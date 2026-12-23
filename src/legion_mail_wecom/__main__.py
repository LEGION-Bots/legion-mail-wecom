"""`legion-mail-wecom` 的入口：stdio MCP server。"""

from __future__ import annotations

import sys


def main() -> None:
    from .server import app_from_env, build_server

    app = app_from_env()
    # 有凭据就把后台长连接线程拉起来；没凭据就只答 mail_status（need=config）
    app.start_poller()
    server = build_server(app)
    try:
        server.run()  # 默认 transport = stdio
    except KeyboardInterrupt:  # pragma: no cover
        pass
    finally:
        app.stop_poller()
    sys.exit(0)


if __name__ == "__main__":
    main()
