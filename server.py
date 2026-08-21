"""WebLLMRelay MCP server 入口。

运行方式:
    python server.py                  # stdio 传输(供 MCP 客户端直接连接)
    python server.py --http --port 8788  # HTTP 独立服务
"""

from __future__ import annotations

import argparse
import asyncio

from webllmrelay.mcp import run_http, server


def main() -> None:
    parser = argparse.ArgumentParser(description="WebLLMRelay MCP server")
    parser.add_argument(
        "--http",
        action="store_true",
        help="以 HTTP 传输运行(独立服务,供客户端连接 URL);不加则 stdio",
    )
    parser.add_argument("--host", default="127.0.0.1", help="HTTP 监听地址")
    parser.add_argument("--port", type=int, default=8788, help="HTTP 监听端口")
    args = parser.parse_args()

    if args.http:
        asyncio.run(run_http(args.host, args.port))
    else:
        asyncio.run(server.run_stdio_async())


if __name__ == "__main__":
    main()
