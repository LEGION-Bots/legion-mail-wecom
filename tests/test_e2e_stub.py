"""真 WebSocket 的冒烟：本地起一个假企业微信网关（`FakeGateway`），走 `WeComClient` 全链路。

不是替代 MockTransport 单测 —— 是证明「真 ws → 真帧 → 真 ack 配对 → 真落队」那一段没写歪。
"""

from __future__ import annotations

import base64
from pathlib import Path

from legion_mail_wecom.server import App, build_server
from legion_mail_wecom.store import State
from legion_mail_wecom.wecom import WeComClient
from tests.fake_gateway import FakeGateway, wait_until
from tests.fake_wecom import make_frame
from tests.test_server import _call


def test_full_path_over_real_websocket(tmp_path: Path):
    gw = FakeGateway(bot_id="aib_test", secret="sec_test")
    gw.start()
    try:
        client = WeComClient("aib_test", "sec_test", ws_url=gw.url)
        state = State(tmp_path / "state.json")
        app = App(bot_id="aib_test", bot_secret="sec_test", state=state, client=client)
        mcp = build_server(app)
        app.start_poller()
        try:
            assert wait_until(lambda: state.connected)

            err, st = _call(mcp, "mail_status")
            assert err is False
            assert st["ready"] is True and st["channel"] == "wecom"
            assert "长连接在线" in st["detail"]

            err, ident = _call(mcp, "mail_identity")
            assert err is False and ident == {"identity": "botaib_test"}

            # 「上游」推了一条消息 → sink 落进本地队（req_id 也记下）
            gw.push_frame(make_frame(msgid="msg_in_1", req_id="req_in_1", text="小月 收到了吗"))
            assert wait_until(lambda: len(state.queue) == 1)

            err, batch = _call(mcp, "mail_poll", {"cursor": ""})
            assert err is False
            assert len(batch["items"]) == 1
            item = batch["items"][0]
            assert item["text"] == "小月 收到了吗"
            assert item["from"] == "DengXuan@user.wecom.local"
            assert item["external_id"] == "wc:DengXuan:msg_in_1"
            assert batch["next_cursor"] == "1"

            # 出站：文字 → aibot_send_msg（markdown）
            err, receipt = _call(
                mcp,
                "mail_send",
                {"message_id": "m_1", "to": "DengXuan@user.wecom.local", "text": "收到了"},
            )
            assert err is False
            assert receipt["external_id"].startswith("wc:DengXuan:aibot_send_msg_")
            sent = [f for f in gw.frames if f["cmd"] == "aibot_send_msg"]
            assert len(sent) == 1
            assert sent[0]["body"]["chatid"] == "DengXuan"
            assert sent[0]["body"]["chat_type"] == 1
            assert sent[0]["body"]["msgtype"] == "markdown"
            assert sent[0]["body"]["markdown"]["content"] == "收到了"

            # 附件 → 上传三步 + aibot_respond_msg（透传入站的 req_id）
            png = tmp_path / "pic.png"
            png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * 64)
            err, receipt2 = _call(
                mcp,
                "mail_send",
                {
                    "message_id": "m_2",
                    "to": "DengXuan@user.wecom.local",
                    "text": "",
                    "attachments": [{"name": "pic.png", "path": str(png)}],
                },
            )
            assert err is False
            assert receipt2["external_id"] == "wc:DengXuan:media_1"
            assert [f["cmd"] for f in gw.frames if f["cmd"].startswith("aibot_upload")] == [
                "aibot_upload_media_init",
                "aibot_upload_media_chunk",
                "aibot_upload_media_finish",
            ]
            assert base64.b64decode(gw.chunks[0]["base64_data"]) == png.read_bytes()
            resp = [f for f in gw.frames if f["cmd"] == "aibot_respond_msg"]
            assert len(resp) == 1
            assert resp[0]["headers"]["req_id"] == "req_in_1"  # 透传入站 req_id
            assert resp[0]["body"] == {"msgtype": "image", "image": {"media_id": "media_1"}}

            # 幂等：同一个 message_id 再发 → 同一张回执、不再打网关
            err, again = _call(
                mcp,
                "mail_send",
                {"message_id": "m_1", "to": "DengXuan@user.wecom.local", "text": "收到了"},
            )
            assert err is False and again == receipt
            assert len([f for f in gw.frames if f["cmd"] == "aibot_send_msg"]) == 1
        finally:
            app.stop_poller()

        err, st = _call(mcp, "mail_status")
        assert err is False and st["ready"] is False
    finally:
        gw.stop()


def test_bad_secret_surfaces_as_reauth(tmp_path: Path):
    gw = FakeGateway(bot_id="aib_test", secret="sec_test")
    gw.start()
    try:
        client = WeComClient("aib_test", "wrong", ws_url=gw.url)
        state = State(tmp_path / "state.json")
        app = App(bot_id="aib_test", bot_secret="wrong", state=state, client=client)
        mcp = build_server(app)
        app.start_poller()
        try:
            assert wait_until(lambda: state.auth_error is not None)
            err, st = _call(mcp, "mail_status")
            assert err is False
            assert st["ready"] is False
            assert st["need"] == "reauth"
        finally:
            app.stop_poller()
    finally:
        gw.stop()
