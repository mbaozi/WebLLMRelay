"""配置:网页版大模型的分发目标与浏览器参数。

配置分为两层:
- 内置默认(BUILTIN_PROVIDERS):代码中自带豆包/deepseek/Kimi 的基础配置;
- 持久化覆盖(platforms.json):用户在 WebUI 中添加/修改/删除的平台,
  以增量方式覆盖内置默认。

MCP server 与 WebUI 共用同一套配置仓库。
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

# 项目根目录(所有相对路径均基于此,不依赖进程工作目录)
PROJECT_ROOT = Path(__file__).resolve().parent.parent

# 浏览器配置
# 内置 Chromium:通过 PLAYWRIGHT_BROWSERS_PATH 让 Playwright 把浏览器存放在
# 项目 browsers/ 目录,随应用一起打包,免系统依赖。
# BROWSER_CHANNEL 留空 = 用内置 Chromium;设为 "msedge" 可改回系统 Edge。
BROWSERS_DIR: Path = PROJECT_ROOT / "browsers"
os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(BROWSERS_DIR))
BROWSER_CHANNEL: str = ""
# 隐藏自动化特征:Playwright 默认带 --enable-automation(navigator.webdriver=true),
# 部分站点/滑动验证码(极验 Geetest 等)会据此拦截。加该参数并掩盖 webdriver 降低误伤。
BROWSER_ARGS: tuple = ("--disable-blink-features=AutomationControlled",)
# 默认可见浏览器(已验证稳定);以后想静默运行改回 True 即可,
# 或给单个平台设置 ProviderSpec.headless 覆盖。
BROWSER_HEADLESS: bool = False
# 页面元素等待超时(毫秒)
DEFAULT_TIMEOUT_MS: int = 30_000
# 等待回答生成的最长时间(秒)
ANSWER_WAIT_SECONDS: float = 120.0

# ---------- 运行时数据目录(统一收进 data/,与源码分离) ----------
DATA_DIR: Path = PROJECT_ROOT / "data"
# 各浏览器 profile 目录(按浏览器隔离,存登录态)
PROFILES_DIR: Path = DATA_DIR / "profiles"
USER_DATA_DIR: str = str(PROFILES_DIR / "chromium")    # 内置 Chromium
USER_DATA_DIR_MSEDGE: str = str(PROFILES_DIR / "msedge")  # 系统 Edge
# 持久化配置文件
CONFIG_FILE: str = str(DATA_DIR / "platforms.json")
# 登录状态持久化文件(与平台配置分离,WebUI/MCP 重启后仍保留)
LOGIN_STATE_FILE: str = str(DATA_DIR / "login_state.json")
# 生图结果落地目录:原图在浏览器会话内下载到本地,经 /generated 静态路由对外
IMAGE_OUT_DIR: Path = DATA_DIR / "generated_images"
# 日志目录(活动日志 + 登录窗口日志)
LOGS_DIR: Path = DATA_DIR / "logs"
ACTIVITY_LOG_FILE: Path = LOGS_DIR / "activity.log"
LOGIN_LOG_FILE: Path = LOGS_DIR / "login.log"

# 确保运行时目录结构存在(首次启动自动创建)
for _d in (DATA_DIR, PROFILES_DIR, LOGS_DIR, IMAGE_OUT_DIR):
    _d.mkdir(parents=True, exist_ok=True)
# 本地服务基准地址(webui_server 单端口模式默认端口;改端口需同步)
IMAGE_BASE_URL: str = "http://127.0.0.1:8787"
# 本地图片缓存上限,超出按修改时间清理最旧的
IMAGE_MAX_FILES: int = 100


@dataclass
class ProviderSpec:
    """单个网页版大模型的分发规格。

    字段把"驱动网页版大模型"所需的每平台知识显式建模,默认值来自豆包
    (已实测验证)。deepseek/kimi 待用 probe.py 实测后回填真实选择器。
    旧字段(input_selector/send_selector/answer_selector/ready_selector)
    保留,platforms.json 旧记录仍可反序列化。
    """

    name: str
    url: str
    # 是否已用新逻辑实测通过(probe/验证后置 True)
    verified: bool = False
    # 输入框
    input_selector: str = '[contenteditable="true"]'
    pick_largest_input: bool = True  # 多匹配时按面积选最大的
    # 新会话(每次提问前开新会话,隔离历史)
    open_new_chat: bool = True
    new_chat_button_text: str = "新对话"
    new_chat_shortcut: str = "Control+j"  # 按钮缺失时的兜底快捷键
    # 发送
    send_selector: str = ""  # 留空 = 填框 + 回车
    send_enter: bool = True
    # 完成判定 + 文本提取
    message_list_selector: str = '[class*="message-list"]'  # 对话容器
    exclude_selectors: tuple = (
        '[class*="suggest" i]',
        '[class*="recommend" i]',
    )  # 从对话容器剔除的元素(推荐追问等)
    generating_selector: str = '[class*="loading" i]'  # 存在 = 仍在生成
    anchor_normalize: bool = True  # 锚点做空白归一化(渲染会加空格)
    answer_max_len: int = 4000
    # 生图
    supports_image: bool = False
    genimage_prefix: str = ""  # 生图时加到提示词前的指令,如 "生成图片："
    # 完成判定兜底:从未观测到生成信号时的文本稳定轮数;0 = 用类默认(6)
    fallback_stable_rounds: int = 0
    image_referer: str = ""  # 下载生图原图时的 Referer(防盗链用);空 = 用 spec.url
    image_id_pattern: str = r"/rc_gen_image/([^?~]+)"  # 图片去重 ID
    # 已停用:曾用于切掉 ~tplv- 模板"取原图",但签名(x-signature)也在其中,
    # 切成裸 URL 会 403。保留字段仅为兼容旧 platforms.json 记录,不再应用。
    image_strip_pattern: str = r"~tplv-"
    # 浏览器(覆盖全局 BROWSER_HEADLESS;None=用全局)
    headless: bool | None = None
    # 发送前需要等待出现的登录/首页元素,用于确认页面就绪
    ready_selector: str = ""
    # 会话 id 提取:从当前 URL 里抓 conversation_id 的正则(豆包 /chat/<数字id>)
    conversation_id_pattern: str = r"/chat/(\d+)"
    # 续聊 URL 模板:{base} = spec.url 去尾斜杠,{id} = conversation_id
    conversation_url_fmt: str = "{base}/{id}"
    # 登录状态真实检测(见 providers.check_login):命中该元素 = 已登录
    logged_in_selector: str = ""
    # 命中该元素 = 未登录(如「登录」按钮);仅配置本字段时,未命中视为已登录
    logged_out_selector: str = ""
    # 兼容旧字段(新逻辑默认不用)
    answer_selector: str = ""
    extra: dict = field(default_factory=dict)


# 内置默认平台:豆包 / deepseek / Kimi
#
# verified 一律 False:已验证状态由 WebUI 测试成功自动标记,持久化在
# platforms.json 的 settings.verified(见 ConfigStore.mark_verified),
# 清除登录(api_login_reset)会同时清除验证标记。
# 选择器均已实测回填;若站点改版,用 `python -m webllmrelay.probe <key>` 复查。
# 提示:deepseek 未登录会跳转 /sign_in,首次使用需人工登录一次。
BUILTIN_PROVIDERS: dict[str, ProviderSpec] = {
    "doubao": ProviderSpec(
        name="豆包",
        url="https://www.doubao.com/chat/",
        verified=False,  # verified 由 WebUI 测试成功自动标记(settings.verified),不再内置
        input_selector='[contenteditable="true"]',
        pick_largest_input=True,
        open_new_chat=True,
        new_chat_button_text="新对话",
        new_chat_shortcut="Control+j",
        send_enter=True,
        message_list_selector='[class*="message-list"]',
        exclude_selectors=('[class*="suggest" i]', '[class*="recommend" i]'),
        generating_selector='[class*="loading" i]',
        anchor_normalize=True,
        supports_image=True,
        genimage_prefix="生成图片：",
        image_referer="https://www.doubao.com/chat/",
        ready_selector='[contenteditable="true"]',
        logged_in_selector='img[src*="avatar" i]',
        logged_out_selector="text=登录",
    ),
    "deepseek": ProviderSpec(
        name="DeepSeek",
        url="https://chat.deepseek.com/",
        verified=False,  # 同上:由测试成功自动标记
        # 2026-08-21 probe 实测回填:
        # - 输入框 textarea;页面就绪 = textarea 可见
        # - 消息容器 ds-virtual-list-visible-items(含全部消息,不含页脚杂项)
        # - 无明显生成指示元素(UI 全 div,无 loading/thinking/button),靠文本稳定兜底
        # - 会话 URL 为 /a/chat/s/<uuid>,与豆包 /chat/<数字id> 不同
        input_selector="textarea",
        ready_selector="textarea",
        message_list_selector='[class*="ds-virtual-list-visible-items"]',
        fallback_stable_rounds=3,
        conversation_id_pattern=r"/a/chat/s/([0-9a-f-]+)",
        conversation_url_fmt="{base}/a/chat/s/{id}",
        # 登录检测:deepseek 登录墙,未登录显示「登录」按钮
        logged_out_selector="text=登录",
    ),
    "kimi": ProviderSpec(
        name="Kimi",
        url="https://www.kimi.com/",
        verified=False,  # 同上:由测试成功自动标记
        # 2026-08-21 probe 实测回填:
        # - 输入框 contenteditable;消息容器 chat-content-container(单个,含全部消息)
        # - 生成信号 core-spiral-loading(转圈,生成结束消失)→ 完成判定走快速通道
        # - 排除三类杂项:用户消息悬停操作(编辑/复制/分享)、思考过程、系统提示
        # - 会话 URL 为 /chat/<uuid>(带 ?chat_enter_method=home 查询,续聊可省略)
        input_selector='[contenteditable="true"]',
        ready_selector='[contenteditable="true"]',
        message_list_selector='[class*="chat-content-container"]',
        exclude_selectors=(
            '[class*="segment-user-action"]',  # 用户消息悬停操作:编辑/复制/分享
            '[class*="toolcall-container"]',   # 思考过程:思考已完成 + 思考内容
            '[class*="upgrade-membership"]',   # 系统提示:高峰时段切换模型等
        ),
        generating_selector='[class*="core-spiral-loading"]',
        conversation_id_pattern=r"/chat/([0-9a-f-]+)",
        conversation_url_fmt="{base}/chat/{id}",
        # 登录检测:kimi 登录墙,未登录显示「登录」按钮
        logged_out_selector="text=登录",
    ),
    # 以下三个为待适配占位(verified=False,由 WebUI 测试成功自动标记):
    # 用 `python -m webllmrelay.probe <key>` 实测后回填真实选择器。
    "qwen": ProviderSpec(
        name="通义千问",
        url="https://www.qianwen.com/",
        verified=False,
        # 2026-08-21 probe 实测回填:
        # - 输入框 contenteditable;消息容器 message-list-content-container
        # - 生成信号不明显,靠 fallback_stable_rounds=3 文本稳定兜底
        # - 会话 URL /chat/<32位hex>;生图与豆包同(「生成图片:」指令)
        input_selector='[contenteditable="true"]',
        ready_selector='[contenteditable="true"]',
        message_list_selector='[class*="message-list-content-container"]',
        exclude_selectors=(
            "script",  # 推荐卡片等 SSR 数据(JSON/JS)
            "style",   # 内联 CSS
            '[class*="card_card_"]',  # 推荐卡片(video/文章等,如 card_card_video)
        ),
        fallback_stable_rounds=3,
        supports_image=True,
        genimage_prefix="生成图片：",
        image_referer="https://www.qianwen.com/chat/",
        conversation_id_pattern=r"/chat/([0-9a-f]+)",
        conversation_url_fmt="{base}/chat/{id}",
        # 登录检测:登录页有「登录」按钮
        logged_out_selector="text=登录",
    ),
    "zhipu": ProviderSpec(
        name="智谱清言",
        url="https://chatglm.cn/",
        verified=False,
        # 2026-08-21 probe 实测回填:
        # - 输入框 textarea;消息容器 conversation-list-outer(含当前问答,不含页脚)
        # - 会话 id 在 URL query 参数 cid= 里(chatglm.cn/main/alltoolsdetail?cid=xxx)
        # - 登录指示 sidebar-avatar(已登录才有)
        input_selector="textarea",
        ready_selector="textarea",
        # answer-content-wrap = 纯答案内容(conversation-list-outer 含用户名/模型名/
        # 来源数/追问建议等无类杂项,太脏)。注意:续聊时取首个答案(多轮场景受限)
        message_list_selector='[class*="answer-content-wrap"]',
        fallback_stable_rounds=3,
        supports_image=True,
        genimage_prefix="生成图片：",
        image_referer="https://chatglm.cn/main/alltoolsdetail",
        conversation_id_pattern=r"cid=([0-9a-f]+)",
        conversation_url_fmt="{base}/main/alltoolsdetail?lang=zh&cid={id}",
        logged_in_selector='[class*="sidebar-avatar"]',
    ),
    "yuanbao": ProviderSpec(
        name="腾讯元宝",
        url="https://yuanbao.tencent.com/",
        verified=False,
        # 2026-08-21 probe 实测回填:
        # - 输入框 contenteditable;消息容器 agent-chat__list
        # - 生成信号 [class*="is-generat"](is-generating)
        # - 会话 URL /chat/<id1>/<id2>,取第一段续聊;登录指示 yb-common-nav__ft__avatar
        input_selector='[contenteditable="true"]',
        ready_selector='[contenteditable="true"]',
        message_list_selector='[class*="agent-chat__list"]',
        generating_selector='[class*="is-generat"]',
        supports_image=True,
        genimage_prefix="生成图片：",
        image_referer="https://yuanbao.tencent.com/chat/",
        conversation_id_pattern=r"/chat/([^/]+)",
        conversation_url_fmt="{base}/chat/{id}",
        logged_in_selector='[class*="yb-common-nav__ft__avatar"]',
    ),
}

# platforms.json 结构:
# {
#   "removed": ["kimi"],                        # 被删除的内置平台 key
#   "providers": {                              # 覆盖/新增的平台
#     "doubao": {"name": "豆包", "url": "...", "input_selector": "..."},
#     "mygpt": {"name": "MyGPT", "url": "..."}
#   }
# }


class ConfigStore:
    """平台配置持久化仓库:内置默认 + platforms.json 增量覆盖。"""

    def __init__(self, path: str = CONFIG_FILE) -> None:
        self.path = path

    # -- 读取 --------------------------------------------------------

    def load(self) -> dict[str, ProviderSpec]:
        """合并内置默认与持久化覆盖,返回最终平台字典。"""
        providers: dict[str, ProviderSpec] = {
            key: ProviderSpec(**asdict(spec))
            for key, spec in BUILTIN_PROVIDERS.items()
        }
        data = self._read_file()
        for key in data.get("removed", []):
            providers.pop(key, None)
        for key, raw in data.get("providers", {}).items():
            if isinstance(raw, dict):
                providers[key] = ProviderSpec(**raw)
        # 自动验证标记:按浏览器隔离(settings.verified = {browser: [keys]},见 mark_verified)
        for key in self._ensure_verified(data).get(self._browser(), []):
            if key in providers:
                providers[key].verified = True
        return providers

    def get(self, key: str) -> ProviderSpec | None:
        return self.load().get(key)

    # -- 写入 --------------------------------------------------------

    def upsert(self, key: str, spec: ProviderSpec) -> None:
        """新增或覆盖一个平台(同时清除其 removed 标记)。"""
        data = self._read_file()
        data.setdefault("providers", {})
        data["providers"][key] = asdict(spec)
        data["removed"] = [r for r in data.get("removed", []) if r != key]
        self._write_file(data)

    def remove(self, key: str) -> None:
        """删除平台:内置平台记入 removed,自定义平台直接从覆盖表移除。"""
        data = self._read_file()
        data.setdefault("providers", {})
        data["providers"].pop(key, None)
        if key in BUILTIN_PROVIDERS:
            data.setdefault("removed", [])
            if key not in data["removed"]:
                data["removed"].append(key)
        # 顺带清理自动验证标记(当前浏览器名下)
        verified = self._ensure_verified(data).get(self._browser(), [])
        if key in verified:
            verified.remove(key)
        self._write_file(data)

    def _browser(self) -> str:
        """当前浏览器(chromium / msedge):验证标记按浏览器隔离存储。"""
        return get_browser_setting()

    def _ensure_verified(self, data: dict) -> dict:
        """把 settings.verified 规范为浏览器键控 dict(旧版列表格式迁移到 chromium)。"""
        settings = data.setdefault("settings", {})
        v = settings.get("verified")
        if isinstance(v, dict):
            return v
        settings["verified"] = {"chromium": v} if isinstance(v, list) else {}
        return settings["verified"]

    def mark_verified(self, key: str) -> None:
        """把某平台标记为已验证(WebUI 测试成功后调用,写入当前浏览器名下)。"""
        data = self._read_file()
        vmap = self._ensure_verified(data)
        vmap.setdefault(self._browser(), [])
        if key not in vmap[self._browser()]:
            vmap[self._browser()].append(key)
            self._write_file(data)

    def unmark_verified(self, key: str) -> None:
        """移除某平台的自动验证标记(当前浏览器名下)。"""
        data = self._read_file()
        vmap = self._ensure_verified(data)
        verified = vmap.get(self._browser(), [])
        if key in verified:
            verified.remove(key)
            self._write_file(data)

    def clear_verified(self) -> None:
        """清空当前浏览器的全部自动验证标记(清除浏览器数据时调用)。"""
        data = self._read_file()
        vmap = self._ensure_verified(data)
        vmap[self._browser()] = []
        self._write_file(data)

    # -- 全局设置(platforms.json 的 settings 键,与平台配置并存) -----------

    def get_settings(self) -> dict:
        """读取全局设置字典(如 settings.headless)。"""
        return self._read_file().get("settings", {})

    def set_setting(self, key: str, value) -> None:
        """写入单个全局设置,保留其余设置与平台配置。"""
        data = self._read_file()
        data.setdefault("settings", {})
        data["settings"][key] = value
        self._write_file(data)

    # -- 文件 IO -----------------------------------------------------

    def _read_file(self) -> dict:
        if not os.path.exists(self.path):
            return {}
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (json.JSONDecodeError, OSError):
            return {}

    def _write_file(self, data: dict) -> None:
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)


# 模块级单例(路径相对项目根目录,即进程工作目录)
_store = ConfigStore()


def get_store() -> ConfigStore:
    return _store


def list_provider_specs() -> dict[str, ProviderSpec]:
    """返回合并后的全部平台(供 MCP 与 WebUI 使用)。"""
    return _store.load()


def get_provider(name: str) -> ProviderSpec:
    """按 key 取平台,不存在时抛 KeyError。"""
    key = name.strip().lower()
    providers = _store.load()
    if key not in providers:
        raise KeyError(
            f"未知的模型来源: {name!r},可选: {', '.join(providers)}"
        )
    return providers[key]


def get_headless_setting() -> bool:
    """全局"智能体调用时隐藏浏览器"设置(默认 False = 可见)。"""
    return bool(_store.get_settings().get("headless", BROWSER_HEADLESS))


def set_headless_setting(flag: bool) -> None:
    """持久化全局 headless 设置(供 WebUI 开关调用)。"""
    _store.set_setting("headless", bool(flag))


def get_browser_setting() -> str:
    """当前浏览器选择(chromium 内置 / msedge 系统 Edge),默认 chromium。

    若存储的选项当前不可用(如 chromium 未下载),自动回退到第一个可用项,
    避免"设置了 chromium 但没装浏览器"导致启动失败。
    """
    stored = str(_store.get_settings().get("browser", "chromium"))
    avail = available_browsers()
    if stored in avail:
        return stored
    return avail[0] if avail else "chromium"


def set_browser_setting(value: str) -> None:
    """持久化浏览器选择(chromium / msedge)。"""
    if value not in ("chromium", "msedge"):
        raise ValueError(f"不支持的浏览器: {value}")
    _store.set_setting("browser", value)


def available_browsers() -> list[str]:
    """可用浏览器列表:内置 Chromium(需 browsers/ 已下载)+ 系统 Edge。"""
    opts = []
    if (PROJECT_ROOT / "browsers").exists():
        opts.append("chromium")
    opts.append("msedge")
    return opts


def get_user_data_dir() -> str:
    """当前浏览器对应的持久化 profile 目录(每个浏览器独立,切换互不影响)。

    chromium → data/profiles/chromium
    msedge   → data/profiles/msedge
    """
    if get_browser_setting() == "msedge":
        return USER_DATA_DIR_MSEDGE
    return USER_DATA_DIR


def mark_verified(key: str) -> None:
    """WebUI 测试成功后把平台标记为已验证(持久化,供自动验证机制使用)。"""
    _store.mark_verified(key)


def unmark_verified(key: str) -> None:
    """移除某平台的自动验证标记。"""
    _store.unmark_verified(key)


def clear_all_verified() -> None:
    """清空全部自动验证标记(清除浏览器数据时调用)。"""
    _store.clear_verified()


# ---------------------------------------------------------------------------
# 登录状态持久化
# ---------------------------------------------------------------------------
#
# login_state.json 结构与 platforms.json 分离:
# {
#   "login_state": {
#     "doubao": {"logged_in": true, "checked_at": "2026-08-20T13:50:00",
#                "method": "auto"}
#   }
# }


@dataclass
class LoginState:
    """单个平台的登录状态(持久化,WebUI 重启后仍保留)。

    - logged_in: 是否已登录;
    - checked_at: 最近一次检测/确认的时间(ISO 字符串);
    - method: 来源,manual=人工登录确认 / auto=自动检测 / test=测试提问成功。
    """

    logged_in: bool = False
    checked_at: str = ""
    method: str = "auto"


class LoginStateStore:
    """登录状态持久化仓库:记录各平台当前是否已登录。

    与 ConfigStore 分离:platforms.json 保存"平台配置",
    login_state.json 保存"登录状态",两者互不影响。
    """

    def __init__(self, path: str = LOGIN_STATE_FILE) -> None:
        self.path = path

    # -- 读取 --------------------------------------------------------

    def _browser(self) -> str:
        """当前浏览器(chromium / msedge):登录状态按浏览器隔离存储。"""
        return get_browser_setting()

    def _browser_map(self, data: dict) -> dict:
        """取当前浏览器对应的登录状态 map(login_state.json 结构:按浏览器嵌套)。"""
        return data.get("login_state", {}).get(self._browser(), {})

    def load(self) -> dict[str, LoginState]:
        data = self._read_file()
        out: dict[str, LoginState] = {}
        for key, raw in self._browser_map(data).items():
            if isinstance(raw, dict):
                out[key] = LoginState(
                    logged_in=bool(raw.get("logged_in", False)),
                    checked_at=str(raw.get("checked_at", "")),
                    method=str(raw.get("method", "auto")),
                )
        return out

    def get(self, key: str) -> LoginState:
        return self.load().get(key, LoginState())

    # -- 写入 --------------------------------------------------------

    def _sync_unmark_verified(self, key: str) -> None:
        """登录态被清除时,顺带撤掉该平台的已验证标记(未验证)。

        规则:只要把平台标记为未登录/清掉登录,都同步撤掉验证——
        已验证只代表"适配测过",不代表"现在能登录可用"。
        不做循环检测,只在写登录态时顺带清。
        """
        try:
            unmark_verified(key)
        except Exception:  # noqa: BLE001 - 验证标记清理失败不影响登录态写入
            pass

    def set(self, key: str, logged_in: bool, method: str = "auto") -> None:
        """记录某平台的最新登录状态(写入当前浏览器名下)。

        标记为未登录时,顺带撤掉该平台的已验证(见 _sync_unmark_verified)。
        """
        data = self._read_file()
        browser_map = data.setdefault("login_state", {}).setdefault(self._browser(), {})
        browser_map[key] = asdict(LoginState(
            logged_in=bool(logged_in),
            checked_at=datetime.now().isoformat(timespec="seconds"),
            method=method,
        ))
        self._write_file(data)
        if not logged_in:
            self._sync_unmark_verified(key)

    def remove(self, key: str) -> None:
        """删除某平台的登录状态记录(当前浏览器名下),顺带撤掉已验证。"""
        data = self._read_file()
        browser_map = data.get("login_state", {}).get(self._browser(), {})
        if key in browser_map:
            del browser_map[key]
            self._write_file(data)
            self._sync_unmark_verified(key)

    def clear(self) -> None:
        """清空当前浏览器的全部登录状态记录(清除浏览器数据时调用)。

        同时清空该浏览器的全部验证标记。
        """
        data = self._read_file()
        data.setdefault("login_state", {})[self._browser()] = {}
        self._write_file(data)
        try:
            clear_all_verified()
        except Exception:  # noqa: BLE001 - 验证标记清理失败不影响登录态清空
            pass

    # -- 文件 IO -----------------------------------------------------

    def _read_file(self) -> dict:
        if not os.path.exists(self.path):
            return {}
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            data = data if isinstance(data, dict) else {}
            # 迁移:旧版平铺 login_state(直接是平台键)→ 按浏览器嵌套到 chromium
            ls = data.get("login_state")
            if isinstance(ls, dict) and ls and "chromium" not in ls and "msedge" not in ls:
                data["login_state"] = {"chromium": ls}
                self._write_file(data)
            return data
        except (json.JSONDecodeError, OSError):
            return {}

    def _write_file(self, data: dict) -> None:
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)


# 模块级单例
_login_state_store = LoginStateStore()


def get_login_state_store() -> LoginStateStore:
    return _login_state_store
