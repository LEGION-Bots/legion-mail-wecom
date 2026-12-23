"""测试用的假企业微信客户端 + 帧工厂 —— 跟 `WeComClient` 同一套方法名，不打网络。"""

from __future__ import annotations

import base64
from typing import Any

from legion_mail_wecom.wecom import WeComError


class FakeWeCom:
    def __init__(self, bot_id: str = "aib_fake") -> None:
        self.bot_id = bot_id
        self.sent: list[dict[str, Any]] = []
        self.uploads: list[dict[str, Any]] = []
        self.responded: list[dict[str, Any]] = []
        self.resources: dict[str, bytes] = {}
        #: 跟 `resources` 配套的「下载响应头里的文件名」（企业微信的帧里没有这个字段）
        self.resource_filenames: dict[str, str] = {}
        self.fail_send: WeComError | None = None
        self.fail_upload: WeComError | None = None
        self.fail_respond: WeComError | None = None
        self.fail_download: WeComError | None = None
        self._next = 0

    # ───── 写 ─────

    def send_markdown(
        self, chatid: str, chat_type: int, content: str, *, req_id: str | None = None
    ) -> dict[str, Any]:
        if self.fail_send is not None:
            raise self.fail_send
        self.sent.append({"chatid": chatid, "chat_type": chat_type, "content": content, "req_id": req_id})
        return {"errcode": 0, "errmsg": "ok"}

    def respond_media(self, req_id: str, media_type: str, media_id: str) -> dict[str, Any]:
        if self.fail_respond is not None:
            raise self.fail_respond
        self.responded.append({"req_id": req_id, "media_type": media_type, "media_id": media_id})
        return {"errcode": 0, "errmsg": "ok"}

    def upload_media(self, data: bytes, media_type: str, filename: str) -> str:
        if self.fail_upload is not None:
            raise self.fail_upload
        self._next += 1
        self.uploads.append(
            {"data": data, "media_type": media_type, "filename": filename, "media_id": f"media_{self._next}"}
        )
        return f"media_{self._next}"

    # ───── 读 ─────

    def download_attachment(self, url: str, aeskey: str) -> tuple[bytes, str | None]:
        if self.fail_download is not None:
            raise self.fail_download
        if url not in self.resources:
            raise WeComError(f"资源 {url} 不存在", kind="retryable")
        return self.resources[url], self.resource_filenames.get(url)


def make_frame(
    *,
    req_id: str = "req_1",
    msgid: str = "msg_1",
    chattype: str = "single",
    userid: str = "DengXuan",
    chatid: str | None = None,
    msgtype: str = "text",
    text: str = "hello",
    from_name: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """一条 `aibot_msg_callback` 整帧，跟企业微信推过来那个形状一样。"""
    body: dict[str, Any] = {
        "msgid": msgid,
        "aibotid": "aib_fake",
        "chattype": chattype,
        "from": {"userid": userid},
        "msgtype": msgtype,
    }
    if from_name is not None:
        body["from"]["name"] = from_name
    if chattype == "group":
        body["chatid"] = chatid or "wr_group1"
    if msgtype == "text":
        body["text"] = {"content": text}
    if msgtype == "image":
        body["image"] = {"url": "https://example.invalid/img", "aeskey": "a2V5"}
    if msgtype == "file":
        # 真机的 file 帧只有 url + aeskey —— 文件名不在帧里
        body["file"] = {"url": "https://example.invalid/file", "aeskey": "a2V5"}
    if extra:
        body.update(extra)
    return {"cmd": "aibot_msg_callback", "headers": {"req_id": req_id}, "body": body}


def encrypt_attachment(plain: bytes, key: bytes) -> tuple[bytes, str]:
    """测试用：按企业微信的口径加密（AES-256-CBC，PKCS#7 补到 32 字节）→ (密文, aeskey b64)。"""
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    pad = 32 - (len(plain) % 32)
    padded = plain + bytes([pad]) * pad
    enc = Cipher(algorithms.AES(key), modes.CBC(key[:16])).encryptor()
    return enc.update(padded) + enc.finalize(), base64.b64encode(key).decode("ascii")
