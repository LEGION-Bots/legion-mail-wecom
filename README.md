# legion-mail-wecom

**Connect a WeCom (企业微信) intelligent bot — the aibot over its WebSocket long connection — to legion as a mail channel, over MCP.**

English | [中文](README.zh-CN.md)

[![Install in legion](https://img.shields.io/badge/Install%20in%20legion-blue)](legion://mcp/install?json=%7B%22mcpServers%22%3A%7B%22wecom%22%3A%7B%22command%22%3A%22uvx%22%2C%22args%22%3A%5B%22legion-mail-wecom%22%5D%2C%22env%22%3A%7B%22WECOM_BOT_ID%22%3A%22aib_xxx%22%2C%22WECOM_BOT_SECRET%22%3A%22your-bot-secret%22%7D%7D%7D%7D)

`legion-mail-wecom` is a small MCP server (stdio). Installed in legion's MCP settings with a WeCom
intelligent bot's **BotID** and **Secret**, it shows up in legion as a `wecom` channel: messages
people send to your bot arrive as incoming mail, and replies go back out through the same bot.

It needs **no changes to legion itself**: it implements the four fixed tools legion expects from any
mail-channel MCP server — `mail_status`, `mail_identity`, `mail_poll`, `mail_send`.

## What is legion?

legion is an agent platform. Its mail system exchanges messages with the outside world through
*channels*, and a channel can be an MCP server offering four tools with fixed names. This package is
such a server for WeCom. The contract itself — the four tool names and the guarantees listed below —
lives in the legion repository at `docs/plans/1229-mcp-mail-channel.md`.

## Install

You need [uv](https://docs.astral.sh/uv/) on the machine. The first start downloads the package.

### 1. Create a WeCom intelligent bot with the long connection (API) mode

In the WeCom admin console (管理后台 → 应用管理 → 智能机器人), create an **智能机器人** and switch its
**API 模式** to **长连接** (WebSocket — outbound, so no public URL is needed). Copy the **BotID** and
the **Secret** (the Secret shown for the long-connection mode; it is not the webhook Token).

Then make sure the bot can read / send messages (at minimum the default bot capability).

### 2. Add the MCP server

Generic JSON form:

```json
{
  "mcpServers": {
    "wecom": {
      "command": "uvx",
      "args": ["legion-mail-wecom"],
      "env": {
        "WECOM_BOT_ID": "aib_xxx",
        "WECOM_BOT_SECRET": "your-bot-secret"
      }
    }
  }
}
```

In legion's MCP panel, install with the same three fields: command `uvx`, argument
`legion-mail-wecom`, environment `WECOM_BOT_ID=...` and `WECOM_BOT_SECRET=...`. To keep the secret
out of the config file, put it in a secrets file (one line, the value only) and reference it as
`WECOM_BOT_SECRET=${secret:wecom_bot_secret}` — the same way legion's other private MCP servers are
configured.

### 3. Start it and talk to the bot

Run `WECOM_BOT_ID=aib_xxx WECOM_BOT_SECRET=... uvx legion-mail-wecom` once — it opens the WebSocket
long connection right away.

After the server is running, find the bot in WeCom and send it a message. It should show up in
legion as incoming mail from `<userid>@user.wecom.local` (direct chat) or
`<chatid>@group.wecom.local` (group), and a reply from legion should arrive in the same chat.

> The Secret is your bot's password: it belongs in the MCP server's environment, never in tool
> arguments. If it leaks, reset it in the admin console and update the environment.

### Configuration

| Environment variable | Required | Meaning |
|---|---|---|
| `WECOM_BOT_ID` | yes | BotID of the intelligent bot (starts with `aib…`). |
| `WECOM_BOT_SECRET` | yes | Secret for the long-connection (API) mode. |
| `LEGION_MAIL_WECOM_STATE` | no | Path of the state file (local queue, cursor, send receipts, req_ids). Default `~/.legion-mail-wecom/state.json`. |
| `LEGION_MAIL_WECOM_WS_URL` | no | Override for `wss://openws.work.weixin.qq.com`; only used by tests (points at a local stub). |

## The four tools

| Tool | Arguments | Returns |
|---|---|---|
| `mail_status` | none | `{"ready", "channel", "detail", "need"?}` — can we send and receive right now? `channel` is always `"wecom"`. |
| `mail_identity` | none | `{"identity"}` — the stable account id, `bot<BotID>`. |
| `mail_poll` | `{"cursor"}` (`""` the first time) | `{"items": [InboundItem, ...], "next_cursor"}` |
| `mail_send` | `{"message_id", "to", "subject"?, "text"?, "reply_to_ext"?, "attachments"?}` | `{"external_id", "sent_at"}` — the delivery receipt |

On success, `content[0].text` is the JSON shown above. On failure, the tool returns
`isError: true` and `content[0].text` is `{"kind": "not_ready" | "retryable" | "fatal", "detail", "need"?}`.

`mail_status.ready` is true only when **both** hold: the bot credentials were accepted by
`aibot_subscribe`, **and** the WebSocket long connection is online right now. WeCom has no separate
"validate the token" REST call — the subscribe frame is the only thing that can tell, so a rejected
subscribe lands in `auth_error` and `mail_status` reports `need: "reauth"`.

### Inbound item

```json
{
  "external_id": "wc:DengXuan:4aba44441fc8eef4065804fb20d3ab46",
  "from": "DengXuan@user.wecom.local",
  "from_name": null,
  "subject": "",
  "text": "小月 收到了吗",
  "timestamp": "2026-12-23T02:00:00Z",
  "reply_to": null,
  "attachments": [],
  "raw": {"...": "the original aibot_msg_callback body"}
}
```

An attachment whose bytes could not be fetched (too large, download failed, wrong key) is still
listed, as `"bytes": {"kind": "unavailable", "reason": "...", "upstream": {"url": "..."}}` — the
whole message is never dropped because one file failed.

Message types: `text` is flattened into `text`; `image` and `file` become attachments (with empty
`text`). Inbound attachments are **encrypted** in long-connection mode: the callback carries a `url`
(valid for 5 minutes) and an `aeskey`; the server downloads and decrypts (AES-256-CBC, PKCS#7 padded
to 32 bytes, IV = first 16 bytes of the key) **at ingest time** and stores base64 bytes.

`timestamp` is the receive time — the `aibot_msg_callback` frame carries no timestamp field.

### Sending

- `to` is one of two shapes — the local part is the **conversation**, not a display name:
  - `<userid>@user.wecom.local` → direct chat with that user (`chatid=userid`, `chat_type=1`)
  - `<chatid>@group.wecom.local` → that group (`chatid=chatid`, `chat_type=2`)
- **Text** goes out as `aibot_send_msg` with `msgtype: markdown` (markdown byte limit 20480 —
  longer text is `fatal`, never silently truncated).
- **Attachments** are a list of `{"path": "/abs/path", "name": "optional filename"}`. They must exist
  on the machine running the server. Images (`.png` `.jpg` `.jpeg` `.gif` `.bmp`) are uploaded via
  the three-step `aibot_upload_media_init` → `_chunk` → `_finish` flow and sent as `aibot_respond_msg`
  `image`; everything else as `file`.
- ⚠️ **Images / files can only go out as a reply**: `aibot_send_msg` supports markdown and
  template cards only. `aibot_respond_msg` must carry the `req_id` of a recent **inbound** message
  in that conversation (a 24-hour window). The server remembers the last `req_id` per conversation;
  if there is none (or it is older than 23 hours) an attachment send is `fatal` with an explanation —
  ask the user to message the bot first.
- ⚠️ `aibot_respond_msg` has **no `text` msgtype** (WeCom answers `40008 invalid message type`).
- `reply_to_ext` is accepted and **ignored** — WeCom has no "reply to that message" API.
- If both `text` and `attachments` are given, the text goes first as one message, then one message
  per attachment. The receipt (`external_id`, `sent_at`) points at the first message sent.
- The result is **idempotent per `message_id`**: sending the same `message_id` again returns the
  stored receipt and does not call WeCom.

## Addresses and ids

| Thing | Shape |
|---|---|
| Inbound `from` (direct chat) | `<userid>@user.wecom.local` |
| Inbound `from` (group) | `<chatid>@group.wecom.local` |
| `external_id` (inbound) | `wc:<conversation>:<msgid>` |
| `external_id` (outbound receipt) | `wc:<local>:<aibot_send_msg req_id>` or `wc:<local>:<media_id>` |
| `mail_identity` | `bot<BotID>` (e.g. `botaibMEx8w…`) |

The `user.` / `group.` subdomain is how the address says "a person" vs "a group": WeCom userids and
chatids have no reliable prefix to guess from, so we don't guess.

## How it works

```
WeCom gateway  (wss://openws.work.weixin.qq.com)
   │  ONE WebSocket long connection — a background thread inside the server
   │  aibot_subscribe  →  ping every 30 s  →  auto reconnect
   ▼
aibot_msg_callback frame
   ├─ headers.req_id  → state.req_ids[address]   (the 24 h reply window, for image/file replies)
   └─ body            → inbound item (attachments downloaded + decrypted right away)
   │  deduplicated on msgid
   ▼
state.json: local queue (items numbered with seq = 1, 2, 3 …) + seen ids + send receipts + req_ids
   │
   │  mail_poll(cursor)  — pure memory + file, never touches the network
   ▼
legion — stores items, deduplicating on (channel, external_id)
   │
   │  next call passes back the cursor it has stored
   ▼
queue prunes everything with seq <= cursor
```

### Why the cursor is a local number

The cursor is **not** any WeCom id. It is the `seq` of the last item you have stored locally, as a
decimal string.

- The long connection receives messages and writes them to the local queue first. If legion crashes
  or restarts, calling `mail_poll` with the same cursor replays the same items.
- `mail_poll` never deletes anything. Only when legion passes back a cursor — meaning "I have this
  stored" — are items at or below that cursor pruned.
- `mail_poll` returns at most 50 items per call; `next_cursor` is the seq of the last item of that
  batch (so a truncated batch continues from where it stopped).
- If the queue is empty it answers immediately with `{"items": [], "next_cursor": <unchanged>}` —
  it never blocks waiting for new mail.

### State file

`~/.legion-mail-wecom/state.json` (override with `LEGION_MAIL_WECOM_STATE`):

| Field | Meaning |
|---|---|
| `next_seq` | Last seq handed to a queued item |
| `queue` | Items not yet confirmed stored by legion |
| `sent` | `message_id → {external_id, sent_at}` receipts (last 2000 kept) |
| `seen` | Recently received WeCom `msgid`s (last 2000 kept; guards against redelivery) |
| `req_ids` | Per-conversation `{req_id, at}` — the last inbound `req_id` (24 h reply window) |
| `auth_error` | The last rejected-subscribe message, `null` when fine (`need: "reauth"`) |
| `last_error` | Last connection / ingest error, `null` when healthy |

Written atomically (temp file + rename). A corrupt file is moved aside to `state.json.corrupt`
rather than being silently treated as empty.

### Error mapping

| WeCom reply | `kind` | `need` |
|---|---|---|
| `aibot_subscribe` rejected (BotID / Secret wrong, long connection not enabled) | `not_ready` | `reauth` |
| `45009` rate limit / ack timeout / connection dropped | `retryable` | — |
| other errcodes (`40008 invalid message type`, …) | `fatal` | — |

Anything unrecognised becomes `fatal` (never silently `retryable`). If `WECOM_BOT_ID` /
`WECOM_BOT_SECRET` is missing, `mail_status` reports `ready: false` with `need: "config"`, and
`mail_poll` / `mail_send` answer `not_ready`.

## Known limitations

- **`subject` is ignored** — WeCom markdown messages have no subject concept.
- **`reply_to_ext` is accepted and ignored** — no reply-to API.
- **Media replies need a recent inbound message** — see "Sending". A conversation that never messaged
  the bot cannot receive an image/file.
- **One long connection per bot**: WeCom kicks the old connection when a new one subscribes — run
  one server process per bot.
- **Outgoing multi-part sends are at-least-once** — one logical message is a text message plus N
  attachment replies. If the server dies midway, the already-sent parts may be sent again on retry.
  Plain text messages are strictly idempotent.
- **Incoming attachments are fetched at ingest time** (the URL lives 5 minutes) and capped at 4 MiB
  of base64 per inbound item. Over the cap, or a failed download/decrypt, marks that attachment
  `unavailable` (never the whole message).
- **The callback carries no timestamp** — `timestamp` is when the server received it.
- **Not verified on a real tenant yet**: group chat send/receive (`group.wecom.local`), inbound
  `image` / `file` attachments, outbound attachments (upload + reply window), and inbound
  `video` / `voice` / `mixed` message types. Verified against a real bot: `aibot_subscribe`,
  inbound `text` callback (`aibot_msg_callback`), `aibot_send_msg` markdown, `aibot_respond_msg`
  `stream`.

## Development

```bash
uv sync --dev
uv run pytest -q            # unit tests + a real-WebSocket stub e2e
WECOM_BOT_ID=aib_xxx WECOM_BOT_SECRET=... uv run legion-mail-wecom   # run the stdio MCP server
```

Source layout:

| File | Responsibility |
|---|---|
| `src/legion_mail_wecom/server.py` | The four tools, argument validation, MCP wiring |
| `src/legion_mail_wecom/poller.py` | Callback frame → inbound item, attachment download/decrypt, sink |
| `src/legion_mail_wecom/store.py` | `state.json`: queue, cursor, send receipt table, seen ids, req_ids |
| `src/legion_mail_wecom/wecom.py` | The WebSocket protocol client: subscribe, heartbeat, send/respond, media upload, decrypt |
| `src/legion_mail_wecom/__main__.py` | Entry point: start long connection, run the stdio MCP server |
| `tests/` | Unit tests, plus `tests/test_e2e_stub.py` (real WebSocket against a local fake gateway) |

## Publishing (PyPI)

The version number has **one source of truth: `pyproject.toml`**. Bump it with `uv version`
(which updates `uv.lock` too — do not edit by hand):

```bash
uv version 0.2.0
git commit -am "chore: 0.2.0" && git push
git tag v0.2.0 && git push origin v0.2.0
```

Two workflows handle the rest:

| Workflow | Trigger | What it does |
|---|---|---|
| `release.yaml` | push tag `v*` (and manual `workflow_dispatch`) | tests → build → `uv publish --dry-run`, **does not publish** |
| `publish.yaml` | Gitea release `published` (the only trigger) | version gate → build → `uv publish` |

Order: **push the tag (dry run goes green) → create and publish a Gitea release → the package is
published**. `publish.yaml` has a hard gate: the release tag (without the leading `v`) must equal
the version in `pyproject.toml`, or the job fails before building. Version numbers on PyPI cannot be
taken back, so a typo must never reach a publish.

Credential: organization secret `PIPY_TOKEN`.

## License

MIT — see [LICENSE](LICENSE).
