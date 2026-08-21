"""WebLLMRelay 统一入口:单端口同时提供 WebUI(/)与 MCP(/mcp)。

用法:
    python -m webllmrelay.webui_server [--port 8787]
默认地址:
    WebUI: http://127.0.0.1:8787/
    MCP:   http://127.0.0.1:8787/mcp
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

import uvicorn
from mcp.server.streamable_http import TransportSecuritySettings

# 项目根目录加入 sys.path,保证 `python -m` 之外的方式也能导入
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from webllmrelay.mcp import server as mcp_server  # noqa: E402
from webllmrelay.webui import app as webui_app  # noqa: E402


def _log_config() -> dict:
    """无 ANSI 颜色的日志配置,避免 bat 控制台显示 [32mINFO[0m 之类乱码。"""
    return {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {
            "default": {
                "format": "%(asctime)s | %(levelname)s | %(message)s",
                "datefmt": "%Y-%m-%d %H:%M:%S",
            },
        },
        "handlers": {
            "default": {
                "formatter": "default",
                "class": "logging.StreamHandler",
                "stream": "ext://sys.stderr",
            },
        },
        "loggers": {
            "uvicorn": {"handlers": ["default"], "level": "INFO", "propagate": False},
            "uvicorn.error": {"handlers": ["default"], "level": "INFO", "propagate": False},
        },
    }


async def _serve(host: str, port: int) -> None:
    """MCP 应用作顶层(服务 /mcp),WebUI 挂载到 / 兜底其它路径。

    streamable_http_app 返回的 Starlette 应用自带 lifespan,
    会启动/关闭 MCP 会话管理器,无需手动 run()。
    """
    mcp_asgi = mcp_server.streamable_http_app(
        streamable_http_path="/mcp",
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=False,
            allowed_hosts=["*"],
        ),
    )
    mcp_asgi.mount("/", webui_app, name="webui")

    config = uvicorn.Config(
        mcp_asgi,
        host=host,
        port=port,
        log_level="info",
        access_log=False,  # 关闭访问日志(WebUI 每 5s 轮询会刷屏)
        log_config=_log_config(),  # 无颜色,避免控制台乱码
    )
    srv = uvicorn.Server(config)
    await srv.serve()


def main() -> None:
    parser = argparse.ArgumentParser(description="WebLLMRelay 统一服务(WebUI + MCP)")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址(默认 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8787, help="监听端口(默认 8787)")
    args = parser.parse_args()

    asyncio.run(_serve(args.host, args.port))


if __name__ == "__main__":
    main()
