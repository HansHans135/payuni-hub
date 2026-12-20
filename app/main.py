from __future__ import annotations

import logging
import secrets
from contextlib import asynccontextmanager
from urllib.parse import urlencode

import httpx
from fastapi import Depends, FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import routes_admin, routes_pay, routes_team
from .db import SessionLocal, User, get_settings, init_db, now, set_settings
from .deps import (BASE_DIR, SESSION_COOKIE, LoginRequired, check_csrf, current_user, get_db, read_session,
                   render, write_session)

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
    yield


app = FastAPI(title="PAYUNi Hub", lifespan=lifespan, docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
app.include_router(routes_team.router)
app.include_router(routes_admin.router)
app.include_router(routes_pay.router)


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
        return RedirectResponse("/setup?err=Setup Token 錯誤，請查看伺服器啟動日誌", status_code=303)
    set_settings(db, {
        "base_url": base_url.strip().rstrip("/"),
        "discord_client_id": discord_client_id.strip(),
        "discord_client_secret": discord_client_secret.strip(),
        "site_name": site_name.strip() or "PAYUNi Hub",
    })
    resp = RedirectResponse("/login?msg=設定完成，請用 Discord 登入，第一位登入者將成為總管理員", status_code=303)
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
        return RedirectResponse("/login?err=登入驗證失敗，請重試", status_code=303)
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
        return RedirectResponse("/login?err=Discord 登入失敗，請確認 OAuth 設定", status_code=303)

    user = db.query(User).filter_by(discord_id=str(me["id"])).first()
    first = not has_users(db)
    if first and not sess.get("setup_ok"):
        return RedirectResponse("/login?err=請使用完成初始設定的瀏覽器登入", status_code=303)
    if not user:
        user = User(discord_id=str(me["id"]), is_admin=first)
        db.add(user)
    user.username = me.get("global_name") or me.get("username") or str(me["id"])
    user.avatar = me.get("avatar")
    user.last_login_at = now()
    db.commit()
    if first:
        set_settings(db, {"setup_token": ""})
        log.info("first user %s is now super admin", user.username)

    resp = RedirectResponse("/admin?msg=歡迎，你是總管理員。請先設定統一金流金鑰" if first else "/", status_code=303)
    write_session(resp, db, {"uid": user.id, "csrf": secrets.token_urlsafe(16)})
    return resp


@app.post("/logout")
def logout(request: Request, db: Session = Depends(get_db), csrf: str = Form("")):
    check_csrf(request, db, csrf)
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(SESSION_COOKIE)
    return resp
