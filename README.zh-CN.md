# legion-mail-wecom

**把企业微信（WeCom）的智能机器人（aibot，WebSocket 长连接）接成 legion 的一条邮件通道（MCP）。**

[English](README.md) | 中文

[![Install in legion](https://img.shields.io/badge/Install%20in%20legion-blue)](legion://mcp/install?json=%7B%22mcpServers%22%3A%7B%22wecom%22%3A%7B%22command%22%3A%22uvx%22%2C%22args%22%3A%5B%22legion-mail-wecom%22%5D%2C%22env%22%3A%7B%22WECOM_BOT_ID%22%3A%22aib_xxx%22%2C%22WECOM_BOT_SECRET%22%3A%22your-bot-secret%22%7D%7D%7D%7D)

`legion-mail-wecom` 是个很小的 MCP server（stdio）。在 legion 的 MCP 面板里填上企业微信智能机器人的
**BotID** 和 **Secret**，它就变成 legion 里的一条 `wecom` 通道：别人发给机器人的消息成为来信，legion
的回信从同一个机器人发出去。

它**不需要改 legion 自己**：只实现 legion 对任何邮件通道 MCP server 要求的那四个固定名字的工具 ——
`mail_status`、`mail_identity`、`mail_poll`、`mail_send`。

## legion 是什么

legion 是一个 agent 平台。它的邮件系统通过*通道*与外界交换消息，一条通道可以是一个提供四个固定名字
工具的 MCP server。这个包就是企业微信的那一个。契约本身（四个工具名 + 下面那些保证）在 legion 仓的
`docs/plans/1229-mcp-mail-channel.md`。

## 安装

机器上要有 [uv](https://docs.astral.sh/uv/)。第一次启动会下载这个包。

### 1. 建一个开了长连接（API 模式）的企业微信智能机器人

企业微信管理后台 → 应用管理 → 智能机器人 → 新建**智能机器人**。把 **API 模式**选成**长连接**
（WebSocket，主动连出去，不需要公网地址）。记下 **BotID** 和 **Secret**（长连接模式下给的那个 Secret，
不是回调模式的 Token）。

然后确认机器人能收发消息（基础的机器人能力开着就行）。

### 2. 把 MCP server 加进去

通用 JSON：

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

在 legion 的 MCP 面板里，用同样的三个字段装：command `uvx`、参数 `legion-mail-wecom`、环境变量
`WECOM_BOT_ID=...` 和 `WECOM_BOT_SECRET=...`。不想把 secret 写进配置正文，就放到 secrets 文件里
（一行，只放值），用 `WECOM_BOT_SECRET=${secret:wecom_bot_secret}` 引用 —— 跟 legion 其它私有 MCP
server 一个写法。

### 3. 启动，然后跟机器人说话

跑一次 `WECOM_BOT_ID=aib_xxx WECOM_BOT_SECRET=... uvx legion-mail-wecom` —— 它会把 WebSocket 长连接
挂上。

server 跑起来后，在企业微信里找到这个机器人给它发一条消息。它应该以
`<userid>@user.wecom.local`（单聊）或 `<chatid>@group.wecom.local`（群聊）的来信出现在 legion 里，
legion 的回信会回到同一个会话。

> Secret 是机器人的密码：放在 MCP server 的环境变量里，绝不进工具参数。泄露了就去后台重置，然后改环境变量。

### 配置项

| 环境变量 | 必填 | 含义 |
|---|---|---|
| `WECOM_BOT_ID` | 是 | 智能机器人的 BotID（`aib…` 开头）。 |
| `WECOM_BOT_SECRET` | 是 | 长连接（API 模式）的 Secret。 |
| `LEGION_MAIL_WECOM_STATE` | 否 | 状态文件路径（本地队、游标、发送回执、req_id）。默认 `~/.legion-mail-wecom/state.json`。 |
| `LEGION_MAIL_WECOM_WS_URL` | 否 | 覆盖 `wss://openws.work.weixin.qq.com`；只给测试用（指向本地假网关）。 |

## 四个工具

| 工具 | 参数 | 返回 |
|---|---|---|
| `mail_status` | 无 | `{"ready", "channel", "detail", "need"?}` —— 此刻能不能收发？`channel` 恒为 `"wecom"`。 |
| `mail_identity` | 无 | `{"identity"}` —— 上游账号的稳定标识，`bot<BotID>`。 |
| `mail_poll` | `{"cursor"}`（第一次是 `""`） | `{"items": [InboundItem, ...], "next_cursor"}` |
| `mail_send` | `{"message_id", "to", "subject"?, "text"?, "reply_to_ext"?, "attachments"?}` | `{"external_id", "sent_at"}` —— 投递回执 |

成功时 `content[0].text` 就是上面那段 JSON；失败时 `isError: true`，`content[0].text` 是
`{"kind": "not_ready" | "retryable" | "fatal", "detail", "need"?}`。

`mail_status.ready` 为真需要**两件事都成立**：BotID / Secret 被 `aibot_subscribe` 接受了，**并且**
WebSocket 长连接此刻在线。企业微信没有单独的「拿个 token 看凭据对不对」的 REST 接口 —— 订阅那一帧
是唯一能说话的，所以订阅被拒会落到 `auth_error`，`mail_status` 报 `need: "reauth"`。

### 入站 item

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
  "raw": {"...": "原始的 aibot_msg_callback body"}
}
```

拿不到字节的附件（太大、下载失败、密钥不对）也照样列出来，标成
`"bytes": {"kind": "unavailable", "reason": "...", "upstream": {"url": "..."}}` —— 不会因为一个文件
失败就把整条消息丢掉。

消息类型：`text` 抠成 `text`；`image` / `file` 变成附件（`text` 为空）。长连接模式下**入站附件是加密的**：
回调里带一个 `url`（5 分钟有效）和一个 `aeskey`；server 在 **ingest 那一刻**下载并解密
（AES-256-CBC，PKCS#7 补到 32 字节，IV = key 的前 16 字节），落成 base64 字节。

`timestamp` 是收到的时间 —— `aibot_msg_callback` 帧里**没有**时间戳字段。

### 发送

- `to` 只有两种形状 —— local 部分是**会话**，不是显示名：
  - `<userid>@user.wecom.local` → 跟那个用户的单聊（`chatid=userid`, `chat_type=1`）
  - `<chatid>@group.wecom.local` → 那个群（`chatid=chatid`, `chat_type=2`）
- **文字**走 `aibot_send_msg` 的 `msgtype: markdown`（字节上限 20480 —— 超了 `fatal`，绝不静默截断）。
- **附件**是 `{"path": "/abs/path", "name": "可选文件名"}` 的列表，文件要在跑 server 的那台机器上。
  图片（`.png` `.jpg` `.jpeg` `.gif` `.bmp`）走三步 `aibot_upload_media_init` → `_chunk` → `_finish`
  上传，然后用 `aibot_respond_msg` 的 `image` 发；其余走 `file`。
- ⚠️ **图片 / 文件只能当「回复」发**：`aibot_send_msg` 只支持 markdown 和模板卡片，`aibot_respond_msg`
  必须透传该会话最近一条**入站**消息的 `req_id`（24 小时窗口）。server 按会话记住最近的 `req_id`；
  没有（或超过 23 小时）就是 `fatal` 并说明原因 —— 让对方先给机器人发一条消息。
- ⚠️ `aibot_respond_msg` **没有 `text` 这个 msgtype**（企业微信回 `40008 invalid message type`）。
- `reply_to_ext` 收下但**不用** —— 企业微信没有「回某条消息」的接口。
- 同时给 `text` 和 `attachments` 时，先发一条文字，然后每个附件一条。回执（`external_id`, `sent_at`）
  指向发出去的第一条。
- 结果是**按 `message_id` 幂等**的：同一个 `message_id` 再发，回同一张回执，不再打企业微信。

## 地址与 id

| 东西 | 形状 |
|---|---|
| 入站 `from`（单聊） | `<userid>@user.wecom.local` |
| 入站 `from`（群聊） | `<chatid>@group.wecom.local` |
| `external_id`（入站） | `wc:<会话>:<msgid>` |
| `external_id`（出站回执） | `wc:<local>:<aibot_send_msg 的 req_id>` 或 `wc:<local>:<media_id>` |
| `mail_identity` | `bot<BotID>`（比如 `botaibMEx8w…`） |

`user.` / `group.` 这个子域就是地址在说「这是一个人」还是「这是一个群」：企业微信的 userid / chatid
没有可当判据的固定前缀，所以我们不猜。

## 怎么跑起来的

```
企业微信网关  (wss://openws.work.weixin.qq.com)
   │  只有一条 WebSocket 长连接 —— server 里的后台线程
   │  aibot_subscribe  →  每 30 秒 ping  →  断线自动重连
   ▼
aibot_msg_callback 帧
   ├─ headers.req_id  → state.req_ids[地址]   （24 小时的回复窗口，图片/文件回复要用）
   └─ body            → 入站 item（附件当场下载 + 解密）
   │  按 msgid 去重
   ▼
state.json：本地队（item 按 seq = 1, 2, 3 … 编号）+ seen + 发送回执 + req_ids
   │
   │  mail_poll(cursor) —— 只碰内存和文件，绝不打网络
   ▼
legion —— 落库，按 (channel, external_id) 去重
   │
   │  下一次把落库了的游标传回来
   ▼
队里 seq <= cursor 的全部清掉
```

### 游标为什么是本地序号

游标**不是**企业微信的任何 id。它是 legion 已落库的最后一条的 `seq`，十进制字符串。

- 长连接收到消息先写本地队。legion 崩了 / 重启了，拿同一个 cursor 调 `mail_poll`，我们还能给同一批。
- `mail_poll` 从不删东西。只有 legion 把 cursor 传回来 —— 意思是「这条我存下了」—— 才清掉
  seq <= cursor 的。
- `mail_poll` 每次最多回 50 条；`next_cursor` 是这一批最后一条的 seq（截断了就接着从那往后拿）。
- 队里没东西就立刻回 `{"items": [], "next_cursor": 原样}` —— 绝不长轮询等新信。

### 状态文件

`~/.legion-mail-wecom/state.json`（用 `LEGION_MAIL_WECOM_STATE` 改）：

| 字段 | 含义 |
|---|---|
| `next_seq` | 发出过的最后一个 seq |
| `queue` | 还没被 legion 确认落库的条 |
| `sent` | `message_id → {external_id, sent_at}` 回执（留最近 2000 条） |
| `seen` | 最近收过的企业微信 `msgid`（留 2000 个，防重投） |
| `req_ids` | 每个会话的 `{req_id, at}` —— 最近一条入站的 `req_id`（24 小时回复窗口） |
| `auth_error` | 最近一次被拒的订阅原话，正常时 `null`（管 `need: "reauth"`） |
| `last_error` | 最近一次连接 / ingest 的错误，正常时 `null` |

原子写（临时文件 + 改名）。坏文件会被挪到 `state.json.corrupt` 留证，不会静默当空状态。

### 错误映射

| 企业微信的回应 | `kind` | `need` |
|---|---|---|
| `aibot_subscribe` 被拒（BotID / Secret 不对、没开长连接） | `not_ready` | `reauth` |
| `45009` 限流 / 回执超时 / 连接断了 | `retryable` | — |
| 其它 errcode（`40008 invalid message type` 之类） | `fatal` | — |

认不出来的一律 `fatal`（绝不静默变成 `retryable`）。没填 `WECOM_BOT_ID` / `WECOM_BOT_SECRET` 时
`mail_status` 报 `ready: false` + `need: "config"`，`mail_poll` / `mail_send` 回 `not_ready`。

## 已知限制

- **`subject` 被忽略** —— 企业微信的 markdown 消息没有主题这个概念。
- **`reply_to_ext` 收下但忽略** —— 没有「回某条消息」的接口。
- **媒体回复要有最近一条入站消息** —— 见「发送」。没给机器人发过话的会话收不到图片 / 文件。
- **一个机器人同时只能有一条长连接**：新连接订阅成功会踢掉旧的 —— 一个 bot 只跑一个 server 进程。
- **出站多段是 at-least-once** —— 一条逻辑消息 = 一条文字 + N 条附件回复。如果 server 中途死了，
  重试时已经发出去的部分可能再发一次。纯文字是严格幂等的。
- **入站附件在 ingest 那一刻就下载**（url 只有 5 分钟有效），单条 item 的 base64 总量上限 4 MiB。
  超了 / 下载或解密失败，那个附件标 `unavailable`（不是整条消息）。
- **回调里没有时间戳** —— `timestamp` 是 server 收到的时间。
- **还没在真租户上验过的**：群聊收发（`group.wecom.local`）、入站 `image` / `file` 附件、出站附件
  （上传 + 回复窗口）、入站 `video` / `voice` / `mixed` 消息类型。真机器人上验过的是：
  `aibot_subscribe`、入站 `text` 回调（`aibot_msg_callback`）、`aibot_send_msg` markdown、
  `aibot_respond_msg` 的 `stream`。

## 开发

```bash
uv sync --dev
uv run pytest -q            # 单测 + 真 WebSocket 的 stub e2e
WECOM_BOT_ID=aib_xxx WECOM_BOT_SECRET=... uv run legion-mail-wecom   # 跑 stdio MCP server
```

源码布局：

| 文件 | 干什么 |
|---|---|
| `src/legion_mail_wecom/server.py` | 四个工具、参数校验、MCP 接线 |
| `src/legion_mail_wecom/poller.py` | 回调帧 → 入站 item、附件下载解密、sink |
| `src/legion_mail_wecom/store.py` | `state.json`：队列、游标、回执表、seen、req_ids |
| `src/legion_mail_wecom/wecom.py` | WebSocket 协议客户端：订阅、心跳、发/回复、素材上传、解密 |
| `src/legion_mail_wecom/__main__.py` | 入口：起长连接，跑 stdio MCP server |
| `tests/` | 单测 + `tests/test_e2e_stub.py`（对本地假网关的真 WebSocket 往返） |

## 发布（PyPI）

版本号只有**一个真源：`pyproject.toml`**。用 `uv version` 改（它会同时更新 `uv.lock` —— 别手改）：

```bash
uv version 0.2.0
git commit -am "chore: 0.2.0" && git push
git tag v0.2.0 && git push origin v0.2.0
```

后面交给两个 workflow：

| workflow | 触发 | 干什么 |
|---|---|---|
| `release.yaml` | push tag `v*`（和手工 `workflow_dispatch`） | 测试 → 构建 → `uv publish --dry-run`，**不发布** |
| `publish.yaml` | Gitea release `published`（唯一触发面） | 版本闸 → 构建 → `uv publish` |

顺序：**推 tag（预演绿）→ 在 Gitea 建 Release 并发布 → 包上 PyPI**。`publish.yaml` 有一道硬闸：
Release 的 tag（去掉开头的 `v`）必须等于 `pyproject.toml` 的版本，不等就红在构建之前。PyPI 上的版本号
收不回来，手误绝不能走到发布。

凭据：组织级 secret `PIPY_TOKEN`。

## License

MIT — 见 [LICENSE](LICENSE)。
