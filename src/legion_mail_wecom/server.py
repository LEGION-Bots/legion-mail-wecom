"""`legion-mail-wecom` —— 企业微信智能机器人（aibot · WebSocket 长连接）作为 legion 的一条 MCP 投递通道。

契约：`legion` 仓 `docs/plans/1229-mcp-mail-channel.md`。
同一个 MCP server 上四个固定名字的工具：

| 工具 | 干什么 |
|---|---|
| `mail_status` | 此刻能不能收发（`ready` / `channel` / `detail` / `need`） |
| `mail_identity` | 上游账号的稳定标识（`bot<bot_id>`，bot_id 就是智能机器人的 BotID） |
| `mail_poll` | 从本地队里拉一批（`cursor` → `items` + `next_cursor`） |
| `mail_send` | 发一条（按 `message_id` 幂等） |

⚠️ 返回必须**原样**是契约里那段 JSON：成功时 `content[0].text` = JSON；
失败时 `isError: true` 且 `content[0].text` = `{"kind","detail","need"?}`。
所以这里直接返回 `CallToolResult`，**不走** SDK 的异常包装
（SDK 会给 ToolError 的文本加 `Error executing tool <name>: ` 前缀 —— 那样就不是 JSON 了）。

⚠️ 地址的形状（`parse_to` 读的就是它）：

- 单聊（`chattype="single"`）：`<userid>@user.wecom.local` → `aibot_send_msg` 的 `chatid=userid, chat_type=1`
- 群聊（`chattype="group"`）：`<chatid>@group.wecom.local` → `chatid=chatid, chat_type=2`

用子域区分人和群，**不猜 local 的长度/前缀**（userid、chatid 都没有硬性前缀可当判据）。

⚠️ 出站两条路（实测）：

- **文字** → `aibot_send_msg` + `msgtype: markdown`（`aibot_respond_msg` 没有 text 这个 msgtype，
  发 text 回 `40008 invalid message type`）。
- **图片 / 文件** → 只能走 `aibot_respond_msg` 的 `image` / `file`（`aibot_send_msg` 只支持
  markdown / template_card），要透传**该会话最近一条入站消息的 `req_id`**（24 小时窗口）。
  所以给一个没回过话的会话发附件 = `fatal`。
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, TextContent

from .poller import Poller
from .store import CursorError, State
from .wecom import WeComClient, WeComError

CHANNEL = "wecom"
SINGLE_DOMAIN = "user.wecom.local"
GROUP_DOMAIN = "group.wecom.local"
BOT_ID_ENV = "WECOM_BOT_ID"
BOT_SECRET_ENV = "WECOM_BOT_SECRET"

#: 这些后缀的附件走「图片」消息（能直接看），其余走「文件」消息。
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".bmp"}

#: 企业微信 markdown 消息体的字节上限（官方：不超过 20480 字节，utf8）。
MAX_MARKDOWN_BYTES = 20480


# ───────────────────────── 契约里的两种返回 ─────────────────────────


def _ok(payload: dict[str, Any]) -> CallToolResult:
    text = json.dumps(payload, ensure_ascii=False)
    return CallToolResult(content=[TextContent(type="text", text=text)], is_error=False)


def _err(kind: str, detail: str, *, need: str | None = None) -> CallToolResult:
    payload: dict[str, Any] = {"kind": kind, "detail": detail}
    if kind == "not_ready":
        payload["need"] = need or "reauth"
    text = json.dumps(payload, ensure_ascii=False)
    return CallToolResult(content=[TextContent(type="text", text=text)], is_error=True)


# ───────────────────────── 编排 ─────────────────────────


class App:
    """四个工具的全部逻辑。测试注入 `client`（假的 WeComClient）就能跑。"""

    def __init__(
        self,
        *,
        bot_id: str,
        bot_secret: str,
        state: State,
        client: Any = None,
    ) -> None:
        self.bot_id = (bot_id or "").strip()
        self.bot_secret = (bot_secret or "").strip()
        self.state = state
        self.client = (
            client
            if client is not None
            else (WeComClient(self.bot_id, self.bot_secret) if self.bot_id and self.bot_secret else None)
        )
        self.poller: Poller | None = None

    # ───── 就绪 ─────

    def status_payload(self) -> dict[str, Any]:
        """`mail_status` 的返回（契约表）。**不抛异常** —— 失败也要有那一格。

        企业微信没有「换个 token 看凭据对不对」的 REST 接口 —— 凭据对不对，只有订阅
        （`aibot_subscribe`）那一帧能说。所以 `auth_error` 由长连接那边回填。
        """
        if not self.bot_id or not self.bot_secret or self.client is None:
            return {
                "ready": False,
                "channel": CHANNEL,
                "detail": (
                    f"没有 {BOT_ID_ENV} / {BOT_SECRET_ENV} —— 在 MCP 面板装这个 server 时"
                    "填企业微信智能机器人的 BotID 和 Secret"
                ),
                "need": "config",
            }
        if self.state.auth_error:
            return {
                "ready": False,
                "channel": CHANNEL,
                "detail": self.state.auth_error,
                "need": "reauth",
            }
        if not self.state.connected:
            last = self.state.last_error
            detail = f"企业微信凭据（bot {self.bot_id}）已配置，但长连接未建立"
            detail += f" —— {last}" if last else " —— 正在连接"
            return {"ready": False, "channel": CHANNEL, "detail": detail, "need": "config"}
        return {
            "ready": True,
            "channel": CHANNEL,
            "detail": f"已连上企业微信机器人（bot {self.bot_id}）；长连接在线",
        }

    def _require_ready(self) -> None:
        status = self.status_payload()
        if not status["ready"]:
            raise WeComError(
                status["detail"],
                kind="not_ready",
                need=status.get("need") or "reauth",
            )

    # ───── 身份 ─────

    def identity_payload(self) -> dict[str, Any]:
        if not self.bot_id or not self.bot_secret or self.client is None:
            return {"identity": None}
        if self.state.auth_error:
            return {"identity": None}
        return {"identity": f"bot{self.bot_id}"}

    # ───── 入站 ─────

    def poll_payload(self, cursor: str) -> dict[str, Any]:
        self._require_ready()
        try:
            return self.state.poll(cursor)
        except CursorError as e:
            raise WeComError(str(e), kind="fatal") from e

    # ───── 出站 ─────

    def send_payload(
        self,
        *,
        message_id: str,
        to: str,
        subject: str = "",
        text: str = "",
        reply_to_ext: str | None = None,
        attachments: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """发一条。

        - 文字 → `aibot_send_msg`（markdown），**不需要** reply 窗口。
        - 图片 / 文件 → 上传拿 `media_id`，再 `aibot_respond_msg`（要该会话的入站 `req_id`）。
        - `reply_to_ext` 收下但**不用** —— 企业微信没有「回某条消息」的接口。
        """
        # 契约义务 1：按 message_id 幂等 —— 发了的再投，回同一个回执
        if not message_id:
            raise WeComError("message_id 是空的 —— 没有幂等键就不许发", kind="fatal")

        cached = self.state.get_sent(message_id)
        if cached is not None:
            return cached

        self._require_ready()
        assert self.client is not None

        target, ident = parse_to(to)
        chatid = target[1]
        chat_type = 1 if target[0] == "user" else 2

        atts = list(attachments or [])
        body = text or ""
        if not body.strip() and not atts:
            raise WeComError("text 和 attachments 都是空的 —— 没什么可发的", kind="fatal")

        reply_req_id: str | None = None
        if atts:
            # 图片 / 文件只能走「回复」那条路 —— 得有一个 24 小时内的入站 req_id
            reply_req_id = self.state.last_req_id(to)
            if not reply_req_id:
                raise WeComError(
                    f"{to} 还没有一条 24 小时内的入站消息 —— 企业微信的图片 / 文件只能走 "
                    "aibot_respond_msg（透传入站 req_id 的回复窗口），让对方先给机器人发一条",
                    kind="fatal",
                )

        first_external: str | None = None

        if body.strip():
            nbytes = len(body.encode("utf-8"))
            if nbytes > MAX_MARKDOWN_BYTES:
                raise WeComError(
                    f"text 太长：{nbytes} 字节 > 企业微信 markdown 的 {MAX_MARKDOWN_BYTES} 字节上限",
                    kind="fatal",
                )
            send_req = f"aibot_send_msg_{uuid.uuid4().hex}"
            self.client.send_markdown(chatid, chat_type, body, req_id=send_req)
            first_external = f"wc:{ident}:{send_req}"

        for a in atts:
            path = a.get("path")
            name = a.get("name") or (os.path.basename(path) if path else "")
            if not path:
                raise WeComError("附件缺 path", kind="fatal")
            if not Path(path).is_file():
                raise WeComError(f"附件不存在：{path}", kind="fatal")
            data = Path(path).read_bytes()
            suffix = Path(name or path).suffix.lower()
            media_type = "image" if suffix in IMAGE_SUFFIXES else "file"
            media_id = self.client.upload_media(data, media_type, name or os.path.basename(path))
            assert reply_req_id is not None
            self.client.respond_media(reply_req_id, media_type, media_id)
            if first_external is None:
                first_external = f"wc:{ident}:{media_id}"

        assert first_external is not None
        receipt = {
            "external_id": first_external,
            "sent_at": datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        self.state.remember_sent(message_id, receipt)
        return receipt

    # ───── 后台长连接 ─────

    def start_poller(self) -> None:
        if self.client is None or self.poller is not None:
            return
        self.poller = Poller(self.client, self.state)
        self.poller.start()

    def stop_poller(self) -> None:
        if self.poller is not None:
            self.poller.stop()
            self.poller = None


# ───────────────────────── 地址 ─────────────────────────


def parse_to(to: str) -> tuple[tuple[str, str], str]:
    """`<userid>@user.wecom.local` / `<chatid>@group.wecom.local` → `(("user"|"group", id), id)`。

    不是这两样中的一种，或有空 local ⇒ fatal。
    """
    local, sep, domain = (to or "").partition("@")
    if not sep or not local:
        raise WeComError(
            f"to {to!r} 不是合法地址（要 <userid>@user.wecom.local 或 <chatid>@group.wecom.local）",
            kind="fatal",
        )
    d = domain.lower()
    if d == SINGLE_DOMAIN:
        return ("user", local), local
    if d == GROUP_DOMAIN:
        return ("group", local), local
    raise WeComError(
        f"to {to!r} 的域是 {domain!r}，不是 {SINGLE_DOMAIN} / {GROUP_DOMAIN} —— 这封信不该这条通道发",
        kind="fatal",
    )


# ───────────────────────── MCP 接线 ─────────────────────────


def _call(fn: Callable[[], CallToolResult]) -> CallToolResult:
    """把 `WeComError` 翻成契约的错误 JSON；别的异常不许变成 `retryable`。"""
    try:
        return fn()
    except WeComError as e:
        return _err(e.kind, e.detail, need=e.need)
    except Exception as e:  # noqa: BLE001
        # 认不出来的错 ⇒ fatal（跟 McpAdapter 对「认不出来」的处理一致）
        return _err("fatal", f"legion-mail-wecom 内部错误：{type(e).__name__}: {e}")


def build_server(app: App) -> MCPServer:
    mcp = MCPServer(
        name="legion-mail-wecom",
        instructions=(
            "企业微信智能机器人（aibot · WebSocket 长连接）作为 legion 的一条 MCP 投递通道。"
            "四个工具：mail_status / mail_identity / mail_poll / mail_send。"
        ),
    )

    @mcp.tool(structured_output=False)
    def mail_status() -> CallToolResult:
        """此刻能不能收发：{ready, channel, detail, need?}"""
        return _call(lambda: _ok(app.status_payload()))

    @mcp.tool(structured_output=False)
    def mail_identity() -> CallToolResult:
        """上游账号的稳定标识：{identity}（企业微信智能机器人的 BotID）"""
        return _call(lambda: _ok(app.identity_payload()))

    @mcp.tool(structured_output=False)
    def mail_poll(cursor: str = "") -> CallToolResult:
        """从本地队里拉一批：入参 {cursor}（第一次是空串），返回 {items, next_cursor}"""
        return _call(lambda: _ok(app.poll_payload(cursor)))

    @mcp.tool(structured_output=False)
    def mail_send(
        message_id: str,
        to: str,
        subject: str = "",
        text: str = "",
        reply_to_ext: str | None = None,
        attachments: list[dict[str, Any]] | None = None,
    ) -> CallToolResult:
        """发一条（按 message_id 幂等）：返回 {external_id, sent_at}"""
        return _call(
            lambda: _ok(
                app.send_payload(
                    message_id=message_id,
                    to=to,
                    subject=subject,
                    text=text,
                    reply_to_ext=reply_to_ext,
                    attachments=attachments,
                )
            )
        )

    return mcp


def app_from_env() -> App:
    return App(
        bot_id=os.environ.get(BOT_ID_ENV, ""),
        bot_secret=os.environ.get(BOT_SECRET_ENV, ""),
        state=State(),
    )
