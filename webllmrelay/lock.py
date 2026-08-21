"""持久化浏览器 profile 的并发互斥锁。

登录窗口(webllmrelay.login_worker)与 MCP 工具调用(webllmrelay.browser)
共用同一个持久化用户目录(USER_DATA_DIR)。Playwright 不允许两个进程
同时使用同一个 profile,因此通过「锁文件 + PID 存活检测」实现互斥:

- acquire:O_EXCL 原子创建锁文件并写入 PID;若已存在且持有者进程
  仍存活,则按超时等待或立即失败;若持有者已退出,清理残留后重试。
- release:删除锁文件。
"""

from __future__ import annotations

import errno
import os
import time
from pathlib import Path


class ProfileLockError(RuntimeError):
    """获取 profile 锁失败(被其他进程占用)。"""


class ProfileLock:
    """基于锁文件的 profile 互斥锁。"""

    def __init__(self, lock_path: str | Path, timeout: float = 0.0) -> None:
        self.lock_path = Path(lock_path)
        self.timeout = timeout
        self._acquired = False

    def acquire(self) -> None:
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                fd = os.open(
                    self.lock_path,
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                    0o644,
                )
                os.write(fd, str(os.getpid()).encode("ascii"))
                os.close(fd)
                self._acquired = True
                return
            except OSError as exc:
                if exc.errno != errno.EEXIST:
                    raise
                if self._owner_alive():
                    if time.monotonic() >= deadline:
                        raise ProfileLockError(
                            f"浏览器 profile 正被占用(锁: {self.lock_path}),"
                            "请先关闭登录窗口或结束正在进行的浏览器会话"
                        )
                    time.sleep(0.3)
                    continue
                # 持有者进程已退出,清理残留锁后重试
                try:
                    self.lock_path.unlink()
                except OSError:
                    pass
                continue

    def release(self) -> None:
        if not self._acquired:
            return
        try:
            self.lock_path.unlink()
        except OSError:
            pass
        self._acquired = False

    def is_held(self) -> bool:
        """锁是否被持有(本进程或其他进程)。"""
        if self._acquired:
            return True
        try:
            return self.lock_path.exists() and self._owner_alive()
        except OSError:
            return True

    def _owner_alive(self) -> bool:
        try:
            pid = int(self.lock_path.read_text(encoding="ascii").strip())
        except (OSError, ValueError):
            # 读不到 PID 视为仍在占用,避免误删他人锁
            return True
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        return True

    def __enter__(self) -> "ProfileLock":
        self.acquire()
        return self

    def __exit__(self, *exc_info) -> None:
        self.release()
