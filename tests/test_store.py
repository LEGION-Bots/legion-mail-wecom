"""`store.py` —— 游标、队列、幂等表、去重表、落盘。"""

from __future__ import annotations

from pathlib import Path

import pytest

from legion_mail_wecom.store import CursorError, State


def _item(i: int) -> dict:
    return {
        "external_id": f"wc:DengXuan:msg_{i}",
        "from": "DengXuan@user.wecom.local",
        "from_name": None,
        "subject": "",
        "text": f"m{i}",
        "timestamp": "2026-12-22T04:00:00Z",
        "reply_to": None,
        "attachments": [],
        "raw": None,
    }


def test_poll_from_empty_cursor_returns_queue(tmp_path: Path):
    s = State(tmp_path / "state.json")
    s.append_item(_item(1))
    s.append_item(_item(2))
    batch = s.poll("")
    assert [it["text"] for it in batch["items"]] == ["m1", "m2"]
    assert batch["next_cursor"] == "2"
    assert "seq" not in batch["items"][0]


def test_poll_with_cursor_clears_acknowledged(tmp_path: Path):
    s = State(tmp_path / "state.json")
    for i in (1, 2, 3):
        s.append_item(_item(i))
    first = s.poll("")
    assert first["next_cursor"] == "3"
    # legion 落库成功后回 cursor=3 → 清掉 <=3 的
    second = s.poll("3")
    assert second["items"] == []
    assert second["next_cursor"] == "3"


def test_same_cursor_twice_returns_same_batch(tmp_path: Path):
    """义务 4：legion 崩溃后拿旧 cursor 重拉，还能给同一批。"""
    s = State(tmp_path / "state.json")
    s.append_item(_item(1))
    s.append_item(_item(2))
    a = s.poll("")
    b = s.poll("")
    assert a == b


def test_poll_limit_truncates_and_cursor_is_batch_end(tmp_path: Path):
    s = State(tmp_path / "state.json")
    for i in range(1, 6):
        s.append_item(_item(i))
    batch = s.poll("", limit=2)
    assert [it["text"] for it in batch["items"]] == ["m1", "m2"]
    assert batch["next_cursor"] == "2"  # 这一批末尾，不是最新
    rest = s.poll("2", limit=10)
    assert [it["text"] for it in rest["items"]] == ["m3", "m4", "m5"]
    assert rest["next_cursor"] == "5"


def test_bad_cursor_is_cursor_error(tmp_path: Path):
    s = State(tmp_path / "state.json")
    with pytest.raises(CursorError):
        s.poll("abc")
    with pytest.raises(CursorError):
        s.poll("-1")


def test_sent_receipt_is_persisted_across_restart(tmp_path: Path):
    path = tmp_path / "state.json"
    s = State(path)
    s.remember_sent("m_1", {"external_id": "wc:DengXuan:qk_1", "sent_at": "2026-12-22T04:00:00Z"})
    s2 = State(path)
    assert s2.get_sent("m_1") == {"external_id": "wc:DengXuan:qk_1", "sent_at": "2026-12-22T04:00:00Z"}
    assert s2.get_sent("m_2") is None


def test_seen_message_dedupes_and_persists(tmp_path: Path):
    path = tmp_path / "state.json"
    s = State(path)
    assert s.seen_message("om_1") is False
    s.mark_seen("om_1")
    assert s.seen_message("om_1") is True
    s2 = State(path)
    assert s2.seen_message("om_1") is True


def test_queue_survives_restart(tmp_path: Path):
    path = tmp_path / "state.json"
    s = State(path)
    s.append_item(_item(1))
    s2 = State(path)
    batch = s2.poll("")
    assert [it["text"] for it in batch["items"]] == ["m1"]
    assert batch["next_cursor"] == "1"


def test_corrupt_state_file_is_moved_aside_not_silently_empty(tmp_path: Path):
    path = tmp_path / "state.json"
    path.write_text("{not json", encoding="utf-8")
    s = State(path)
    assert s.queue == []
    assert (tmp_path / "state.json.corrupt").exists()


def test_connected_is_memory_only_not_persisted(tmp_path: Path):
    path = tmp_path / "state.json"
    s = State(path)
    s.set_connected(True)
    assert s.connected is True
    s2 = State(path)
    assert s2.connected is False


def test_req_id_is_remembered_and_persisted(tmp_path: Path):
    path = tmp_path / "state.json"
    s = State(path)
    s.remember_req_id("DengXuan@user.wecom.local", "req_abc", now=1000.0)
    s2 = State(path)
    assert s2.last_req_id("DengXuan@user.wecom.local", now=1001.0) == "req_abc"
    assert s2.last_req_id("other@user.wecom.local", now=1001.0) is None


def test_req_id_expires_after_reply_window(tmp_path: Path):
    """企业微信的回复窗口是 24 小时 —— 过了就当我没这个 req_id，不拿去瞎发。"""
    s = State(tmp_path / "state.json")
    s.remember_req_id("DengXuan@user.wecom.local", "req_abc", now=1000.0)
    assert s.last_req_id("DengXuan@user.wecom.local", now=1000.0 + 22 * 3600) == "req_abc"
    assert s.last_req_id("DengXuan@user.wecom.local", now=1000.0 + 25 * 3600) is None


def test_auth_error_is_persisted_and_cleared(tmp_path: Path):
    path = tmp_path / "state.json"
    s = State(path)
    s.set_auth_error("订阅被拒（errcode 40001）")
    assert State(path).auth_error == "订阅被拒（errcode 40001）"
    s.set_auth_error(None)
    assert State(path).auth_error is None
