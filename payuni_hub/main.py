from __future__ import annotations

import logging
import secrets
from contextlib import asynccontextmanager
from urllib.parse import urlencode

import httpx
from fastapi import Depends, FastAPI, Form, Request
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import routes_admin, routes_api, routes_pay, routes_team, usdt
from .audit import audit
from .db import SessionLocal, User, get_settings, init_db, now, set_settings
from .deps import (BASE_DIR, SESSION_COOKIE, LoginRequired, check_csrf, current_user, flash_url, get_db,
                   read_session, render, write_session)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("payuni-hub")

DISCORD_AUTHORIZE = "https://discord.com/oauth2/authorize"
DISCORD_TOKEN = "https://discord.com/api/oauth2/token"
DISCORD_ME = "https://discord.com/api/users/@me"


def bootstrap() -> None:
    init_db()
    with SessionLocal() as db:
        s = get_settings(db)
        if not s["session_secret"]:
            set_settings(db, {"session_secret": secrets.token_urlsafe(48)})
        has_user = db.scalar(select(func.count(User.id)).where(User.last_login_at.is_not(None))) > 0
        if not has_user:
            token = s["setup_token"] or secrets.token_urlsafe(9)
            set_settings(db, {"setup_token": token})
            log.warning("=" * 60)
            log.warning("  尚未有任何使用者。請開啟 /setup 完成初始設定")
            log.warning("  Setup Token: %s", token)
            log.warning("=" * 60)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    bootstrap()
    usdt.start_poller()
    yield
    usdt.stop_poller()


app = FastAPI(title="PAYUNi Hub", lifespan=lifespan, docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
app.include_router(routes_team.router)
app.include_router(routes_admin.router)
app.include_router(routes_pay.router)
app.include_router(routes_api.router)


def is_api(request: Request) -> bool:
    return request.url.path.startswith("/api/")


@app.exception_handler(routes_api.ApiError)
async def _api_error(_request: Request, exc: routes_api.ApiError):
    return routes_api.api_error_response(exc.status, exc.code, exc.message, **exc.extra)


@app.exception_handler(RequestValidationError)
async def _validation_error(request: Request, exc: RequestValidationError):
    if not is_api(request):
        return await request_validation_exception_handler(request, exc)
    errs = exc.errors()
    first = errs[0] if errs else {}
    loc = [str(x) for x in first.get("loc", []) if x not in ("body", "query", "path")]
    return routes_api.api_error_response(422, "invalid_request", f"{'.'.join(loc) or '請求'}：{first.get('msg', '格式錯誤')}",
                                         param=".".join(loc) or None)


@app.exception_handler(StarletteHTTPException)
async def _http_error(request: Request, exc: StarletteHTTPException):
    if not is_api(request):
        return await http_exception_handler(request, exc)
    code = {404: "not_found", 405: "method_not_allowed"}.get(exc.status_code, "error")
    return routes_api.api_error_response(exc.status_code, code, str(exc.detail))


@app.exception_handler(LoginRequired)
async def _login_required(request: Request, _exc: LoginRequired):
    return RedirectResponse("/login", status_code=303)


def needs_setup(db: Session) -> bool:
    s = get_settings(db)
    return not (s["discord_client_id"] and s["discord_client_secret"] and s["base_url"])


def has_users(db: Session) -> bool:
    return db.scalar(select(func.count(User.id)).where(User.last_login_at.is_not(None))) > 0


# ── 初始設定 (只在沒有任何使用者時開放) ────────────────────────
@app.get("/setup", response_class=HTMLResponse)
def setup_page(request: Request, db: Session = Depends(get_db)):
    if has_users(db):
        return RedirectResponse("/", status_code=303)
    s = get_settings(db)
    guess = str(request.base_url).rstrip("/")
    return render(request, db, "setup.html", {"s": s, "guess_base": s["base_url"] or guess,
                                              "redirect_uri": (s["base_url"] or guess) + "/auth/callback"})


@app.post("/setup")
def setup_save(request: Request, db: Session = Depends(get_db), setup_token: str = Form(...),
               base_url: str = Form(...), discord_client_id: str = Form(...),
               discord_client_secret: str = Form(...), site_name: str = Form("PAYUNi Hub")):
    if has_users(db):
        return RedirectResponse("/", status_code=303)
    if not secrets.compare_digest(setup_token.strip(), get_settings(db)["setup_token"]):
        return RedirectResponse(flash_url("/setup", err="Setup Token 錯誤，請查看伺服器啟動日誌"), status_code=303)
    set_settings(db, {
        "base_url": base_url.strip().rstrip("/"),
        "discord_client_id": discord_client_id.strip(),
        "discord_client_secret": discord_client_secret.strip(),
        "site_name": site_name.strip() or "PAYUNi Hub",
    })
    audit(db, "setup", f"完成初始設定，對外網址 {base_url.strip()}", request=request, actor_label="(setup)")
    resp = RedirectResponse(flash_url("/login", msg="設定完成，請用 Discord 登入，第一位登入者將成為總管理員"), status_code=303)
    # 記住是誰完成 setup，避免別人搶先登入成為管理員
    sess = read_session(request, db)
    sess["setup_ok"] = True
    write_session(resp, db, sess)
    return resp


# ── 登入 ──────────────────────────────────────────────────
@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    if user:
        return RedirectResponse("/", status_code=303)
    if needs_setup(db) and not has_users(db):
        return RedirectResponse("/setup", status_code=303)
    return render(request, db, "login.html", {"first_run": not has_users(db)})


@app.get("/auth/discord")
def auth_discord(request: Request, db: Session = Depends(get_db)):
    s = get_settings(db)
    state = secrets.token_urlsafe(16)
    q = urlencode({"client_id": s["discord_client_id"], "redirect_uri": s["base_url"] + "/auth/callback",
                   "response_type": "code", "scope": "identify", "state": state, "prompt": "none"})
    resp = RedirectResponse(f"{DISCORD_AUTHORIZE}?{q}", status_code=303)
    sess = read_session(request, db)
    sess["oauth_state"] = state
    write_session(resp, db, sess)
    return resp


@app.get("/auth/callback")
def auth_callback(request: Request, code: str = "", state: str = "", db: Session = Depends(get_db)):
    sess = read_session(request, db)
    if not code or not state or not secrets.compare_digest(state, sess.get("oauth_state", "")):
        return RedirectResponse(flash_url("/login", err="登入驗證失敗，請重試"), status_code=303)
    s = get_settings(db)
    try:
        tok = httpx.post(DISCORD_TOKEN, data={
            "client_id": s["discord_client_id"], "client_secret": s["discord_client_secret"],
            "grant_type": "authorization_code", "code": code, "redirect_uri": s["base_url"] + "/auth/callback",
        }, timeout=15).raise_for_status().json()
        me = httpx.get(DISCORD_ME, headers={"Authorization": f"Bearer {tok['access_token']}"},
                       timeout=15).raise_for_status().json()
    except Exception as e:  # noqa: BLE001
        log.warning("discord oauth failed: %s", e)
        audit(db, "login_failed", f"Discord OAuth 失敗：{type(e).__name__}", request=request, actor_label="")
        return RedirectResponse(flash_url("/login", err="Discord 登入失敗，請確認 OAuth 設定"), status_code=303)

    discord_id = str(me["id"])
    discord_name = me.get("global_name") or me.get("username") or discord_id
    user = db.query(User).filter_by(discord_id=discord_id).first()
    first = not has_users(db)
    if first and not sess.get("setup_ok"):
        audit(db, "login_denied", f"{discord_name} ({discord_id}) 嘗試以第一位使用者登入，但不是完成初始設定的瀏覽器",
              request=request, actor_label=discord_name, meta={"discord_id": discord_id})
        return RedirectResponse(flash_url("/login", err="請使用完成初始設定的瀏覽器登入"), status_code=303)
    if not user and not first:
        # 未被預先加入的帳號：不建立使用者，只留紀錄
        audit(db, "login_denied", f"{discord_name} ({discord_id}) 未被加入任何團隊或使用者名單",
              request=request, actor_label=discord_name,
              meta={"discord_id": discord_id, "username": me.get("username")})
        return RedirectResponse(
            flash_url("/login", err=f"此 Discord 帳號尚未被加入，請將你的 Discord ID {discord_id} 提供給團隊管理員"),
            status_code=303)
    if not user:
        user = User(discord_id=discord_id, is_admin=True)
        db.add(user)
    user.username = discord_name
    user.avatar = me.get("avatar")
    user.last_login_at = now()
    db.commit()
    if first:
        set_settings(db, {"setup_token": ""})
        log.info("first user %s is now super admin", user.username)
    audit(db, "login", f"{user.username} 登入" + ("（第一位使用者，成為總管理員）" if first else ""),
          request=request, actor=user)

    resp = RedirectResponse(flash_url("/admin", msg="歡迎，你是總管理員。請先設定統一金流金鑰") if first else "/", status_code=303)
    write_session(resp, db, {"uid": user.id, "did": user.discord_id, "csrf": secrets.token_urlsafe(16)})
    return resp


@app.post("/logout")
def logout(request: Request, db: Session = Depends(get_db), csrf: str = Form(""),
           user: User | None = Depends(current_user)):
    check_csrf(request, db, csrf)
    if user:
        audit(db, "logout", f"{user.username} 登出", request=request, actor=user)
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(SESSION_COOKIE)
    return resp
