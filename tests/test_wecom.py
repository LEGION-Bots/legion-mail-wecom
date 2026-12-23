"""`wecom.py` —— `WeComClient` 的协议层（对一个真的本地 WebSocket 网关跑）：

订阅 / 心跳 / 出站三种帧 / 分片上传 / 错误码分档 / 附件解密。
"""

from __future__ import annotations

import base64
import os

import httpx
import pytest

from legion_mail_wecom.wecom import WeComClient, WeComError, decrypt_attachment
from tests.fake_gateway import FakeGateway, wait_until
from tests.fake_wecom import encrypt_attachment


@pytest.fixture()
def gw():
    g = FakeGateway(bot_id="aib_test", secret="sec_test")
    g.start()
    yield g
    g.stop()


def _client(gw: FakeGateway, *, bot_id: str = "aib_test", secret: str = "sec_test", **kw) -> WeComClient:
    return WeComClient(bot_id, secret, ws_url=gw.url, **kw)


# ───────────────────────── 连接 / 订阅 ─────────────────────────


def test_subscribe_connects_and_marks_connected(gw: FakeGateway):
    client = _client(gw)
    seen: list[dict] = []
    client.start(seen.append)
    try:
        assert wait_until(lambda: client.connected)
        sub = [f for f in gw.frames if f["cmd"] == "aibot_subscribe"]
        assert len(sub) == 1
        assert sub[0]["body"] == {"bot_id": "aib_test", "secret": "sec_test"}
        assert sub[0]["headers"]["req_id"]
    finally:
        client.stop()


def test_bad_credentials_fire_auth_error_and_stay_disconnected(gw: FakeGateway):
    client = _client(gw, secret="wrong")
    errs: list[str] = []
    client.start(lambda f: None, on_auth_error=errs.append)
    try:
        assert wait_until(lambda: errs)
        assert "40001" in errs[0]
        assert "invalid credential" in errs[0]
        assert client.connected is False
    finally:
        client.stop()


def test_on_connected_and_on_disconnected_hooks(gw: FakeGateway):
    client = _client(gw)
    connected: list[bool] = []
    gone: list[str | None] = []
    client.start(lambda f: None, on_connected=lambda: connected.append(True), on_disconnected=gone.append)
    try:
        assert wait_until(lambda: connected)
        assert client.connected is True
        client.stop()
        assert wait_until(lambda: len(gone) >= 1)
    finally:
        client.stop()


# ───────────────────────── 出站：文字 / 回复 ─────────────────────────


def test_send_markdown_goes_out_as_aibot_send_msg(gw: FakeGateway):
    client = _client(gw)
    client.start(lambda f: None)
    try:
        assert wait_until(lambda: client.connected)
        ack = client.send_markdown("DengXuan", 1, "你好", req_id="send_1")
        assert ack["errcode"] == 0
        f = [x for x in gw.frames if x["cmd"] == "aibot_send_msg"][0]
        assert f["headers"]["req_id"] == "send_1"
        assert f["body"] == {
            "chatid": "DengXuan",
            "chat_type": 1,
            "msgtype": "markdown",
            "markdown": {"content": "你好"},
        }
    finally:
        client.stop()


def test_respond_stream_passes_the_inbound_req_id_through(gw: FakeGateway):
    client = _client(gw)
    client.start(lambda f: None)
    try:
        assert wait_until(lambda: client.connected)
        ack = client.respond_stream("req_in_1", "**你好**")
        assert ack["errcode"] == 0
        f = [x for x in gw.frames if x["cmd"] == "aibot_respond_msg"][0]
        assert f["headers"]["req_id"] == "req_in_1"  # 必须透传
        assert f["body"]["msgtype"] == "stream"
        assert f["body"]["stream"]["finish"] is True
        assert f["body"]["stream"]["content"] == "**你好**"
        assert f["body"]["stream"]["id"]
    finally:
        client.stop()


def test_respond_media_builds_image_and_file_bodies(gw: FakeGateway):
    client = _client(gw)
    client.start(lambda f: None)
    try:
        assert wait_until(lambda: client.connected)
        client.respond_media("req_in_1", "image", "media_9")
        client.respond_media("req_in_1", "file", "media_10")
        fs = [x for x in gw.frames if x["cmd"] == "aibot_respond_msg"]
        assert fs[0]["body"] == {"msgtype": "image", "image": {"media_id": "media_9"}}
        assert fs[1]["body"] == {"msgtype": "file", "file": {"media_id": "media_10"}}
    finally:
        client.stop()


def test_errcode_40008_is_fatal(gw: FakeGateway):
    gw.errcode_by_cmd["aibot_respond_msg"] = 40008
    client = _client(gw)
    client.start(lambda f: None)
    try:
        assert wait_until(lambda: client.connected)
        with pytest.raises(WeComError) as ei:
            client.respond_stream("req_in_1", "x")
        assert ei.value.kind == "fatal"
        assert ei.value.code == 40008
    finally:
        client.stop()


def test_errcode_45009_is_retryable(gw: FakeGateway):
    gw.errcode_by_cmd["aibot_send_msg"] = 45009
    client = _client(gw)
    client.start(lambda f: None)
    try:
        assert wait_until(lambda: client.connected)
        with pytest.raises(WeComError) as ei:
            client.send_markdown("DengXuan", 1, "hi")
        assert ei.value.kind == "retryable"
    finally:
        client.stop()


def test_send_before_connected_is_not_ready():
    client = WeComClient("aib_test", "sec_test", ws_url="ws://127.0.0.1:1")
    with pytest.raises(WeComError) as ei:
        client.send_markdown("DengXuan", 1, "hi")
    assert ei.value.kind == "not_ready"


# ───────────────────────── 入站帧 ─────────────────────────


def test_inbound_callback_frame_is_delivered_to_on_frame(gw: FakeGateway):
    client = _client(gw)
    got: list[dict] = []
    client.start(got.append)
    try:
        assert wait_until(lambda: client.connected)
        frame = {
            "cmd": "aibot_msg_callback",
            "headers": {"req_id": "req_1"},
            "body": {"msgid": "m1", "msgtype": "text", "text": {"content": "hi"}},
        }
        gw.push_frame(frame)
        assert wait_until(lambda: len(got) == 1)
        assert got[0]["headers"]["req_id"] == "req_1"
        assert got[0]["body"]["msgid"] == "m1"
    finally:
        client.stop()


# ───────────────────────── 素材上传 ─────────────────────────


def test_upload_media_single_chunk_roundtrip(gw: FakeGateway):
    client = _client(gw)
    client.start(lambda f: None)
    try:
        assert wait_until(lambda: client.connected)
        data = b"\x89PNG\r\n\x1a\n" + b"abc" * 100
        media_id = client.upload_media(data, "image", "pic.png")
        assert media_id == "media_1"
        init = [x for x in gw.frames if x["cmd"] == "aibot_upload_media_init"][0]
        assert init["body"]["type"] == "image"
        assert init["body"]["filename"] == "pic.png"
        assert init["body"]["total_size"] == len(data)
        assert init["body"]["total_chunks"] == 1
        assert init["body"]["md5"]
        assert len(gw.chunks) == 1
        assert base64.b64decode(gw.chunks[0]["base64_data"]) == data
        assert gw.chunks[0]["upload_id"] == "up_1"
        fin = [x for x in gw.frames if x["cmd"] == "aibot_upload_media_finish"][0]
        assert fin["body"] == {"upload_id": "up_1"}
    finally:
        client.stop()


def test_upload_media_two_chunks_reassemble_to_the_original(gw: FakeGateway):
    client = _client(gw)
    client.start(lambda f: None)
    try:
        assert wait_until(lambda: client.connected)
        data = os.urandom(600 * 1024)  # > 512 KiB ⇒ 2 片
        media_id = client.upload_media(data, "file", "big.bin")
        assert media_id == "media_1"
        init = [x for x in gw.frames if x["cmd"] == "aibot_upload_media_init"][0]
        assert init["body"]["total_chunks"] == 2
        assert [c["chunk_index"] for c in gw.chunks] == [0, 1]
        joined = base64.b64decode(gw.chunks[0]["base64_data"]) + base64.b64decode(gw.chunks[1]["base64_data"])
        assert joined == data
    finally:
        client.stop()


def test_upload_empty_media_is_fatal(gw: FakeGateway):
    client = _client(gw)
    client.start(lambda f: None)
    try:
        assert wait_until(lambda: client.connected)
        with pytest.raises(WeComError) as ei:
            client.upload_media(b"", "file", "empty.bin")
        assert ei.value.kind == "fatal"
    finally:
        client.stop()


# ───────────────────────── 附件解密 / 下载 ─────────────────────────


def test_decrypt_attachment_roundtrip():
    key = os.urandom(32)
    plain = b'--myboundary\nContent-Disposition: form-data; name="file"\n\nhello\n'
    enc, aeskey = encrypt_attachment(plain, key)
    assert decrypt_attachment(enc, aeskey) == plain


def test_decrypt_attachment_handles_pkcs7_block_of_32():
    """明文长度刚好 32 的倍数 ⇒ 补满 32 个 pad 字节（不是 AES 默认的 16）。"""
    key = os.urandom(32)
    plain = b"x" * 32
    enc, aeskey = encrypt_attachment(plain, key)
    assert len(enc) % 32 == 0
    assert decrypt_attachment(enc, aeskey) == plain


def test_decrypt_attachment_rejects_wrong_key():
    key = os.urandom(32)
    enc, _ = encrypt_attachment(b"hello world", key)
    with pytest.raises(WeComError) as ei:
        decrypt_attachment(enc, base64.b64encode(os.urandom(32)).decode())
    assert ei.value.kind == "fatal"


def test_download_attachment_gets_and_decrypts():
    key = os.urandom(32)
    enc, aeskey = encrypt_attachment(b"hello wecom", key)

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://example.invalid/x"
        return httpx.Response(
            200,
            content=enc,
            headers={
                "content-disposition": "attachment; filename=\"searchRes.txt\"; filename*=UTF-8''searchRes.txt"
            },
        )

    http = httpx.Client(transport=httpx.MockTransport(handler))
    client = WeComClient("b", "s", http=http)
    assert client.download_attachment("https://example.invalid/x", aeskey) == (
        b"hello wecom",
        "searchRes.txt",
    )


def test_download_attachment_without_disposition_has_no_name():
    key = os.urandom(32)
    enc, aeskey = encrypt_attachment(b"hello wecom", key)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=enc)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    client = WeComClient("b", "s", http=http)
    assert client.download_attachment("https://example.invalid/x", aeskey) == (b"hello wecom", None)


def test_download_attachment_http_error_is_fatal():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, content=b"not found")

    http = httpx.Client(transport=httpx.MockTransport(handler))
    client = WeComClient("b", "s", http=http)
    with pytest.raises(WeComError) as ei:
        client.download_attachment("https://example.invalid/x", "a2V5")
    assert ei.value.kind == "fatal"
    assert "404" in ei.value.detail


def test_filename_from_content_disposition_prefers_utf8_star():
    from legion_mail_wecom.wecom import filename_from_content_disposition as f

    cd = "attachment; filename=\"fallback.txt\"; filename*=UTF-8''%E6%8A%A5%E5%91%8A.txt"
    assert f(cd) == "报告.txt"
    assert f('attachment; filename="searchRes.txt"') == "searchRes.txt"
    assert f("") is None
