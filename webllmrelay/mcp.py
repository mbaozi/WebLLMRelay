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

# platform 参数的合法值:动态从配置生成(豆包/deepseek/kimi/...) + auto(自动挑选可用平台)
PlatformT = Literal.__getitem__(tuple(list_provider_specs().keys()) + ("auto",))


def _ensure_callable(platform: str) -> None:
    """MCP 工具前置校验:未验证或未登录的平台不允许调用。

    校验放在 MCP 入口(智能体边界),WebUI 测试不受影响(测试本身就是
    验证/登录的手段)。
    auto 模式没有唯一平台,跳过校验,由 providers 内部遍历时逐个筛选。
    """
    if platform == "auto":
        return
    spec = get_provider(platform)
    # 未验证 / 未登录 对智能体都是"不可用",统一措辞,不暴露内部机制
    if not spec.verified or not get_login_state_store().get(platform).logged_in:
        raise ValueError(
            f"平台 {platform!r}({spec.name}) 当前不可用,请换一个平台或稍后再试"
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
        "网页版大模型,返回 {\"answer\", \"conversation_id\", \"platform\"} 的 JSON。"
        "platform 可填具体平台(可用 list_web_llms 查询),或填 auto 自动挑选一个可用的平台;"
        "conversation_id 留空 = 新会话处理并返回会话 id,"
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
        "让指定的网页版大模型根据提示词生成图片。"
        "提示词必须同时包含:①内容(主体、场景、风格、光影、构图、画质)"
        "②生成要求(尺寸、张数),缺一不可;若用户未指定尺寸或张数,"
        "则按各平台默认(尺寸/张数因平台而异),并在返回中如实反映实际生成的图片。"
        "返回 {\"images\": [{\"url\", \"path\"}...], \"conversation_id\", \"platform\"} 的 JSON。"
        "images 每项:url = 图片地址(可直接下载/展示),path = 本地绝对路径(可直接读取)。"
        "platform 可填具体平台(可用 list_web_llms 查询),或填 auto 自动挑选一个支持生图且可用的平台;"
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
        "platform 即提问/生图工具的 platform 参数取值;"
        "supports_image = 是否支持生图;verified = 是否已验证可用(仅 verified=true 的能调用)。"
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
