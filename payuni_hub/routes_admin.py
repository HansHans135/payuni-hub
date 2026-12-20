"""總管理員：全域設定、使用者、團隊。所有設定皆存於資料庫。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .audit import audit
from .db import AuditLog, Bill, Team, User, get_settings, set_settings
from .deps import check_csrf, get_db, render, require_admin
from .routes_team import DISCORD_ID_RE, PER_PAGE, back, user_teams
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
    old = get_settings(db)
    labels = {"site_name": "站台名稱", "base_url": "Base URL", "discord_client_id": "Discord Client ID",
              "discord_client_secret": "Discord Client Secret", "payuni_mer_id": "PAYUNi MerID",
              "payuni_hash_key": "PAYUNi Hash Key", "payuni_hash_iv": "PAYUNi Hash IV",
              "payuni_sandbox": "測試區", "allow_user_create_team": "允許使用者建立團隊"}
    changes = []
    for k, v in values.items():
        if old.get(k) == v:
            continue
        if k in SECRETS:
            changes.append(f"{labels[k]} 已更新")
        elif k in ("payuni_sandbox", "allow_user_create_team"):
            changes.append(f"{labels[k]} {'開啟' if v == '1' else '關閉'}")
        else:
            changes.append(f"{labels[k]}「{old.get(k)}」→「{v}」")
    set_settings(db, values)
    if changes:
        audit(db, "settings_update", "；".join(changes), request=request, actor=user)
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
        audit(db, "user_admin", f"{target.display_name} {'設為' if target.is_admin else '移除'}總管理員",
              request=request, actor=user, meta={"discord_id": target.discord_id}, commit=False)
    elif action == "delete":
        audit(db, "user_delete", f"刪除使用者 {target.display_name}", request=request, actor=user,
              meta={"discord_id": target.discord_id}, commit=False)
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
    db.query(AuditLog).filter(AuditLog.team_id == team.id).delete()
    audit(db, "team_delete", f"刪除團隊「{team.name}」（含 {len(team.bills)} 張帳單）", request=request, actor=user,
          commit=False)
    db.delete(team)
    db.commit()
    return back("/admin", msg="團隊已刪除")


@router.post("/users")
def admin_add_user(request: Request, db: Session = Depends(get_db), user: User = Depends(require_admin),
                   discord_id: str = Form(...), is_admin: str = Form(""), csrf: str = Form("")):
    """預先加入使用者 (不加入任何團隊)，對方首次登入後補齊資料。"""
    check_csrf(request, db, csrf)
    discord_id = discord_id.strip()
    if not DISCORD_ID_RE.match(discord_id):
        return back("/admin", err="Discord ID 應為 15–21 位數字")
    if db.query(User).filter_by(discord_id=discord_id).first():
        return back("/admin", err="此 Discord ID 已存在")
    target = User(discord_id=discord_id, username=discord_id, is_admin=is_admin == "on")
    db.add(target)
    audit(db, "user_add", f"預先加入使用者 {discord_id}" + ("（總管理員）" if target.is_admin else ""),
          request=request, actor=user, meta={"discord_id": discord_id})
    return back("/admin", msg="使用者已加入，對方首次登入後會自動補齊名稱")


@router.get("/logs", response_class=HTMLResponse)
def admin_logs(request: Request, db: Session = Depends(get_db), user: User = Depends(require_admin),
               scope: str = "system", action: str = "", team_id: int = 0, page: int = 1):
    q = select(AuditLog)
    if scope in ("system", "team"):
        q = q.where(AuditLog.scope == scope)
    if action:
        q = q.where(AuditLog.action == action)
    if team_id:
        q = q.where(AuditLog.team_id == team_id)
    total = db.scalar(select(func.count()).select_from(q.subquery()))
    page = max(page, 1)
    logs = list(db.scalars(q.order_by(AuditLog.id.desc()).offset((page - 1) * PER_PAGE).limit(PER_PAGE)))
    return render(request, db, "logs.html", {
        "user": user, "teams": user_teams(db, user), "nav": "logs", "logs": logs, "scope": scope,
        "action": action, "team_id": team_id, "page": page, "pages": max(1, -(-total // PER_PAGE)),
        "total": total, "all_teams": list(db.scalars(select(Team).order_by(Team.name))), "admin_view": True,
        "base_path": "/admin/logs",
    })
