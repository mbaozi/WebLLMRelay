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
from webllmrelay.adapters import get_adapter
from webllmrelay.browser import get_browser_manager
from webllmrelay.config import (
    DEFAULT_TIMEOUT_MS,
    IMAGE_BASE_URL,
    IMAGE_MAX_FILES,
    IMAGE_OUT_DIR,
    ProviderSpec,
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


def _session(spec: ProviderSpec, run: Callable) -> T:
    """开一个会话执行 run(page),浏览器死掉自动重启重试一次。"""
    manager = get_browser_manager()
    last_exc: Exception | None = None
    for attempt in (1, 2):
        try:
            with manager.session(headless=spec.headless) as ctx:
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
                    return run(page)
                finally:
                    page.close()
        except PlaywrightTimeoutError as exc:
            raise RuntimeError(
                f"操作超时(页面加载或元素未按预期出现):{spec.name}"
            ) from exc
        except TargetClosedError as exc:
            # 浏览器进程已死:第一次失败后重启浏览器重试一次
            last_exc = exc
            if attempt == 1:
                continue
            raise RuntimeError(f"浏览器连接中断,重试后仍失败:{spec.name}") from exc
    assert last_exc is not None
    raise RuntimeError(f"浏览器连接中断:{spec.name}") from last_exc


def ask_web_llm(
    platform: str, prompt: str, conversation_id: str = ""
) -> dict:
    """向网页版大模型分发文本问题/任务,返回 {"answer", "conversation_id"}。

    conversation_id 为空:新会话处理并返回会话 id(可用于续聊);
    conversation_id 非空:继续该对话(保留上下文,业务实现待接入)。
    """
    spec = get_provider(platform)
    if not prompt.strip():
        raise ValueError("prompt 不能为空")

    def run(page):
        adapter = get_adapter(page, spec, platform)
        return adapter.ask(prompt, conversation_id=conversation_id)

    try:
        answer, cid = _session(spec, run)
    except Exception as exc:
        log_activity("call", platform, f"文本问答失败: {exc} (问: {prompt[:200]})")
        raise
    if not answer or not answer.strip():
        msg = (
            f"未能获取到 {spec.name} 的回答(可能未登录或提取失败)。"
            "请先在 WebUI 中对该平台「去登录」,确认登录态有效后重试。"
        )
        log_activity("call", platform, f"文本问答失败: {msg} (问: {prompt[:200]})")
        raise RuntimeError(msg)
    # 日志带具体对话内容,便于在 WebUI 查看
    log_activity("call", platform, f"问: {prompt[:200]}")
    log_activity("call", platform, f"答: {answer[:500]}")
    return {"answer": answer, "conversation_id": cid}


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
    """让指定网页版大模型生成图片,返回 {"images": [{"url","path"}...], "conversation_id": "..."}。

    conversation_id 为空:开启新会话生图,并返回生成的会话 id;
    conversation_id 非空:基于该会话的历史图片继续生成/调整。
    images 为下载到本地的图片列表:url = 本机服务可直取的图片地址,
    path = 本地磁盘绝对路径(可直接读取)。原图防盗链已在内部处理。
    """
    spec = get_provider(platform)
    if not spec.supports_image:
        raise RuntimeError(f"{spec.name} 当前配置不支持生图")
    if not prompt.strip():
        raise ValueError("prompt 不能为空")

    def run(page):
        adapter = get_adapter(page, spec, platform)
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
        log_activity("call", platform, f"图片生成失败: {exc} (prompt: {prompt[:200]})")
        raise
    if not images:
        msg = f"{spec.name} 生图失败:未取到图片 (prompt: {prompt[:200]})"
        log_activity("call", platform, msg)
        raise RuntimeError(msg)
    # 日志带提示词与图片链接(不渲染图片,只给可点链接)
    urls = " ".join(e["url"] for e in images)
    log_activity("call", platform, f"生图: {prompt[:200]}")
    log_activity("call", platform, f"图片生成成功({len(images)}张): {urls}")
    return {"images": images, "conversation_id": cid}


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

    def run(page):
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
        log_activity("login", platform, "登录检测:已登录")
    elif state == "out":
        store.set(platform, False, method="auto")
        log_activity("login", platform, "登录检测:未登录")
    else:
        store.set(platform, False, method="unknown")
        log_activity("login", platform, "登录检测:待确认(无法判定)")
    st = store.get(platform)
    return {
        "platform": platform,
        "logged_in": st.logged_in,
        "method": st.method,
        "checked_at": st.checked_at,
    }
