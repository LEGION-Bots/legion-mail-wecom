"""`poller.py` —— 入站映射（aibot_msg_callback → InboundItem）、附件、去重、落队。"""

from __future__ import annotations

import base64
from pathlib import Path

import pytest

from legion_mail_wecom import poller as poller_mod
from legion_mail_wecom.poller import (
    WeComSink,
    build_item,
    extract_text,
    from_address,
    rfc3339_from_epoch,
    sniff_mime,
)
from legion_mail_wecom.store import State
from legion_mail_wecom.wecom import WeComError
from tests.fake_wecom import FakeWeCom, make_frame


def _body(**kw) -> dict:
    return make_frame(**kw)["body"]


# ───────────────────────── 文本 / 地址 ─────────────────────────


def test_build_item_text_single_chat():
    item = build_item(_body(msgid="m1", text="小月 收到了吗"), None)
    assert item is not None
    assert item["external_id"] == "wc:DengXuan:m1"
    assert item["from"] == "DengXuan@user.wecom.local"
    assert item["text"] == "小月 收到了吗"
    assert item["attachments"] == []
    assert item["reply_to"] is None
    assert item["raw"]["msgid"] == "m1"


def test_build_item_group_chat_uses_chatid():
    body = _body(msgid="m2", chattype="group", chatid="wr_group9", text="@小月 hi")
    item = build_item(body, None)
    assert item is not None
    assert item["from"] == "wr_group9@group.wecom.local"
    assert item["external_id"] == "wc:wr_group9:m2"


def test_from_address_none_without_conversation():
    assert from_address({"chattype": "single", "from": {}}) is None
    assert from_address({"chattype": "group"}) is None


def test_extract_text_only_text_type_has_text():
    assert extract_text("text", {"text": {"content": "hi"}}) == "hi"
    assert extract_text("image", {}) == ""


def test_build_item_without_msgid_is_none():
    assert build_item({"chattype": "single", "from": {"userid": "u"}}, None) is None


def test_rfc3339_from_epoch():
    assert rfc3339_from_epoch(0) == "1970-01-01T00:00:00Z"
    assert rfc3339_from_epoch(None).endswith("Z")


# ───────────────────────── 附件 ─────────────────────────


def test_image_attachment_downloads_and_base64s():
    fake = FakeWeCom()
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    fake.resources["https://example.invalid/img"] = png
    item = build_item(_body(msgid="m3", msgtype="image", text=""), fake)
    assert item is not None
    assert item["text"] == ""
    att = item["attachments"][0]
    assert att["bytes"]["kind"] == "base64"
    assert base64.b64decode(att["bytes"]["data"]) == png
    assert att["filename"] is None
    assert att["mime"] == "image/png"  # 图片没名字 → 看字节头
    assert att["external_ref"] == "https://example.invalid/img"


def test_file_attachment_takes_filename_from_content_disposition():
    # 真机的 file 帧里没有文件名 —— 真名来自下载响应的 Content-Disposition
    fake = FakeWeCom()
    fake.resources["https://example.invalid/file"] = b"--myboundary\nhello"
    fake.resource_filenames["https://example.invalid/file"] = "searchRes.txt"
    item = build_item(_body(msgid="m4", msgtype="file", text=""), fake)
    assert item is not None
    att = item["attachments"][0]
    assert att["filename"] == "searchRes.txt"
    assert att["mime"] == "text/plain"


def test_file_attachment_without_header_filename_is_null():
    fake = FakeWeCom()
    fake.resources["https://example.invalid/file"] = b"--myboundary\nhello"
    item = build_item(_body(msgid="m4b", msgtype="file", text=""), fake)
    assert item is not None
    att = item["attachments"][0]
    assert att["filename"] is None
    assert att["mime"] is None


def test_download_failure_is_unavailable_not_batch_failure():
    fake = FakeWeCom()
    fake.fail_download = WeComError("下载附件 HTTP 500", kind="retryable")
    item = build_item(_body(msgid="m5", msgtype="image", text=""), fake)
    assert item is not None
    att = item["attachments"][0]
    assert att["bytes"]["kind"] == "unavailable"
    assert "HTTP 500" in att["bytes"]["reason"]


def test_oversized_attachment_is_unavailable(monkeypatch: pytest.MonkeyPatch):
    fake = FakeWeCom()
    fake.resources["https://example.invalid/img"] = b"\x89PNG\r\n\x1a\n" + b"x" * 1000
    monkeypatch.setattr(poller_mod, "MAX_ATTACHMENT_B64_TOTAL", 100)
    item = build_item(_body(msgid="m6", msgtype="image", text=""), fake)
    assert item is not None
    att = item["attachments"][0]
    assert att["bytes"]["kind"] == "unavailable"
    assert "太大" in att["bytes"]["reason"]


def test_offline_client_marks_attachment_unavailable():
    item = build_item(_body(msgid="m7", msgtype="image", text=""), None)
    assert item is not None
    assert item["attachments"][0]["bytes"]["kind"] == "unavailable"


def test_sniff_mime_known_and_unknown():
    assert sniff_mime(b"\xff\xd8\xff\xe0") == "image/jpeg"
    assert sniff_mime(b"GIF89a") == "image/gif"
    assert sniff_mime(b"RIFF0000WEBPVP8") == "image/webp"
    assert sniff_mime(b"not an image") is None


# ───────────────────────── sink ─────────────────────────


def test_sink_ingests_frame_into_queue(tmp_path: Path):
    state = State(tmp_path / "state.json")
    sink = WeComSink(None, state)
    sink.ingest_frame(make_frame(msgid="m1", text="hi"))
    batch = state.poll("")
    assert [it["text"] for it in batch["items"]] == ["hi"]
    assert batch["items"][0]["external_id"] == "wc:DengXuan:m1"


def test_sink_remembers_inbound_req_id_and_updates_it_on_redelivery(tmp_path: Path):
    state = State(tmp_path / "state.json")
    sink = WeComSink(None, state)
    sink.ingest_frame(make_frame(msgid="m1", req_id="req_1"))
    assert state.last_req_id("DengXuan@user.wecom.local") == "req_1"
    # 重投（同 msgid，新 req_id）：不重复入队，但 req_id 要更新（新窗口）
    sink.ingest_frame(make_frame(msgid="m1", req_id="req_2"))
    assert state.last_req_id("DengXuan@user.wecom.local") == "req_2"
    assert len(state.poll("")["items"]) == 1


def test_sink_dedupes_same_msgid(tmp_path: Path):
    state = State(tmp_path / "state.json")
    sink = WeComSink(None, state)
    sink.ingest_frame(make_frame(msgid="m9", req_id="req_1"))
    sink.ingest_frame(make_frame(msgid="m9", req_id="req_1"))
    assert len(state.poll("")["items"]) == 1


def test_sink_ignores_frames_without_body_or_msgid(tmp_path: Path):
    state = State(tmp_path / "state.json")
    sink = WeComSink(None, state)
    sink.ingest_frame({"cmd": "aibot_msg_callback", "headers": {"req_id": "r"}})
    sink.ingest_frame({"cmd": "aibot_msg_callback", "body": {"chattype": "single"}})
    assert state.poll("")["items"] == []


def test_sink_marks_connected_and_clears_errors(tmp_path: Path):
    state = State(tmp_path / "state.json")
    sink = WeComSink(None, state)
    sink.mark_auth_error("订阅被拒")
    assert state.auth_error == "订阅被拒"
    assert state.connected is False
    sink.mark_connected()
    assert state.connected is True
    assert state.auth_error is None
    assert state.last_error is None


def test_sink_mark_disconnected_keeps_last_error(tmp_path: Path):
    state = State(tmp_path / "state.json")
    sink = WeComSink(None, state)
    sink.mark_connected()
    sink.mark_disconnected("ConnectionClosed: 1006")
    assert state.connected is False
    assert "1006" in (state.last_error or "")
