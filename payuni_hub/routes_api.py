"""對外 REST API (/api/v1)、團隊 API 設定頁、API 文件頁。"""
from __future__ import annotations

import json
import re
import time

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import apihooks, services
from .audit import audit
from .db import Bill, Team, User, WebhookDelivery, get_settings
from .deps import check_csrf, current_user, get_db, get_team_for, render, require_user
from .routes_team import back, sync_payments, user_teams

router = APIRouter()
ORDER_ID_RE = re.compile(r"^[A-Za-z0-9_\-.:]{1,64}$")
STATUSES = ("unpaid", "issued", "paid", "cancelled")
_last_refresh: dict[int, float] = {}


# ── 錯誤格式 ───────────────────────────────────────────────
class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, **extra):
        self.status, self.code, self.message, self.extra = status, code, message, extra


def api_error_response(status: int, code: str, message: str, **extra) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message, **extra}}, status_code=status)


# ── 驗證 ──────────────────────────────────────────────────
def api_team(request: Request, db: Session = Depends(get_db)) -> Team:
    auth = request.headers.get("authorization", "")
    scheme, _, key = auth.partition(" ")
    if scheme.lower() != "bearer" or not key.strip():
        raise ApiError(401, "unauthorized", "缺少 Authorization: Bearer <API 金鑰>")
    team = apihooks.team_for_key(db, key.strip())
    if not team:
        raise ApiError(401, "unauthorized", "API 金鑰無效或已撤銷")
    return team


def find_bill(db: Session, team: Team, bill_id: str) -> Bill:
    bill = db.query(Bill).filter_by(token=bill_id, team_id=team.id).first()
    if not bill:
        raise ApiError(404, "not_found", "找不到帳單")
    return bill


# ── API ───────────────────────────────────────────────────
Scalar = str | int | float | bool | None


class BillCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    product_name: str = Field(min_length=1, max_length=200)
    amount: int = Field(ge=1, le=2_000_000)
    note: str = Field("", max_length=1000)
    order_id: str | None = None
    notify_url: str | None = None
    metadata: dict[str, Scalar] | None = None


@router.post("/api/v1/bills", status_code=201)
def api_create_bill(body: BillCreate, request: Request, db: Session = Depends(get_db),
                    team: Team = Depends(api_team)):
    name = body.product_name.strip()
    if not name:
        raise ApiError(422, "invalid_request", "product_name 不可為空白", param="product_name")
    order_id = (body.order_id or "").strip()
    if order_id and not ORDER_ID_RE.match(order_id):
        raise ApiError(422, "invalid_request", "order_id 限 1–64 字元的英數字與 _ - . :", param="order_id")
    notify_url = (body.notify_url or "").strip()
    if not apihooks.valid_notify_url(notify_url):
        raise ApiError(422, "invalid_request", "notify_url 必須是 https 網址", param="notify_url")
    meta = body.metadata or None
    if meta is not None and (len(meta) > 20 or len(json.dumps(meta, ensure_ascii=False)) > 2000
                             or any(len(k) > 40 for k in meta)):
        raise ApiError(422, "invalid_request", "metadata 最多 20 個鍵、鍵名 40 字、總長 2000 字", param="metadata")
    if order_id:
        dup = db.query(Bill).filter_by(team_id=team.id, order_id=order_id).first()
        if dup:
            raise ApiError(409, "order_id_exists", "此 order_id 已建立過帳單", bill_id=dup.token)

    bill = Bill(team_id=team.id, creator_id=None, product_name=name, amount=body.amount, note=body.note.strip(),
                source="api", order_id=order_id, notify_url=notify_url, extra=meta)
    db.add(bill)
    db.commit()
    audit(db, "bill_create", f"API 建立帳單「{name}」NT${body.amount:,}" + (f"（{order_id}）" if order_id else ""),
          request=request, actor_label="API", team=team, meta={"bill_id": bill.id, "order_id": order_id})
    services.notify_discord(db, bill, None, "created")
    return apihooks.bill_json(db, bill)


@router.get("/api/v1/bills")
def api_list_bills(db: Session = Depends(get_db), team: Team = Depends(api_team),
                   status: str = "", order_id: str = "", limit: int = Query(20, ge=1, le=100),
                   offset: int = Query(0, ge=0)):
    if status and status not in STATUSES:
        raise ApiError(422, "invalid_request", f"status 只能是 {', '.join(STATUSES)}", param="status")
    stmt = select(Bill).where(Bill.team_id == team.id)
    if status:
        stmt = stmt.where(Bill.status == status)
    if order_id:
        stmt = stmt.where(Bill.order_id == order_id)
    rows = list(db.scalars(stmt.order_by(Bill.id.desc()).offset(offset).limit(limit + 1)))
    return {"data": [apihooks.bill_json(db, b) for b in rows[:limit]], "has_more": len(rows) > limit}


@router.get("/api/v1/bills/{bill_id}")
def api_get_bill(bill_id: str, db: Session = Depends(get_db), team: Team = Depends(api_team),
                 refresh: bool = False):
    bill = find_bill(db, team, bill_id)
    if refresh and bill.status not in ("paid", "cancelled") and time.time() - _last_refresh.get(bill.id, 0) > 10:
        _last_refresh[bill.id] = time.time()
        sync_payments(db, bill)
        db.refresh(bill)
    services.expire_stale(db, bill)
    return apihooks.bill_json(db, bill)


@router.post("/api/v1/bills/{bill_id}/cancel")
def api_cancel_bill(bill_id: str, request: Request, db: Session = Depends(get_db),
                    team: Team = Depends(api_team)):
    bill = find_bill(db, team, bill_id)
    if bill.status == "paid":
        raise ApiError(409, "bill_paid", "已付款帳單不可取消")
    if bill.status != "cancelled":
        services.cancel_bill(db, bill)
        audit(db, "bill_cancel", f"API 取消帳單「{bill.product_name}」", request=request, actor_label="API",
              team=team, meta={"bill_id": bill.id})
    return apihooks.bill_json(db, bill)


# ── 團隊 API 設定頁 (擁有者) ─────────────────────────────────
def api_page(request: Request, db: Session, user: User, team: Team, role: str, new_key: str = "",
             msg: str = "", err: str = ""):
    deliveries = list(db.scalars(select(WebhookDelivery).where(WebhookDelivery.team_id == team.id)
                                 .order_by(WebhookDelivery.id.desc()).limit(20)))
    ctx = {"user": user, "team": team, "role": role, "teams": user_teams(db, user), "nav": f"team{team.id}",
           "new_key": new_key, "deliveries": deliveries, "events": apihooks.EVENTS,
           "base": get_settings(db)["base_url"].rstrip("/")}
    if msg:
        ctx["flash"] = msg
    if err:
        ctx["error"] = err
    return render(request, db, "team_api.html", ctx)


@router.get("/teams/{team_id}/api", response_class=HTMLResponse)
def team_api(request: Request, team_id: int, db: Session = Depends(get_db), user: User = Depends(require_user)):
    team, role = get_team_for(db, team_id, user, need_owner=True)
    return api_page(request, db, user, team, role)


@router.post("/teams/{team_id}/api/key", response_class=HTMLResponse)
def team_api_key(request: Request, team_id: int, action: str = Form("create"), csrf: str = Form(""),
                 db: Session = Depends(get_db), user: User = Depends(require_user)):
    check_csrf(request, db, csrf)
    team, role = get_team_for(db, team_id, user, need_owner=True)
    if action == "revoke":
        team.api_key_hash, team.api_key_prefix, team.api_key_created_at = "", "", None
        db.commit()
        audit(db, "api_key", "撤銷 API 金鑰", request=request, actor=user, team=team)
        return back(f"/teams/{team.id}/api", msg="API 金鑰已撤銷")
    had = bool(team.api_key_hash)
    key = apihooks.new_api_key(team)
    db.commit()
    audit(db, "api_key", f"{'重新產生' if had else '產生'} API 金鑰 {team.api_key_prefix}…", request=request,
          actor=user, team=team)
    # 直接回傳頁面而不是轉址，金鑰不會出現在網址或瀏覽紀錄
    return api_page(request, db, user, team, role, new_key=key,
                    msg="舊金鑰已立即失效。" if had else "")


@router.post("/teams/{team_id}/api/webhook")
def team_api_webhook(request: Request, team_id: int, url: str = Form(""), csrf: str = Form(""),
                     db: Session = Depends(get_db), user: User = Depends(require_user)):
    check_csrf(request, db, csrf)
    team, _ = get_team_for(db, team_id, user, need_owner=True)
    url = url.strip()
    if not apihooks.valid_notify_url(url):
        return back(f"/teams/{team.id}/api", err="通知網址必須是 https 網址")
    if url != team.api_webhook_url:
        team.api_webhook_url = url
        audit(db, "api_webhook", f"通知網址{'改為 ' + url if url else '已移除'}", request=request, actor=user,
              team=team, commit=False)
    if not team.api_webhook_secret:
        team.api_webhook_secret = apihooks.new_webhook_secret()
    db.commit()
    return back(f"/teams/{team.id}/api", msg="已儲存")


@router.post("/teams/{team_id}/api/webhook/secret")
def team_api_secret(request: Request, team_id: int, csrf: str = Form(""), db: Session = Depends(get_db),
                    user: User = Depends(require_user)):
    check_csrf(request, db, csrf)
    team, _ = get_team_for(db, team_id, user, need_owner=True)
    team.api_webhook_secret = apihooks.new_webhook_secret()
    db.commit()
    audit(db, "api_webhook", "重新產生通知簽章密鑰", request=request, actor=user, team=team)
    return back(f"/teams/{team.id}/api", msg="簽章密鑰已更新，請同步更新接收端")


@router.post("/teams/{team_id}/api/webhook/test")
def team_api_test(request: Request, team_id: int, csrf: str = Form(""), db: Session = Depends(get_db),
                  user: User = Depends(require_user)):
    check_csrf(request, db, csrf)
    team, _ = get_team_for(db, team_id, user, need_owner=True)
    if not team.api_webhook_url or not team.api_webhook_secret:
        return back(f"/teams/{team.id}/api", err="請先設定通知網址")
    apihooks.enqueue(db, team, team.api_webhook_url, "ping", {"team": team.name, "message": "測試通知"})
    audit(db, "api_webhook", "傳送測試通知", request=request, actor=user, team=team)
    return back(f"/teams/{team.id}/api", msg="已送出測試通知，重新整理即可看到結果")


@router.post("/teams/{team_id}/api/deliveries/{delivery_id}/retry")
def team_api_retry(request: Request, team_id: int, delivery_id: int, csrf: str = Form(""),
                   db: Session = Depends(get_db), user: User = Depends(require_user)):
    check_csrf(request, db, csrf)
    team, _ = get_team_for(db, team_id, user, need_owner=True)
    d = db.get(WebhookDelivery, delivery_id)
    if not d or d.team_id != team.id:
        raise HTTPException(404)
    if d.status == "pending":
        return back(f"/teams/{team.id}/api", err="此通知仍在重試中")
    # 同一事件 (相同 event_id 與內容) 再送一次，接收端可用 event_id 去重
    d.status, d.error = "pending", ""
    db.commit()
    apihooks.run_bg(lambda: apihooks.deliver(delivery_id))
    return back(f"/teams/{team.id}/api", msg="已重新送出")


# ── API 文件 (公開) ────────────────────────────────────────
@router.get("/docs/api", response_class=HTMLResponse)
def api_docs(request: Request, db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    base = get_settings(db)["base_url"].rstrip("/") or str(request.base_url).rstrip("/")
    return render(request, db, "docs_api.html", {
        "user": user, "base": base, "layout": "base.html" if user else "_public.html", "nav": "docs",
        "teams": user_teams(db, user) if user else [], "methods": services.ALL_METHODS, "events": apihooks.EVENTS, "retry": apihooks.RETRY_DELAYS,
        "sig_header": apihooks.SIGNATURE_HEADER, "ts_header": apihooks.TIMESTAMP_HEADER,
        "ev_header": apihooks.EVENT_HEADER, "id_header": apihooks.DELIVERY_HEADER,
    })
