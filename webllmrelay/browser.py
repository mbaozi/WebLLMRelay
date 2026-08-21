"""Playwright 浏览器管理。

设计要点:
- 复用系统浏览器(channel="msedge"),免去下载 Chromium;
- 使用持久化用户目录(USER_DATA_DIR),首次使用需人工在该浏览器窗口
  中登录目标网站,登录态保存在本地,之后每次分发自动复用;
- **锁只在使用期间持有**:每次问答 = 一次 session(),进入时拿锁并启动
  浏览器,finally 中关闭浏览器并释放锁。这样 WebUI 登录窗口、MCP 问答
  之间互不永久阻塞,浏览器死后下次使用也能自动恢复。
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator, Optional

from playwright.sync_api import Browser, BrowserContext, sync_playwright

from webllmrelay.config import (
    BROWSER_ARGS,
    get_browser_setting,
    get_headless_setting,
    get_user_data_dir,
)
from webllmrelay.lock import ProfileLock


class BrowserManager:
    """持有 Playwright 浏览器与持久化上下文的单例管理器。

    核心 API 是 session():上下文管理器。进入时确保浏览器可用
    (拿 profile 锁 + 启动),退出时关闭浏览器并释放锁。
    """

    def __init__(self) -> None:
        self._pw = None
        self._browser: Optional[Browser] = None
        self._context: Optional[BrowserContext] = None
        self._headless: Optional[bool] = None
        # profile 目录按当前浏览器隔离(chromium/msedge 各自独立登录态)
        self._user_data_dir = get_user_data_dir()
        self._lock: Optional[ProfileLock] = None

    # -- 连接检测 ----------------------------------------------------

    def _is_connected(self) -> bool:
        """浏览器进程是否还活着。"""
        if self._context is None:
            return False
        try:
            return self._context.is_connected()
        except Exception:  # noqa: BLE001 - 异常一律视为已断开
            return False

    # -- 启动 / 释放 --------------------------------------------------

    def ensure_started(self, headless: Optional[bool] = None) -> None:
        """确保浏览器可用:已连上则复用;死了则重启;否则全新启动。"""
        if self._context is not None and self._is_connected():
            return
        if self._context is not None:
            # 浏览器已死:先清理并释放锁,再重新启动
            self.stop()
        # headless 未显式指定(平台无 ProviderSpec.headless 覆盖)时,
        # 用 WebUI 可调的全局设置;否则回退到代码常量 BROWSER_HEADLESS。
        mode = get_headless_setting() if headless is None else headless
        self._launch(mode)

    def _launch(self, headless: bool) -> None:
        """拿锁 + 启动持久化上下文;失败时释放锁。"""
        # 先获取 profile 锁;登录窗口/其他会话占用时立即失败
        self._lock = ProfileLock(self._user_data_dir + ".lock")
        self._lock.acquire()
        try:
            self._pw = sync_playwright().start()
            self._context = self._pw.chromium.launch_persistent_context(
                user_data_dir=self._user_data_dir,
                # 按设置选浏览器:chromium = 内置(无 channel);msedge = 系统 Edge
                channel=("msedge" if get_browser_setting() == "msedge" else None),
                headless=headless,
                handle_sigint=False,
                handle_sigterm=False,
                args=list(BROWSER_ARGS),  # 隐藏自动化特征,降低验证码拦截
            )
            # 掩盖 navigator.webdriver,进一步规避反爬检测
            self._context.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
            )
            self._browser = self._context.browser
            self._headless = headless
        except Exception:
            # 启动失败:释放锁,避免留下残留锁
            self._cleanup_launch_failure()
            raise

    def _cleanup_launch_failure(self) -> None:
        if self._pw is not None:
            try:
                self._pw.stop()
            except Exception:  # noqa: BLE001
                pass
            self._pw = None
        if self._lock is not None:
            try:
                self._lock.release()
            except Exception:  # noqa: BLE001
                pass
            self._lock = None
        self._context = None
        self._browser = None
        self._headless = None

    def stop(self) -> None:
        """关闭浏览器与 Playwright,并释放 profile 锁。

        每一步单独包 try/except,确保即使浏览器已死,
        context.close() / pw.stop() / lock.release() 都不会被跳过。
        """
        if self._context is not None:
            try:
                self._context.close()
            except Exception:  # noqa: BLE001 - 浏览器可能已死
                pass
            self._context = None
            self._browser = None
        if self._pw is not None:
            try:
                self._pw.stop()
            except Exception:  # noqa: BLE001
                pass
            self._pw = None
        if self._lock is not None:
            try:
                self._lock.release()
            except Exception:  # noqa: BLE001
                pass
            self._lock = None
        self._headless = None

    # -- 会话 ---------------------------------------------------------

    @contextmanager
    def session(self, headless: Optional[bool] = None) -> Iterator[BrowserContext]:
        """一次问答会话:进入时确保浏览器可用,退出时关闭并释放锁。"""
        self.ensure_started(headless)
        try:
            assert self._context is not None
            yield self._context
        finally:
            self.stop()

    # -- 兼容访问器(已由 session() 取代,仅供外部只读使用) ------------

    @property
    def context(self) -> BrowserContext:
        if self._context is None or not self._is_connected():
            self.ensure_started()
        assert self._context is not None
        return self._context

    @property
    def browser(self) -> Browser:
        return self.context.browser


# 模块级单例
_manager = BrowserManager()


def get_browser_manager() -> BrowserManager:
    return _manager
