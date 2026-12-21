"""總管理員：全域設定、使用者、團隊。所有設定皆存於資料庫。"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import okx, usdt
from .audit import audit
from .db import AuditLog, Bill, OkxDeposit, Team, User, get_settings, set_settings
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


# ── USDT 收款 (OKX) ────────────────────────────────────────
OKX_SECRETS = {"okx_api_key": "OKX API Key", "okx_secret": "OKX Secret Key", "okx_passphrase": "OKX Passphrase"}
OKX_FIELDS = {"okx_base_url": "OKX API 網域", "okx_rate_source": "匯率來源", "okx_manual_rate": "手動匯率",
              "okx_rate_min": "匯率下限", "okx_rate_max": "匯率上限", "okx_quote_minutes": "報價有效分鐘",
              "okx_chains": "收款網路"}


@router.get("/usdt", response_class=HTMLResponse)
def admin_usdt(request: Request, db: Session = Depends(get_db), user: User = Depends(require_admin),
               show: str = "open"):
    s = get_settings(db)
    nets = usdt.networks(db)
    selected = usdt.selected_chains(db)
    chains = [{"chain": c, "label": okx.chain_label(c), "on": c in selected, "net": nets.get(c)}
              for c in dict.fromkeys([*selected, *(nets or okx.CHAINS)])]  # 讀到 OKX 資料後只列 OKX 實際支援的網路
    try:
        live = okx.usdt_twd_rate()
        live_err = ""
    except okx.OkxError as e:
        live, live_err = None, str(e)
    try:
        rate, rate_src = usdt.current_rate(db)
    except okx.OkxError:
        rate, rate_src = None, ""
    q = select(OkxDeposit)
    if show != "all":
        q = q.where(OkxDeposit.payment_id.is_(None), OkxDeposit.ignored.is_(False))
    deposits = list(db.scalars(q.order_by(OkxDeposit.id.desc()).limit(200)))
    unmatched = db.scalar(select(func.count(OkxDeposit.id)).where(
        OkxDeposit.payment_id.is_(None), OkxDeposit.ignored.is_(False)))
    return render(request, db, "admin_usdt.html", {
        "user": user, "teams": user_teams(db, user), "nav": "usdt", "s": s, "chains": chains,
        "secret_set": {k: bool(s[k]) for k in OKX_SECRETS}, "ready": bool(usdt.enabled_chains(db)),
        "configured": usdt.config(db).ready, "live": live, "live_err": live_err, "rate": rate,
        "rate_src": rate_src, "deposits": deposits, "show": show, "unmatched": unmatched,
        "grace_hours": int(usdt.GRACE.total_seconds() // 3600),
    })


def _dec(v: str) -> Decimal | None:
    try:
        d = Decimal(v)
    except (InvalidOperation, ValueError):
        return None
    return d if d > 0 else None


@router.post("/usdt/settings")
async def admin_usdt_save(request: Request, db: Session = Depends(get_db), user: User = Depends(require_admin)):
    form = await request.form()
    check_csrf(request, db, str(form.get("csrf", "")))
    url = "/admin/usdt"
    values = {k: str(form.get(k, "")).strip() for k in OKX_FIELDS if k != "okx_chains"}
    values["okx_base_url"] = (values["okx_base_url"] or okx.DEFAULT_BASE).rstrip("/")
    if not values["okx_base_url"].startswith("https://"):
        return back(url, err="OKX API 網域必須以 https:// 開頭")
    if values["okx_rate_source"] not in ("okx", "manual"):
        values["okx_rate_source"] = "okx"
    for k in ("okx_rate_min", "okx_rate_max") + (("okx_manual_rate",) if values["okx_manual_rate"] else ()):
        if not _dec(values[k]):
            return back(url, err=f"{OKX_FIELDS[k]}必須是大於 0 的數字")
    if _dec(values["okx_rate_min"]) >= _dec(values["okx_rate_max"]):
        return back(url, err="匯率下限必須小於上限")
    if values["okx_rate_source"] == "manual" and not values["okx_manual_rate"]:
        return back(url, err="選擇手動匯率時必須填寫匯率")
    if not values["okx_quote_minutes"].isdigit() or not 5 <= int(values["okx_quote_minutes"]) <= 1440:
        return back(url, err="報價有效時間需介於 5 與 1440 分鐘")
    values["okx_chains"] = ",".join(c for c in form.getlist("chain") if str(c).startswith("USDT-"))
    for k in OKX_SECRETS:  # 留空 = 不變更
        v = str(form.get(k, "")).strip()
        if v:
            values[k] = v
    old = get_settings(db)
    changes = []
    for k, v in values.items():
        if old.get(k) == v:
            continue
        changes.append(f"{OKX_SECRETS[k]} 已更新" if k in OKX_SECRETS else f"{OKX_FIELDS[k]}「{old.get(k)}」→「{v}」")
    set_settings(db, values)
    if changes:
        audit(db, "settings_update", "；".join(changes), request=request, actor=user)
    if usdt.config(db).ready and (any(k in values for k in OKX_SECRETS)
                                  or values["okx_base_url"] != old["okx_base_url"]):
        return _refresh(request, db, user, "設定已儲存。")
    return back(url, msg="設定已儲存")


def _refresh(request: Request, db: Session, user: User, prefix: str = ""):
    if not usdt.config(db).ready:
        return back("/admin/usdt", err=prefix + "請先填寫 OKX API Key、Secret Key 與 Passphrase")
    try:
        nets = usdt.refresh_networks(db)
    except okx.OkxError as e:
        return back("/admin/usdt", err=f"{prefix}OKX 連線失敗：{e}")
    with_addr = [c for c, n in nets.items() if n.get("addr")]
    audit(db, "usdt_refresh", f"讀取 OKX USDT 收款地址：{len(with_addr)} 條網路", request=request, actor=user,
          meta={"chains": with_addr})
    missing = [okx.chain_label(c) for c in usdt.selected_chains(db) if not (nets.get(c) or {}).get("addr")]
    msg = f"{prefix}已連線 OKX，讀到 {len(with_addr)} 條網路的收款地址"
    if missing:
        return back("/admin/usdt", err=msg + f"；勾選的 {', '.join(missing)} 沒有地址，請到 OKX 資金帳戶產生後再按更新")
    return back("/admin/usdt", msg=msg)


@router.post("/usdt/refresh")
def admin_usdt_refresh(request: Request, db: Session = Depends(get_db), user: User = Depends(require_admin),
                       csrf: str = Form("")):
    check_csrf(request, db, csrf)
    return _refresh(request, db, user)


@router.post("/usdt/sync")
def admin_usdt_sync(request: Request, db: Session = Depends(get_db), user: User = Depends(require_admin),
                    csrf: str = Form("")):
    check_csrf(request, db, csrf)
    try:
        n = usdt.sync(db)
    except okx.OkxError as e:
        return back("/admin/usdt", err=f"查詢失敗：{e}")
    return back("/admin/usdt", msg=f"已查詢 OKX 入帳紀錄，{n} 筆有更新")


@router.post("/usdt/deposits/{dep_id}")
def admin_usdt_deposit(request: Request, dep_id: int, db: Session = Depends(get_db),
                       user: User = Depends(require_admin), action: str = Form(...), bill: str = Form(""),
                       csrf: str = Form("")):
    check_csrf(request, db, csrf)
    dep = db.get(OkxDeposit, dep_id)
    if not dep:
        raise HTTPException(404)
    if dep.payment_id:
        return back("/admin/usdt", err="此入帳已配對")
    amount = f"{okx.fmt_micro(dep.amount)} USDT（{okx.chain_label(dep.chain)}）"
    if action in ("ignore", "unignore"):
        dep.ignored = action == "ignore"
        audit(db, "usdt_ignore", f"{'忽略' if dep.ignored else '取消忽略'} USDT 入帳 {amount}", request=request,
              actor=user, meta={"dep_id": dep.dep_id, "tx_id": dep.tx_id}, commit=False)
        db.commit()
        return back("/admin/usdt", msg="已更新")
    if action != "assign":
        raise HTTPException(400)
    token = bill.strip().rstrip("/").rsplit("/pay/", 1)[-1].split("/")[0].split("?")[0]
    target = db.query(Bill).filter_by(token=token).first() if token else None
    if not target:
        return back("/admin/usdt", err="找不到帳單，請貼上付款連結或帳單代碼")
    audit(db, "usdt_assign", f"將 USDT 入帳 {amount} 手動配對到「{target.product_name}」", request=request,
          actor=user, team=target.team, meta={"dep_id": dep.dep_id, "tx_id": dep.tx_id, "bill_id": target.id})
    usdt.assign_deposit(db, dep, target, user)
    return back("/admin/usdt", msg=f"已配對到「{target.product_name}」")
