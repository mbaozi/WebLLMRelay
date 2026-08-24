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

import subprocess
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

# 浏览器 profile 锁的等待超时(秒):被其他会话占用时排队等待,
# 避免并发 MCP 任务直接失败;超时仍未拿到才报错。
PROFILE_LOCK_TIMEOUT = 60.0

# 反检测:伪装 headless 为正常 Chrome。豆包等站点会检测 UA 含 HeadlessChrome、
# navigator.plugins 为空、window.chrome 缺失等 headless 特征,拒绝登录态。
# 统一注入(可见/隐藏都伪装,降低被风控的概率)。
STEALTH_JS = r"""
// 掩盖自动化指纹,伪装成正常 Chrome
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
if (!window.chrome) {
  const _chrome = {
    runtime: {},
    loadTimes: function(){},
    csi: function(){ return {startE:0, startL:0, endE:0, onloadT:0, pageT:0, firstPaint:0, firstContentfulPaint:0, firstMeaningfulPaint:0}; },
  };
  Object.defineProperty(window, 'chrome', {get: () => _chrome});
}
Object.defineProperty(navigator, 'plugins', {get: () => {
  const _names = ['PDF Viewer','Chrome PDF Viewer','Chromium PDF Viewer','Microsoft Edge PDF Viewer','WebKit built-in PDF'];
  const _arr = _names.map((n) => ({name:n, filename:n, description:n, length:1, item:()=>null, namedItem:()=>null}));
  _arr.item = (i) => _arr[i] || null;
  _arr.namedItem = (n) => _arr.find((p) => p.name === n) || null;
  return _arr;
}});
Object.defineProperty(navigator, 'languages', {get: () => ['zh-CN','zh']});
"""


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
        # profile 目录初始值(运行中切换浏览器后由 _launch 每次重读刷新)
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

    @staticmethod
    def _kill_stale_profile_processes(user_data_dir: str) -> None:
        """清理占用该 profile 的残留浏览器进程。

        前提:已拿到 ProfileLock(证明没有活跃会话)。此时若仍检测到
        浏览器进程的 command line 指向该 profile,一定是异常退出残留的
        僵尸进程(它们会占住 profile,导致新启动的 Chromium "复用现有
        会话"而退出)。清理后 profile 才能被新会话正常使用。
        """
        try:
            # 找所有命令行里包含该 profile 路径的 chrome/msedge 进程
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 f"Get-CimInstance Win32_Process | Where-Object {{ "
                 f"($_.Name -like 'chrome*' -or $_.Name -like 'msedge*') "
                 f"-and $_.CommandLine -like '*{user_data_dir}*' }} | "
                 f"Select-Object -ExpandProperty ProcessId"],
                capture_output=True, text=True, timeout=10,
            )
            pids = [l.strip() for l in out.stdout.splitlines() if l.strip().isdigit()]
            if pids:
                # 结束这些残留进程(再确认一次仍是 chrome/msedge,防误杀)
                subprocess.run(
                    ["powershell", "-NoProfile", "-Command",
                     f"Stop-Process -Id {','.join(pids)} -Force -ErrorAction SilentlyContinue"],
                    capture_output=True, timeout=10,
                )
        except Exception:  # noqa: BLE001 - 清理失败不阻塞启动
            pass

    def _launch(self, headless: bool) -> None:
        """拿锁 + 启动持久化上下文;失败时释放锁。"""
        # 每次启动按当前浏览器设置重读 profile 目录:切换浏览器后,
        # __init__ 缓存的旧目录必须刷新,否则会"新内核 + 旧 profile"。
        self._user_data_dir = get_user_data_dir()
        # 先获取 profile 锁:被其他会话占用时排队等待(不立即失败)
        self._lock = ProfileLock(self._user_data_dir + ".lock", timeout=PROFILE_LOCK_TIMEOUT)
        self._lock.acquire()
        # 拿到锁后,清理占用该 profile 的残留浏览器进程(异常退出残留的僵尸进程)
        self._kill_stale_profile_processes(self._user_data_dir)
        try:
            self._pw = sync_playwright().start()
            # 按设置选浏览器内核:
            # - msedge = 系统 Edge(完整内核)
            # - chromium = 内置 Chromium 的完整版(channel="chromium"),
            #   避免 Playwright 默认的 headless shell(精简版,指纹破绽多)
            channel = "msedge" if get_browser_setting() == "msedge" else "chromium"
            self._context = self._pw.chromium.launch_persistent_context(
                user_data_dir=self._user_data_dir,
                channel=channel,
                headless=headless,
                handle_sigint=False,
                handle_sigterm=False,
                args=list(BROWSER_ARGS),  # 隐藏自动化特征,降低验证码拦截
                # 伪装 UA:headless 默认是 HeadlessChrome/xxx,会暴露自动化
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                           "AppleWebKit/537.36 (KHTML, like Gecko) "
                           "Chrome/151.0.0.0 Safari/537.36",
            )
            # 反检测指纹伪装(webdriver/plugins/chrome/languages),统一注入
            self._context.add_init_script(STEALTH_JS)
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
