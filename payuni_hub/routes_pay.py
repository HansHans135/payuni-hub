"""公開付款頁：不需登入即可付款與查看狀態。"""
from __future__ import annotations

import logging
import time

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from sqlalchemy.orm import Session

from . import payuni, services
from .audit import audit
from .db import Bill, Payment, get_settings
from .deps import get_db, render
from .routes_team import sync_payments

router = APIRouter()
log = logging.getLogger("payuni-hub")
_last_sync: dict[str, float] = {}


def get_bill(db: Session, token: str) -> Bill:
    bill = db.query(Bill).filter_by(token=token).first()
    if not bill:
        raise HTTPException(404, "找不到帳單")
    return bill


@router.get("/pay/{token}", response_class=HTMLResponse)
def pay_page(request: Request, token: str, db: Session = Depends(get_db)):
    bill = get_bill(db, token)
    services.expire_stale(db, bill)
    options = services.method_options(bill.team, bill.amount)
    for o in options:
        o["fee_text"] = services.describe_fee(o)
    active = next((p for p in bill.payments if p.status == "issued"), None)
    paid = next((p for p in bill.payments if p.status == "paid"), None)
    # 最近一筆 ATM/超商代碼若已逾期且沒有新的有效代碼，提示付款人重新選擇
    last_code = next((p for p in bill.payments if p.method in ("atm", "cvs") and p.pay_no), None)
    expired = last_code if (last_code and last_code.status == "expired" and not active) else None
    return render(request, db, "pay.html", {
        "bill": bill, "options": options, "active": active, "paid": paid, "expired": expired,
        "ready": services.payuni_config(db).ready,
        "sandbox": get_settings(db)["payuni_sandbox"] == "1",
    })


@router.post("/pay/{token}/checkout", response_class=HTMLResponse)
def checkout(request: Request, token: str, method: str = Form(...), email: str = Form(""),
             db: Session = Depends(get_db)):
    bill = get_bill(db, token)
    if bill.status in ("paid", "cancelled"):
        return RedirectResponse(f"/pay/{token}", status_code=303)
    opt = next((o for o in services.method_options(bill.team, bill.amount) if o["key"] == method), None)
    cfg = services.payuni_config(db)
    if not opt or not cfg.ready:
        return RedirectResponse(f"/pay/{token}?err=此付款方式目前無法使用", status_code=303)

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
