"""WebLLMRelay MCP server 定义(工具注册)。

server 对象可被 stdio 入口(server.py)和 WebUI(/mcp 挂载)复用。
"""

from __future__ import annotations

import asyncio
import json
from typing import Literal

from mcp.server.mcpserver import MCPServer

from webllmrelay import __version__
from webllmrelay.config import (
    get_login_state_store,
    get_provider,
    list_provider_specs,
)
from webllmrelay.providers import ask_web_llm, ask_web_llm_image, list_web_llms

# platform 参数的合法值:动态从配置生成(豆包/deepseek/kimi)
PlatformT = Literal.__getitem__(tuple(list_provider_specs().keys()))


def _ensure_callable(platform: str) -> None:
    """MCP 工具前置校验:未验证或未登录的平台不允许调用。

    校验放在 MCP 入口(智能体边界),WebUI 测试不受影响(测试本身就是
    验证/登录的手段)。
    """
    spec = get_provider(platform)
    if not spec.verified:
        raise ValueError(
            f"平台 {platform!r}({spec.name}) 尚未验证适配(verified=false),"
            "暂不可通过 MCP 调用。请先在 WebUI 配置中心测试确认后再使用。"
        )
    if not get_login_state_store().get(platform).logged_in:
        raise ValueError(
            f"平台 {platform!r}({spec.name}) 当前未登录,"
            "请先在 WebUI 配置中心登录该平台。"
        )

# 创建 MCP server
server = MCPServer(
    name="webllmrelay",
    version=__version__,
)


@server.tool(
    name="ask_web_llm",
    title="向网页版大模型发送文本问题/任务",
    description=(
        "把纯文本问题或任务(提问、写作、总结、翻译、写代码等)分发给指定的"
        "网页版大模型,返回 {\"answer\": ..., \"conversation_id\": ...} 的 JSON。"
        "platform 取值见参数枚举;conversation_id 留空 = 新会话处理并返回会话 id,"
        "传入 conversation_id 可继续(保留上下文)。"
    ),
)
async def ask_web_llm_tool(
    platform: PlatformT,
    prompt: str,
    conversation_id: str = "",
) -> str:
    """分发文本问题/任务;conversation_id 留空开新会话,传入则续聊。"""
    _ensure_callable(platform)
    result = await asyncio.to_thread(
        ask_web_llm, platform, prompt, conversation_id
    )
    return json.dumps(result, ensure_ascii=False)


@server.tool(
    name="ask_web_llm_image",
    title="让网页版大模型生成图片",
    description=(
        "让指定的网页版大模型根据提示词生成图片(通过「生成图片:」指令触发),"
        "返回 {\"images\": [{\"url\", \"path\"}...], \"conversation_id\": ...} 的 JSON。"
        "images 为已下载到本地的图片:url = 本机服务可直取的图片地址"
        "(可直接下载/展示),path = 图片在本地磁盘的绝对路径(可直接读取),"
        "原图防盗链已在内部处理,无需调用方额外处理。"
        "conversation_id 留空 = 新会话生图并返回会话 id,"
        "传入 conversation_id 可基于历史图片继续调整。"
    ),
)
async def ask_web_llm_image_tool(
    platform: PlatformT,
    prompt: str,
    conversation_id: str = "",
) -> str:
    """生图;传 conversation_id 可基于原图续图。"""
    _ensure_callable(platform)
    result = await asyncio.to_thread(
        ask_web_llm_image, platform, prompt, conversation_id
    )
    return json.dumps(result, ensure_ascii=False)


@server.tool(
    name="list_web_llms",
    title="列出可用的网页版大模型",
    description=(
        "列出当前已配置的网页版大模型,返回 JSON 数组:"
        '[{"platform", "name", "supports_image", "verified"}],'
        "platform 即提问工具的 platform 参数取值。"
    ),
)
async def list_web_llms_tool() -> str:
    """返回可用平台的 JSON 列表。"""
    return json.dumps(list_web_llms(), ensure_ascii=False)


async def run_http(host: str, port: int) -> None:
    """以 HTTP(Streamable)传输运行,作为独立服务供 MCP 客户端连接。"""
    from mcp.server.streamable_http import TransportSecuritySettings

    await server.run_streamable_http_async(
        host=host,
        port=port,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=False,
            allowed_hosts=["*"],
        ),
    )
