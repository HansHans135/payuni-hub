from __future__ import annotations

import math
import re

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import okx, payuni, services, usdt
from .audit import audit
from .db import AuditLog, Bill, Team, TeamMember, User, get_settings
from .deps import check_csrf, flash_url, get_db, get_team_for, render, require_user, valid_webhook

router = APIRouter()
DISCORD_ID_RE = re.compile(r"^\d{15,21}$")
PER_PAGE = 50
MAX_FIXED_FEE = 100_000


def back(url: str, msg: str = "", err: str = "") -> RedirectResponse:
    return RedirectResponse(flash_url(url, msg, err), status_code=303)


def can_create_team(db: Session, user: User) -> bool:
    return user.is_admin or get_settings(db)["allow_user_create_team"] == "1"


def user_teams(db: Session, user: User) -> list[tuple[Team, str]]:
    if user.is_admin:
        return [(t, "owner") for t in db.scalars(select(Team).order_by(Team.name))]
    return [(m.team, m.role) for m in sorted(user.memberships, key=lambda m: m.team.name)]


@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
    teams = user_teams(db, user)
    stats = {}
    for t, _ in teams:
        row = db.execute(select(func.count(Bill.id), func.coalesce(func.sum(Bill.amount), 0))
                         .where(Bill.team_id == t.id, Bill.status == "paid")).one()
        stats[t.id] = {"paid_count": row[0], "paid_sum": row[1],
                       "open": db.scalar(select(func.count(Bill.id)).where(
                           Bill.team_id == t.id, Bill.status.in_(["unpaid", "issued"])))}
    return render(request, db, "dashboard.html", {"user": user, "teams": teams, "stats": stats,
                                                   "can_create": can_create_team(db, user), "nav": "home"})


@router.post("/teams")
def create_team(request: Request, db: Session = Depends(get_db), user: User = Depends(require_user),
                name: str = Form(...), csrf: str = Form("")):
    check_csrf(request, db, csrf)
    if not can_create_team(db, user):
        raise HTTPException(403, "沒有建立團隊的權限")
    name = name.strip()
    if not name or len(name) > 60:
        return back("/", err="團隊名稱需為 1–60 字")
    if db.query(Team).filter_by(name=name).first():
        return back("/", err="團隊名稱已存在")
    team = Team(name=name, methods={"credit": {"enabled": True}, "atm": {"enabled": True, "fee_type": "fixed",
                                                                          "fee_value": 0}})
    db.add(team)
    db.flush()
    db.add(TeamMember(team_id=team.id, user_id=user.id, role="owner"))
    db.commit()
    audit(db, "team_create", f"建立團隊「{name}」", request=request, actor=user, team=team)
    return back(f"/teams/{team.id}/settings", msg="團隊已建立，請設定付款方式")


# ── 帳單 ──────────────────────────────────────────────────
@router.get("/teams/{team_id}", response_class=HTMLResponse)
def team_bills(request: Request, team_id: int, status: str = "", q: str = "", db: Session = Depends(get_db),
               user: User = Depends(require_user)):
    team, role = get_team_for(db, team_id, user)
    for b in db.scalars(select(Bill).where(Bill.team_id == team.id, Bill.status == "issued")):
        services.expire_stale(db, b)
    stmt = select(Bill).where(Bill.team_id == team.id)
    if status:
        stmt = stmt.where(Bill.status == status)
    if q:
        stmt = stmt.where(Bill.product_name.contains(q))
    bills = list(db.scalars(stmt.order_by(Bill.id.desc()).limit(500)))
    paid_sum = db.scalar(select(func.coalesce(func.sum(Bill.amount), 0))
                         .where(Bill.team_id == team.id, Bill.status == "paid"))
    base = get_settings(db)["base_url"].rstrip("/")
    return render(request, db, "team.html", {
        "user": user, "team": team, "role": role, "bills": bills, "status": status, "q": q,
        "paid_sum": paid_sum, "base": base, "nav": f"team{team.id}", "teams": user_teams(db, user),
        "has_methods": bool(services.method_options(team, 100)),
    })


@router.post("/teams/{team_id}/bills")
def create_bill(request: Request, team_id: int, db: Session = Depends(get_db), user: User = Depends(require_user),
                product_name: str = Form(...), amount: int = Form(...), note: str = Form(""),
                webhook_url: str = Form(""), csrf: str = Form("")):
    check_csrf(request, db, csrf)
    team, _ = get_team_for(db, team_id, user)
    product_name = product_name.strip()
    if not product_name or len(product_name) > 200:
        return back(f"/teams/{team.id}", err="商品名稱需為 1–200 字")
    if amount < 1 or amount > 2_000_000:
        return back(f"/teams/{team.id}", err="金額需介於 1 與 2,000,000")
    if not valid_webhook(webhook_url):
        return back(f"/teams/{team.id}", err="Discord Webhook 網址格式不正確")
    bill = Bill(team_id=team.id, creator_id=user.id, product_name=product_name, amount=amount,
                note=note.strip()[:1000], webhook_url=webhook_url.strip())
    db.add(bill)
    db.commit()
    audit(db, "bill_create", f"建立帳單「{product_name}」NT${amount:,}", request=request, actor=user, team=team,
          meta={"bill_id": bill.id})
    services.notify_discord(db, bill, None, "created")
    return back(f"/teams/{team.id}/bills/{bill.id}", msg="帳單已建立，複製連結給付款人即可")


@router.get("/teams/{team_id}/bills/{bill_id}", response_class=HTMLResponse)
def bill_detail(request: Request, team_id: int, bill_id: int, db: Session = Depends(get_db),
                user: User = Depends(require_user)):
    team, role = get_team_for(db, team_id, user)
    bill = db.get(Bill, bill_id)
    if not bill or bill.team_id != team.id:
        raise HTTPException(404, "找不到帳單")
    services.expire_stale(db, bill)
    return render(request, db, "bill.html", {
        "user": user, "team": team, "role": role, "bill": bill, "teams": user_teams(db, user),
        "url": services.bill_url(db, bill), "nav": f"team{team.id}",
    })


@router.post("/teams/{team_id}/bills/{bill_id}/cancel")
def cancel_bill(request: Request, team_id: int, bill_id: int, db: Session = Depends(get_db),
                user: User = Depends(require_user), csrf: str = Form("")):
    check_csrf(request, db, csrf)
    team, _ = get_team_for(db, team_id, user)
    bill = db.get(Bill, bill_id)
    if not bill or bill.team_id != team.id:
        raise HTTPException(404)
    if bill.status == "paid":
        return back(f"/teams/{team.id}/bills/{bill.id}", err="已付款帳單不可取消")
    if bill.status == "cancelled":
        return back(f"/teams/{team.id}/bills/{bill.id}", msg="帳單已取消")
    services.cancel_bill(db, bill)
    audit(db, "bill_cancel", f"取消帳單「{bill.product_name}」", request=request, actor=user, team=team,
          meta={"bill_id": bill.id})
    return back(f"/teams/{team.id}/bills/{bill.id}", msg="帳單已取消")


@router.post("/teams/{team_id}/bills/{bill_id}/sync")
def sync_bill(request: Request, team_id: int, bill_id: int, db: Session = Depends(get_db),
              user: User = Depends(require_user), csrf: str = Form("")):
    check_csrf(request, db, csrf)
    team, _ = get_team_for(db, team_id, user)
    bill = db.get(Bill, bill_id)
    if not bill or bill.team_id != team.id:
        raise HTTPException(404)
    n = sync_payments(db, bill)
    audit(db, "bill_sync", f"查詢「{bill.product_name}」{n} 筆交易狀態", request=request, actor=user, team=team,
          meta={"bill_id": bill.id})
    return back(f"/teams/{team.id}/bills/{bill.id}", msg=f"已查詢 {n} 筆交易狀態")


def sync_payments(db: Session, bill: Bill) -> int:
    n = 0
    if usdt.has_open(db, bill):
        try:
            usdt.sync(db)
        except okx.OkxError as e:
            services.log.warning("usdt sync failed: %s", e)
        n += sum(1 for p in bill.payments if p.method == "usdt" and p.status in ("issued", "pending", "expired"))
    cfg = services.payuni_config(db)
    if not cfg.ready:
        return n
    for p in bill.payments:
        if p.method == "usdt" or p.status in ("paid", "failed", "cancelled", "expired"):
            continue
        try:
            r = payuni.query_trade(cfg, p.mer_trade_no)
        except Exception:  # noqa: BLE001
            r = None
        if r:
            r.setdefault("MerTradeNo", p.mer_trade_no)
            services.apply_result(db, r, "query")
            n += 1
    return n


# ── 團隊設定 ───────────────────────────────────────────────
@router.get("/teams/{team_id}/settings", response_class=HTMLResponse)
def team_settings(request: Request, team_id: int, db: Session = Depends(get_db),
                  user: User = Depends(require_user)):
    team, role = get_team_for(db, team_id, user, need_owner=True)
    return render(request, db, "team_settings.html", {
        "user": user, "team": team, "role": role, "teams": user_teams(db, user),
        "nav": f"team{team.id}", "methods": services.ALL_METHODS, "conf": team.methods or {},
        "usdt_ready": bool(usdt.enabled_chains(db)),
        "members": sorted(team.members, key=lambda m: (m.role != "owner", m.user.display_name)),
    })


@router.post("/teams/{team_id}/settings")
async def team_settings_save(request: Request, team_id: int, db: Session = Depends(get_db),
                             user: User = Depends(require_user)):
    form = await request.form()
    check_csrf(request, db, str(form.get("csrf", "")))
    team, _ = get_team_for(db, team_id, user, need_owner=True)
    url = f"/teams/{team.id}/settings"

    name = str(form.get("name", "")).strip()
    if not name or len(name) > 60:
        return back(url, err="團隊名稱需為 1–60 字")
    if name != team.name and db.query(Team).filter_by(name=name).first():
        return back(url, err="團隊名稱已存在")
    webhook = str(form.get("webhook_url", "")).strip()
    if not valid_webhook(webhook):
        return back(url, err="Discord Webhook 網址格式不正確")
    inst = str(form.get("inst_periods", "3,6,12")).replace(" ", "")
    if inst and not re.fullmatch(r"\d{1,2}(,\d{1,2})*", inst):
        return back(url, err="分期期數格式應為 3,6,12")

    methods = {}
    for key, (_label, _p, is_card) in services.ALL_METHODS.items():
        enabled = form.get(f"m_{key}") == "on"
        fee_type = str(form.get(f"t_{key}", "fixed"))
        if fee_type not in ("fixed", "percent"):
            fee_type = "fixed"
        try:
            fee_value = float(form.get(f"v_{key}") or 0)
        except ValueError:
            return back(url, err="手續費必須是數字")
        if not math.isfinite(fee_value):  # inf / nan 會讓付款頁計算手續費時當掉
            return back(url, err="手續費必須是數字")
        fee_value = max(0.0, fee_value)
        if fee_type == "percent" and fee_value > 100:
            return back(url, err="百分比手續費不可超過 100%")
        if fee_type == "fixed" and fee_value > MAX_FIXED_FEE:
            return back(url, err=f"固定手續費不可超過 {MAX_FIXED_FEE:,} 元")
        if is_card:  # 信用卡類不得向消費者加收手續費
            fee_type, fee_value = "fixed", 0
        methods[key] = {"enabled": enabled, "fee_type": fee_type, "fee_value": fee_value}

    changes = describe_team_changes(team, name, webhook, inst or "3,6,12", methods)
    team.name, team.webhook_url, team.inst_periods, team.methods = name, webhook, inst or "3,6,12", methods
    db.commit()
    if changes:
        audit(db, "team_settings", "；".join(changes), request=request, actor=user, team=team)
    return back(url, msg="已儲存")


@router.post("/teams/{team_id}/webhook-test")
def webhook_test(request: Request, team_id: int, db: Session = Depends(get_db),
                 user: User = Depends(require_user), csrf: str = Form("")):
    check_csrf(request, db, csrf)
    team, _ = get_team_for(db, team_id, user, need_owner=True)
    if not team.webhook_url:
        return back(f"/teams/{team.id}/settings", err="尚未設定 Webhook")
    audit(db, "webhook_test", "傳送 Webhook 測試訊息", request=request, actor=user, team=team)
    services.send_webhook(team.webhook_url, {"embeds": [{
        "title": "Webhook 測試", "description": f"{team.name} 的帳單通知會送到這裡。", "color": 0x5E6AD2}]})
    return back(f"/teams/{team.id}/settings", msg="已送出測試訊息")


# ── 成員 (以 Discord ID 加入，首次登入後補齊資料) ───────────────
@router.post("/teams/{team_id}/members")
def add_member(request: Request, team_id: int, db: Session = Depends(get_db), user: User = Depends(require_user),
               discord_id: str = Form(...), role: str = Form("member"), csrf: str = Form("")):
    check_csrf(request, db, csrf)
    team, _ = get_team_for(db, team_id, user, need_owner=True)
    url = f"/teams/{team.id}/settings"
    discord_id = discord_id.strip()
    if not DISCORD_ID_RE.match(discord_id):
        return back(url, err="Discord ID 應為 15–21 位數字（Discord 開發者模式 → 右鍵使用者 → 複製使用者 ID）")
    target = db.query(User).filter_by(discord_id=discord_id).first()
    if not target:
        target = User(discord_id=discord_id, username=discord_id)  # 佔位，首次登入後補齊
        db.add(target)
        db.flush()
    if db.query(TeamMember).filter_by(team_id=team.id, user_id=target.id).first():
        return back(url, err="此成員已在團隊中")
    db.add(TeamMember(team_id=team.id, user_id=target.id, role="owner" if role == "owner" else "member"))
    db.commit()
    audit(db, "member_add", f"加入{'擁有者' if role == 'owner' else '成員'} {target.display_name}", request=request,
          actor=user, team=team, meta={"discord_id": discord_id})
    return back(url, msg="成員已加入" + ("" if target.registered else "，對方首次登入後會自動補齊名稱"))


@router.post("/teams/{team_id}/members/{member_id}")
def update_member(request: Request, team_id: int, member_id: int, db: Session = Depends(get_db),
                  user: User = Depends(require_user), action: str = Form(...), csrf: str = Form("")):
    check_csrf(request, db, csrf)
    team, _ = get_team_for(db, team_id, user, need_owner=True)
    url = f"/teams/{team.id}/settings"
    m = db.get(TeamMember, member_id)
    if not m or m.team_id != team.id:
        raise HTTPException(404)
    owners = [x for x in team.members if x.role == "owner"]
    if action == "remove":
        if m.role == "owner" and len(owners) <= 1 and not user.is_admin:
            return back(url, err="團隊至少需要一位擁有者")
        db.delete(m)
        audit(db, "member_remove", f"移除 {m.user.display_name}", request=request, actor=user, team=team,
              meta={"discord_id": m.user.discord_id}, commit=False)
    elif action == "toggle_role":
        if m.role == "owner" and len(owners) <= 1:
            return back(url, err="團隊至少需要一位擁有者")
        m.role = "member" if m.role == "owner" else "owner"
        audit(db, "member_role", f"{m.user.display_name} 改為{'擁有者' if m.role == 'owner' else '成員'}",
              request=request, actor=user, team=team, meta={"discord_id": m.user.discord_id}, commit=False)
    db.commit()
    return back(url, msg="已更新成員")


def describe_team_changes(team: Team, name: str, webhook: str, inst: str, methods: dict) -> list[str]:
    out = []
    if name != team.name:
        out.append(f"名稱「{team.name}」→「{name}」")
    if webhook != (team.webhook_url or ""):
        out.append("預設 Webhook " + ("已更新" if webhook else "已移除"))
    if inst != (team.inst_periods or "3,6,12"):
        out.append(f"分期期數 {team.inst_periods} → {inst}")
    old = team.methods or {}

    def fee(c: dict) -> str:
        v = c.get("fee_value") or 0
        if not v:
            return "免手續費"
        return f"+{v:g}%" if c.get("fee_type") == "percent" else f"+{v:g} 元"

    for key, new in methods.items():
        label = services.ALL_METHODS[key][0]
        prev = old.get(key) or {}
        if bool(prev.get("enabled")) != new["enabled"]:
            out.append(f"{'啟用' if new['enabled'] else '停用'} {label}")
        elif new["enabled"] and fee(prev) != fee(new):
            out.append(f"{label} 手續費 {fee(prev)} → {fee(new)}")
    return out


@router.get("/teams/{team_id}/logs", response_class=HTMLResponse)
def team_logs(request: Request, team_id: int, action: str = "", page: int = 1, db: Session = Depends(get_db),
              user: User = Depends(require_user)):
    team, role = get_team_for(db, team_id, user)
    q = select(AuditLog).where(AuditLog.scope == "team", AuditLog.team_id == team.id)
    if action:
        q = q.where(AuditLog.action == action)
    total = db.scalar(select(func.count()).select_from(q.subquery()))
    page = max(page, 1)
    logs = list(db.scalars(q.order_by(AuditLog.id.desc()).offset((page - 1) * PER_PAGE).limit(PER_PAGE)))
    return render(request, db, "logs.html", {
        "user": user, "team": team, "role": role, "teams": user_teams(db, user), "nav": f"team{team.id}",
        "logs": logs, "action": action, "page": page, "pages": max(1, -(-total // PER_PAGE)), "total": total,
        "admin_view": False, "scope": "team", "team_id": 0, "base_path": f"/teams/{team.id}/logs",
    })
