"""一个真的 WebSocket 服务端，说企业微信智能机器人那套帧协议 —— 给 `WeComClient` 做协议级测试。"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from typing import Any

import websockets


class FakeGateway:
    """`wss://openws.work.weixin.qq.com` 的替身（ws:// 本机）。

    - 收帧记进 `frames`；按 cmd 回一条 `{headers:{req_id}, errcode, errmsg}` 回执
    - `errcode_by_cmd` 可以按 cmd 注入错误码（40008 / 45009 …）
    - `push_frame()` 服务端主动推一帧（`aibot_msg_callback`）
    """

    def __init__(self, *, bot_id: str = "aib_test", secret: str = "sec_test") -> None:
        self.bot_id = bot_id
        self.secret = secret
        self.frames: list[dict[str, Any]] = []
        self.chunks: list[dict[str, Any]] = []
        self.subscribes = 0
        self.media_seq = 0
        self.errcode_by_cmd: dict[str, int] = {}

        self._ws: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop: asyncio.Event | None = None
        self.port: int | None = None
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        return f"ws://127.0.0.1:{self.port}"

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        assert self._ready.wait(timeout=5), "fake gateway 没起来"

    def stop(self) -> None:
        if self._loop is not None and self._stop is not None:
            try:
                self._loop.call_soon_threadsafe(self._stop.set)
            except Exception:  # noqa: BLE001
                pass
        if self._thread is not None:
            self._thread.join(timeout=5)

    def _run(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        loop.run_until_complete(self._main())

    async def _main(self) -> None:
        self._stop = asyncio.Event()
        async with websockets.serve(self._handle, "127.0.0.1", 0) as srv:
            self.port = srv.sockets[0].getsockname()[1]
            self._ready.set()
            await self._stop.wait()

    async def _handle(self, ws: Any) -> None:
        self._ws = ws
        try:
            async for raw in ws:
                obj = json.loads(raw)
                self.frames.append(obj)
                acks = self._ack_for(obj)
                if acks is not None:
                    await ws.send(json.dumps(acks, ensure_ascii=False))
        except Exception:  # noqa: BLE001 - 客户端断开就这样
            pass
        finally:
            if self._ws is ws:
                self._ws = None

    def _ack_for(self, obj: dict[str, Any]) -> dict[str, Any]:
        cmd = obj.get("cmd")
        req_id = (obj.get("headers") or {}).get("req_id")
        base: dict[str, Any] = {"headers": {"req_id": req_id}}
        if cmd == "aibot_subscribe":
            self.subscribes += 1
            body = obj.get("body") or {}
            if body.get("bot_id") != self.bot_id or body.get("secret") != self.secret:
                return {**base, "errcode": 40001, "errmsg": "invalid credential"}
            return {**base, "errcode": 0, "errmsg": "ok"}
        if cmd in self.errcode_by_cmd:
            return {**base, "errcode": self.errcode_by_cmd[cmd], "errmsg": "injected"}
        if cmd == "aibot_upload_media_init":
            return {**base, "errcode": 0, "errmsg": "ok", "body": {"upload_id": "up_1"}}
        if cmd == "aibot_upload_media_chunk":
            self.chunks.append(obj.get("body") or {})
            return {**base, "errcode": 0, "errmsg": "ok"}
        if cmd == "aibot_upload_media_finish":
            self.media_seq += 1
            return {
                **base,
                "errcode": 0,
                "errmsg": "ok",
                "body": {"media_id": f"media_{self.media_seq}"},
            }
        return {**base, "errcode": 0, "errmsg": "ok"}

    def push_frame(self, frame: dict[str, Any]) -> None:
        """服务端主动给客户端推一帧（`aibot_msg_callback`）。"""
        if self._ws is None:
            raise AssertionError("还没有客户端连上来")
        ws = self._ws

        async def _send() -> None:
            await ws.send(json.dumps(frame, ensure_ascii=False))

        asyncio.run_coroutine_threadsafe(_send(), self._loop).result(timeout=5)


def wait_until(pred, timeout: float = 5.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return bool(pred())
