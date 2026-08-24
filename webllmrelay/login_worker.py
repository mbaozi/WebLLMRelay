"""登录工作进程:打开持久化浏览器窗口,供用户在 WebUI 中完成平台登录。

作为独立子进程运行(由 WebUI 后端通过 subprocess 启动):

    python -m webllmrelay.login_worker <provider_key>

流程:
1. 用持久化用户目录(USER_DATA_DIR)打开可见浏览器窗口(系统 Edge);
2. 跳转到目标平台的 URL;
3. 用户在该窗口中人工登录,完成后手动关闭浏览器窗口;
4. 进程检测到窗口关闭后退出,登录态已保存在持久化目录中,
   之后 MCP 工具与后续登录窗口都能复用。

注意:同一时间只能有一个进程占用持久化目录(见 webllmrelay.lock),
login_worker 启动时获取 profile 互斥锁,退出时释放。
"""

from __future__ import annotations

import argparse
import sys
import threading
import time

from playwright._impl._errors import TargetClosedError
from playwright.sync_api import sync_playwright

from webllmrelay.activity_log import log as log_activity
from webllmrelay.config import (
    BROWSER_ARGS,
    DEFAULT_TIMEOUT_MS,
    get_browser_setting,
    get_provider,
    get_user_data_dir,
)
from webllmrelay.lock import ProfileLock, ProfileLockError

# 窗口最长保留时间(秒),超时自动退出,防止挂死
LOGIN_MAX_SECONDS: float = 30 * 60


def main() -> int:
    parser = argparse.ArgumentParser(
        description="打开持久化浏览器窗口,供人工登录网页版大模型"
    )
    parser.add_argument("provider", help="平台 key,如 doubao / deepseek / kimi")
    parser.add_argument("--mode", choices=["login", "open"], default="login",
                        help="login=登录(关窗后检测登录态) / open=仅打开网页(关窗不检测)")
    args = parser.parse_args()
    mode = args.mode

    try:
        spec = get_provider(args.provider)
    except KeyError as exc:
        print(f"[login_worker] 错误: {exc}", file=sys.stderr)
        return 2

    if mode == "open":
        log_activity("login", spec.name, "打开网页")
    else:
        log_activity("login", spec.name, "登录窗口启动")

    user_data_dir = get_user_data_dir()  # 按当前浏览器隔离的 profile 目录
    print(f"[login_worker] 启动浏览器(profile={user_data_dir})…", file=sys.stderr)

    # 获取 profile 互斥锁:与 MCP 工具调用(webllmrelay.browser)互斥
    try:
        lock = ProfileLock(user_data_dir + ".lock", timeout=0)
        lock.acquire()
    except ProfileLockError as exc:
        print(f"[login_worker] 错误: {exc}", file=sys.stderr)
        return 3

    try:
        with sync_playwright() as pw:
            context = pw.chromium.launch_persistent_context(
                user_data_dir=user_data_dir,
                # 按设置选浏览器内核:chromium = 内置完整版;msedge = 系统 Edge
                channel=("msedge" if get_browser_setting() == "msedge" else "chromium"),
                # 登录必须可见,不能 headless
                headless=False,
                handle_sigint=False,
                handle_sigterm=False,
                args=list(BROWSER_ARGS),  # 隐藏自动化特征,降低滑动验证码拦截
            )
            # 掩盖 navigator.webdriver,进一步规避反爬检测
            context.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
            )

            closed = threading.Event()
            context.on("close", lambda: closed.set())
            # 浏览器进程退出(被强杀/异常退出)也视为窗口关闭
            browser = getattr(context, "browser", None)
            if browser is not None:
                try:
                    browser.on("disconnected", lambda: closed.set())
                except Exception:  # noqa: BLE001 - 事件 API 差异,忽略
                    pass

            page = context.pages[0] if context.pages else context.new_page()
            try:
                page.goto(
                    spec.url,
                    wait_until="domcontentloaded",
                    timeout=DEFAULT_TIMEOUT_MS,
                )
            except Exception as exc:  # noqa: BLE001 - 页面加载失败也允许用户手动操作
                print(f"[login_worker] 跳转 {spec.url} 失败: {exc}", file=sys.stderr)

            print(
                f"[login_worker] 已打开 {spec.name} 窗口: {spec.url}\n"
                f"[login_worker] "
                + ("请在窗口中完成登录,完成后关闭浏览器窗口即可。"
                   if mode == "login"
                   else "窗口供查看/操作,完成后关闭即可。"),
                file=sys.stderr,
            )

            # 等待窗口关闭(用户关窗/进程退出)或超时
            deadline = time.monotonic() + LOGIN_MAX_SECONDS
            while not closed.is_set() and time.monotonic() < deadline:
                try:
                    if not context.pages:
                        # 连续两次无页面才视为关窗(避免登录后页面跳转瞬间误判)
                        time.sleep(0.5)
                        if not context.pages:
                            break
                        continue
                    # 主动探活:连接断开时(浏览器被关闭/强杀)这里抛 TargetClosedError
                    context.pages[0].evaluate("1")
                except TargetClosedError:
                    # 浏览器连接真正断开 = 窗口被关闭/强杀
                    break
                except Exception:  # noqa: BLE001 - 页面导航中的瞬时错误(如登录后跳转),忽略
                    pass
                time.sleep(1.0)

            try:
                context.close()
            except Exception:  # noqa: BLE001 - 上下文可能已被关闭
                pass
    finally:
        # 无论如何都要释放 profile 锁
        lock.release()

    log_activity("login", spec.name, "登录窗口关闭" if mode == "login" else "网页窗口关闭")
    print("[login_worker] 窗口已关闭,登录会话结束。", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
