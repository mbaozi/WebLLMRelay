"""分发工具:把问题/任务分发给网页版大模型并取回回答/图片。

流程(核心逻辑见 webllmrelay.adapters,在豆包上端到端验证):
1. 通过 BrowserManager.session() 取得浏览器上下文(进入拿锁、退出放锁);
2. 打开目标页面(复用持久化登录态);
3. get_adapter 取平台适配器,执行 新会话 → 发送 → 等完成(站点信号)→ 提取;
4. 浏览器进程死掉时自动重启重试一次。
"""

from __future__ import annotations

from typing import Callable, TypeVar

from playwright._impl._errors import TargetClosedError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from webllmrelay.activity_log import log as log_activity
from webllmrelay.adapters import CaptchaDetected, CaptchaTimeout, get_adapter
from webllmrelay.browser import get_browser_manager
from webllmrelay.config import (
    DEFAULT_TIMEOUT_MS,
    IMAGE_BASE_URL,
    IMAGE_MAX_FILES,
    IMAGE_OUT_DIR,
    ProviderSpec,
    get_headless_setting,
    get_login_state_store,
    get_provider,
    list_provider_specs,
)

T = TypeVar("T")


def list_web_llms() -> list[dict]:
    """列出可用网页平台:[{platform, name, supports_image, verified}]。"""
    out = []
    for key, spec in list_provider_specs().items():
        out.append({
            "platform": key,
            "name": spec.name,
            "supports_image": spec.supports_image,
            "verified": spec.verified,
        })
    return out


def _effective_headless(spec: ProviderSpec) -> bool:
    """该平台实际是否 headless(平台覆盖优先,否则用全局设置)。"""
    return get_headless_setting() if spec.headless is None else spec.headless


# headless 下触发验证码的重试次数(关掉浏览器重开)
CAPTCHA_RETRIES = 2


def _session(spec: ProviderSpec, run: Callable) -> T:
    """开一个会话执行 run(page, headless)。

    重试策略:
    - 浏览器死掉 → 关掉重开(每次迭代都重开浏览器)
    - headless 触发验证码 → 重试 CAPTCHA_RETRIES 次;仍触发则自动切可见模式(仅此次)
    - 可见模式触发验证码且用户超时未完成 → 报"平台不可用,换平台"

    headless 真实模式随 run 传入,供适配器区分验证码处理方式
    (headless→重试/可见→等人工),不能靠 UA 判断——UA 已被伪装。
    """
    manager = get_browser_manager()
    if _effective_headless(spec):
        # headless:初始 + CAPTCHA_RETRIES 次重试,最后一次兜底用可见模式
        modes = [True] * (CAPTCHA_RETRIES + 1) + [False]
    else:
        modes = [False]  # 可见:单次

    last_exc: Exception | None = None
    for mode in modes:
        try:
            with manager.session(headless=mode) as ctx:
                page = ctx.new_page()
                try:
                    page.goto(
                        spec.url,
                        wait_until="domcontentloaded",
                        timeout=DEFAULT_TIMEOUT_MS,
                    )
                    if spec.ready_selector:
                        page.locator(spec.ready_selector).first.wait_for(
                            state="visible", timeout=DEFAULT_TIMEOUT_MS
                        )
                    return run(page, mode)
                finally:
                    page.close()
        except PlaywrightTimeoutError as exc:
            raise RuntimeError(
                f"操作超时(页面加载或元素未按预期出现):{spec.name}"
            ) from exc
        except CaptchaTimeout as exc:
            # 可见模式用户超时未完成验证 → 终止,提示换平台
            raise RuntimeError(
                f"{spec.name} 当前暂时不可用,请稍后再试或换一个平台"
            ) from exc
        except CaptchaDetected:
            # headless 触发验证码 → 下一次迭代(重试或自动切可见)
            continue
        except TargetClosedError as exc:
            # 浏览器进程已死 → 下一次迭代重启浏览器
            last_exc = exc
            continue
    if last_exc is not None:
        raise RuntimeError(f"浏览器连接中断,重试后仍失败:{spec.name}") from last_exc
    # headless 触发验证码、重试+切可见后仍失败(异常都被吞掉走到这里)
    raise RuntimeError(f"{spec.name} 当前暂时不可用,请稍后再试或换一个平台")


def ask_web_llm(
    platform: str, prompt: str, conversation_id: str = ""
) -> dict:
    """向网页版大模型分发文本问题/任务,返回 {"answer", "conversation_id", "platform"}。

    platform 指定具体平台;platform="auto" 时自动挑选一个可用的平台执行(兜底)。
    conversation_id 为空:新会话处理并返回会话 id(可用于续聊);
    conversation_id 非空:继续该对话(保留上下文,业务实现待接入)。
    """
    if not prompt.strip():
        raise ValueError("prompt 不能为空")

    def run_one(key: str, spec):
        def run(page, headless):
            # 记录提问(发送时刻),便于日志呈现真实时间线
            log_activity("call", spec.name, f"问: {prompt[:200]}")
            adapter = get_adapter(page, spec, key, headless=headless)
            return adapter.ask(prompt, conversation_id=conversation_id)

        try:
            answer, cid = _session(spec, run)
        except Exception as exc:
            log_activity("call", spec.name, f"文本问答失败: {exc} (问: {prompt[:200]})")
            _refresh_login_state(key)  # 失败后纠正登录态
            raise
        if not answer or not answer.strip():
            log_activity("call", spec.name, f"文本问答失败: 返回空 (问: {prompt[:200]})")
            _refresh_login_state(key)
            raise RuntimeError(f"{spec.name} 当前暂时不可用")
        # 日志带回答内容
        log_activity("call", spec.name, f"答: {answer[:500]}")
        return {"answer": answer, "conversation_id": cid, "platform": key}

    if platform == "auto":
        # 自动模式:按配置顺序,取已登录+已验证的平台逐个试
        candidates = [
            (k, s) for k, s in list_provider_specs().items()
            if s.verified and get_login_state_store().get(k).logged_in
        ]
        if not candidates:
            raise RuntimeError("所有可用平台均暂时不可用,请稍后再试")
        for key, spec in candidates:
            log_activity("call", spec.name, "auto:尝试该平台")
            try:
                return run_one(key, spec)
            except Exception:
                continue  # 试下一个
        raise RuntimeError("所有可用平台均暂时不可用,请稍后再试")

    spec = get_provider(platform)
    return run_one(platform, spec)


def _to_png(body: bytes) -> bytes | None:
    """用 Pillow 把图片字节转成 PNG;失败返回 None(保留原格式)。"""
    try:
        from io import BytesIO

        from PIL import Image

        img = Image.open(BytesIO(body))
        buf = BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()
    except Exception:  # noqa: BLE001 - 转换失败按原格式处理
        return None


def _save_image(
    page, url: str, referer: str, index: int, conv: str
) -> dict | None:
    """把防盗链的图片 URL 经浏览器会话下载到本地,返回 {"url", "path"}。

    原图 URL 只对豆包网页会话有效(防盗链),直接 curl 会 403。这里复用
    当前浏览器上下文(带登录 cookie)+ 平台 Referer 取回原图,落地到
    IMAGE_OUT_DIR,返回本机可直取的 url 与本地绝对路径 path。
    单张失败返回 None(不阻塞其余);扩展名按响应 content-type 判断
    (豆包会返回"URL 是 .jpeg、内容实为 PNG"的情况)。
    """
    try:
        resp = page.context.request.get(url, headers={"Referer": referer})
        if resp.status != 200:
            return None
        body = resp.body()
        if not body:
            return None
        ct = (resp.headers.get("content-type") or "").lower()
    except Exception:  # noqa: BLE001 - 单张下载失败不阻塞其余
        return None
    ext = "png" if "png" in ct else ("webp" if "webp" in ct else "jpg")
    # 统一转 PNG:webp/jpg 用 Pillow 转成 png,方便调用方;转换失败则保留原格式
    if ext != "png":
        png = _to_png(body)
        if png is not None:
            body, ext = png, "png"
    name = f"{conv or 'img'}_{index}.{ext}"
    IMAGE_OUT_DIR.mkdir(parents=True, exist_ok=True)
    path = IMAGE_OUT_DIR / name
    try:
        path.write_bytes(body)
    except OSError:
        return None
    _trim_old_images()
    return {"url": f"{IMAGE_BASE_URL}/generated/{name}", "path": str(path)}


def _trim_old_images() -> None:
    """超出 IMAGE_MAX_FILES 时,按修改时间清理最旧的图片。"""
    try:
        files = sorted(
            IMAGE_OUT_DIR.iterdir(),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for f in files[IMAGE_MAX_FILES:]:
            try:
                f.unlink()
            except OSError:
                pass
    except OSError:
        pass


def ask_web_llm_image(
    platform: str, prompt: str, conversation_id: str = ""
) -> dict:
    """让指定网页版大模型生成图片,返回 {"images": [...], "conversation_id": "...", "platform": "..."}。

    platform 指定具体平台;platform="auto" 时自动挑选一个支持生图且可用的平台(兜底)。
    conversation_id 为空:开启新会话生图,并返回生成的会话 id;
    conversation_id 非空:基于该会话的历史图片继续生成/调整。
    images 为下载到本地的图片列表:url = 本机服务可直取的图片地址,
    path = 本地磁盘绝对路径(可直接读取)。原图防盗链已在内部处理。
    """
    if not prompt.strip():
        raise ValueError("prompt 不能为空")

    def run_one(key: str, spec):
        if not spec.supports_image:
            raise RuntimeError(f"{spec.name} 当前配置不支持生图")

        def run(page, headless):
            # 记录生图请求(发送时刻),便于日志呈现真实时间线
            log_activity("call", spec.name, f"生图: {prompt[:200]}")
            adapter = get_adapter(page, spec, key, headless=headless)
            images, cid = adapter.gen_image(prompt, conversation_id=conversation_id)
            # 原图 URL 有防盗链:在浏览器会话内下载,返回可直接用的 url + path
            referer = spec.image_referer or spec.url
            entries = [
                e for e in (_save_image(page, u, referer, i, cid)
                            for i, u in enumerate(images, 1))
                if e
            ]
            return entries, cid

        try:
            images, cid = _session(spec, run)
        except Exception as exc:
            log_activity("call", spec.name, f"图片生成失败: {exc} (prompt: {prompt[:200]})")
            _refresh_login_state(key)  # 失败后纠正登录态
            raise
        if not images:
            log_activity("call", spec.name, f"生图失败:未取到图片 (prompt: {prompt[:200]})")
            _refresh_login_state(key)
            raise RuntimeError(f"{spec.name} 当前暂时不可用")
        # 日志带图片链接(不渲染图片,只给可点链接)
        urls = " ".join(e["url"] for e in images)
        log_activity("call", spec.name, f"图片生成成功({len(images)}张): {urls}")
        return {"images": images, "conversation_id": cid, "platform": key}

    if platform == "auto":
        # 自动模式:按配置顺序,取支持生图且已登录+已验证的平台逐个试
        candidates = [
            (k, s) for k, s in list_provider_specs().items()
            if s.supports_image
            and s.verified
            and get_login_state_store().get(k).logged_in
        ]
        if not candidates:
            raise RuntimeError("所有可用平台均暂时不可用,请稍后再试")
        for key, spec in candidates:
            log_activity("call", spec.name, "auto:尝试该平台生图")
            try:
                return run_one(key, spec)
            except Exception:
                continue  # 试下一个
        raise RuntimeError("所有可用平台均暂时不可用,请稍后再试")

    spec = get_provider(platform)
    return run_one(platform, spec)


def check_login(platform: str) -> dict:
    """真实检测平台登录状态:打开该平台页面,查登录指示元素。

    依据 ProviderSpec.logged_in_selector / logged_out_selector:
    - 命中已登录元素 → 已登录;
    - 命中未登录元素 → 未登录;
    - 仅配置 logged_out_selector(登录墙站点)且未命中 → 视为已登录;
    - 两者都配置但都未命中 → 待确认(unknown)。
    结果写入 login_state.json,返回 {"platform", "logged_in", "method", "checked_at"}。
    """
    spec = get_provider(platform)
    if not (spec.logged_in_selector or spec.logged_out_selector):
        raise RuntimeError(f"{spec.name} 未配置登录检测选择器,无法检测")

    def run(page, headless):  # headless 不影响登录检测,仅与 _session 签名一致
        if spec.ready_selector:
            try:
                page.locator(spec.ready_selector).first.wait_for(
                    state="visible", timeout=DEFAULT_TIMEOUT_MS
                )
            except Exception:  # noqa: BLE001 - 就绪等待失败不阻塞检测
                pass
        page.wait_for_timeout(3000)
        if spec.logged_in_selector and page.locator(spec.logged_in_selector).count() > 0:
            return "in"
        if spec.logged_out_selector and page.locator(spec.logged_out_selector).count() > 0:
            return "out"
        if spec.logged_out_selector and not spec.logged_in_selector:
            return "in"  # 登录墙:"登录按钮消失"≈已登录
        if spec.logged_in_selector and not spec.logged_out_selector:
            return "out"  # 头像信号:"头像缺失"≈未登录
        return "unknown"

    state = _session(spec, run)
    store = get_login_state_store()
    if state == "in":
        store.set(platform, True, method="auto")
        log_activity("login", spec.name, "登录检测:已登录")
    elif state == "out":
        store.set(platform, False, method="auto")
        log_activity("login", spec.name, "登录检测:未登录")
    else:
        store.set(platform, False, method="unknown")
        log_activity("login", spec.name, "登录检测:待确认(无法判定)")
    st = store.get(platform)
    return {
        "platform": platform,
        "logged_in": st.logged_in,
        "method": st.method,
        "checked_at": st.checked_at,
    }


def _refresh_login_state(platform: str) -> None:
    """调用失败后,检测真实登录态并更新(未登录则标记,避免下次还误判已登录)。

    检测本身可能失败(如浏览器问题),一律忽略,不影响原始调用的失败结果。
    """
    try:
        spec = get_provider(platform)
    except KeyError:
        return
    if not (spec.logged_in_selector or spec.logged_out_selector):
        return  # 未配置登录检测选择器,跳过
    try:
        check_login(platform)
    except Exception:  # noqa: BLE001 - 登录检测失败不影响原始异常
        pass
