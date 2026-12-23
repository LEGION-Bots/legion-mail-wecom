"""持久化状态：本地队列（已从企业微信长连接收下来的信）+ 游标 + 已发送幂等表 + 去重表。

一条契约义务 4 的落点在这里：

    「`next_cursor` 只在 legion 落库成功之后才算数」

所以这个 server 的**游标是本地队列里的序号（seq）**，不是企业微信的任何 id。长连接那边收一条
就立刻落进这个文件里的队 —— legion 崩溃 / 重启拿同一个 cursor 重拉，我们从队里再给同一批
（幂等靠 `external_id`，那是 legion 那边去重的键）。

另外两样只能存在这里：

- `req_ids`：每个会话最近一条入站消息的 `req_id`。企业微信的图片 / 文件只能走「回复」
  （`aibot_respond_msg`，要透传这个 req_id，**24 小时**窗口）—— `aibot_send_msg` 不支持媒体。
- `auth_error`：订阅被拒时的那句话（下次读 `mail_status` 要报 `need: reauth`）。

⚠️ 落盘是原子写（tmp + os.replace）：半截的文件不能变成「空状态」。
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

#: 队里最多留多少条没被 legion 取走的信。超了丢最旧的 —— 这很糟，所以留一个大数。
MAX_QUEUE = 1000

#: 用过即忘的 msgid 去重表留多长（长连接断线重连可能重推同一条）。
MAX_SEEN = 2000

#: 一次 `mail_poll` 最多回多少条（截断时 `next_cursor` 是这批的末尾，不是最新）。
POLL_LIMIT = 50

#: 企业微信的「回复窗口」是 24 小时；留一点余量，23 小时之后就不再当它还活着。
REQ_ID_TTL_SECS = 23 * 3600


def default_state_path() -> Path:
    env = os.environ.get("LEGION_MAIL_WECOM_STATE")
    if env:
        return Path(env)
    return Path.home() / ".legion-mail-wecom" / "state.json"


class CursorError(ValueError):
    """cursor 不是这个 server 发出来的形状。"""


class State:
    """state.json 的内存镜像 + 原子落盘。

    锁只管内存与落盘 —— **网络调用绝不能在锁里**。
    """

    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path) if path is not None else default_state_path()
        self._lock = threading.RLock()
        self.next_seq: int = 0
        self.queue: list[dict[str, Any]] = []
        self.sent: dict[str, dict[str, str]] = {}
        self.last_error: str | None = None
        self.auth_error: str | None = None
        self.seen: list[str] = []
        self._seen_set: set[str] = set()
        #: 会话地址 → {"req_id": ..., "at": epoch 秒}
        self.req_ids: dict[str, dict[str, Any]] = {}
        #: 长连接此刻活不活 —— **不落盘**（那是「这一刻」的事，不是事实记录）。
        self.connected: bool = False
        self._load()

    # ───────────────────────── 落盘 ─────────────────────────

    def _load(self) -> None:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        try:
            data = json.loads(raw)
        except ValueError:
            # 坏文件：不静默当空状态 —— 挪开留证，再当空状态起。
            broken = self.path.with_suffix(self.path.suffix + ".corrupt")
            try:
                os.replace(self.path, broken)
            except OSError:
                pass
            return
        self.next_seq = int(data.get("next_seq") or 0)
        self.queue = list(data.get("queue") or [])
        self.sent = dict(data.get("sent") or {})
        self.last_error = data.get("last_error")
        self.auth_error = data.get("auth_error")
        self.seen = [str(x) for x in (data.get("seen") or [])]
        self._seen_set = set(self.seen)
        self.req_ids = dict(data.get("req_ids") or {})

    def _save_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "next_seq": self.next_seq,
            "queue": self.queue,
            "sent": self.sent,
            "last_error": self.last_error,
            "auth_error": self.auth_error,
            "seen": self.seen,
            "req_ids": self.req_ids,
        }
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)

    def save(self) -> None:
        with self._lock:
            self._save_locked()

    # ───────────────────────── 入站队 ─────────────────────────

    def append_item(self, item: dict[str, Any]) -> int:
        """把一条 InboundItem 放进队尾，返回它的 seq（从 1 开始）。"""
        with self._lock:
            self.next_seq += 1
            seq = self.next_seq
            self.queue.append({**item, "seq": seq})
            overflow = len(self.queue) - MAX_QUEUE
            if overflow > 0:
                del self.queue[:overflow]
                self.last_error = f"队列超过 {MAX_QUEUE} 条，丢了最旧的 {overflow} 条"
            self._save_locked()
            return seq

    def seen_message(self, message_id: str) -> bool:
        with self._lock:
            return message_id in self._seen_set

    def mark_seen(self, message_id: str) -> None:
        """记下一条已收的 msgid（有上限，最旧的忘掉）。"""
        with self._lock:
            if message_id in self._seen_set:
                return
            self._seen_set.add(message_id)
            self.seen.append(message_id)
            overflow = len(self.seen) - MAX_SEEN
            if overflow > 0:
                for old in self.seen[:overflow]:
                    self._seen_set.discard(old)
                del self.seen[:overflow]
            self._save_locked()

    def poll(self, cursor: str, limit: int = POLL_LIMIT) -> dict[str, Any]:
        """`mail_poll` 的全部逻辑（纯内存 + 落盘，不碰网络）。

        - `cursor == ""` ⇒ 从队头开始（`Cursor::initial()`）。
        - 返回 `items`（去掉内部 `seq`）和 `next_cursor`。
        - 收到的 `cursor` 是 legion **已落库**的位置 ⇒ `seq <= cursor` 的可以清掉。
        """
        with self._lock:
            after = self._parse_cursor(cursor)
            pending = [it for it in self.queue if int(it["seq"]) > after]
            batch = pending[:limit]
            if batch:
                next_cursor = str(batch[-1]["seq"])
            else:
                next_cursor = cursor
            # 清掉 legion 已确认（已落库）的；留下的都是 > after 的
            if after > 0:
                self.queue = [it for it in self.queue if int(it["seq"]) > after]
                self._save_locked()
            items = [{k: v for k, v in it.items() if k != "seq"} for it in batch]
            return {"items": items, "next_cursor": next_cursor}

    def _parse_cursor(self, cursor: str) -> int:
        if cursor == "":
            return 0
        try:
            n = int(cursor)
        except (TypeError, ValueError):
            raise CursorError(f"cursor {cursor!r} 不是这个 server 发的（应该是十进制序号或空串）")
        if n < 0:
            raise CursorError(f"cursor {cursor!r} 是负数")
        return n

    # ───────────────────────── 出站幂等 ─────────────────────────

    def get_sent(self, message_id: str) -> dict[str, str] | None:
        with self._lock:
            hit = self.sent.get(message_id)
            return dict(hit) if hit else None

    def remember_sent(self, message_id: str, receipt: dict[str, str]) -> None:
        with self._lock:
            self.sent[message_id] = dict(receipt)
            # 幂等表不用无限长：留最近 2000 条
            if len(self.sent) > 2000:
                for key in list(self.sent.keys())[: len(self.sent) - 2000]:
                    del self.sent[key]
            self._save_locked()

    # ───────────────────────── 回复窗口（req_id） ─────────────────────────

    def remember_req_id(self, address: str, req_id: str, *, now: float | None = None) -> None:
        """记下这个会话最近一条入站消息的 req_id —— 图片 / 文件回复要用它。"""
        with self._lock:
            self.req_ids[address] = {
                "req_id": req_id,
                "at": time.time() if now is None else now,
            }
            # 只留最近 500 个会话
            if len(self.req_ids) > 500:
                oldest = sorted(self.req_ids, key=lambda k: self.req_ids[k].get("at", 0))
                for key in oldest[: len(self.req_ids) - 500]:
                    del self.req_ids[key]
            self._save_locked()

    def last_req_id(self, address: str, *, now: float | None = None) -> str | None:
        """这个会话可用的入站 req_id；没有 / 超过 24 小时窗口 ⇒ None。"""
        with self._lock:
            hit = self.req_ids.get(address)
            if not hit:
                return None
            req_id = hit.get("req_id")
            at = float(hit.get("at") or 0)
            if not req_id:
                return None
            cur = time.time() if now is None else now
            if cur - at > REQ_ID_TTL_SECS:
                return None
            return str(req_id)

    # ───────────────────────── 诊断 ─────────────────────────

    def set_last_error(self, err: str | None) -> None:
        with self._lock:
            if self.last_error == err:
                return
            self.last_error = err
            self._save_locked()

    def set_auth_error(self, err: str | None) -> None:
        with self._lock:
            if self.auth_error == err:
                return
            self.auth_error = err
            self._save_locked()

    def set_connected(self, connected: bool) -> None:
        with self._lock:
            self.connected = bool(connected)
