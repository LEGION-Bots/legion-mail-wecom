"""legion-mail-wecom —— 企业微信智能机器人（aibot · WebSocket 长连接）作为 legion 的一条 MCP 投递通道。

契约：`legion` 仓 `docs/plans/1229-mcp-mail-channel.md`（#1229）。
启动：`legion-mail-wecom`（stdio MCP server）。
凭据：环境变量 `WECOM_BOT_ID` / `WECOM_BOT_SECRET`（MCP 配置里填，不进工具参数）。
状态：默认 `~/.legion-mail-wecom/state.json`，可用 `LEGION_MAIL_WECOM_STATE` 改。
"""

from .server import CHANNEL, App, app_from_env, build_server

__all__ = ["CHANNEL", "App", "build_server", "app_from_env"]
