"""總管理員：全域設定、使用者、團隊。所有設定皆存於資料庫。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .db import Bill, Team, User, get_settings, set_settings
from .deps import check_csrf, get_db, render, require_admin
from .routes_team import back, user_teams
from .services import payuni_config

router = APIRouter(prefix="/admin")

EDITABLE = ["site_name", "base_url", "discord_client_id", "payuni_mer_id"]
SECRETS = ["discord_client_secret", "payuni_hash_key", "payuni_hash_iv"]


@router.get("", response_class=HTMLResponse)
def admin_home(request: Request, db: Session = Depends(get_db), user: User = Depends(require_admin)):
    s = get_settings(db)
    users = list(db.scalars(select(User).order_by(User.id)))
    teams = list(db.scalars(select(Team).order_by(Team.name)))
    counts = dict(db.execute(select(Bill.team_id, func.count(Bill.id)).group_by(Bill.team_id)).all())
    return render(request, db, "admin.html", {
        "user": user, "s": s, "users": users, "all_teams": teams, "counts": counts, "nav": "admin",
        "teams": user_teams(db, user), "payuni_ready": payuni_config(db).ready,
        "secret_set": {k: bool(s[k]) for k in SECRETS},
        "callback": s["base_url"].rstrip("/") + "/auth/callback",
        "notify": s["base_url"].rstrip("/") + "/payuni/notify",
    })


@router.post("/settings")
async def admin_save(request: Request, db: Session = Depends(get_db), user: User = Depends(require_admin)):
    form = await request.form()
    check_csrf(request, db, str(form.get("csrf", "")))
    values = {k: str(form.get(k, "")).strip() for k in EDITABLE}
    values["base_url"] = values["base_url"].rstrip("/")
    if not values["base_url"].startswith(("http://", "https://")):
        return back("/admin", err="Base URL 必須以 http:// 或 https:// 開頭")
    for k in SECRETS:  # 留空 = 不變更
        v = str(form.get(k, "")).strip()
        if v:
            values[k] = v
    if "payuni_hash_key" in values and len(values["payuni_hash_key"]) != 32:
        return back("/admin", err="Hash Key 長度應為 32 字元")
    if "payuni_hash_iv" in values and len(values["payuni_hash_iv"]) != 16:
        return back("/admin", err="Hash IV 長度應為 16 字元")
    values["payuni_sandbox"] = "1" if form.get("payuni_sandbox") == "on" else "0"
    values["allow_user_create_team"] = "1" if form.get("allow_user_create_team") == "on" else "0"
    set_settings(db, values)
    return back("/admin", msg="設定已儲存")


@router.post("/users/{uid}")
def admin_user(request: Request, uid: int, db: Session = Depends(get_db), user: User = Depends(require_admin),
               action: str = Form(...), csrf: str = Form("")):
    check_csrf(request, db, csrf)
    target = db.get(User, uid)
    if not target:
        raise HTTPException(404)
    if target.id == user.id:
        return back("/admin", err="不能變更自己的權限")
    if action == "toggle_admin":
        target.is_admin = not target.is_admin
    elif action == "delete":
        db.delete(target)
    db.commit()
    return back("/admin", msg="已更新使用者")


@router.post("/teams/{tid}/delete")
def admin_delete_team(request: Request, tid: int, db: Session = Depends(get_db),
                      user: User = Depends(require_admin), csrf: str = Form(""), confirm: str = Form("")):
    check_csrf(request, db, csrf)
    team = db.get(Team, tid)
    if not team:
        raise HTTPException(404)
    if confirm != team.name:
        return back("/admin", err="請輸入完整團隊名稱以確認刪除")
    db.delete(team)
    db.commit()
    return back("/admin", msg="團隊已刪除")
