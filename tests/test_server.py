"""`server.py` —— 四个工具的契约形状（经 MCPServer 真走一遍 `call_tool`）。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from legion_mail_wecom.server import App, build_server
from legion_mail_wecom.store import State
from legion_mail_wecom.wecom import WeComError
from tests.fake_wecom import FakeWeCom


def _call(mcp, name: str, args: dict | None = None) -> tuple[bool, dict[str, Any]]:
    res = asyncio.run(mcp.call_tool(name, args or {}))
    assert len(res.content) == 1
    block = res.content[0]
    assert block.type == "text"
    return bool(res.is_error), json.loads(block.text)


def _app(
    tmp_path: Path,
    *,
    fake: FakeWeCom | None = None,
    bot_id: str = "aib_x",
    bot_secret: str = "sec_x",
    connected: bool = True,
) -> App:
    state = State(tmp_path / "state.json")
    state.set_connected(connected)
    return App(
        bot_id=bot_id,
        bot_secret=bot_secret,
        state=state,
        client=fake if fake is not None else FakeWeCom(bot_id=bot_id),
    )


def _item(i: int = 1) -> dict[str, Any]:
    return {
        "external_id": f"wc:DengXuan:msg_{i}",
        "from": "DengXuan@user.wecom.local",
        "from_name": None,
        "subject": "",
        "text": f"m{i}",
        "timestamp": "2026-12-23T02:00:00Z",
        "reply_to": None,
        "attachments": [],
        "raw": None,
    }


# ───────────────────────── 工具面 ─────────────────────────


def test_exactly_four_contract_tool_names(tmp_path: Path):
    mcp = build_server(_app(tmp_path))
    tools = asyncio.run(mcp.list_tools())
    assert {t.name for t in tools} == {
        "mail_status",
        "mail_identity",
        "mail_poll",
        "mail_send",
    }


# ───────────────────────── mail_status ─────────────────────────


def test_status_without_credentials_is_not_ready_config(tmp_path: Path):
    app = App(bot_id="", bot_secret="", state=State(tmp_path / "state.json"), client=None)
    is_err, payload = _call(build_server(app), "mail_status")
    assert is_err is False  # mail_status 本身成功 —— 它就是在报「没就绪」
    assert payload["ready"] is False
    assert payload["channel"] == "wecom"
    assert payload["need"] == "config"
    assert payload["detail"]


def test_status_ready_when_credentials_ok_and_long_connection_online(tmp_path: Path):
    is_err, payload = _call(build_server(_app(tmp_path)), "mail_status")
    assert is_err is False
    assert payload["ready"] is True
    assert payload["channel"] == "wecom"
    assert "aib_x" in payload["detail"]
    assert "长连接在线" in payload["detail"]


def test_status_long_connection_down_is_not_ready_config(tmp_path: Path):
    app = _app(tmp_path, connected=False)
    is_err, payload = _call(build_server(app), "mail_status")
    assert is_err is False
    assert payload["ready"] is False
    assert payload["need"] == "config"
    assert "长连接" in payload["detail"]


def test_status_auth_error_needs_reauth(tmp_path: Path):
    app = _app(tmp_path, connected=False)
    app.state.set_auth_error("企业微信拒了订阅（errcode 40001）：invalid credential")
    is_err, payload = _call(build_server(app), "mail_status")
    assert is_err is False
    assert payload["ready"] is False
    assert payload["need"] == "reauth"
    assert "40001" in payload["detail"]


# ───────────────────────── mail_identity ─────────────────────────


def test_identity_is_bot_bot_id(tmp_path: Path):
    is_err, payload = _call(build_server(_app(tmp_path)), "mail_identity")
    assert is_err is False
    assert payload == {"identity": "botaib_x"}


def test_identity_without_credentials_is_null(tmp_path: Path):
    app = App(bot_id="", bot_secret="", state=State(tmp_path / "state.json"), client=None)
    is_err, payload = _call(build_server(app), "mail_identity")
    assert is_err is False
    assert payload == {"identity": None}


def test_identity_on_auth_error_is_null(tmp_path: Path):
    app = _app(tmp_path, connected=False)
    app.state.set_auth_error("订阅被拒")
    is_err, payload = _call(build_server(app), "mail_identity")
    assert is_err is False
    assert payload == {"identity": None}


# ───────────────────────── mail_poll ─────────────────────────


def test_poll_not_ready_is_error_not_empty_batch(tmp_path: Path):
    """义务 2：未就绪时必须 isError（`not_ready`），不许回空 items。"""
    app = App(bot_id="", bot_secret="", state=State(tmp_path / "state.json"), client=None)
    is_err, payload = _call(build_server(app), "mail_poll", {"cursor": ""})
    assert is_err is True
    assert payload["kind"] == "not_ready"
    assert payload["need"] == "config"


def test_poll_long_connection_down_is_error_not_empty_batch(tmp_path: Path):
    app = _app(tmp_path, connected=False)
    is_err, payload = _call(build_server(app), "mail_poll", {"cursor": ""})
    assert is_err is True
    assert payload["kind"] == "not_ready"


def test_poll_returns_items_and_cursor(tmp_path: Path):
    app = _app(tmp_path)
    app.state.append_item(_item(1))
    is_err, payload = _call(build_server(app), "mail_poll", {"cursor": ""})
    assert is_err is False
    assert payload["next_cursor"] == "1"
    item = payload["items"][0]
    assert item["external_id"] == "wc:DengXuan:msg_1"
    assert item["from"] == "DengXuan@user.wecom.local"
    assert item["attachments"] == []


def test_poll_same_cursor_twice_same_batch(tmp_path: Path):
    app = _app(tmp_path)
    app.state.append_item(_item(1))
    _, a = _call(build_server(app), "mail_poll", {"cursor": ""})
    _, b = _call(build_server(app), "mail_poll", {"cursor": ""})
    assert a == b


def test_poll_cursor_ack_clears_queue(tmp_path: Path):
    app = _app(tmp_path)
    app.state.append_item(_item(1))
    _, first = _call(build_server(app), "mail_poll", {"cursor": ""})
    _, second = _call(build_server(app), "mail_poll", {"cursor": first["next_cursor"]})
    assert second["items"] == []


def test_poll_bad_cursor_is_fatal(tmp_path: Path):
    app = _app(tmp_path)
    is_err, payload = _call(build_server(app), "mail_poll", {"cursor": "not-a-number"})
    assert is_err is True
    assert payload["kind"] == "fatal"


# ───────────────────────── mail_send ─────────────────────────


def test_send_requires_message_id(tmp_path: Path):
    is_err, payload = _call(
        build_server(_app(tmp_path)),
        "mail_send",
        {"message_id": "", "to": "DengXuan@user.wecom.local", "text": "hi"},
    )
    assert is_err is True
    assert payload["kind"] == "fatal"


def test_send_bad_domain_is_fatal(tmp_path: Path):
    is_err, payload = _call(
        build_server(_app(tmp_path)),
        "mail_send",
        {"message_id": "m1", "to": "DengXuan@user.dingtalk.local", "text": "hi"},
    )
    assert is_err is True and payload["kind"] == "fatal"


def test_send_bare_domain_without_user_or_group_is_fatal(tmp_path: Path):
    is_err, payload = _call(
        build_server(_app(tmp_path)),
        "mail_send",
        {"message_id": "m1", "to": "DengXuan@wecom.local", "text": "hi"},
    )
    assert is_err is True and payload["kind"] == "fatal"
    assert "user.wecom.local" in payload["detail"]


def test_send_empty_text_and_attachments_is_fatal(tmp_path: Path):
    is_err, payload = _call(
        build_server(_app(tmp_path)),
        "mail_send",
        {"message_id": "m1", "to": "DengXuan@user.wecom.local", "text": "", "attachments": []},
    )
    assert is_err is True and payload["kind"] == "fatal"


def test_send_text_to_user_uses_send_msg_markdown(tmp_path: Path):
    fake = FakeWeCom()
    is_err, receipt = _call(
        build_server(_app(tmp_path, fake=fake)),
        "mail_send",
        {"message_id": "m_1", "to": "DengXuan@user.wecom.local", "text": "你好"},
    )
    assert is_err is False
    assert receipt["external_id"].startswith("wc:DengXuan:aibot_send_msg_")
    assert receipt["sent_at"]
    assert fake.sent[0]["chatid"] == "DengXuan"
    assert fake.sent[0]["chat_type"] == 1
    assert fake.sent[0]["content"] == "你好"
    assert fake.sent[0]["req_id"].startswith("aibot_send_msg_")
    assert fake.responded == []


def test_send_text_to_group_targets_chatid_with_chat_type_2(tmp_path: Path):
    fake = FakeWeCom()
    is_err, _ = _call(
        build_server(_app(tmp_path, fake=fake)),
        "mail_send",
        {"message_id": "m_g", "to": "wr_group1@group.wecom.local", "text": "群里好"},
    )
    assert is_err is False
    assert fake.sent[0]["chatid"] == "wr_group1"
    assert fake.sent[0]["chat_type"] == 2


def test_send_is_idempotent_by_message_id(tmp_path: Path):
    fake = FakeWeCom()
    mcp = build_server(_app(tmp_path, fake=fake))
    args = {"message_id": "m_1", "to": "DengXuan@user.wecom.local", "text": "只发一次"}
    _, a = _call(mcp, "mail_send", args)
    _, b = _call(mcp, "mail_send", args)
    assert a == b
    assert len(fake.sent) == 1


def test_send_reply_to_ext_is_accepted_and_ignored(tmp_path: Path):
    fake = FakeWeCom()
    is_err, _ = _call(
        build_server(_app(tmp_path, fake=fake)),
        "mail_send",
        {
            "message_id": "m_2",
            "to": "DengXuan@user.wecom.local",
            "text": "回你",
            "reply_to_ext": "msg_parent",
        },
    )
    assert is_err is False
    assert fake.sent[0]["content"] == "回你"


def test_send_text_too_long_for_markdown_is_fatal(tmp_path: Path):
    fake = FakeWeCom()
    is_err, payload = _call(
        build_server(_app(tmp_path, fake=fake)),
        "mail_send",
        {"message_id": "m_long", "to": "DengXuan@user.wecom.local", "text": "字" * 8000},
    )
    assert is_err is True and payload["kind"] == "fatal"
    assert "20480" in payload["detail"]
    assert fake.sent == []


def test_send_attachment_needs_an_inbound_req_id_for_that_conversation(tmp_path: Path):
    """图片 / 文件只能走回复窗口（aibot_respond_msg）—— 没入站 req_id 就是 fatal，不静默降级。"""
    fake = FakeWeCom()
    f = tmp_path / "pic.png"
    f.write_bytes(b"\x89PNG\r\n\x1a\n")
    is_err, payload = _call(
        build_server(_app(tmp_path, fake=fake)),
        "mail_send",
        {
            "message_id": "m_att",
            "to": "DengXuan@user.wecom.local",
            "text": "",
            "attachments": [{"name": "pic.png", "path": str(f)}],
        },
    )
    assert is_err is True and payload["kind"] == "fatal"
    assert "req_id" in payload["detail"]
    assert fake.uploads == [] and fake.responded == []


def test_send_image_attachment_uploads_and_responds_with_image(tmp_path: Path):
    fake = FakeWeCom()
    app = _app(tmp_path, fake=fake)
    app.state.remember_req_id("DengXuan@user.wecom.local", "req_in_1")
    f = tmp_path / "pic.png"
    f.write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * 16)
    is_err, receipt = _call(
        build_server(app),
        "mail_send",
        {
            "message_id": "m_4",
            "to": "DengXuan@user.wecom.local",
            "text": "",
            "attachments": [{"name": "pic.png", "path": str(f)}],
        },
    )
    assert is_err is False
    assert receipt["external_id"] == "wc:DengXuan:media_1"
    assert [u["media_type"] for u in fake.uploads] == ["image"]
    assert [r["media_type"] for r in fake.responded] == ["image"]
    assert fake.responded[0]["req_id"] == "req_in_1"
    assert fake.responded[0]["media_id"] == "media_1"


def test_send_file_attachment_uploads_as_file_and_responds(tmp_path: Path):
    fake = FakeWeCom()
    app = _app(tmp_path, fake=fake)
    app.state.remember_req_id("DengXuan@user.wecom.local", "req_in_1")
    f = tmp_path / "报告.zip"
    f.write_bytes(b"PK\x05\x06" + b"\x00" * 18)
    is_err, _ = _call(
        build_server(app),
        "mail_send",
        {
            "message_id": "m_3",
            "to": "DengXuan@user.wecom.local",
            "text": "报告来了",
            "attachments": [{"name": "报告.zip", "path": str(f)}],
        },
    )
    assert is_err is False
    assert len(fake.sent) == 1
    assert [u["media_type"] for u in fake.uploads] == ["file"]
    assert fake.uploads[0]["filename"] == "报告.zip"
    assert fake.responded[0]["media_type"] == "file"


def test_send_expired_req_id_is_not_usable(tmp_path: Path):
    fake = FakeWeCom()
    app = _app(tmp_path, fake=fake)
    app.state.remember_req_id("DengXuan@user.wecom.local", "req_in_old", now=0)
    f = tmp_path / "pic.png"
    f.write_bytes(b"\x89PNG\r\n\x1a\n")
    is_err, payload = _call(
        build_server(app),
        "mail_send",
        {
            "message_id": "m_5",
            "to": "DengXuan@user.wecom.local",
            "text": "",
            "attachments": [{"name": "pic.png", "path": str(f)}],
        },
    )
    assert is_err is True and payload["kind"] == "fatal"


def test_send_missing_attachment_path_is_fatal(tmp_path: Path):
    fake = FakeWeCom()
    app = _app(tmp_path, fake=fake)
    app.state.remember_req_id("DengXuan@user.wecom.local", "req_in_1")
    is_err, payload = _call(
        build_server(app),
        "mail_send",
        {
            "message_id": "m_6",
            "to": "DengXuan@user.wecom.local",
            "text": "",
            "attachments": [{"name": "gone.zip", "path": str(tmp_path / "nope.zip")}],
        },
    )
    assert is_err is True and payload["kind"] == "fatal"
    assert fake.responded == []


def test_send_not_ready_is_error(tmp_path: Path):
    app = _app(tmp_path, connected=False)
    is_err, payload = _call(
        build_server(app),
        "mail_send",
        {"message_id": "m_7", "to": "DengXuan@user.wecom.local", "text": "hi"},
    )
    assert is_err is True
    assert payload["kind"] == "not_ready"


def test_send_upstream_failure_is_passed_through(tmp_path: Path):
    fake = FakeWeCom()
    fake.fail_send = WeComError("aibot_send_msg 被拒（errcode 40008）：invalid message type", kind="fatal")
    is_err, payload = _call(
        build_server(_app(tmp_path, fake=fake)),
        "mail_send",
        {"message_id": "m_8", "to": "nope@user.wecom.local", "text": "hi"},
    )
    assert is_err is True
    assert payload["kind"] == "fatal"
    assert "40008" in payload["detail"]
