"""WebUI 后端:平台配置管理 + 登录窗口管理 + 测试提问。

运行入口见 webllmrelay/webui_server.py,默认地址 http://127.0.0.1:8787
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import threading
import time
from dataclasses import asdict
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from webllmrelay import activity_log, providers as providers_module
from webllmrelay.config import (
    IMAGE_OUT_DIR,
    LOGIN_LOG_FILE,
    ProviderSpec,
    available_browsers,
    get_browser_setting,
    get_headless_setting,
    get_login_state_store,
    get_provider,
    get_user_data_dir,
    list_provider_specs,
    mark_verified,
    set_browser_setting,
    set_headless_setting,
    unmark_verified,
)
from webllmrelay.lock import ProfileLockError

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LOGIN_LOG = LOGIN_LOG_FILE
STATIC_DIR = Path(__file__).resolve().parent / "webui_static"


# ---------------------------------------------------------------------------
# 请求/响应模型
# ---------------------------------------------------------------------------

class TestRequest(BaseModel):
    platform: str
    prompt: str = Field(..., min_length=1)


class TestImageRequest(BaseModel):
    platform: str
    prompt: str = Field(..., min_length=1)


class SettingsUpdate(BaseModel):
    headless: bool | None = None
    browser: str | None = None


# ---------------------------------------------------------------------------
# 登录窗口子进程管理
# ---------------------------------------------------------------------------

def _verify_login_in_background(key: str) -> None:
    """后台跑真实登录检测(登录窗口关闭后触发),失败只记日志。"""
    try:
        providers_module.check_login(key)
    except Exception as exc:  # noqa: BLE001 - 后台检测失败不影响主流程
        try:
            pname = get_provider(key).name
        except KeyError:
            pname = key
        activity_log.log("login", pname, f"登录检测失败: {exc}")


class LoginManager:
    """管理 login_worker 子进程:启动 / 查询 / 停止。

    登录窗口「自然结束」(用户登录后关闭窗口,而非点击「停止」)时,
    后台启动真实登录检测(check_login)并持久化到 login_state.json。
    不再"关窗即登录"——避免把"只是关窗但没登录"误判为已登录。
    """

    def __init__(self) -> None:
        self._proc: subprocess.Popen | None = None
        self._key: str | None = None
        self._started_at: float | None = None
        self._saved = False    # 本次登录窗口的检测是否已触发
        self._mode = "login"   # login=登录(关窗后检测登录态) / open=打开网页(关窗不检测)
        # RLock:start() 在持锁时会调用 is_running(),需要可重入锁
        self._lock = threading.RLock()

    def start(self, key: str, mode: str = "login") -> None:
        """启动登录窗口(独立子进程运行 login_worker)。"""
        with self._lock:
            if self.is_running():
                raise HTTPException(
                    status_code=409,
                    detail=f"已有登录窗口在运行(平台 {self._key}),"
                           "请先关闭该窗口或停止登录",
                )
            log_f = open(LOGIN_LOG, "w", encoding="utf-8")
            proc = subprocess.Popen(
                [sys.executable, "-m", "webllmrelay.login_worker", key, "--mode", mode],
                cwd=str(PROJECT_ROOT),
                stdout=log_f,
                stderr=log_f,
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
            )
            self._proc = proc
            self._key = key
            self._started_at = time.time()
            self._saved = False
            self._mode = mode
            # 注意:不在这里打「登录窗口启动」日志——login_worker 子进程启动时
            # 会自己打一条(进程没起来就不打,更准确,且配套「关闭」日志)

    def is_running(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def status(self) -> dict:
        """返回登录窗口状态;首次检测到自然结束时,后台触发真实登录检测。

        登录窗口关闭后到底有没有登录,由 check_login 打开平台页面判定,
        不再"关窗即登录"。
        """
        with self._lock:
            running = self._proc is not None and self._proc.poll() is None
            if self._proc is not None and not running and not self._saved:
                if self._key and self._mode == "login":
                    # 登录模式:关窗后检测真实登录态
                    key = self._key
                    pname = get_provider(key).name if get_provider_key_exists(key) else key
                    activity_log.log("login", pname, "登录窗口已关闭,正在检测登录状态…")
                    threading.Thread(
                        target=_verify_login_in_background,
                        args=(key,),
                        daemon=True,
                    ).start()
                # open 模式(打开网页):关窗不检测,避免无谓的开销
                self._saved = True
            return {
                "running": running,
                "key": self._key,
                "started_at": self._started_at,
            }


login_manager = LoginManager()


# ---------------------------------------------------------------------------
# FastAPI 应用
# ---------------------------------------------------------------------------

app = FastAPI(title="WebLLMRelay WebUI", version="0.1.0")


def _spec_to_dict(key: str, spec: ProviderSpec) -> dict:
    data = asdict(spec)
    data["key"] = key
    # 合并持久化的登录状态,供前端直接展示
    state = get_login_state_store().get(key)
    data["logged_in"] = state.logged_in
    data["checked_at"] = state.checked_at
    data["method"] = state.method  # auto/test=已确认;unknown=待确认
    return data


# -- 平台 CRUD -----------------------------------------------------------

@app.get("/api/providers")
def api_list_providers() -> list[dict]:
    """列出全部平台。"""
    return [
        _spec_to_dict(key, spec)
        for key, spec in list_provider_specs().items()
    ]


# -- 全局设置 ------------------------------------------------------------

@app.get("/api/settings")
def api_get_settings() -> dict:
    """读取全局设置(headless / 浏览器选择 + 可用浏览器)。"""
    return {
        "headless": get_headless_setting(),
        "browser": get_browser_setting(),
        "available_browsers": available_browsers(),
    }


@app.post("/api/settings")
def api_set_settings(request: SettingsUpdate) -> dict:
    """更新全局设置并持久化(platforms.json 的 settings 键)。"""
    if request.headless is not None:
        set_headless_setting(request.headless)
    if request.browser is not None:
        set_browser_setting(request.browser)
    return api_get_settings()


@app.get("/api/info")
def api_info() -> dict:
    """返回接入信息(项目/python 路径),供前端生成 MCP 客户端配置。

    python 优先用内置 python/python.exe(随应用打包时);没有则用系统 python。
    """
    embedded = PROJECT_ROOT / "python" / "python.exe"
    python_path = str(embedded) if embedded.exists() else "python"
    return {
        "project_root": str(PROJECT_ROOT),
        "python_path": python_path,
    }


@app.post("/api/browser/clear")
def api_clear_browser_data() -> dict:
    """删除浏览器数据(持久化 profile)+ 清除所有登录/验证状态。"""
    if login_manager.is_running():
        raise HTTPException(
            status_code=409,
            detail="登录窗口正在运行,请先关闭再清除",
        )
    # 1. 删除当前浏览器的持久化 profile(含 cookie 等)
    profile_dir = Path(get_user_data_dir())
    if profile_dir.exists():
        shutil.rmtree(profile_dir, ignore_errors=True)
    lock_file = Path(get_user_data_dir() + ".lock")
    if lock_file.exists():
        lock_file.unlink(missing_ok=True)
    # 2. 清空所有登录状态记录(clear() 内部会顺带清空验证标记)
    get_login_state_store().clear()
    activity_log.log("system", "browser", "已清除浏览器数据与所有登录/验证状态")
    return {"ok": True}


# -- 登录窗口 ------------------------------------------------------------

@app.post("/api/login/start")
def api_login_start(key: str, mode: str = "login") -> dict:
    """打开指定平台的浏览器窗口。

    mode=login:登录(关窗后自动检测登录态);mode=open:仅打开网页(关窗不检测)。
    """
    if not get_provider_key_exists(key):
        raise HTTPException(status_code=404, detail=f"平台 {key!r} 不存在")
    if mode not in ("login", "open"):
        raise HTTPException(status_code=400, detail=f"非法 mode: {mode}")
    login_manager.start(key, mode=mode)
    return {"ok": True, "key": key, "mode": mode}


@app.post("/api/login/reset")
def api_login_reset(key: str) -> dict:
    """清除某平台的登录标记(手动标为未登录),同时把验证改为未验证。"""
    if not get_provider_key_exists(key):
        raise HTTPException(status_code=404, detail=f"平台 {key!r} 不存在")
    get_login_state_store().remove(key)
    unmark_verified(key)
    pname = get_provider(key).name if get_provider_key_exists(key) else key
    activity_log.log("login", pname, "清除登录,验证已改为未验证")
    return {"ok": True, "key": key}


@app.post("/api/login/check")
def api_login_check(key: str) -> dict:
    """手动触发一次真实登录检测(打开平台页面查指示元素)。"""
    if not get_provider_key_exists(key):
        raise HTTPException(status_code=404, detail=f"平台 {key!r} 不存在")
    if login_manager.is_running():
        raise HTTPException(
            status_code=409,
            detail="登录窗口正在运行,请先关闭再检测",
        )
    try:
        return providers_module.check_login(key)
    except Exception as exc:  # noqa: BLE001 - 把真实错误返回给前端展示
        raise HTTPException(status_code=500, detail=f"登录检测失败: {exc}") from exc


@app.get("/api/logs")
def api_logs() -> dict:
    """读取活动日志尾部;同时触发登录窗口自然结束的处理(标记登录)。"""
    login_manager.status()  # 若登录窗口刚关闭,这里会写「登录完成」日志
    return {"logs": activity_log.tail(100)}


# -- 测试提问 ------------------------------------------------------------

@app.post("/api/test")
def api_test(request: TestRequest) -> dict:
    """向指定平台发起一次真实提问,验证配置与登录态。"""
    if login_manager.is_running():
        raise HTTPException(
            status_code=409,
            detail="登录窗口正在运行,浏览器被占用。请先关闭登录窗口再测试。",
        )
    try:
        was_verified = get_provider(request.platform).verified
        result = providers_module.ask_web_llm(request.platform, request.prompt)
        # 提问成功 = 登录态真实可用 + 适配验证通过,自动标记
        get_login_state_store().set(request.platform, True, method="test")
        if not was_verified:
            mark_verified(request.platform)
            activity_log.log("call", get_provider(request.platform).name,
                             "测试成功,已自动标记为已验证")
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ProfileLockError as exc:
        raise HTTPException(status_code=409, detail=f"浏览器正被占用: {exc}") from exc
    except Exception as exc:  # noqa: BLE001 - 把真实错误返回给前端展示
        raise HTTPException(status_code=500, detail=f"提问失败: {exc}") from exc
    return {
        "platform": request.platform,
        "prompt": request.prompt,
        "answer": result["answer"],
        "conversation_id": result["conversation_id"],
    }


@app.post("/api/test/image")
def api_test_image(request: TestImageRequest) -> dict:
    """向指定平台发起一次生图,验证生图配置与登录态。"""
    if login_manager.is_running():
        raise HTTPException(
            status_code=409,
            detail="登录窗口正在运行,浏览器被占用。请先关闭登录窗口再测试。",
        )
    try:
        was_verified = get_provider(request.platform).verified
        result = providers_module.ask_web_llm_image(request.platform, request.prompt)
        get_login_state_store().set(request.platform, True, method="test")
        if not was_verified:
            mark_verified(request.platform)
            activity_log.log("call", get_provider(request.platform).name,
                             "测试成功,已自动标记为已验证")
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ProfileLockError as exc:
        raise HTTPException(status_code=409, detail=f"浏览器正被占用: {exc}") from exc
    except Exception as exc:  # noqa: BLE001 - 把真实错误返回给前端展示
        raise HTTPException(status_code=500, detail=f"生图失败: {exc}") from exc
    return {
        "platform": request.platform,
        "prompt": request.prompt,
        "images": result["images"],
        "conversation_id": result["conversation_id"],
    }


# -- 静态页面 ------------------------------------------------------------

def get_provider_key_exists(key: str) -> bool:
    return key in list_provider_specs()


# -- 生图结果静态服务 --------------------------------------------------
# 必须在 "/" 兜底挂载之前注册(路由按注册顺序匹配,/generated 更具体,
# 否则会被 "/" 的 catch-all 先匹配掉)。目录可能尚不存在,这里确保创建后挂载。

IMAGE_OUT_DIR.mkdir(parents=True, exist_ok=True)
app.mount(
    "/generated",
    StaticFiles(directory=str(IMAGE_OUT_DIR)),
    name="generated",
)

if STATIC_DIR.is_dir():
    app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="webui")
