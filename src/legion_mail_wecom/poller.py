"""收进站：企业微信智能机器人长连接（`aibot_msg_callback`）收到 → InboundItem → 落本地队。

为什么要「后台长连接 + 本地队」而不是在 `mail_poll` 里现拉 —— 跟 `legion-mail-telegram` /
`legion-mail-feishu` / `legion-mail-dingtalk` 同一条口径：

- 契约的时延约束：`mail_poll` **不许长轮询阻塞**（`tools/call` 上限 120s，而 legion 那边
  的 ingress 线程只有一条 —— 卡住就整条通道停摆）。所以 `mail_poll` 只从队里拿。
- 推送型通道的「推」由 server 进程自己收：企业微信是 `wss://openws.work.weixin.qq.com`
  长连接（server 主动连出去，不需要公网地址）。
- 落盘队列 + legion 的游标（本地 seq）解出契约义务 4：legion 崩溃后拿同一个 cursor
  重拉，我们还能给同一批。

⚠️ 入站附件（图片 / 文件）是加密的（`url` + `aeskey`，AES-256-CBC / PKCS#7 补到 32 字节），
而且 `url` 只有 **5 分钟**有效 —— 所以 ingest 那一刻就把字节拉下来解好、落成 base64。
拉不到 / 解不开 / 太大 ⇒ `unavailable`，**不整批失败、不静默丢**。
"""

from __future__ import annotations

import base64
import mimetypes
import time
from datetime import UTC, datetime
from typing import Any

from .store import State
from .wecom import WeComClient

#: 契约：单条 item 的附件总字节 ≤ 4 MiB（**base64 之后**）—— 超了走 unavailable。
MAX_ATTACHMENT_B64_TOTAL = 4 * 1024 * 1024

#: `chattype`：单聊 / 群聊（企业微信的取值就是这个英文小写）。
CHAT_SINGLE = "single"
CHAT_GROUP = "group"


def rfc3339_from_epoch(secs: float | None) -> str:
    if secs is None:
        secs = time.time()
    return datetime.fromtimestamp(float(secs), tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _dict(v: Any) -> dict[str, Any]:
    return v if isinstance(v, dict) else {}


# ───────────────────────── 地址 ─────────────────────────


def conversation_id(body: dict[str, Any]) -> str:
    """这条消息属于哪个会话：单聊是 `from.userid`，群聊是 `chatid`。"""
    if str(body.get("chattype") or "") == CHAT_GROUP:
        return str(body.get("chatid") or "")
    return str(_dict(body.get("from")).get("userid") or "")


def from_address(body: dict[str, Any]) -> str | None:
    """入站消息的 `from` 地址 —— 地址的 local 部分是「回到哪儿去」。

    - 单聊（chattype="single"）：`<userid>@user.wecom.local` → 发回去 `chatid=userid, chat_type=1`
    - 群聊（chattype="group"）：`<chatid>@group.wecom.local` → 发回去 `chatid=chatid, chat_type=2`

    用**子域**（`user.` / `group.`）区分人和群 —— userid / chatid 都没有硬性前缀可当判据。
    """
    conv = conversation_id(body)
    if not conv:
        return None
    if str(body.get("chattype") or "") == CHAT_GROUP:
        return f"{conv}@group.wecom.local"
    return f"{conv}@user.wecom.local"


# ───────────────────────── 文本 ─────────────────────────


def extract_text(msgtype: str, body: dict[str, Any]) -> str:
    """从一条入站消息里抠出正文。目前只有 text 有正文（图片 / 文件走附件）。"""
    if msgtype == "text":
        t = _dict(body.get("text"))
        return str(t.get("content") or "")
    return ""


# ───────────────────────── 附件 ─────────────────────────


def sniff_mime(raw: bytes) -> str | None:
    """入站图片没文件名（`filename` 是 None）—— 从字节头猜一个 mime。"""
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith(b"GIF87a") or raw.startswith(b"GIF89a"):
        return "image/gif"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    if raw.startswith(b"BM"):
        return "image/bmp"
    return None


def _media_sources(msgtype: str, body: dict[str, Any]) -> list[dict[str, Any]]:
    """一条消息里带的资源：企业微信长连接把 `url` + `aeskey` 放在 `body[msgtype]` 里。"""
    out: list[dict[str, Any]] = []
    if msgtype == "image":
        m = _dict(body.get("image"))
        if m.get("url"):
            out.append({"url": str(m["url"]), "aeskey": str(m.get("aeskey") or ""), "filename": None})
    elif msgtype == "file":
        m = _dict(body.get("file"))
        if m.get("url"):
            fname = m.get("filename") or m.get("file_name")
            out.append(
                {
                    "url": str(m["url"]),
                    "aeskey": str(m.get("aeskey") or ""),
                    "filename": str(fname) if fname else None,
                }
            )
    elif msgtype in ("video", "voice"):
        m = _dict(body.get(msgtype))
        if m.get("url"):
            fname = m.get("filename") or m.get("file_name")
            out.append(
                {
                    "url": str(m["url"]),
                    "aeskey": str(m.get("aeskey") or ""),
                    "filename": str(fname) if fname else None,
                }
            )
    return out


def _unavailable(
    url: str,
    reason: str,
    *,
    filename: str | None,
    mime: str | None,
) -> dict[str, Any]:
    return {
        "external_ref": url,
        "bytes": {"kind": "unavailable", "reason": reason, "upstream": {"url": url}},
        "filename": filename,
        "mime": mime,
        "transcript": None,
    }


def _collect_attachments(
    msgtype: str, body: dict[str, Any], client: WeComClient | None
) -> list[dict[str, Any]]:
    """把消息里的资源逐个下载 + 解密成字节（现在就做 —— 企业微信的 url 只有 5 分钟）。

    失败 / 超限 ⇒ `unavailable`，**不整批失败、不静默丢**。
    """
    out: list[dict[str, Any]] = []
    budget = MAX_ATTACHMENT_B64_TOTAL

    for src in _media_sources(msgtype, body):
        url = src["url"]
        aeskey = src["aeskey"]
        filename = src.get("filename")
        mime = mimetypes.guess_type(filename)[0] if filename else None

        if client is None:
            out.append(_unavailable(url, "没装企业微信客户端（离线建 item）", filename=filename, mime=mime))
            continue

        try:
            raw, header_name = client.download_attachment(url, aeskey)
        except Exception as e:  # noqa: BLE001 - 一条附件失败不整批失败（WeComError 也一样）
            out.append(_unavailable(url, f"拿不到资源：{e}", filename=filename, mime=mime))
            continue

        # 企业微信的帧里**不带文件名**（file 帧只有 url + aeskey）—— 真名在响应头里
        filename = filename or header_name
        mime = mimetypes.guess_type(filename)[0] if filename else None

        b64 = base64.b64encode(raw).decode("ascii")
        if len(b64) > budget:
            out.append(
                _unavailable(
                    url,
                    f"附件太大：{len(raw)} 字节（base64 后 {len(b64)} > 4 MiB 上限）",
                    filename=filename,
                    mime=mime,
                )
            )
            continue
        budget -= len(b64)
        out.append(
            {
                "external_ref": url,
                "bytes": {"kind": "base64", "data": b64},
                "filename": filename,
                # 文件名猜得出来（.txt → text/plain）就先用文件名；图片没名字 ⇒ 看字节头
                "mime": mime or sniff_mime(raw),
                "transcript": None,
            }
        )
    return out


# ───────────────────────── 消息 → item ─────────────────────────


def build_item(
    body: dict[str, Any],
    client: WeComClient | None,
    *,
    now: float | None = None,
) -> dict[str, Any] | None:
    """一条 `aibot_msg_callback` 的 `body` → 契约里的 `InboundItem`；缺字段 ⇒ `None`。"""
    msgid = body.get("msgid")
    conv = conversation_id(body)
    if not msgid or not conv:
        return None
    from_addr = from_address(body)
    if not from_addr:
        return None

    msgtype = str(body.get("msgtype") or "")
    text = extract_text(msgtype, body)
    attachments = _collect_attachments(msgtype, body, client)

    return {
        # 上游稳定 id：同一条消息重投时不变（企业微信 msgid 是 32 位 hex）
        "external_id": f"wc:{conv}:{msgid}",
        "from": from_addr,
        "from_name": _dict(body.get("from")).get("name") or None,
        "subject": "",
        "text": text,
        # ⚠️ 实测这条回调里**没有**时间戳字段 —— 用收到的时候
        "timestamp": rfc3339_from_epoch(now),
        "reply_to": None,  # 回调里没有「在回哪条」的字段
        "attachments": attachments,
        "raw": body,
    }


class WeComSink:
    """长连接回调 → 本地队。只做「收下来」：映射、去重、落队、记错。"""

    def __init__(self, client: WeComClient | None, state: State, *, logger: Any = None) -> None:
        self.client = client
        self.state = state
        self._logger = logger

    def _log(self, msg: str) -> None:
        if self._logger is not None:
            self._logger(msg)

    # ───── 长连接状态（`WeComClient.start` 的钩子调） ─────

    def mark_connected(self) -> None:
        self.state.set_connected(True)
        self.state.set_last_error(None)
        self.state.set_auth_error(None)

    def mark_disconnected(self, detail: str | None = None) -> None:
        self.state.set_connected(False)
        if detail:
            self.state.set_last_error(detail)

    def mark_auth_error(self, detail: str) -> None:
        self.state.set_connected(False)
        self.state.set_auth_error(detail)
        self.state.set_last_error(detail)

    # ───── 回调 ─────

    def ingest_frame(self, frame: dict[str, Any]) -> None:
        """一条 `aibot_msg_callback` 整帧 → 必要时落队并记去重。

        `headers.req_id` 要记进 `state.req_ids`（按会话地址）—— 企业微信的图片 / 文件回复
        只能透传它（24 小时窗口）。**重复消息也要更新 req_id**（重投带的是新的 req_id）。
        """
        body = _dict(frame.get("body"))
        if not body:
            return
        msgid = body.get("msgid")
        if not msgid:
            return

        addr = from_address(body)
        req_id = _dict(frame.get("headers")).get("req_id")
        if addr and req_id:
            self.state.remember_req_id(addr, str(req_id))

        if self.state.seen_message(str(msgid)):
            return
        try:
            item = build_item(body, self.client)
        except Exception as e:  # noqa: BLE001 - 一条坏消息不能卡死后面
            self.state.set_last_error(f"build_item 失败：{e!r}")
            return
        if item is not None:
            self.state.append_item(item)
        self.state.mark_seen(str(msgid))
        self.state.set_last_error(None)


class Poller:
    """把 `WeComClient` 的长连接挂上 sink —— 只负责收进本地队，不碰 `mail_poll` 那条路。"""

    def __init__(
        self,
        client: WeComClient,
        state: State,
        *,
        logger: Any = None,
    ) -> None:
        self.client = client
        self.state = state
        self._logger = logger
        self.sink = WeComSink(client, state, logger=logger)
        self._started = False

    def start(self) -> None:
        if self._started:
            return
        self.state.set_connected(False)
        self.client.start(
            self.sink.ingest_frame,
            on_connected=self.sink.mark_connected,
            on_disconnected=self.sink.mark_disconnected,
            on_auth_error=self.sink.mark_auth_error,
        )
        self._started = True

    def stop(self) -> None:
        if not self._started:
            return
        try:
            self.client.stop()
        finally:
            self._started = False
            self.state.set_connected(False)
