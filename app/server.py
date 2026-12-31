"""FastAPI 服务端：页面、会话管理、流式对话。"""

import asyncio
import html
import json
import logging
import time
import unicodedata
from contextlib import asynccontextmanager
from urllib.parse import quote

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel

from app import __version__, auth, core, media, tools, world
from app.config import COMPACT_KEEP_TURNS_MAX
from app.llm import (
    build_request,
    close_clients,
    generate_options,
    generate_summary,
    stream_body,
)

logger = logging.getLogger("airp")

STATIC = core.ROOT / "app" / "static"

# 单页应用、文件少且常改：禁用缓存，避免浏览器拿旧版 JS
NO_CACHE = {"Cache-Control": "no-cache"}

# resolver 找不到 ref / 快照失败时返回的错误图。ref 是模型写的路径，显示前
# 做 XML 转义和按显示宽度截断；完整值放在 <title> 里，鼠标悬停可见。
_IMAGE_ERROR_MAX_UNITS = 74


def _char_units(ch: str) -> int:
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _take_units(text: str, limit: int, from_end: bool = False) -> str:
    chars = reversed(text) if from_end else text
    out: list[str] = []
    used = 0
    for ch in chars:
        width = _char_units(ch)
        if used + width > limit:
            break
        out.append(ch)
        used += width
    value = "".join(out)
    return value[::-1] if from_end else value


def _display_ref(ref: str) -> str:
    """把路径压成一行；太长时按显示宽度保留头尾，至少能看见文件名。"""
    ref = "".join(ch if ch >= " " and ch != "\x7f" else " " for ch in ref)
    if sum(_char_units(ch) for ch in ref) <= _IMAGE_ERROR_MAX_UNITS:
        return ref
    half = (_IMAGE_ERROR_MAX_UNITS - 1) // 2
    return _take_units(ref, half) + "…" + _take_units(ref, half, from_end=True)


def _image_error(ref: str = "") -> Response:
    ref = "".join(ch if ch >= " " and ch != "\x7f" else " " for ch in (ref or ""))
    visible = _display_ref(ref)
    title = html.escape(ref or "图片不可用", quote=True)
    path = (
        '<text x="16" y="64" fill="#a9adb8" '
        'font-family="Consolas, monospace" font-size="11">'
        f"{html.escape(visible, quote=True)}</text>"
        if visible
        else ""
    )
    svg = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<svg xmlns="http://www.w3.org/2000/svg" width="520" height="104" viewBox="0 0 520 104">'
        f"<title>{title}</title>"
        '<rect width="520" height="104" rx="12" fill="#24262b" stroke="#35383e"/>'
        '<text x="16" y="34" fill="#e07a5f" '
        'font-family="system-ui, sans-serif" font-size="13">图片不可用</text>'
        f"{path}"
        "</svg>"
    )
    return Response(
        content=svg,
        media_type="image/svg+xml",
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
        },
    )


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    yield
    # 关掉按端点缓存的 LLM 客户端，断开 keep-alive 连接（正常退出时不留悬挂连接）
    await close_clients()


app = FastAPI(title="AIRP", version=__version__, lifespan=_lifespan)

# 未登录也能访问的接口：登录本身，以及前端用来判断「要不要显示登录页」的自身状态
PUBLIC_PATHS = {"/api/login", "/api/me"}


@app.middleware("http")
async def auth_gate(request: Request, call_next):
    """鉴权闸门（默认拒绝）：启用 auth 后除 PUBLIC_PATHS 外所有 /api/* 都要求有效 cookie。

    未启用 auth（本地模式）时 request.state.user 恒为 None，会话不带用户名前缀。
    """
    try:
        cfg = auth.auth_settings()
    except ValueError as e:
        return JSONResponse({"detail": f"config.yaml 的 auth 配置非法：{e}"}, status_code=500)
    user = (
        auth.session_user(request.cookies.get(auth.COOKIE_NAME)) if cfg.enabled else None
    )
    request.state.user = user
    path = request.url.path
    if user is None and cfg.enabled:
        if path.startswith("/api/"):
            if path not in PUBLIC_PATHS:
                return JSONResponse({"detail": "未登录或登录已过期"}, status_code=401)
        elif path not in ("/", "/favicon.ico"):
            # 页面（/preview.html 这类调试页）未登录就回首页——首页自己会弹登录框
            return RedirectResponse("/", status_code=302)
    return await call_next(request)


def current_user(request: Request) -> str | None:
    """当前登录用户名（未启用鉴权时为 None）。"""
    return getattr(request.state, "user", None)


def _key(user: str | None, name: str) -> str:
    """API 路径里的裸会话名 -> 内部会话键（带当前用户作用域）。"""
    return core.session_key(user, name)


def _busy(key: str) -> None:
    """生成期间禁止改动会话：回滚/编辑/换预设等会与落盘的历史和世界状态打架。"""
    if _gen_of(key) is not None:
        raise HTTPException(409, "该会话正在生成中，请先打断或等它结束")


def _with_options_generator(state: dict) -> dict:
    """把实际生效的选项生成器写进响应字段（只改内存副本，不落盘）。

    state 里的选择可能因换预设/删块而失效；这里统一回退到默认项（卡 > 预设 > 内置），
    前端始终能显示一个具体的生成器，不提供「自动」这种说不清的选项。
    """
    generator = core.resolve_option_generator(state)
    state["options_generator"] = generator["id"]
    state["options_generator_label"] = core.option_generator_label(generator)
    return state


def _remember_user_config(user: str | None, state: dict, update) -> None:
    """会话级偏好回写到 user_config；测试会话（save_user_config=False）只改会话不落用户配置。"""
    if state.get("save_user_config", True):
        core.update_user_config(user, update)


# 每会话一把锁，解决两个问题：
# 1) 「检查是否在生成」与「注册本轮生成」之间原本有个毫秒级窗口（_busy 在工作线程里
#    跑，_active 在事件循环里写）：撞上时回滚会被随后那一轮的 save_history 覆盖回去；
# 2) 改会话的端点彼此之间也不会重叠。
# 只在「检查 + _prepare + 注册」这一小段持有，流式转发不持锁——否则一次生成会把
# 端点锁上几分钟。_locks 每个会话一个空锁，量级与 _runtimes 相同，不必回收。
_locks: dict = {}


def _lock_for(key: str) -> asyncio.Lock:
    lock = _locks.get(key)
    if lock is None:
        lock = _locks[key] = asyncio.Lock()
    return lock


# ---------- 鉴权接口 ----------


class LoginReq(BaseModel):
    username: str
    password: str


@app.post("/api/login")
def login(req: LoginReq, request: Request, response: Response):
    try:
        cfg = auth.auth_settings()
    except ValueError as e:
        raise HTTPException(500, f"config.yaml 的 auth 配置非法：{e}")
    client = request.client.host if request.client else ""
    username = req.username.strip()
    token, error = auth.login(username, req.password, client)
    if token is None:
        logger.warning("登录失败：%s（来源 %s）", username or "(空用户名)", client or "未知")
        raise HTTPException(401, error)
    response.set_cookie(
        auth.COOKIE_NAME,
        token,
        max_age=int(cfg.ttl),
        httponly=True,
        samesite="lax",
        secure=cfg.cookie_secure,
        path="/",
    )
    logger.info("登录成功：%s（来源 %s）", username, client or "未知")
    return {"user": username}


@app.post("/api/logout")
def logout(request: Request, response: Response):
    auth.logout(request.cookies.get(auth.COOKIE_NAME))
    response.delete_cookie(auth.COOKIE_NAME, path="/")
    return {"ok": True}


@app.get("/api/me")
def me(request: Request):
    """前端启动时问一次：要不要显示登录页、当前是谁。"""
    try:
        enabled = auth.auth_settings().enabled
    except ValueError:
        enabled = True
    return {"user": current_user(request), "auth_enabled": enabled}


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html", headers=NO_CACHE)


@app.get("/preview.html")
def preview_page():
    return FileResponse(STATIC / "preview.html", headers=NO_CACHE)


@app.get("/favicon.ico")
def favicon():
    return FileResponse(STATIC / "favicon.ico", headers=NO_CACHE)


# ---------- 资源列表 ----------


@app.get("/api/presets")
def get_presets():
    try:
        presets = core.load_presets()
    except ValueError as e:
        raise HTTPException(400, str(e))
    return [
        {"id": p["id"], "name": p["name"], "description": p["description"]}
        for p in presets.values()
    ]


@app.get("/api/cards")
def get_cards():
    try:
        cards = core.load_cards()
    except ValueError as e:
        raise HTTPException(400, str(e))
    return [
        {
            "id": c["id"],
            "name": c["name"],
            "description": c["description"],
        }
        for c in cards.values()
    ]


@app.get("/api/sessions")
def get_sessions(user: str | None = Depends(current_user)):
    """侧栏列表：除会话名外，附上角色卡显示名与已运行轮数供前端直接展示。

    只列当前用户自己的会话（本地模式下列 sessions/ 根目录）。
    """
    sessions = core.list_sessions(user)
    for s in sessions:
        key = _key(user, s["id"])
        # 侧栏每 5 秒轮询一次：开头快照（整段预设文本）只在打开会话时才有用，别塞进列表
        s.pop("head", None)
        s.pop("head_key", None)
        s["card_name"] = s.get("card_name") or s.get("card") or ""
        s["turns"] = core.count_turns(key)
        # 侧栏状态：正在生成 / 最近一次失败（失败事件可能不落盘，前端切走期间看不到）
        gen = _gen_of(key)
        s["generating"] = gen["mode"] if gen else None
        s["last_error"] = _session_error_of(key)
    return sessions


@app.get("/api/endpoints")
def get_endpoints():
    """前端模型下拉用：config.yaml 里定义的端点列表（不含 api_key）。"""
    try:
        eps = core.load_settings().endpoints
    except ValueError as e:
        raise HTTPException(400, str(e))
    return [
        {"index": i, "display_name": ep.display_name, "model": ep.model}
        for i, ep in enumerate(eps)
    ]


# ---------- 会话管理 ----------


class CreateSession(BaseModel):
    name: str = ""
    preset: str
    card: str
    save_user_config: bool = True


@app.get("/api/user_config")
def get_user_config(user: str | None = Depends(current_user)):
    """前端新建会话弹窗读取默认预设；其余项由后端建会话时直接套用。"""
    return core.load_user_config(user)


@app.post("/api/sessions")
def post_session(req: CreateSession, user: str | None = Depends(current_user)):
    # 名字归一化、留空自动命名、作用域拼装都在 core.create_session 里（格式规则只在一处）
    try:
        state = core.create_session(
            user, req.name, req.preset, req.card, save_user_config=req.save_user_config
        )
        return _with_options_generator(state)
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get("/api/sessions/{name}")
def get_session(name: str, history_from: int = 0, user: str | None = Depends(current_user)):
    """会话快照。`history_from=N` 只返回 history[N:]（掉线重连/打断后补块用）。

    响应里始终带 `history_total`（完整长度）和 `history_from`（实际切点，0 = 全量）：
    前端拿这两项决定「接到本地 history 后面」还是「整份替换」。参数越界（负数 / 超过
    总长度）一律退化成全量，不做静默截断。
    """
    key = _key(user, name)
    try:
        state = core.load_state(key)
        history = core.load_history(key)
        total = len(history)
        start = history_from if 0 < history_from <= total else 0
        state["history"] = history[start:]
        state["history_total"] = total
        state["history_from"] = start
        # 还没开始、也还没有开场输入：把这张卡的全部开局给前端做成「立即开始 / 加入输入框」候选。
        # 只在这个阶段付全文的代价（角色卡的 <game_beginning> 不再进任何宏）。
        # 判空要看完整 history，不能用上面的切片。
        if not total and not state.get("opening_input"):
            card = core.load_cards().get(state.get("card"), {})
            state["card_beginnings"] = [b for b in card.get("beginnings", []) if b.strip()]
        settings = core.load_settings()
        # 返回实际生效值（会话值非法/缺失时回退默认），供前端选中/填显当前配置
        state["reasoning_effort"] = core.resolve_reasoning_effort(
            state.get("reasoning_effort"), settings
        )
        state["endpoint"] = core.resolve_endpoint_index(state.get("endpoint"), settings)
        state["temperature"] = core.resolve_temperature(state.get("temperature"), settings)
        state["max_tokens"] = core.resolve_max_tokens(state.get("max_tokens"), settings)
        state["options_enabled"] = core.resolve_options_enabled(
            state.get("options_enabled"), settings
        )
        state["compact_keep_turns"] = core.resolve_compact_keep_turns(
            state.get("compact_keep_turns"), settings
        )
        # 选中项可能因换预设/删块失效；返回实际生效的那一项（卡 > 预设 > 内置）
        _with_options_generator(state)
        # 正在进行的一轮生成：用户输入已在开局时落盘，前端靠 mode/user_input 还原界面
        # （regenerate 时被替换掉的旧 AI 块已从磁盘删掉），再接 /stream 续看
        gen = _gen_of(key)
        state["generating"] = (
            {"mode": gen["mode"], "user_input": gen["user_input"]} if gen else None
        )
        state["last_error"] = _session_error_of(key)
        return state
    except FileNotFoundError:
        raise HTTPException(404, "session 不存在")
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get("/api/sessions/{name}/world")
def get_world(name: str, user: str | None = Depends(current_user)):
    """只读查看已提交的世界状态与函数源码（供外部测试 agent 核对数值，不触发模型请求）。"""
    key = _key(user, name)
    try:
        core.load_state(key)
    except FileNotFoundError:
        raise HTTPException(404, "session 不存在")
    return {"text": world.dump_text(key)}


@app.get("/api/sessions/{name}/assets/{asset}")
def get_asset(name: str, asset: str, user: str | None = Depends(current_user)):
    """会话内图片快照。asset 是 <sha256>.<ext>，内容不可变，所以可以长缓存。

    路径不带用户前缀，作用域由 cookie 决定（与其他会话端点一致）；文件名严格校验，
    只能命中本会话 assets 目录，杜绝 ../ 穿越与跨用户读取。
    """
    if not media.valid_asset_id(asset):
        raise HTTPException(400, "非法的图片标识")
    key = _key(user, name)
    try:
        core.load_state(key)
    except FileNotFoundError:
        raise HTTPException(404, "session 不存在")
    path = media.asset_path(key, asset)
    if not path.is_file():
        raise HTTPException(404, "图片不存在")
    return FileResponse(
        path,
        media_type=media.mime_for(asset),
        headers={
            "Cache-Control": "private, max-age=31536000, immutable",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
        },
    )


@app.get("/api/sessions/{name}/turns/{index}/image")
def get_turn_image(
    name: str,
    index: int,
    ref: str,
    user: str | None = Depends(current_user),
):
    """把模型写的本地 ref 解析成该 turn 的快照。

    只做查表：ref 必须正好是该块 images 里的旧引用。编辑时改了 ref 就查不到，
    返回带该路径的「图片不可用」图，绝不读文件或补快照。命中后用 302 去已有
    immutable asset 端点，资源本身仍然可以长缓存。
    """
    if not ref or len(ref) > 8192:
        return _image_error(ref)
    key = _key(user, name)
    try:
        history = core.load_history(key)
    except FileNotFoundError:
        raise HTTPException(404, "session 不存在")
    if not (0 <= index < len(history)):
        raise HTTPException(404, "turn 不存在")
    entry = history[index]
    if entry.get("role") != "assistant":
        raise HTTPException(404, "turn 不是 AI 块")
    item = next(
        (x for x in (entry.get("images") or []) if x.get("ref") == ref),
        None,
    )
    if not item or not item.get("asset"):
        return _image_error(ref)
    asset = str(item["asset"])
    if not media.valid_asset_id(asset) or not media.asset_path(key, asset).is_file():
        return _image_error(ref)
    return RedirectResponse(
        f"/api/sessions/{quote(name, safe='')}/assets/{quote(asset, safe='')}",
        status_code=302,
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/sessions/{name}/dismiss_error")
async def dismiss_error(name: str, user: str | None = Depends(current_user)):
    """用户点了「知道了」：清掉侧栏/会话页的最近失败状态（不改历史）。"""
    key = _key(user, name)
    try:
        core.load_state(key)
    except FileNotFoundError:
        raise HTTPException(404, "session 不存在")
    async with _lock_for(key):
        _clear_session_error(key)
    return {"ok": True}


@app.delete("/api/sessions/{name}")
async def delete_session(name: str, user: str | None = Depends(current_user)):
    import shutil

    key = _key(user, name)
    async with _lock_for(key):
        _busy(key)
        try:
            shutil.rmtree(core._session_dir(key))
        except FileNotFoundError:
            raise HTTPException(404, "session 不存在")
        world.drop(key)
        _clear_session_error(key)
    return {"ok": True}


class SwitchPreset(BaseModel):
    preset: str


@app.post("/api/sessions/{name}/preset")
async def switch_preset(name: str, req: SwitchPreset, user: str | None = Depends(current_user)):
    key = _key(user, name)
    async with _lock_for(key):
        _busy(key)
        try:
            presets = core.load_presets()
            if req.preset not in presets:
                raise HTTPException(400, "预设不存在")
            state = core.load_state(key)
            old_preset, old_id = state["preset"], state.get("options_generator")
            state["preset"] = req.preset
            _remember_user_config(user, state, lambda p: p.__setitem__("preset", req.preset))
            # 换预设时，旧预设里的选择一律作废（同名块内容也可能完全不同），落到新环境
            # 的默认项；卡/内置的选择不受预设影响，仍存在就保留。始终存具体 id，不留
            # 「自动」状态。
            card = core.load_cards().get(state["card"], {})
            generators = core.option_generators(presets[req.preset], card)
            if (
                (old_preset != req.preset and str(old_id or "").startswith("preset:"))
                or old_id not in {g["id"] for g in generators}
            ):
                state["options_generator"] = generators[0]["id"]
            core.save_state(state)
        except ValueError as e:
            raise HTTPException(400, str(e))
        except FileNotFoundError:
            raise HTTPException(404, "session 不存在")
    return _with_options_generator(state)


class SetReasoningEffort(BaseModel):
    effort: str


@app.post("/api/sessions/{name}/reasoning_effort")
async def set_reasoning_effort(
    name: str, req: SetReasoningEffort, user: str | None = Depends(current_user)
):
    key = _key(user, name)
    async with _lock_for(key):
        _busy(key)
        if req.effort not in core.EFFORT_LEVELS:
            raise HTTPException(
                400, f"非法的思考强度: {req.effort}（可选值: {', '.join(core.EFFORT_LEVELS)}）"
            )
        state = core.load_state(key)
        state["reasoning_effort"] = req.effort
        core.save_state(state)
        _remember_user_config(user, state, lambda p: p.__setitem__("reasoning_effort", req.effort))
    return state


class SetEndpoint(BaseModel):
    index: int


@app.post("/api/sessions/{name}/endpoint")
async def set_endpoint(name: str, req: SetEndpoint, user: str | None = Depends(current_user)):
    key = _key(user, name)
    async with _lock_for(key):
        _busy(key)
        try:
            eps = core.load_settings().endpoints
        except ValueError as e:
            raise HTTPException(400, str(e))
        if not (0 <= req.index < len(eps)):
            raise HTTPException(400, f"端点下标越界: {req.index}（共 {len(eps)} 个端点）")
        state = core.load_state(key)
        settings = core.load_settings()
        state["endpoint"] = req.index

        if state.get("save_user_config", True):
            def remember(p: dict) -> None:
                p["endpoint"] = req.index
                state["temperature"] = core.user_temperature_from(p, req.index, settings)

            core.update_user_config(user, remember)
        else:
            prefs = core.load_user_config(user)
            state["temperature"] = core.user_temperature_from(prefs, req.index, settings)
        core.save_state(state)
    return state


class SetParams(BaseModel):
    # 传 null 清除会话与用户默认里的覆盖（回退全局默认）；未传的键不动
    temperature: float | None = None
    max_tokens: int | None = None
    # 压缩时保留最近几轮原文；0 合法（全部压成摘要）
    compact_keep_turns: int | None = None


@app.post("/api/sessions/{name}/params")
async def set_params(name: str, req: SetParams, user: str | None = Depends(current_user)):
    key = _key(user, name)
    async with _lock_for(key):
        _busy(key)
        state = core.load_state(key)
        if "temperature" in req.model_fields_set:
            if req.temperature is None:
                state.pop("temperature", None)
            elif 0 <= req.temperature <= 2:
                state["temperature"] = req.temperature
            else:
                raise HTTPException(400, f"temperature 必须在 0-2 之间: {req.temperature}")
        if "max_tokens" in req.model_fields_set:
            if req.max_tokens is None:
                state.pop("max_tokens", None)
            elif req.max_tokens >= 1:
                state["max_tokens"] = req.max_tokens
            else:
                raise HTTPException(400, f"max_tokens 必须是正整数: {req.max_tokens}")
        if "compact_keep_turns" in req.model_fields_set:
            if req.compact_keep_turns is None:
                state.pop("compact_keep_turns", None)
            elif 0 <= req.compact_keep_turns <= COMPACT_KEEP_TURNS_MAX:
                state["compact_keep_turns"] = req.compact_keep_turns
            else:
                raise HTTPException(
                    400,
                    f"compact_keep_turns 必须在 0-{COMPACT_KEEP_TURNS_MAX} 之间: "
                    f"{req.compact_keep_turns}",
                )
        core.save_state(state)
        settings = core.load_settings()
        endpoint = core.resolve_endpoint_index(state.get("endpoint"), settings)
        fields = req.model_fields_set

        def remember(p: dict) -> None:
            if "temperature" in fields:
                temps = p.get("temperatures")
                if req.temperature is None:
                    if isinstance(temps, dict):
                        temps.pop(str(endpoint), None)
                else:
                    if not isinstance(temps, dict):
                        temps = {}
                        p["temperatures"] = temps
                    temps[str(endpoint)] = req.temperature
            if "max_tokens" in fields:
                if req.max_tokens is None:
                    p.pop("max_tokens", None)
                else:
                    p["max_tokens"] = req.max_tokens

        _remember_user_config(user, state, remember)
    return state


class SetOptions(BaseModel):
    enabled: bool


@app.post("/api/sessions/{name}/options")
async def set_options(name: str, req: SetOptions, user: str | None = Depends(current_user)):
    """选项生成开关：关掉后正文照常生成，只是不再发那次选项请求。"""
    key = _key(user, name)
    async with _lock_for(key):
        _busy(key)
        state = core.load_state(key)
        state["options_enabled"] = req.enabled
        core.save_state(state)
        _remember_user_config(user, state, lambda p: p.__setitem__("options_enabled", req.enabled))
    return state


@app.get("/api/sessions/{name}/options_generators")
def get_options_generators(name: str, user: str | None = Depends(current_user)):
    """当前会话可用的选项生成器列表（不含完整提示词，按需用 render 接口取）。

    顺序就是默认优先级：角色卡 > 预设 > 内置。`selected` 是实际生效的 id；会话里存的
    选择失效时这里返回回退后的默认项。
    """
    key = _key(user, name)
    try:
        state = core.load_state(key)
        generators = core.list_option_generators(state)
        selected = core.resolve_option_generator(state)
    except FileNotFoundError:
        raise HTTPException(404, "session 不存在")
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {
        "selected": selected["id"],
        "generators": [
            {
                "id": g["id"],
                "source": g["source"],
                "name": g["name"],
                "label": core.option_generator_label(g),
                "chars": len(g["text"]),
            }
            for g in generators
        ],
    }


@app.get("/api/sessions/{name}/options_generators/render")
def render_options_generator(
    name: str, id: str, user: str | None = Depends(current_user)
):
    """按当前会话的宏环境渲染某个生成器的完整提示词，供选择弹窗查看。

    渲染失败也返回 200：`error` + `raw` 让前端能同时展示错误和原始块文本；选中它生成
    选项时，同样的错误会记进 options_error，正文不受影响。
    """
    key = _key(user, name)
    try:
        state = core.load_state(key)
        generator = next(
            (g for g in core.list_option_generators(state) if g["id"] == id), None
        )
        if generator is None:
            raise HTTPException(404, f"选项生成器不存在: {id}")
        try:
            text = core.render_option_generator(state, generator)
        except ValueError as e:
            return {"id": id, "error": str(e), "raw": generator["text"]}
        return {"id": id, "text": text}
    except FileNotFoundError:
        raise HTTPException(404, "session 不存在")
    except ValueError as e:
        raise HTTPException(400, str(e))


class SetOptionsGenerator(BaseModel):
    id: str


@app.post("/api/sessions/{name}/options_generator")
async def set_options_generator(
    name: str, req: SetOptionsGenerator, user: str | None = Depends(current_user)
):
    """切换选项生成器：只影响下一次选项请求末尾的指令，不重 roll 已生成的选项。"""
    key = _key(user, name)
    async with _lock_for(key):
        _busy(key)
        try:
            state = core.load_state(key)
            generators = core.list_option_generators(state)
            if req.id not in {g["id"] for g in generators}:
                raise HTTPException(400, f"选项生成器不存在: {req.id}")
            state["options_generator"] = req.id
            core.save_state(state)

            def remember(p: dict, card_id: str = state["card"]) -> None:
                mapping = p.get("options_generators")
                if not isinstance(mapping, dict):
                    mapping = {}
                    p["options_generators"] = mapping
                mapping[card_id] = req.id

            _remember_user_config(user, state, remember)
        except FileNotFoundError:
            raise HTTPException(404, "session 不存在")
        except ValueError as e:
            raise HTTPException(400, str(e))
    return _with_options_generator(state)


class EditOpening(BaseModel):
    text: str


@app.post("/api/sessions/{name}/opening_input")
async def edit_opening_input(
    name: str, req: EditOpening, user: str | None = Depends(current_user)
):
    """改「开场输入」：它只进预设 section 的 {{user_input}}，不在 history 里。

    和改开局一样，改它会改下一次请求的前缀（缓存从头失效），这是有意的：玩家在调整
    开局设定，而不是在已发生的对话里插话。
    """
    key = _key(user, name)
    async with _lock_for(key):
        _busy(key)
        state = core.load_state(key)
        state["opening_input"] = req.text
        core.save_state(state)
    return state


class EditAI(BaseModel):
    index: int
    content: str
    options: list[str] = []


@app.post("/api/sessions/{name}/edit_ai")
async def edit_ai(name: str, req: EditAI, user: str | None = Depends(current_user)):
    key = _key(user, name)
    # 编辑只改正文，不重新快照：images 是生成时冻结的块级映射。新正文里的
    # 本地 ref 如果在旧 mapping 里找不到，前端渲染出的 resolver URL 会返回错误图。
    async with _lock_for(key):
        _busy(key)
        history = core.load_history(key)
        if not (0 <= req.index < len(history)) or history[req.index]["role"] != "assistant":
            raise HTTPException(400, "目标不是 AI 块")
        entry = history[req.index]
        entry["content"] = req.content
        entry["options"] = req.options
        core.save_history(key, history)
    return {"ok": True}


class Rollback(BaseModel):
    index: int


@app.post("/api/sessions/{name}/rollback")
async def rollback(name: str, req: Rollback, user: str | None = Depends(current_user)):
    key = _key(user, name)
    async with _lock_for(key):
        _busy(key)
        history = core.load_history(key)
        if not (0 <= req.index < len(history)) or history[req.index]["role"] != "user":
            raise HTTPException(400, "目标不是用户块")
        text = history[req.index]["content"]
        core.save_history(key, history[: req.index])
        # 世界状态跟着历史回滚到同一位置
        world.sync(key, req.index)
    return {"input": text}


class Fork(BaseModel):
    index: int


@app.post("/api/sessions/{name}/fork")
async def fork(name: str, req: Fork, user: str | None = Depends(current_user)):
    key = _key(user, name)
    async with _lock_for(key):
        _busy(key)
        # 「只能从用户块分支」是面向用户的约束，放在这里：core.fork_session 本身支持任意
        # 位置（压缩前留完整副本要 fork 到历史末尾）
        history = core.load_history(key)
        if not (0 <= req.index < len(history)) or history[req.index].get("role") != "user":
            raise HTTPException(400, "fork 目标不是用户块")
        try:
            state = core.fork_session(key, req.index)
        except ValueError as e:
            raise HTTPException(400, str(e))
        # 世界状态复制到同一断点（新会话同样在用户作用域内）
        world.fork(key, _key(user, state["id"]), req.index)
    return state


# ---------- 上下文预览 ----------


class Preview(BaseModel):
    session: str
    input: str = ""


@app.post("/api/preview")
def preview(req: Preview, user: str | None = Depends(current_user)):
    key = _key(user, req.session)
    state = core.load_state(key)
    history = core.load_history(key)
    try:
        # 预览的首句和真实 /chat 走同一条路：空历史时它不是一条 user 消息，而是填进
        # state.opening_input 由预设 section 渲染；这里只改内存副本，不落盘。
        draft = req.input or None
        if not history:
            if draft:
                state = {**state, "opening_input": draft}
            draft = None
        # 预览展示的就是真实生成会用的那一份 TurnConfig（同一处构造，不会与线上漂移）
        turn = core.build_turn(state)
        if draft:
            # 预览的这条输入也走与真实发送相同的渲染（有 <preset_user_input> 时套模板）
            history = history + [
                core.apply_user_context(state, {"role": "user", "content": draft})
            ]
        core.ensure_head(state)  # 只改内存副本：预览不落盘
        input_items = core.build_input(state, history, turn)
    except ValueError as e:
        # 预设宏执行失败：用户侧错误，返回 400 而非 500
        raise HTTPException(400, str(e))
    # 展示实际发送给模型的请求参数
    return build_request(input_items, turn)


# ---------- 流式对话 ----------

# 每个 session 本轮生成的状态：转发（events/wake）、重连续看（重放 events）、打断（task），
# 键是带用户作用域的会话键（_key 的结果），所以不同用户的同名会话互不干扰。
_active: dict = {}

# 进程内的「最近一次失败」：popup 类错误没有落盘 entry，切走/换设备后前端看不到，
# 所以侧栏和会话页从服务端读它。重启即清空；删会话/开新一轮会清掉。
_session_errors: dict = {}

# 全服务器同时在跑的生成上限（config.yaml 的 server.max_concurrent_generations，缺省 4）：
# 多人同时按下去时排队，而不是一起把上游打到 429。第一次用到时建好，改配置需重启生效。
_generation_sem_obj: asyncio.Semaphore | None = None


def _generation_sem() -> asyncio.Semaphore:
    global _generation_sem_obj
    if _generation_sem_obj is None:
        # 配置非法在 Settings 构造时就报错了，这里拿到的一定是 ≥1 的整数
        size = core.load_settings().server.max_concurrent_generations
        _generation_sem_obj = asyncio.Semaphore(size)
    return _generation_sem_obj


def _sse(event: dict) -> str:
    return f"data: {json.dumps(event, ensure_ascii=False)}\n\n"


def _gen_of(name: str) -> dict | None:
    """该会话当前正在进行的生成；没在跑（或刚结束）时为 None。"""
    gen = _active.get(name)
    return None if gen is None or gen["finished"] else gen


def _session_error_of(name: str) -> dict | None:
    return _session_errors.get(name)


def _set_session_error(name: str, message: str) -> None:
    _session_errors[name] = {"message": message, "at": time.time()}


def _clear_session_error(name: str) -> None:
    _session_errors.pop(name, None)


def _emit(gen: dict, event: dict) -> None:
    """向本轮事件缓冲追加一个事件，并唤醒正在转发的请求。"""
    gen["events"].append(_sse(event))
    gen["wake"].set()


async def _tail(gen: dict):
    """把本轮已产出的事件转发给这个客户端。

    客户端断开只打断本请求(Starlette 取消的是请求任务),生成任务不受影响;
    重连时从头重放即可,所以不需要偏移量。
    """
    i = 0
    while True:
        gen["wake"].clear()  # 先清后查，避免漏掉刚好追加的事件
        while i < len(gen["events"]):
            yield gen["events"][i]
            i += 1
        if gen["finished"]:
            return
        try:
            await asyncio.wait_for(gen["wake"].wait(), timeout=15)
        except asyncio.TimeoutError:
            # 心跳：长思考/慢接口期间别让手机 NAT 掐掉空闲连接
            yield ": ping\n\n"


def _persist(name, history, mode, user_input, draft, content, options, rounds,
             tail_reasoning="", error=None, options_error=None, options_raw=None,
             interrupted=None, images=None):
    """把本轮结果落盘。

    用户块不在这里追加：_prepare 开局时就把它写进 history 了（这样进程被 kill 也不丢
    用户输入），这里只补上助手那一块。图片快照由调用方在落盘前生成并传进来，
    正文原文保持模型原话，块上只挂 ref -> 不可变快照的映射（见 app.media）。

    rounds 是模型这一轮真实产出的回合序列（每轮一段思考 + 带结果的工具调用），最后补一个
    calls 为空的收尾轮——它的正文就是 content。上下文回放直接照它拼，不靠猜哪些调用同轮。
    """
    # 回合是共享引用：先拷贝，免得落盘后的 entry 和调用方手里的 list 互相改
    rounds = [{**r, "calls": [dict(c) for c in r.get("calls") or []]} for r in rounds]
    if not rounds or rounds[-1]["calls"]:
        # 收尾轮没跑到（被打断/出错）：正文就是 content，思考是最后那段没跑完的
        rounds.append({"reasoning": tail_reasoning, "text": "", "calls": []})
    # 收尾轮的正文不在回合里另存一份（entry.content 就是它）；中间几轮的文字必须是
    # content 的前缀才对得上，对不上（理论上不该发生）就整块都算收尾轮，别再分发。
    rounds[-1]["text"] = ""
    middle = "".join(r.get("text") or "" for r in rounds[:-1])
    if not content.startswith(middle):
        for r in rounds:
            r["text"] = ""
    entry = {
        "role": "assistant",
        "content": content,
        "options": options,
        "rounds": rounds,
    }
    if images:
        entry["images"] = images
    # 生成失败时落盘的错误说明(前端显示;build_input 回放时忽略,不进模型上下文)
    if error:
        entry["error"] = error
    # 选项请求失败:正文照常保留,只标注选项没拿到,前端据此给「重新生成选项」
    if options_error:
        entry["options_error"] = options_error
    # 失败时模型实际产出的原文(build_input 同样忽略,不进模型上下文),前端折叠显示
    if options_raw:
        entry["options_raw"] = options_raw
    # 用户打断:记录打断发生在正文还是选项阶段,前端据此就地给重试按钮。
    # 与 error/options_error 一样只供前端显示,build_input 回放忽略,不进模型上下文。
    if interrupted:
        entry["interrupted"] = interrupted
    history.append(entry)
    core.save_history(name, history)
    return entry


def _saved_event(entry: dict, history: list, mode: str | None) -> dict:
    """一轮落盘后发给前端的 saved：带上落盘块本身。

    前端拿到它就能就地定稿，不必再 GET 整份 history（长会话每轮少传几百 KB）。
    `user` 只在这轮确实新写了一条 user 块时给（mode=chat 且已有历史）：那条块
    前端本地 history 里还没有，要让前端知道先补什么。
    """
    return {
        "type": "saved",
        "index": len(history) - 1,
        "entry": entry,
        "user": history[-2] if mode == "chat" and len(history) >= 2 else None,
    }


def _prepare(name: str, mode: str, user_input: str | None) -> dict:
    """流式开始前的全部准备与校验；用户侧错误以 ValueError 抛出。"""
    state = core.load_state(name)
    history = core.load_history(name)
    draft = None
    draft_entry = None
    if mode == "start":
        if history:
            raise ValueError("会话已开始，不能再次开局")
    elif mode == "chat":
        if not (user_input or "").strip():
            raise ValueError("输入为空")
        if history:
            if history[-1]["role"] != "assistant":
                raise ValueError("当前不能发送：没有待回复的 AI 块")
            draft = user_input
        else:
            # 会话还一块都没有：这是玩家的第一句。它不追加 user 块，而是存进
            # state.opening_input，由预设 section 的 {{user_input}} 决定插到哪；
            # 预设没写这个宏就等于玩家没说过。先落盘再拼上下文——生成中途进程
            # 被杀，这句话也还在，点「开始」会带着它重来。
            state["opening_input"] = user_input
            core.save_state(state)
    else:  # regenerate：丢弃最后一个 AI 块，用它回复的用户输入重新生成
        if history and history[-1]["role"] == "assistant":
            # 压缩后的摘要块不能重掷：把它 pop 掉再重发，等于删掉整个前情、从空历史重开
            if history[-1].get("compacted"):
                raise ValueError("摘要块是压缩后的前情起点，不能重新生成")
            history.pop()
        if history and history[-1]["role"] == "user":
            draft_entry = history.pop()
            draft = draft_entry["content"]
    # 世界状态对齐到当前历史长度（重生成/回滚后状态跟着回退；
    # 上一轮被打断时丢弃未提交的内存改动）。用户块尚未追加，这个长度即上一轮 commit 的长度。
    world.sync(name, len(history))
    if draft is not None:
        # 先把用户块落盘：之后无论被打断、出错还是进程重启，这句输入都不会丢。
        # 发送文本（<preset_user_input>）在这里渲染一次并存进块里，回放/重掷不再重渲。
        entry = draft_entry or {"role": "user", "content": draft}
        core.apply_user_context(state, entry)
        history.append(entry)
        core.save_history(name, history)
    # 本轮实际生效的配置：Settings + 会话覆盖 + 预设派生的工具白名单，全项目只在这一处构造。
    turn = core.build_turn(state)
    # 开头（预设宏）只在会话开始时渲染一次，之后用存下来的文本；只有预设/角色卡/
    # 开场输入/解释器配置变了才重渲（见 core.ensure_head）。
    if core.ensure_head(state):
        core.save_state(state)
    input_items = core.build_input(state, history, turn)
    return {
        "name": name,
        "mode": mode,
        "user_input": user_input,
        "state": state,
        "history": history,
        "draft": draft,
        "input_items": input_items,
        # 本轮实际生效的配置（端点/温度/上限/思考强度/工具白名单），正文与选项共用同一份
        "turn": turn,
        # 正文落盘后要不要再发一次选项请求（会话开关，见 core.resolve_options_enabled）
        "options_enabled": turn.options_enabled,
    }


def _close_partial_round(rounds: list, pending_calls: list, tail_reasoning: str) -> str:
    """把「已执行、但整轮没跑完」的调用补成一个回合，返回新的 tail_reasoning。

    被打断/出错时用：这些调用已经改了世界状态，历史里不能没有它们（否则叙事和状态对不上）。
    """
    if not pending_calls:
        return tail_reasoning
    # 这一轮说的话还没跑完，已经算进 content（回放时归到收尾轮），回合里不另存
    rounds.append({"reasoning": tail_reasoning, "text": "", "calls": list(pending_calls)})
    return ""


async def _run(gen: dict, prep: dict) -> None:
    """本轮生成的生产者：事件写进 gen["events"]，结束时（被打断/出错时亦然）落盘。"""
    name = prep["name"]
    mode = prep["mode"]
    user_input = prep["user_input"]
    draft = prep["draft"]
    history = prep["history"]
    rounds = []  # 本轮跑完的回合（该轮的思考 + 带结果的调用），落盘进 entry["rounds"]
    pending_calls = []  # 当前这轮已执行、但整轮还没跑完的调用（打断/出错时要落盘）
    partial_content = ""
    # 当前未完成轮（还没跑成回合）累积的思维链；打断/出错落盘时作为收尾轮的 reasoning
    tail_reasoning = ""
    streaming_started = False
    acquired = False
    options_started = False  # 是否已进入选项阶段（打断时据此标注 interrupted=body/options）
    try:
        # 全局并发上限：排队等一个槽位再发请求（等待期间被打断走下面的 CancelledError 分支）。
        # 这里不做超时/拒绝——朋友间的小服务器，排队比报错友好。
        sem = _generation_sem()
        await sem.acquire()
        acquired = True
        done = None
        streaming_started = True
        options: list = []
        options_error = None
        options_raw = ""
        async def run_tool(tool_name, arguments):
            return await tools.execute_tool(name, tool_name, arguments)
        async for event in stream_body(prep["input_items"], prep["turn"], run_tool):
            kind = event["type"]
            if kind == "round":
                # 回合记录只用于落盘（结果已经随 tool 事件发给前端了），不进 SSE
                rounds.append(event["round"])
                pending_calls = []
                tail_reasoning = ""
                continue
            if kind == "done":
                done = event
            elif kind == "content":
                partial_content += event["delta"]
            elif kind == "reasoning":
                tail_reasoning += event["delta"]
            elif kind == "tool":
                # 这一轮还没跑完（批次里后一个调用可能失败/被打断）：先记下来，
                # 万一落盘时拿到的是半截结果，这些已执行调用不能丢。
                pending_calls.append({
                    "id": event["id"],
                    "name": event["name"],
                    "arguments": event["arguments"],
                    "result": event["result"],
                })
            _emit(gen, event)
        if done is None:
            raise RuntimeError("API 未返回完整结果")
        # 正文已经是完整一轮：选项是它之后的第二次请求，失败也不影响正文落盘。
        # 选项提示词由当前生效的 <preset_options> 生成器渲染，可能因空块/宏报错而构建
        # 失败；那也只是选项没拿到，正文已经流完并会照常落盘（错误进 options_error）。
        if prep["options_enabled"]:
            options_started = True
            _emit(gen, {"type": "options_start"})
            try:
                options_input = core.build_options_input(
                    prep["state"], history,
                    {"role": "assistant", "content": done["content"], "rounds": rounds},
                    prep["turn"],
                )
                options, options_error, options_raw = await generate_options(
                    options_input, prep["turn"]
                )
            except Exception as e:
                logger.exception("会话 %s 选项阶段失败", name)
                options_error = str(e) if isinstance(e, ValueError) else f"{type(e).__name__}: {e}"
                options_raw = ""
            if options_error:
                _emit(gen, {"type": "options_error", "message": options_error, "raw": options_raw})
            else:
                _emit(gen, {"type": "options", "options": options})
        # 成功后一次性落盘（图片快照在这一刻生成；前端用 turn+ref 的 resolver 取图）
        entry = _persist(
            name,
            history,
            mode,
            user_input,
            draft,
            done["content"],
            options,
            rounds,
            options_error=options_error,
            options_raw=options_raw,
            images=await media.snapshot(name, done["content"] or ""),
        )
        # 世界状态随历史提交,快照键为落盘后的历史长度
        world.commit_turn(name, len(history))
        # 助手块已落盘：前端据此把流式块就地定稿（不用再拉整份 history）
        _emit(gen, _saved_event(entry, history, mode))
    except asyncio.CancelledError:
        # 用户打断：半截输出落盘，由用户手动回滚、修改或就地重试
        if streaming_started:
            interrupted_content = partial_content or "（输出已被打断）"
            tail_reasoning = _close_partial_round(rounds, pending_calls, tail_reasoning)
            entry = _persist(
                name,
                history,
                mode,
                user_input,
                draft,
                interrupted_content,
                [],
                rounds,
                tail_reasoning=tail_reasoning,
                # 选项阶段被打断时正文已完整落盘，只是选项没拿到；正文阶段则是半截。
                interrupted="options" if options_started else "body",
                images=await media.snapshot(name, interrupted_content),
            )
            # 半截回合已进历史,其世界状态改动一并提交,保持叙事与状态一致
            world.commit_turn(name, len(history))
            _emit(gen, _saved_event(entry, history, mode))
        else:
            world.abort_turn(name)
    except ValueError as e:
        # 用户侧错误（会话状态、预设宏执行失败）：前端弹窗提示，不是后端内部错误
        world.abort_turn(name)
        _set_session_error(name, str(e))
        logger.warning("会话 %s 用户侧错误: %s", name, e)
        _emit(gen, {"type": "error", "message": str(e), "popup": True,
                    "last_error": _session_error_of(name)})
    except Exception as e:
        # 后端/API 错误：控制台保留完整堆栈。半截结果照打断的先例落盘（带 error
        # 标记），让用户看到到底发生了什么，可修改/回滚/重新输出；已执行的工具
        # 调用改动一并提交，保持叙事与世界状态一致。尚未开始流式输出时无内容可
        # 落盘，只丢弃未提交的世界状态改动。
        logger.exception("会话 %s 生成失败", name)
        _set_session_error(name, str(e))
        if streaming_started:
            failed_content = partial_content or "（生成失败，无正文输出）"
            tail_reasoning = _close_partial_round(rounds, pending_calls, tail_reasoning)
            entry = _persist(
                name,
                history,
                mode,
                user_input,
                draft,
                failed_content,
                [],
                rounds,
                tail_reasoning=tail_reasoning,
                error=str(e),
                images=await media.snapshot(name, failed_content),
            )
            world.commit_turn(name, len(history))
            _emit(gen, _saved_event(entry, history, mode))
        else:
            world.abort_turn(name)
        _emit(gen, {"type": "error", "message": str(e), "persisted": streaming_started,
                    "last_error": _session_error_of(name)})
    finally:
        gen["finished"] = True
        gen["wake"].set()
        if _active.get(name) is gen:
            _active.pop(name, None)
        if acquired:
            sem.release()


def _prepare_options(name: str) -> dict:
    """只重新生成选项：正文不动、不发正文请求。用户侧错误以 ValueError 抛出。"""
    state = core.load_state(name)
    history = core.load_history(name)
    if not history or history[-1]["role"] != "assistant":
        raise ValueError("最后一轮不是 AI 块，没有可以重新生成选项的对象")
    entry = history[-1]
    turn = core.build_turn(state)
    if core.ensure_head(state):
        core.save_state(state)
    return {
        "name": name,
        "turn": turn,
        "input_items": core.build_options_input(
            state,
            history[:-1],
            # 落盘的那一块原样回拼：正文循环拼过什么，选项请求的前缀就是什么
            entry,
            turn,
        ),
    }


async def _run_options(gen: dict, prep: dict) -> None:
    """只重新生成选项的生产者：改写历史最后一轮的 options / options_error。"""
    name = prep["name"]
    acquired = False
    try:
        sem = _generation_sem()
        await sem.acquire()
        acquired = True
        _emit(gen, {"type": "options_start"})
        options, options_error, options_raw = await generate_options(
            prep["input_items"], prep["turn"]
        )
        history = core.load_history(name)
        if not history or history[-1]["role"] != "assistant":
            raise RuntimeError("最后一轮已不是 AI 块，选项无处可写")
        entry = history[-1]
        if options_error:
            entry["options_error"] = options_error
            entry["options_raw"] = options_raw
            _emit(gen, {"type": "options_error", "message": options_error, "raw": options_raw})
        else:
            entry["options"] = options
            entry.pop("options_error", None)
            entry.pop("options_raw", None)
            _emit(gen, {"type": "options", "options": options})
        core.save_history(name, history)
        # 改写后的末块也用 saved 送回：前端就地替换，不必再拉整份 history
        _emit(gen, _saved_event(entry, history, None))
    except asyncio.CancelledError:
        raise  # 用户打断：选项没生成出来，历史保持原样
    except Exception as e:
        logger.exception("会话 %s 重新生成选项失败", name)
        message = f"重新生成选项失败：{e}"
        _set_session_error(name, message)
        _emit(gen, {"type": "error", "message": message, "popup": True,
                    "last_error": _session_error_of(name)})
    finally:
        gen["finished"] = True
        gen["wake"].set()
        if _active.get(name) is gen:
            _active.pop(name, None)
        if acquired:
            sem.release()


async def _generate(name: str, mode: str, user_input: str | None):
    """mode: start（首轮）/ chat（带用户输入）/ regenerate（重发最后一轮）/ options（只重生成选项）。

    生成跑在会话级后台任务 _run 里，本请求只把事件转发给客户端：客户端断开
    （刷新、掉线、锁屏）只停这一次转发，生成继续跑完并落盘，重连走 /stream 续看。

    「检查有没有在跑 + 准备 + 注册 _active」整段在会话锁里完成（不能边持锁边 yield：
    那会把锁一直握到流结束），这样任何拿到锁的改会话端点要么看到 409，要么在注册前
    就把活干完了。
    """
    gen = None
    error: str | None = None
    async with _lock_for(name):
        if _gen_of(name) is not None:
            error = "该会话已有生成在进行中"
        else:
            # 开始任何一轮都先清掉「最近一次失败」；这一轮再失败会重新写入
            _clear_session_error(name)
            try:
                prep = (
                    _prepare_options(name) if mode == "options"
                    else _prepare(name, mode, user_input)
                )
            except ValueError as e:
                # 用户侧错误（会话状态、预设宏执行失败）：前端弹窗提示，不是后端内部错误
                if mode != "options":
                    world.abort_turn(name)
                _set_session_error(name, str(e))
                logger.warning("会话 %s 用户侧错误: %s", name, e)
                error = str(e)
            else:
                gen = {
                    "task": None,
                    "events": [],
                    "wake": asyncio.Event(),
                    "finished": False,
                    "mode": mode,
                    "user_input": user_input,
                }
                gen["task"] = asyncio.create_task(
                    _run_options(gen, prep) if mode == "options" else _run(gen, prep)
                )
                _active[name] = gen
    if gen is None:
        yield _sse({"type": "error", "message": error, "popup": True,
                    "last_error": _session_error_of(name)})
        return
    async for chunk in _tail(gen):
        yield chunk


@app.post("/api/sessions/{name}/interrupt")
async def interrupt(name: str, user: str | None = Depends(current_user)):
    gen = _gen_of(_key(user, name))
    if gen is not None:
        gen["task"].cancel()
        try:
            await gen["task"]  # 等半截输出落盘后再返回
        except BaseException:
            pass
    return {"ok": True}


@app.get("/api/sessions/{name}/stream")
async def stream(name: str, user: str | None = Depends(current_user)):
    """接上该会话正在进行的生成：从头重放本轮事件，直到本轮结束。幂等，可多个客户端同时接。

    没有进行中的生成时返回立即结束的空流（前端据此回到按 history 渲染）。
    """
    gen = _gen_of(_key(user, name))
    if gen is None:
        return StreamingResponse(iter(()), media_type="text/event-stream")
    return StreamingResponse(_tail(gen), media_type="text/event-stream")


class ChatInput(BaseModel):
    input: str


@app.post("/api/sessions/{name}/chat")
def chat(name: str, req: ChatInput, user: str | None = Depends(current_user)):
    return StreamingResponse(
        _generate(_key(user, name), "chat", req.input), media_type="text/event-stream"
    )


@app.post("/api/sessions/{name}/start")
def start(name: str, user: str | None = Depends(current_user)):
    return StreamingResponse(
        _generate(_key(user, name), "start", None), media_type="text/event-stream"
    )


@app.post("/api/sessions/{name}/regenerate")
def regenerate(name: str, user: str | None = Depends(current_user)):
    return StreamingResponse(
        _generate(_key(user, name), "regenerate", None), media_type="text/event-stream"
    )


@app.post("/api/sessions/{name}/regenerate_options")
def regenerate_options(name: str, user: str | None = Depends(current_user)):
    """只重新生成最后一轮的选项：正文不动，也不重新跑正文请求。"""
    return StreamingResponse(
        _generate(_key(user, name), "options", None), media_type="text/event-stream"
    )


# ---------- 上下文压缩 ----------
# 全手动（前端解析 /compact 后调这里）。它只重写 history：预设段落与角色卡是每次
# build_input 现拼的，缩不到；world 的 state 与函数也一样不改，只是快照下标要跟着
# 平移（见 world.remap_after_compact）。
#
# 压缩后的 history = [摘要块] + 保留的最近若干轮，摘要块是一条**普通的 assistant 块**：
# 前端按普通块渲染，玩家看到的就是模型真实拿到的上下文。compacted 标记只用来做三件事：
# 不算进轮数、不许重掷、隐藏「重新输出」。


class CompactReq(BaseModel):
    # /compact 后面的补充要求（可空），作为压缩指令的前缀交给模型
    instruction: str = ""


def _prepare_compact(name: str, extra: str) -> dict:
    """压缩前的全部准备与校验；用户侧错误以 ValueError 抛出，且不改任何东西。"""
    state = core.load_state(name)
    history = core.load_history(name)
    if not history:
        raise ValueError("会话还没有内容，没什么可压缩的")
    if history[-1].get("role") != "assistant":
        # 末尾是用户块 = 上一轮还没写出来（可恢复状态），这时压会把玩家刚打的字一起吞掉
        raise ValueError("上一轮还没写完，等它结束再压缩")
    turn = core.build_turn(state)
    cut = core.compact_cut(history, turn.compact_keep_turns)
    if cut <= 0:
        raise ValueError(
            f"没有可压缩的内容：保留最近 {turn.compact_keep_turns} 轮原文后，前面已经没有历史了"
        )
    if core.ensure_head(state):
        core.save_state(state)
    return {
        "name": name,
        "state": state,
        "turn": turn,
        "history": history,
        "cut": cut,
        # 与正文请求共用同一份 turn、且是它的严格续写，前缀缓存能整段命中
        "input_items": core.build_compact_input(state, history, turn, extra),
    }


def _summary_content(text: str, dump: str) -> str:
    """摘要块的正文：模型写的摘要 + 由代码附加的 world 快照。

    单独抽出来是因为「摘要块的正文」有两个消费者：写进 history 的那一份，和（keep_turns=0
    时）紧接着为它请求选项的那一次请求。两处必须逐字一致，否则选项请求的前缀和下一轮正文
    请求的前缀对不上，缓存白丢。
    """
    return f"【前情摘要】\n{text}\n\n{dump}"


def _summary_entry(text: str, dump: str, archive: str, dropped: int,
                   options: list, options_error: str, options_raw: str,
                   images: list | None = None) -> dict:
    """压缩后的摘要块。role=assistant + content，就是一条能直接进 build_input 的普通块。

    world 状态与代码源码紧跟在摘要后面（dump 由代码生成，不花模型输出），这样模型压缩
    后仍然知道自己 state 里有什么、有哪些函数可以调用——否则它会丢掉全部账本记忆。
    """
    content = _summary_content(text, dump)
    entry = {
        "role": "assistant",
        "content": content,
        "options": options,
        # 摘要块没有工具调用：一个只有收尾轮的回合序列，回放时就是一条普通 assistant 消息
        "rounds": core.reply_only_rounds(),
        "compacted": True,
        "compacted_at": time.time(),
        # 被摘要替换掉的 history 条数，仅用于展示
        "compacted_from": dropped,
        # 压缩前完整历史的会话 id（普通会话，留在侧栏，可点开继续看）
        "archive": archive,
    }
    if options_error:
        entry["options_error"] = options_error
        entry["options_raw"] = options_raw
    if images:
        entry["images"] = images
    return entry


async def _run_compact(gen: dict, prep: dict) -> None:
    """压缩的生产者：先问摘要（长 await，不持锁），拿到之后才动磁盘。

    落盘顺序：fork 完整旧历史 → 改写原会话 history → 平移 world 快照。fork 放在改写
    之前，所以改写途中任何失败都还有一份完整副本可回到。摘要块独占新历史时，压缩前末块
    的选项会搬到摘要块上；没有选项才补问一次（失败不影响压缩，只记在块上）。
    """
    name = prep["name"]
    acquired = False
    try:
        sem = _generation_sem()
        await sem.acquire()
        acquired = True
        _emit(
            gen,
            {"type": "compact_start", "entries": len(prep["history"]), "cut": prep["cut"]},
        )
        text, error = await generate_summary(prep["input_items"], prep["turn"])
        if error:
            raise ValueError(f"压缩失败：{error}")
        dump = world.dump_text(name)
        summary_text = _summary_content(text, dump)
        # 摘要也是一次模型输出：正文里的图片同样要冻结，否则 keep_turns=0 时
        # 摘要里的引用会读到被覆盖后的源文件。
        images = await media.snapshot(name, summary_text)
        # keep_turns=0 时摘要块就是新历史的最后一轮，选项跟着它走：压缩前那一轮已经问出过
        # 选项就直接沿用——那是同一段剧情的延续，重问一遍只会换个措辞、白花一次请求；没有
        # 才补问一次（走正文结束后那同一个选项请求，同一份 turn，前缀正好是下一次正文请求
        # 的前缀，缓存不浪费）。保留原文时不带选项：末块还是原来那一轮，它的 options 原样留着。
        summary_is_last = prep["cut"] >= len(prep["history"])
        carried = list(prep["history"][-1].get("options") or []) if summary_is_last else []
        options, options_error, options_raw = carried, "", ""
        if summary_is_last and not carried and prep["turn"].options_enabled:
            try:
                options, options_error, options_raw = await generate_options(
                    core.build_options_input(
                        prep["state"], [],
                        {"role": "assistant", "content": summary_text,
                         "rounds": core.reply_only_rounds()},
                        prep["turn"],
                    ),
                    prep["turn"],
                )
            except Exception as e:
                # 选项只是附赠：失败就记在摘要块上，压缩本身照常完成
                logger.exception("会话 %s 压缩后的选项阶段失败", name)
                options, options_error, options_raw = [], (
                    str(e) if isinstance(e, ValueError) else f"{type(e).__name__}: {e}"
                ), ""
        async with _lock_for(name):
            # 注册在 _active 里，改会话的端点都被 _busy 挡着，这里只是兜底
            history = core.load_history(name)
            if len(history) != len(prep["history"]):
                raise RuntimeError("压缩期间会话历史被改动，已放弃本次压缩")
            cut = prep["cut"]
            archive_state = core.fork_session(name, len(history), suffix="precompact")
            # 世界状态按末尾长度复制（_snapshot_at 会取到不晚于它的最近一条）
            world.fork(name, core.session_key(archive_state.get("owner"), archive_state["id"]),
                       len(history))
            new_history = [
                _summary_entry(
                    text, dump, archive_state["id"], cut, options, options_error, options_raw,
                    images,
                )
            ] + history[cut:]
            core.save_history(name, new_history)
            # 历史长度变了：快照 key 必须平移到新坐标系，否则下一轮 _prepare 的
            # world.sync(name, len(history)) 会把世界状态静默回滚到开局
            world.remap_after_compact(name, cut, len(new_history))
        _emit(
            gen,
            {
                "type": "compacted",
                "archive": archive_state["id"],
                "before": len(history),
                "after": len(new_history),
                "dropped": cut,
                "summary_chars": len(text),
            },
        )
    except asyncio.CancelledError:
        # 用户打断：还没写盘就是什么都不改，直接退出（写盘是同步的，取消只会在请求处生效）
        raise
    except ValueError as e:
        _set_session_error(name, str(e))
        logger.warning("会话 %s 压缩失败: %s", name, e)
        _emit(gen, {"type": "error", "message": str(e), "popup": True})
    except Exception as e:
        logger.exception("会话 %s 压缩失败", name)
        _set_session_error(name, str(e))
        _emit(gen, {"type": "error", "message": f"压缩失败：{e}", "popup": True})
    finally:
        gen["finished"] = True
        gen["wake"].set()
        if _active.get(name) is gen:
            _active.pop(name, None)
        if acquired:
            sem.release()


async def _compact_stream(name: str, extra: str):
    """压缩入口：与 _generate 同一套「锁内注册 → 后台任务 → 转发事件」。

    锁内不做任何 await（摘要请求在后台任务里），所以压缩期间这个会话的其它改动会被
    _busy 以 409 挡掉，而不是排队等到锁释放。
    """
    gen = None
    error: str | None = None
    async with _lock_for(name):
        if _gen_of(name) is not None:
            error = "该会话已有任务在进行中"
        else:
            _clear_session_error(name)
            try:
                prep = _prepare_compact(name, extra)
            except ValueError as e:
                _set_session_error(name, str(e))
                logger.warning("会话 %s 压缩前置检查失败: %s", name, e)
                error = str(e)
            else:
                gen = {
                    "task": None,
                    "events": [],
                    "wake": asyncio.Event(),
                    "finished": False,
                    "mode": "compact",
                    "user_input": None,
                }
                gen["task"] = asyncio.create_task(_run_compact(gen, prep))
                _active[name] = gen
    if gen is None:
        yield _sse({"type": "error", "message": error, "popup": True,
                    "last_error": _session_error_of(name)})
        return
    async for chunk in _tail(gen):
        yield chunk


@app.post("/api/sessions/{name}/compact")
def compact(name: str, req: CompactReq, user: str | None = Depends(current_user)):
    """把会话历史压成一份摘要块（手动触发）。压缩前会 fork 一份完整旧历史到侧栏。"""
    return StreamingResponse(
        _compact_stream(_key(user, name), req.instruction), media_type="text/event-stream"
    )
