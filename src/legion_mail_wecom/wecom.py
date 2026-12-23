"""企业微信智能机器人（aibot）WebSocket 长连接的最小协议层（只碰协议，不碰编排）。

凭据：`WECOM_BOT_ID` / `WECOM_BOT_SECRET` 从环境变量来（MCP 配置里 `${secret:...}` 展开的），
**不进任何工具参数** —— 契约里「凭据不进契约」那条。

这条路只有**一条连接**：企业微信规定每个机器人同一时间只能保持 1 条有效长连接，新连接订阅成功
会踢掉旧连接。所以收（`aibot_msg_callback`）和发全走同一条 ws —— 不像钉钉 / 飞书那样
「长连接收 + HTTP 发」。**没有 REST 发送接口**。

帧格式统一 `{"cmd", "headers": {"req_id"}, "body"}`；每条请求都会收到一条
`{"headers": {"req_id"}, "errcode", "errmsg", "body"?}` 的回执（按 req_id 配对）。

| 命令 | 方向 | 干什么 |
|---|---|---|
| `aibot_subscribe` | → | 连接后第一帧：`{bot_id, secret}` |
| `ping` | → | 心跳（30 秒一次） |
| `aibot_send_msg` | → | 主动推送：`chatid` + `chat_type`（1 单聊 / 2 群聊）+ `msgtype: markdown` |
| `aibot_respond_msg` | → | 回复（**透传入站帧的 req_id**，24 小时窗口内）：`stream` / `image` / `file` / `template_card` |
| `aibot_upload_media_init` / `_chunk` / `_finish` | → | 素材上传三步（图片 / 文件的 `media_id` 只能这么拿） |
| `aibot_msg_callback` | ← | 入站消息 |

⚠️ 实测：`aibot_respond_msg` **没有 `text` 这个 msgtype**（发 text 回 `40008 invalid message type`）。
所以文字走 `aibot_send_msg` 的 markdown；`aibot_respond_msg` 只用来回图片 / 文件
（`aibot_send_msg` 只支持 markdown / template_card）。

错误分三档，跟契约的错误形状对齐（`kind ∈ {not_ready, retryable, fatal}`）：

| 上游 | kind | need |
|---|---|---|
| 订阅被拒（BotID / Secret 错、没开「API 模式 → 长连接」） | not_ready | reauth |
| 限流（45009）/ 回执超时 / 连接断了 | retryable | — |
| 其它 errcode（40008 invalid message type…） | fatal | — |
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import threading
import time
import uuid
from collections.abc import Callable
from typing import Any
from urllib.parse import unquote

import httpx

WS_URL = "wss://openws.work.weixin.qq.com"

#: 素材上传：单片的原始字节上限（base64 编码前）；最多 100 片（≈ 50 MiB）。
CHUNK_SIZE = 512 * 1024
MAX_CHUNKS = 100

#: 心跳间隔（官方文档建议 30 秒）。
HEARTBEAT_SECS = 30.0

#: 一条请求等回执的默认上限。
ACK_TIMEOUT = 15.0

#: 企业微信「接口调用超过限制」的经典 errcode —— 可重试。
CODE_FREQ_LIMIT = 45009


class WeComError(Exception):
    """一次企业微信调用的失败。`kind` 直接对应契约里的三档。"""

    def __init__(
        self,
        detail: str,
        *,
        kind: str = "retryable",
        need: str = "reauth",
        code: Any = None,
    ) -> None:
        super().__init__(detail)
        self.detail = detail
        self.kind = kind
        self.need = need
        self.code = code

    def contract_payload(self) -> dict[str, Any]:
        """契约里 `isError` 的那段 JSON。"""
        out: dict[str, Any] = {"kind": self.kind, "detail": self.detail}
        if self.kind == "not_ready":
            out["need"] = self.need
        return out


# ───────────────────────── 附件解密 ─────────────────────────


def decrypt_attachment(encrypted: bytes, aeskey: str) -> bytes:
    """长连接入站的图片 / 文件是加密的：AES-256-CBC，`aeskey` 是 base64 的 32 字节密钥
    （IV 取 key 的前 16 字节），明文按 PKCS#7 **填充到 32 字节的倍数**（不是 AES 默认的 16）。

    所以不能交给库自带的 unpad —— 要关掉自动去填充再自己按 32 去。（跟官方 SDK 一致）
    """
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    if not encrypted:
        raise WeComError("附件是空的 —— 没法解密", kind="fatal")
    padded = aeskey.strip()
    padded += "=" * (-len(padded) % 4)
    try:
        key = base64.b64decode(padded)
    except Exception as e:  # noqa: BLE001 - 解码失败就是 aeskey 坏了
        raise WeComError(f"aeskey 不是合法 base64：{e}", kind="fatal") from e
    if len(key) != 32:
        raise WeComError(f"aeskey 解出来 {len(key)} 字节，不是 32 字节的 AES-256 密钥", kind="fatal")
    iv = key[:16]

    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    try:
        out = decryptor.update(encrypted) + decryptor.finalize()
    except Exception as e:  # noqa: BLE001 - 密文坏了 / 密钥不对
        raise WeComError(f"附件解密失败：{e}", kind="fatal") from e

    pad_len = out[-1]
    if pad_len < 1 or pad_len > 32 or pad_len > len(out):
        raise WeComError(f"解密后的 PKCS#7 填充值不合法：{pad_len}", kind="fatal")
    if any(b != pad_len for b in out[-pad_len:]):
        raise WeComError("解密后的 PKCS#7 填充字节不一致（aeskey 不对？）", kind="fatal")
    return out[:-pad_len]


# ───────────────────────── 客户端 ─────────────────────────


class WeComClient:
    """企业微信智能机器人的同步外衣 —— 底下是一条 asyncio 管理的 WebSocket 长连接。

    - `start()` 起后台线程：连 ws → `aibot_subscribe` → 心跳 → 断线重连（指数退避）
    - 入站帧 `aibot_msg_callback` → `on_frame(frame)`（在**工作线程**里跑，不堵收帧循环）
    - 出站（`send_markdown` / `respond_stream` / `respond_media` / `upload_media`）都是
      线程安全的同步调用：往那条 ws 里塞一帧、按 `req_id` 等回执。
    """

    def __init__(
        self,
        bot_id: str,
        secret: str,
        *,
        ws_url: str | None = None,
        timeout: float = ACK_TIMEOUT,
        http: httpx.Client | None = None,
    ) -> None:
        self.bot_id = (bot_id or "").strip()
        self.secret = (secret or "").strip()
        self.ws_url = (ws_url or os.environ.get("LEGION_MAIL_WECOM_WS_URL") or WS_URL).strip()
        self._timeout = timeout
        self._http = http or httpx.Client(timeout=timeout)

        self._lock = threading.RLock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._main_task: asyncio.Task[None] | None = None
        self._thread: threading.Thread | None = None
        self._ws: Any = None
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._connected = False
        self._stop_flag = False

        self._on_frame: Callable[[dict[str, Any]], None] | None = None
        self._on_connected: Callable[[], None] | None = None
        self._on_disconnected: Callable[[str | None], None] | None = None
        self._on_auth_error: Callable[[str], None] | None = None

    # ───────────────────────── 生命周期 ─────────────────────────

    @property
    def connected(self) -> bool:
        return self._connected

    def start(
        self,
        on_frame: Callable[[dict[str, Any]], None],
        *,
        on_connected: Callable[[], None] | None = None,
        on_disconnected: Callable[[str | None], None] | None = None,
        on_auth_error: Callable[[str], None] | None = None,
    ) -> None:
        """起后台线程连长连接（幂等：已经在跑就什么都不做）。"""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_flag = False
            self._on_frame = on_frame
            self._on_connected = on_connected
            self._on_disconnected = on_disconnected
            self._on_auth_error = on_auth_error
            self._thread = threading.Thread(
                target=self._thread_main, name="legion-mail-wecom-ws", daemon=True
            )
            self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """停：取消重连循环（顺带关 ws）、等线程退出。"""
        self._stop_flag = True
        loop = self._loop
        task = self._main_task
        if loop is not None and task is not None:
            try:
                loop.call_soon_threadsafe(task.cancel)
            except Exception:  # noqa: BLE001 - loop 已经关了就算了
                pass
        thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout)
        self._thread = None
        self._loop = None
        self._main_task = None
        self._connected = False

    def _thread_main(self) -> None:  # pragma: no cover - 线程主循环，靠 e2e_stub 的真 ws 覆盖
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        with self._lock:
            self._loop = loop
        try:
            task = loop.create_task(self._run_forever())
            self._main_task = task
            try:
                loop.run_until_complete(task)
            except asyncio.CancelledError:
                pass
        finally:
            try:
                loop.close()
            except Exception:  # noqa: BLE001
                pass

    # ───────────────────────── 连 / 断 / 订阅 ─────────────────────────

    async def _run_forever(self) -> None:
        import websockets  # 延迟导入：没装也还能 import 本模块看文档

        backoff = 1.0
        while not self._stop_flag:
            err: str | None = None
            try:
                async with websockets.connect(
                    self.ws_url, ping_interval=None, open_timeout=15, max_size=None
                ) as ws:
                    self._ws = ws
                    await self._subscribe(ws)
                    self._connected = True
                    self._fire(self._on_connected)
                    backoff = 1.0
                    hb = asyncio.create_task(self._heartbeat(ws))
                    try:
                        async for raw in ws:
                            self._dispatch(raw)
                    finally:
                        hb.cancel()
            except WeComError as e:
                if e.kind == "not_ready":
                    self._fire(self._on_auth_error, e.detail)
                err = e.detail
            except Exception as e:  # noqa: BLE001 - 线程不能死；断线了就重连
                err = f"{type(e).__name__}: {e}"
            finally:
                self._connected = False
                self._ws = None
                self._pending.clear()
                self._fire(self._on_disconnected, err if not self._stop_flag else None)
            if self._stop_flag:
                break
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30.0)

    def _fire(self, cb: Callable[..., None] | None, *args: Any) -> None:
        if cb is None:
            return
        try:
            cb(*args)
        except Exception:  # noqa: BLE001 - 回调炸了不能把连接带死
            pass

    async def _subscribe(self, ws: Any) -> None:
        """连接后第一帧：`aibot_subscribe`（`bot_id` + `secret`），等同 req_id 的回执。"""
        req_id = str(uuid.uuid4())
        await ws.send(
            json.dumps(
                {
                    "cmd": "aibot_subscribe",
                    "headers": {"req_id": req_id},
                    "body": {"bot_id": self.bot_id, "secret": self.secret},
                },
                ensure_ascii=False,
            )
        )
        deadline = time.monotonic() + self._timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise WeComError("订阅企业微信长连接超时（没等到回执）", kind="retryable")
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
            except TimeoutError as e:
                raise WeComError("订阅企业微信长连接超时（没等到回执）", kind="retryable") from e
            try:
                obj = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            if (obj.get("headers") or {}).get("req_id") != req_id:
                self._dispatch(raw)
                continue
            code = obj.get("errcode")
            if code in (0, "0"):
                return
            msg = str(obj.get("errmsg") or "")
            raise WeComError(
                f"企业微信拒了订阅（errcode {code}）：{msg} —— 去企业微信管理后台核对 BotID / Secret，"
                "并确认智能机器人的「API 模式」选的是「长连接」",
                kind="not_ready",
                need="reauth",
                code=code,
            )

    async def _heartbeat(self, ws: Any) -> None:
        """每 30 秒 `ping` 一次；超时没回执就关连接（让外层重连）。"""
        while True:
            await asyncio.sleep(HEARTBEAT_SECS)
            req_id = f"ping_{uuid.uuid4().hex[:12]}"
            fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
            self._pending[req_id] = fut
            try:
                await ws.send(json.dumps({"cmd": "ping", "headers": {"req_id": req_id}}))
                await asyncio.wait_for(fut, timeout=10.0)
            except Exception:  # noqa: BLE001 - 心跳失败 ⇒ 断掉重连
                try:
                    await ws.close()
                except Exception:  # noqa: BLE001
                    pass
                return
            finally:
                self._pending.pop(req_id, None)

    # ───────────────────────── 收帧 ─────────────────────────

    def _dispatch(self, raw: str | bytes) -> None:
        try:
            obj = json.loads(raw)
        except ValueError:
            return
        if not isinstance(obj, dict):
            return
        req_id = (obj.get("headers") or {}).get("req_id")
        if req_id and req_id in self._pending:
            fut = self._pending[req_id]
            if not fut.done():
                fut.set_result(obj)
            return
        if obj.get("cmd") == "aibot_msg_callback":
            self._spawn_frame(obj)
            return
        # aibot_event_callback / pong 的意外回执等：不收，也不要紧

    def _spawn_frame(self, frame: dict[str, Any]) -> None:
        cb = self._on_frame
        if cb is None:
            return

        def call() -> None:
            try:
                cb(frame)
            except Exception:  # noqa: BLE001 - 一条坏消息不能把收帧循环带死
                pass

        loop = self._loop
        if loop is not None:
            loop.run_in_executor(None, call)

    # ───────────────────────── 发帧 ─────────────────────────

    async def _request(
        self,
        cmd: str,
        body: dict[str, Any] | None,
        *,
        req_id: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        ws = self._ws
        if ws is None or not self._connected:
            raise WeComError("长连接不在线 —— 企业微信这条 ws 没连上", kind="not_ready", need="config")
        req = req_id or f"{cmd}_{uuid.uuid4().hex}"
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[req] = fut
        frame: dict[str, Any] = {"cmd": cmd, "headers": {"req_id": req}}
        if body is not None:
            frame["body"] = body
        try:
            await ws.send(json.dumps(frame, ensure_ascii=False))
        except Exception as e:  # noqa: BLE001
            self._pending.pop(req, None)
            raise WeComError(f"{cmd} 发送失败：{e}", kind="retryable") from e
        try:
            return await asyncio.wait_for(fut, timeout=timeout or self._timeout)
        except TimeoutError as e:
            raise WeComError(f"{cmd} 等回执超时（{timeout or self._timeout}s）", kind="retryable") from e
        finally:
            self._pending.pop(req, None)

    def _call(self, coro: Any, *, timeout: float | None = None) -> dict[str, Any]:
        """同步外衣：把协程丢进那个后台 loop，等它回来。"""
        loop = self._loop
        if loop is None or not loop.is_running():
            raise WeComError("长连接没起来（后台线程不在）", kind="not_ready", need="config")
        fut = asyncio.run_coroutine_threadsafe(coro, loop)
        wait = (timeout or self._timeout) + 5.0
        try:
            return fut.result(timeout=wait)
        except TimeoutError as e:
            fut.cancel()
            raise WeComError("等企业微信回执超时（整体）", kind="retryable") from e

    @staticmethod
    def _check_ack(what: str, ack: dict[str, Any]) -> dict[str, Any]:
        code = ack.get("errcode")
        if code in (0, "0"):
            return ack
        msg = str(ack.get("errmsg") or "")
        if code in (CODE_FREQ_LIMIT, str(CODE_FREQ_LIMIT)):
            raise WeComError(f"{what} 被限流（{code}）：{msg}", kind="retryable", code=code)
        raise WeComError(f"{what} 被拒（errcode {code}）：{msg}", kind="fatal", code=code)

    # ───────────────────────── 出站 ─────────────────────────

    def _require_online(self) -> None:
        if self._ws is None or not self._connected:
            raise WeComError("长连接不在线 —— 企业微信这条 ws 没连上", kind="not_ready", need="config")

    def send_markdown(
        self, chatid: str, chat_type: int, content: str, *, req_id: str | None = None
    ) -> dict[str, Any]:
        """`aibot_send_msg` —— 主动推送一条 markdown（单聊 chat_type=1，群聊 chat_type=2）。"""
        self._require_online()
        body = {
            "chatid": chatid,
            "chat_type": chat_type,
            "msgtype": "markdown",
            "markdown": {"content": content},
        }
        ack = self._call(self._request("aibot_send_msg", body, req_id=req_id))
        return self._check_ack("aibot_send_msg", ack)

    def respond_stream(self, req_id: str, content: str, *, stream_id: str | None = None) -> dict[str, Any]:
        """`aibot_respond_msg` 的 stream 消息（`finish: true` 一次成型）—— 回复窗口内用入站 req_id。"""
        self._require_online()
        body = {
            "msgtype": "stream",
            "stream": {
                "id": stream_id or f"stream_{uuid.uuid4().hex}",
                "finish": True,
                "content": content,
            },
        }
        ack = self._call(self._request("aibot_respond_msg", body, req_id=req_id))
        return self._check_ack("aibot_respond_msg", ack)

    def respond_media(self, req_id: str, media_type: str, media_id: str) -> dict[str, Any]:
        """`aibot_respond_msg` 回一条图片 / 文件（`image` / `file` + `media_id`）。

        ⚠️ `aibot_send_msg` 只支持 markdown / template_card —— 图片 / 文件**只能**走回复窗口。
        """
        if media_type not in ("image", "file", "video", "voice"):
            raise WeComError(f"不认识的媒体类型 {media_type!r}", kind="fatal")
        self._require_online()
        body = {"msgtype": media_type, media_type: {"media_id": media_id}}
        ack = self._call(self._request("aibot_respond_msg", body, req_id=req_id))
        return self._check_ack("aibot_respond_msg", ack)

    def upload_media(self, data: bytes, media_type: str, filename: str) -> str:
        """素材上传三步（init → chunk × N → finish）→ `media_id`。"""
        self._require_online()
        if not data:
            raise WeComError("上传的素材是空的 —— 企业微信拒空素材", kind="fatal")
        total = len(data)
        chunks = max(1, (total + CHUNK_SIZE - 1) // CHUNK_SIZE)
        if chunks > MAX_CHUNKS:
            raise WeComError(f"素材太大：{total} 字节，{chunks} 片 > {MAX_CHUNKS} 片上限", kind="fatal")
        md5 = hashlib.md5(data).hexdigest()
        return self._call(
            self._upload(data, media_type, filename, md5, total, chunks),
            timeout=max(self._timeout, 30.0 + chunks * 2),
        )

    async def _upload(
        self,
        data: bytes,
        media_type: str,
        filename: str,
        md5: str,
        total: int,
        chunks: int,
    ) -> str:
        ack = await self._request(
            "aibot_upload_media_init",
            {
                "type": media_type,
                "filename": filename,
                "total_size": total,
                "total_chunks": chunks,
                "md5": md5,
            },
        )
        self._check_ack("aibot_upload_media_init", ack)
        upload_id = (ack.get("body") or {}).get("upload_id")
        if not upload_id:
            raise WeComError("aibot_upload_media_init 没回 upload_id", kind="fatal")

        for index in range(chunks):
            part = data[index * CHUNK_SIZE : (index + 1) * CHUNK_SIZE]
            b64 = base64.b64encode(part).decode("ascii")
            last: WeComError | None = None
            for attempt in range(3):
                try:
                    ack = await self._request(
                        "aibot_upload_media_chunk",
                        {
                            "upload_id": upload_id,
                            "chunk_index": index,
                            "base64_data": b64,
                        },
                    )
                    self._check_ack("aibot_upload_media_chunk", ack)
                    last = None
                    break
                except WeComError as e:
                    last = e
                    if e.kind != "retryable":
                        raise
                    await asyncio.sleep(0.5 * (attempt + 1))
            if last is not None:
                raise last

        ack = await self._request("aibot_upload_media_finish", {"upload_id": upload_id})
        self._check_ack("aibot_upload_media_finish", ack)
        media_id = (ack.get("body") or {}).get("media_id")
        if not media_id:
            raise WeComError("aibot_upload_media_finish 没回 media_id", kind="fatal")
        return str(media_id)

    # ───────────────────────── 读（下载附件） ─────────────────────────

    def download_attachment(self, url: str, aeskey: str) -> tuple[bytes, str | None]:
        """入站图片 / 文件的 `url`（5 分钟有效）+ `aeskey` → (解密后的字节, 响应头里的文件名)。

        企业微信的 `aibot_msg_callback` 帧里**不带文件名**（`file` 帧只有 `url` + `aeskey`）——
        真名在下载响应的 `Content-Disposition` 里（官方 SDK 也这么取）。
        """
        try:
            resp = self._http.get(url, timeout=120.0)
        except httpx.HTTPError as e:
            raise WeComError(f"下载附件网络错误：{e}", kind="retryable") from e
        if resp.status_code >= 500 or resp.status_code == 429:
            raise WeComError(f"下载附件 HTTP {resp.status_code}", kind="retryable")
        if resp.status_code >= 400:
            raise WeComError(f"下载附件 HTTP {resp.status_code}", kind="fatal")
        if not aeskey:
            # 没给密钥就没法解 —— 把原文当正文只能是错的，明确报出来
            raise WeComError("入站附件没带 aeskey —— 解不了密", kind="fatal")
        name = filename_from_content_disposition(resp.headers.get("content-disposition", ""))
        return decrypt_attachment(resp.content, aeskey), name


def filename_from_content_disposition(value: str) -> str | None:
    """`Content-Disposition` → 文件名（优先 `filename*=UTF-8''…`，其次 `filename=`）。"""
    if not value:
        return None
    m = re.search(r"filename\*\s*=\s*UTF-8''([^;\s]+)", value, re.IGNORECASE)
    if m:
        return unquote(m.group(1))
    m = re.search(r'filename\s*=\s*"?([^";\s]+)"?', value, re.IGNORECASE)
    if m:
        return unquote(m.group(1))
    return None
