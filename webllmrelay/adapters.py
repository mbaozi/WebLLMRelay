"""平台适配层:接口 + 选择器驱动默认实现(CssAdapter)+ 注册表。

逻辑来源:原 ChatPageDriver(已并入 CssAdapter,在豆包上端到端验证)。

设计:
- PlatformAdapter 定义接口与顶层流程(ask / gen_image);
- CssAdapter 是选择器驱动的默认实现,所有选择器/行为参数从 ProviderSpec 读,
  覆盖"入口/选择器不同"的常见差异;
- 行为不同的平台(发送方式/完成信号/提取逻辑不同)可继承并覆写对应方法,
  通过注册表挂到特定平台 key 上,不用改核心逻辑。
"""

from __future__ import annotations

import random
import re
import time

from playwright.sync_api import Locator, Page

from webllmrelay.activity_log import log as log_activity
from webllmrelay.config import DEFAULT_TIMEOUT_MS, ProviderSpec


class CaptchaDetected(RuntimeError):
    """检测到安全验证,且当前为隐藏浏览器(headless)模式,无法手动通过。"""


class CaptchaTimeout(RuntimeError):
    """可见模式下检测到安全验证,但用户未在时限内完成。"""


class PlatformAdapter:
    """平台适配接口:顶层流程 + 可覆写钩子。"""

    def __init__(self, page: Page, spec: ProviderSpec, headless: bool | None = None) -> None:
        self.page = page
        self.spec = spec
        # 真实 headless 模式(由 _session 传入);None 时退回 UA 判断
        self.headless = headless

    # -- 会话续接(conversation_id = 平台侧会话 id,默认按 URL 实现) ----

    def conversation_url(self, conversation_id: str) -> str:
        """conversation_id 对应的可续接 URL(按 spec.conversation_url_fmt)。"""
        base = self.spec.url.rstrip("/")
        return self.spec.conversation_url_fmt.format(base=base, id=conversation_id)

    def current_conversation_id(self) -> str:
        """从当前页面 URL 提取会话 id(按 spec.conversation_id_pattern)。

        各站格式不同:豆包 /chat/<数字id>,deepseek /a/chat/s/<uuid>。
        新会话发送后 URL 的 id 可能延迟出现,做较长轮询兜底。
        """
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            m = re.search(self.spec.conversation_id_pattern, self.page.url)
            if m:
                return m.group(1)
            time.sleep(0.5)
        return ""

    def resume(self, conversation_id: str) -> None:
        """重新打开指定会话,准备续聊。"""
        self.page.goto(
            self.conversation_url(conversation_id),
            wait_until="domcontentloaded",
            timeout=DEFAULT_TIMEOUT_MS,
        )
        if self.spec.ready_selector:
            try:
                self.page.locator(self.spec.ready_selector).first.wait_for(
                    state="visible", timeout=DEFAULT_TIMEOUT_MS
                )
            except Exception:  # noqa: BLE001 - 就绪元素缺失不阻塞
                pass
        self.page.wait_for_timeout(3000)

    # -- 顶层流程(一般不用覆写) ------------------------------------

    def ask(
        self, prompt: str, timeout: float = 90.0, conversation_id: str = ""
    ) -> tuple[str, str]:
        """分发文本问题/任务;返回 (answer, conversation_id)。

        conversation_id 为空:新会话;非空:续聊该会话。
        """
        if conversation_id:
            self.resume(conversation_id)
        else:
            self.new_chat()
        self.send(prompt)
        answer = self.wait_answer(prompt, timeout)
        cid = conversation_id or self.current_conversation_id()
        return answer, cid

    def gen_image(
        self, prompt: str, timeout: float = 180.0, conversation_id: str = ""
    ) -> tuple[list[str], str]:
        """生图;返回 (images, conversation_id)。

        conversation_id 为空:新会话生图;非空:基于原图续调。
        通过给提示词加 genimage_prefix 指令触发生图(豆包:「生成图片:」),
        无需点击模式按钮。
        """
        if conversation_id:
            self.resume(conversation_id)
        else:
            self.new_chat()
        if self.spec.genimage_prefix:
            # 防止重复:若调用方已自带「生成图片」类前缀,不再叠加
            normalized = re.sub(r"[:：]", "", prompt.strip())
            prefix_norm = re.sub(r"[:：]", "", self.spec.genimage_prefix.strip())
            if not normalized.startswith(prefix_norm):
                prompt = f"{self.spec.genimage_prefix}{prompt}"
        self.send(prompt)
        images = self.wait_images(timeout)
        cid = conversation_id or self.current_conversation_id()
        return images, cid

    # -- 可覆写钩子(默认实现见 CssAdapter) ---------------------------

    def new_chat(self) -> None:
        raise NotImplementedError

    def send(self, text: str) -> None:
        raise NotImplementedError

    def is_generating(self) -> bool:
        raise NotImplementedError

    def message_list_text(self) -> str:
        raise NotImplementedError

    def cut_after_anchor(self, text: str, anchor: str) -> str:
        raise NotImplementedError

    def get_images(self) -> list[str]:
        raise NotImplementedError

    def wait_answer(self, prompt: str, timeout: float) -> str:
        raise NotImplementedError

    def wait_images(self, timeout: float) -> list[str]:
        raise NotImplementedError


class CssAdapter(PlatformAdapter):
    """选择器驱动的默认实现:一切从 ProviderSpec 读。"""

    POLL_INTERVAL = 2.0  # 完成判定轮询间隔(秒)
    STABLE_ROUNDS = 1  # 生成信号消失后需连续稳定的轮数
    FALLBACK_STABLE = 6  # 兜底:从未观测到生成信号时,文本稳定轮数(12s)

    # -- 拟人化输入 ---------------------------------------------------
    TYPING_MAX_LEN = 40  # 短于此长度逐字符输入,超过则 fill(模拟粘贴)
    TYPING_DELAY_MIN = 30  # 逐字符输入延迟下限(毫秒)
    TYPING_DELAY_MAX = 80  # 逐字符输入延迟上限(毫秒)

    # -- 安全验证检测 -------------------------------------------------
    CAPTCHA_SELECTORS = (
        'iframe[src*="captcha" i]',
        'iframe[src*="verify" i]',
        'iframe[src*="geetest" i]',
        '[class*="captcha" i]',
        'text=安全验证',
        'text=拖动滑块',
        'text=请完成验证',
        'text=完成验证',
    )
    CAPTCHA_EXTRA_WAIT = 60  # 检测到验证码后,每次额外延长等待的秒数(供人工处理)
    CAPTCHA_MANUAL_TIMEOUT = 120  # 可见模式下,给用户手动过验证码的最长时限(秒)

    # -- 输入框 ------------------------------------------------------

    def pick_input(self) -> Locator | None:
        """选输入框:优先 spec.input_selector(按面积选最大),否则自动发现。"""
        selectors = [self.spec.input_selector] if self.spec.input_selector else []
        selectors += ('[contenteditable="true"]', '[role="textbox"]', 'textarea')
        seen: set[str] = set()
        for sel in selectors:
            if sel in seen:
                continue
            seen.add(sel)
            loc = self.page.locator(sel)
            if loc.count() == 0:
                continue
            if self.spec.pick_largest_input and loc.count() > 1:
                return self._largest(loc)
            return loc.first
        return None

    def _largest(self, loc: Locator) -> Locator:
        best, best_area = 0, -1
        for i in range(loc.count()):
            info = loc.nth(i).evaluate(
                "el => {const r = el.getBoundingClientRect(); return {w: r.width, h: r.height}}"
            )
            area = info["w"] * info["h"]
            if area > best_area:
                best, best_area = i, area
        return loc.nth(best)

    # -- 新会话 / 发送 ------------------------------------------------

    def new_chat(self) -> None:
        """开启新会话:优先点「新对话」按钮,失败则用快捷键。"""
        if not self.spec.open_new_chat:
            return
        try:
            btn = self.page.get_by_text(
                self.spec.new_chat_button_text, exact=True
            ).first
            if btn.count() > 0:
                btn.click()
                self.page.wait_for_timeout(2000)
                return
        except Exception:  # noqa: BLE001 - 按钮不可用时尝试快捷键
            pass
        try:
            self.page.keyboard.press(self.spec.new_chat_shortcut)
            self.page.wait_for_timeout(2000)
        except Exception:  # noqa: BLE001 - 快捷键失败不阻塞后续
            pass

    def send(self, text: str) -> None:
        """填框并发送(有 send_selector 则点击,否则回车)。

        短文本逐字符输入 + 随机延迟(拟人,降低验证码触发);长文本用 fill(模拟粘贴)。
        """
        box = self.pick_input()
        if box is None:
            raise RuntimeError("未找到聊天输入框(请确认已登录 / 页面已就绪)")
        box.click()
        if len(text) <= self.TYPING_MAX_LEN:
            # 逐字符输入,模拟真人打字
            try:
                box.press_sequentially(
                    text,
                    delay=random.randint(self.TYPING_DELAY_MIN, self.TYPING_DELAY_MAX),
                )
            except Exception:  # noqa: BLE001 - 逐字符失败回退到 fill
                box.fill(text)
        else:
            box.fill(text)
        self.page.wait_for_timeout(random.randint(300, 700))  # 发送前短暂停顿
        if self.spec.send_selector:
            self.page.locator(self.spec.send_selector).first.click()
        else:
            self.page.keyboard.press("Enter")

    # -- 完成判定 ----------------------------------------------------

    def is_generating(self) -> bool:
        """站点完成信号:存在 generating_selector 元素 = 仍在生成。"""
        try:
            return self.page.locator(self.spec.generating_selector).count() > 0
        except Exception:  # noqa: BLE001 - 检测失败按仍在生成处理
            return True

    def detect_captcha(self) -> bool:
        """检测页面是否出现安全验证(验证码 / 滑块 / 点选等)。

        只检测**可见**元素:验证码通过后组件通常只是隐藏(display:none)
        而非从 DOM 移除,若按"存在"计数会一直误报,导致"验证已过但判定失败"。
        """
        for sel in self.CAPTCHA_SELECTORS:
            try:
                loc = self.page.locator(sel)
                for i in range(min(loc.count(), 3)):  # 最多检查前 3 个匹配
                    if loc.nth(i).is_visible():
                        return True
            except Exception:  # noqa: BLE001 - 单个选择器检测失败忽略
                pass
        return False

    def _is_headless(self) -> bool:
        """判断当前是否 headless:优先用调用方传入的真实模式。

        UA 判断不可靠:内置浏览器为防指纹会把 headless 也伪装成普通 Chrome UA
        (见 browser.py 的 user_agent 覆盖),UA 里根本没有 HeadlessChrome 标记。
        因此真实模式由 _session 显式传入,UA 判断只作兜底。
        """
        if self.headless is not None:
            return self.headless
        try:
            return "HeadlessChrome" in self.page.evaluate("navigator.userAgent")
        except Exception:  # noqa: BLE001
            return False

    # -- 文本提取 ----------------------------------------------------

    def message_list_text(self) -> str:
        """取对话容器文本,剔除 exclude_selectors 指定元素(推荐追问等)。"""
        sel = self.spec.message_list_selector
        if not sel:
            return ""
        loc = self.page.locator(sel).first
        if loc.count() == 0:
            return ""
        excludes = ",".join(self.spec.exclude_selectors)
        return loc.evaluate(
            "(el, ex) => {"
            "  const clone = el.cloneNode(true);"
            "  clone.querySelectorAll(ex).forEach(n => n.remove());"
            "  return clone.innerText;"
            "}",
            excludes,
        )

    @staticmethod
    def _norm(s: str) -> str:
        """归一化:去空白、转小写、全角标点转半角,容忍渲染差异。

        豆包等站点回显问题时常用全角标点(：？),半角提问会匹配不上,
        导致锚点切不掉回显、把问题原样带进回答。
        """
        s = re.sub(r"\s+", "", s).lower()
        trans = str.maketrans({
            "：": ":", "；": ";", "，": ",", "。": ".",
            "？": "?", "！": "!", "（": "(", "）": ")",
            "、": ",", "“": '"', "”": '"', "‘": "'", "’": "'",
        })
        return s.translate(trans)

    def cut_after_anchor(self, text: str, anchor: str) -> str:
        """按锚点切出回答;anchor_normalize=True 时容忍空白差异。"""
        if not self.spec.anchor_normalize:
            idx = text.rfind(anchor)
            return text[idx + len(anchor):].strip() if idx != -1 else ""
        nt, na = self._norm(text), self._norm(anchor)
        i = nt.rfind(na)
        if i == -1:
            return ""
        norm_end = i + len(na)
        count = 0
        end = len(text)
        for idx, ch in enumerate(text):
            if not ch.isspace():
                if count == norm_end:
                    end = idx
                    break
                count += 1
        return text[end:].strip()

    # -- 图片提取 ----------------------------------------------------

    def get_images(self) -> list[str]:
        """取对话区图片 URL:过滤占位符、按图片 ID 去重,保留完整签名 URL。

        注意:绝不能切掉 `~tplv-` 模板/query 部分 —— CDN 的访问凭证
        (x-signature)就在其中,切成裸 URL 会得到 403。同一图片 ID 可能
        对应多个模板变体,取首个即可。
        """
        sel = self.spec.message_list_selector
        base = f"{sel} img" if sel else "img"
        raw = self.page.locator(base).evaluate_all(
            "els => els.map(e => e.currentSrc || e.src || e.getAttribute('data-src') || '')"
        )
        seen: dict[str, str] = {}
        for url in raw:
            if not url.startswith("http"):
                continue  # 跳过 data:/blob: 懒加载占位符
            m = re.search(self.spec.image_id_pattern, url)
            key = m.group(1) if m else url
            seen.setdefault(key, url)
        return list(seen.values())

    # -- 顶层钩子实现 -------------------------------------------------

    def wait_answer(self, prompt: str, timeout: float = 90.0) -> str:
        """等待回答完成并提取。

        完成判据:先观测到生成信号出现 → 信号消失 + 文本稳定 STABLE_ROUNDS 轮
        → 完成;若从未观测到生成信号,则以 FALLBACK_STABLE 轮无变化为兜底。
        """
        deadline = time.monotonic() + timeout
        prompt = prompt.strip()
        last = ""
        stable = 0
        seen_generating = False
        captcha_seen_at = None
        while time.monotonic() < deadline:
            time.sleep(self.POLL_INTERVAL)
            # 安全验证:headless 则抛异常交给上层重试;可见则等用户手动完成
            if self.detect_captcha():
                if self._is_headless():
                    raise CaptchaDetected(f"{self.spec.name} 触发安全验证")
                if captcha_seen_at is None:
                    captcha_seen_at = time.monotonic()
                    log_activity(
                        "call", self.spec.name,
                        "检测到安全验证,请在浏览器窗口手动完成,完成后自动继续",
                    )
                elif time.monotonic() - captcha_seen_at > self.CAPTCHA_MANUAL_TIMEOUT:
                    raise CaptchaTimeout(
                        f"{self.spec.name} 触发安全验证,用户未在时限内完成"
                    )
                deadline = max(deadline, time.monotonic() + self.CAPTCHA_EXTRA_WAIT)
                continue
            if self.is_generating():
                seen_generating = True
            text = self.message_list_text().strip()
            # message_list 选择器未命中时 fallback 到 body 文本
            if not text:
                try:
                    text = self.page.locator("body").inner_text().strip()
                except Exception:  # noqa: BLE001
                    text = ""
            if text != last:
                last = text
                stable = 0
            else:
                stable += 1
            # 主判据:曾生成中 → 生成信号消失 + 文本稳定 + 回答已出现
            if (
                seen_generating
                and not self.is_generating()
                and last
                and stable >= self.STABLE_ROUNDS
            ):
                if not prompt or self.cut_after_anchor(last, prompt).strip():
                    break
            # 兜底:长时间完全无变化(可用 spec.fallback_stable_rounds 缩短)
            fallback = self.spec.fallback_stable_rounds or self.FALLBACK_STABLE
            if stable >= fallback:
                break

        if not prompt:
            return last[: self.spec.answer_max_len]
        answer = self.cut_after_anchor(last, prompt)
        if not answer:
            # 锚点未匹配(罕见),返回对话全文
            return last[: self.spec.answer_max_len]
        return answer[: self.spec.answer_max_len]

    def wait_images(self, timeout: float = 180.0) -> list[str]:
        """等待图片出现且生成结束。"""
        deadline = time.monotonic() + timeout
        imgs: list[str] = []
        captcha_seen_at = None
        while time.monotonic() < deadline:
            time.sleep(self.POLL_INTERVAL)
            # 安全验证:headless 则抛异常交给上层重试;可见则等用户手动完成
            if self.detect_captcha():
                if self._is_headless():
                    raise CaptchaDetected(f"{self.spec.name} 触发安全验证")
                if captcha_seen_at is None:
                    captcha_seen_at = time.monotonic()
                    log_activity(
                        "call", self.spec.name,
                        "检测到安全验证,请在浏览器窗口手动完成,完成后自动继续",
                    )
                elif time.monotonic() - captcha_seen_at > self.CAPTCHA_MANUAL_TIMEOUT:
                    raise CaptchaTimeout(
                        f"{self.spec.name} 触发安全验证,用户未在时限内完成"
                    )
                deadline = max(deadline, time.monotonic() + self.CAPTCHA_EXTRA_WAIT)
                continue
            imgs = self.get_images()
            if imgs and not self.is_generating():
                break
        return imgs


# -- 注册表与工厂 ----------------------------------------------------

# 特定平台需要自定义行为时在此注册,如:
#   _ADAPTERS["deepseek"] = DeepSeekAdapter
#   _ADAPTERS["kimi"] = KimiAdapter
_ADAPTERS: dict[str, type[PlatformAdapter]] = {}


def get_adapter(
    page: Page, spec: ProviderSpec, key: str, headless: bool | None = None
) -> PlatformAdapter:
    """按平台 key 返回适配器;未注册则用默认 CssAdapter。

    headless 为真实模式(由 _session 传入);None 时适配器退回 UA 判断。
    """
    cls = _ADAPTERS.get(key, CssAdapter)
    return cls(page, spec, headless)
