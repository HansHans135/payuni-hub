"""公開付款頁：不需登入即可付款與查看狀態。"""
from __future__ import annotations

import logging
import threading
import time
from collections import deque
from datetime import timedelta

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

import segno

from . import apihooks, okx, payuni, services, usdt
from .audit import audit
from .db import Bill, Payment, get_settings, now
from .deps import flash_url, get_db, render
from .routes_team import sync_payments

router = APIRouter()
log = logging.getLogger("payuni-hub")
_last_sync: dict[str, float] = {}

# ── 付款頁防濫用 ────────────────────────────────────────────
# 付款頁不需登入，沒有限制時任何拿到連結的人都能無限建立付款紀錄 / USDT 報價：
# 資料庫與紀錄膨脹、Discord 與 API 通知洗版，USDT 唯一尾數也會被佔滿 (每個價位每條鏈只有 4,950 個)。
CHECKOUT_WINDOW = timedelta(minutes=10)
CHECKOUT_PER_BILL = 10           # 每張帳單每 10 分鐘最多建立幾筆付款
CHECKOUT_PER_IP = 30             # 每個 IP 每 10 分鐘最多建立幾筆付款 (跨帳單)
USDT_QUOTES_PER_BILL = 10        # 每張帳單在寬限期 (24 小時) 內最多產生幾筆 USDT 報價
TOO_MANY = "操作太頻繁，請稍後再試"
_ip_hits: dict[str, deque] = {}
_ip_lock = threading.Lock()


def ip_allowed(ip: str) -> bool:
    """滑動視窗計數；只在真的要建立付款時呼叫。"""
    cutoff = time.time() - CHECKOUT_WINDOW.total_seconds()
    with _ip_lock:
        if len(_ip_hits) > 10_000:  # 清掉已過期的 IP，避免字典無限成長
            for k in [k for k, q in _ip_hits.items() if not q or q[-1] < cutoff]:
                del _ip_hits[k]
        q = _ip_hits.setdefault(ip, deque())
        while q and q[0] < cutoff:
            q.popleft()
        if len(q) >= CHECKOUT_PER_IP:
            return False
        q.append(time.time())
        return True


def recent_payments(db: Session, bill: Bill, since, method: str | None = None) -> int:
    stmt = select(func.count(Payment.id)).where(Payment.bill_id == bill.id, Payment.created_at > since)
    if method:
        stmt = stmt.where(Payment.method == method)
    return db.scalar(stmt) or 0


def reusable_quote(bill: Bill, chain: str) -> Payment | None:
    """同一張帳單、同一條鏈還在有效期內的報價直接沿用，不重新產生。"""
    current = now()
    return next((p for p in bill.payments if p.method == "usdt" and p.chain == chain and p.status == "issued"
                 and p.quote_expires_at and p.quote_expires_at > current), None)


def get_bill(db: Session, token: str) -> Bill:
    bill = db.query(Bill).filter_by(token=token).first()
    if not bill:
        raise HTTPException(404, "找不到帳單")
    return bill


def available_options(db: Session, bill: Bill) -> tuple[list[dict], list[dict]]:
    """團隊啟用、且金流已設定的付款方式；USDT 另外回傳可用網路。"""
    payuni_ready = services.payuni_config(db).ready
    chains = usdt.enabled_chains(db)
    options = [o for o in services.method_options(bill.team, bill.amount)
               if (chains if o["key"] == "usdt" else payuni_ready)]
    return options, chains


@router.get("/pay/{token}", response_class=HTMLResponse)
def pay_page(request: Request, token: str, db: Session = Depends(get_db)):
    bill = get_bill(db, token)
    services.expire_stale(db, bill)
    options, chains = available_options(db, bill)
    for o in options:
        o["fee_text"] = services.describe_fee(o)
    active = next((p for p in bill.payments
                   if p.status == "issued" or (p.method == "usdt" and p.status == "pending")), None)
    paid = next((p for p in bill.payments if p.status == "paid"), None)
    # 最近一筆 ATM/超商代碼/USDT 報價若已逾期且沒有新的有效代碼，提示付款人重新選擇
    last_code = next((p for p in bill.payments if (p.method in ("atm", "cvs") and p.pay_no) or p.method == "usdt"),
                     None)
    expired = last_code if (last_code and last_code.status == "expired" and not active) else None
    qr = ""
    if active and active.method == "usdt" and active.address:
        qr = segno.make(active.address, error="m").svg_inline(scale=4, border=2, dark="#111", light="#fff")
    return render(request, db, "pay.html", {
        "bill": bill, "options": options, "active": active, "paid": paid, "expired": expired,
        "ready": bool(options), "chains": chains, "qr": qr,
        "memo": ((active.raw or {}).get("quote") or {}).get("memo", "") if active else "",
        "has_payuni": any(o["key"] != "usdt" for o in options),
        "sandbox": get_settings(db)["payuni_sandbox"] == "1",
    })


@router.post("/pay/{token}/checkout", response_class=HTMLResponse)
def checkout(request: Request, token: str, method: str = Form(...), email: str = Form(""), chain: str = Form(""),
             db: Session = Depends(get_db)):
    bill = get_bill(db, token)
    if bill.status in ("paid", "cancelled"):
        return RedirectResponse(f"/pay/{token}", status_code=303)
    options, _chains = available_options(db, bill)
    opt = next((o for o in options if o["key"] == method), None)
    if not opt:
        return RedirectResponse(flash_url(f"/pay/{token}", err="此付款方式目前無法使用"), status_code=303)
    if method == "usdt" and reusable_quote(bill, chain):
        return RedirectResponse(f"/pay/{token}", status_code=303)
    too_many = (recent_payments(db, bill, now() - CHECKOUT_WINDOW) >= CHECKOUT_PER_BILL
                or (method == "usdt" and recent_payments(db, bill, now() - usdt.GRACE, "usdt") >= USDT_QUOTES_PER_BILL))
    if too_many or not ip_allowed(request.client.host if request.client else ""):
        log.warning("checkout rate limited: bill=%s ip=%s", bill.id, request.client.host if request.client else "")
        return RedirectResponse(flash_url(f"/pay/{token}", err=TOO_MANY), status_code=303)

    if method == "usdt":
        try:
            pay = usdt.create_quote(db, bill, opt, chain)
        except okx.OkxError as e:
            return RedirectResponse(flash_url(f"/pay/{token}", err=str(e)), status_code=303)
        audit(db, "checkout", f"付款人以 USDT {okx.chain_label(pay.chain)} 付款「{bill.product_name}」"
              f"NT${pay.total:,}（手續費 {pay.fee}）→ {okx.fmt_micro(pay.crypto_amount)} USDT，"
              f"匯率 {pay.rate}，有效至 {pay.expire_date}",
              request=request, actor_label="付款人", team=bill.team,
              meta={"bill_id": bill.id, "mer_trade_no": pay.mer_trade_no, "chain": pay.chain})
        services.notify_discord(db, bill, pay, "issued")
        apihooks.notify(db, bill, "bill.issued", {"trade_no": pay.mer_trade_no})
        return RedirectResponse(f"/pay/{token}", status_code=303)

    cfg = services.payuni_config(db)
    pay = Payment(bill_id=bill.id, mer_trade_no=services.new_mer_trade_no(bill), method=method,
                  fee=opt["fee"], total=opt["total"])
    db.add(pay)
    db.commit()
    audit(db, "checkout", f"付款人以 {opt['label']} 前往付款「{bill.product_name}」NT${pay.total:,}（手續費 {pay.fee}）",
          request=request, actor_label="付款人", team=bill.team,
          meta={"bill_id": bill.id, "mer_trade_no": pay.mer_trade_no})

    base = get_settings(db)["base_url"].rstrip("/")
    params = dict(payuni.METHODS[method][1])
    if method == "credit_inst":
        params["CreditInst"] = bill.team.inst_periods or "3,6,12"
    fields = {
        "MerTradeNo": pay.mer_trade_no,
        "TradeAmt": pay.total,
        "ProdDesc": f"{bill.team.name}-{bill.product_name}"[:550],
        "ReturnURL": f"{base}/pay/{token}/return",
        "NotifyURL": f"{base}/payuni/notify",
        "BackURL": f"{base}/pay/{token}",
        "UsrMail": email.strip()[:100],
        **params,
    }
    action, form = payuni.build_upp_form(cfg, fields)
    return render(request, db, "redirect.html", {"action": action, "form": form, "bill": bill})


def _handle_payuni_post(db: Session, form: dict, source: str) -> Payment | None:
    cfg = services.payuni_config(db)
    enc, h = form.get("EncryptInfo", ""), form.get("HashInfo", "")
    if not enc or not payuni.verify(enc, h, cfg):
        log.warning("%s: hash verify failed", source)
        return None
    try:
        data = payuni.decrypt(enc, cfg.hash_key, cfg.hash_iv)
    except Exception as e:  # noqa: BLE001
        log.warning("%s: decrypt failed %s", source, e)
        return None
    log.info("%s: %s %s TradeStatus=%s", source, data.get("MerTradeNo"), data.get("Status"), data.get("TradeStatus"))
    return services.apply_result(db, data, source)


@router.post("/payuni/notify")
async def notify(request: Request, db: Session = Depends(get_db)):
    form = dict(await request.form())
    pay = _handle_payuni_post(db, form, "notify")
    return PlainTextResponse("SUCCESS" if pay else "FAIL")


@router.api_route("/pay/{token}/return", methods=["GET", "POST"])
async def payment_return(request: Request, token: str, db: Session = Depends(get_db)):
    bill = get_bill(db, token)
    if request.method == "POST":
        form = dict(await request.form())
        pay = _handle_payuni_post(db, form, "return")
        if pay and pay.bill_id != bill.id:
            log.warning("return token mismatch")
    return RedirectResponse(f"/pay/{token}", status_code=303)


@router.post("/pay/{token}/refresh")
def refresh(token: str, db: Session = Depends(get_db)):
    """付款人手動向統一金流查詢最新狀態 (每張帳單 15 秒限一次)。"""
    bill = get_bill(db, token)
    if time.time() - _last_sync.get(token, 0) > 15:
        _last_sync[token] = time.time()
        sync_payments(db, bill)
    return RedirectResponse(f"/pay/{token}", status_code=303)
