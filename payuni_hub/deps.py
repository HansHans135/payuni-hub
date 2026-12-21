from __future__ import annotations

import hashlib
import hmac
import re
from datetime import timezone
from zoneinfo import ZoneInfo
import secrets
from pathlib import Path
from typing import Iterator
from urllib.parse import urlencode, urlsplit

from fastapi import Depends, HTTPException, Request
from fastapi.templating import Jinja2Templates
from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy.orm import Session

from . import okx, payuni, services
from .audit import ACTIONS
from .db import SessionLocal, Team, TeamMember, User, get_settings

BASE_DIR = Path(__file__).parent
templates = Jinja2Templates(directory=BASE_DIR / "templates")

SESSION_COOKIE = "ph_session"
SESSION_MAX_AGE = 60 * 60 * 24 * 14

STATUS_LABEL = {
    "unpaid": "未付款", "issued": "待繳費", "paid": "已付款", "cancelled": "已取消",
    "created": "已建立", "pending": "處理中", "failed": "失敗", "expired": "已逾期", "mismatch": "金額不符",
}
# 靜態檔版本號（檔案修改時間），避免瀏覽器快取舊的 CSS
STATIC_V = int(max(f.stat().st_mtime for f in (BASE_DIR / "static").rglob("*") if f.is_file()))
templates.env.globals.update(STATIC_V=STATIC_V, ACTIONS=ACTIONS, STATUS_LABEL=STATUS_LABEL, METHODS=services.ALL_METHODS,
                             PAYMENT_TYPE=payuni.PAYMENT_TYPE, LOGO_TILED=payuni.LOGO_TILED,
                             method_label=services.method_label, chain_label=okx.chain_label, tx_url=okx.tx_url)
templates.env.filters["usdt"] = okx.fmt_micro
templates.env.filters["short_id"] = lambda v: v if len(v or "") <= 20 else f"{v[:10]}…{v[-6:]}"
templates.env.filters["money"] = lambda v: f"{int(v or 0):,}"
TZ = ZoneInfo("Asia/Taipei")
templates.env.filters["dt"] = (
    lambda d: d.replace(tzinfo=timezone.utc).astimezone(TZ).strftime("%Y-%m-%d %H:%M") if d else "")

WEBHOOK_RE = re.compile(r"^https://(?:(?:ptb|canary)\.)?discord(?:app)?\.com/api/webhooks/\d+/[\w-]+$")


def valid_webhook(url: str) -> bool:
    return not url or bool(WEBHOOK_RE.match(url.strip()))


def get_db() -> Iterator[Session]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def serializer(db: Session) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_settings(db)["session_secret"], salt="session")


def read_session(request: Request, db: Session) -> dict:
    raw = request.cookies.get(SESSION_COOKIE)
    if not raw:
        return {}
    try:
        return serializer(db).loads(raw, max_age=SESSION_MAX_AGE)
    except BadSignature:
        return {}


def write_session(response, db: Session, data: dict) -> None:
    response.set_cookie(SESSION_COOKIE, serializer(db).dumps(data), max_age=SESSION_MAX_AGE,
                        httponly=True, samesite="lax", secure=get_settings(db)["base_url"].startswith("https"))


def current_user(request: Request, db: Session = Depends(get_db)) -> User | None:
    sess = read_session(request, db)
    uid = sess.get("uid")
    if not uid:
        return None
    user = db.get(User, uid)
    # session 同時綁定 discord_id：使用者被刪除後 id 可能被新使用者重用，舊 cookie 不得沿用
    if not user or not sess.get("did") or not secrets.compare_digest(user.discord_id, str(sess["did"])):
        return None
    return user


class LoginRequired(Exception):
    pass


def require_user(user: User | None = Depends(current_user)) -> User:
    if not user:
        raise LoginRequired()
    return user


def require_admin(user: User = Depends(require_user)) -> User:
    if not user.is_admin:
        raise HTTPException(403, "需要總管理員權限")
    return user


def team_role(db: Session, team: Team, user: User) -> str | None:
    if user.is_admin:
        return "owner"
    m = db.query(TeamMember).filter_by(team_id=team.id, user_id=user.id).first()
    return m.role if m else None


def get_team_for(db: Session, team_id: int, user: User, need_owner: bool = False) -> tuple[Team, str]:
    team = db.get(Team, team_id)
    if not team:
        raise HTTPException(404, "找不到團隊")
    role = team_role(db, team, user)
    if role is None or (need_owner and role != "owner"):
        raise HTTPException(403, "沒有此團隊的權限")
    return team, role


def csrf_token(request: Request, db: Session) -> str:
    return read_session(request, db).get("csrf", "")


def check_csrf(request: Request, db: Session, token: str) -> None:
    expected = csrf_token(request, db)
    if not expected or not secrets.compare_digest(expected, token or ""):
        raise HTTPException(400, "表單已過期，請重新整理後再試")


# ── 提示訊息 ───────────────────────────────────────────────
# 轉址時把訊息放在網址 (?msg= / ?err=)，並附上綁定路徑的 HMAC 簽章 (fs)。
# 沒有正確簽章的訊息不顯示，避免有人在真的付款連結後面加上「改匯款到 XXX」之類的假訊息。
def flash_sig(path: str, msg: str, err: str, db: Session | None = None) -> str:
    if db is None:
        with SessionLocal() as own:
            secret = get_settings(own)["session_secret"]
    else:
        secret = get_settings(db)["session_secret"]
    mac = hmac.new(("flash:" + secret).encode(), f"{path}\x00{msg}\x00{err}".encode(), hashlib.sha256)
    return mac.hexdigest()[:32]


def flash_url(url: str, msg: str = "", err: str = "") -> str:
    if not msg and not err:
        return url
    q = {k: v for k, v in (("msg", msg), ("err", err)) if v}
    q["fs"] = flash_sig(urlsplit(url).path, msg, err)
    return f"{url}{'&' if '?' in url else '?'}{urlencode(q)}"


def read_flash(request: Request, db: Session) -> tuple[str | None, str | None]:
    qp = request.query_params
    msg, err = qp.get("msg") or "", qp.get("err") or ""
    if not msg and not err:
        return None, None
    if not secrets.compare_digest(flash_sig(request.url.path, msg, err, db), qp.get("fs") or ""):
        return None, None
    return msg or None, err or None


def render(request: Request, db: Session, name: str, ctx: dict | None = None, status_code: int = 200):
    s = get_settings(db)
    flash, error = read_flash(request, db)
    base = {
        "request": request,
        "site_name": s["site_name"],
        "csrf": csrf_token(request, db),
        "flash": flash,
        "error": error,
    }
    base.update(ctx or {})
    return templates.TemplateResponse(request, name, base, status_code=status_code)
