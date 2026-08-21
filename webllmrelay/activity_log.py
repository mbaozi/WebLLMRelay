"""活动日志:记录 登录 / 测试 / MCP 调用 等事件,供 WebUI 日志卡片查看。

WebUI、MCP server、login_worker 分属不同进程,统一以追加方式写入
项目根目录的 .webllmrelay.log(带时间戳);WebUI 读取尾部展示。
并发写由各进程自带的锁保护,单行小写入在文件系统层面足够原子。
"""

from __future__ import annotations

import threading
from datetime import datetime
from pathlib import Path

from webllmrelay.config import PROJECT_ROOT

LOG_FILE: Path = PROJECT_ROOT / ".webllmrelay.log"
MAX_LINES: int = 500  # 超过后裁剪旧行

_lock = threading.Lock()


def log(scope: str, subject: str, detail: str = "") -> None:
    """追加一条日志: 时间 | 类型 | 对象 | 详情"""
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"{ts} | {scope} | {subject} | {detail}".rstrip()
    with _lock:
        try:
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass
        _trim()


def _trim() -> None:
    try:
        lines = LOG_FILE.read_text(encoding="utf-8").splitlines()
        if len(lines) > MAX_LINES:
            LOG_FILE.write_text(
                "\n".join(lines[-MAX_LINES:]) + "\n", encoding="utf-8"
            )
    except OSError:
        pass


def tail(lines: int = 100) -> str:
    """读取日志尾部(最新的 lines 行)。"""
    with _lock:
        try:
            text = LOG_FILE.read_text(encoding="utf-8")
        except OSError:
            return ""
        return "\n".join(text.splitlines()[-lines:])
