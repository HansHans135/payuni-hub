from __future__ import annotations

import logging
import math
import secrets
import threading
import time

import httpx
from sqlalchemy.orm import Session

from . import payuni
from .db import Bill, Payment, Team, get_settings, now

log = logging.getLogger("payuni-hub")


def payuni_config(db: Session) -> payuni.PayuniConfig:
    s = get_settings(db)
    return payuni.PayuniConfig(
        mer_id=s["payuni_mer_id"], hash_key=s["payuni_hash_key"], hash_iv=s["payuni_hash_iv"],
        sandbox=s["payuni_sandbox"] == "1",
    )


# ── 付款方式與手續費 ─────────────────────────────────────────
def method_options(team: Team, amount: int) -> list[dict]:
    """回傳團隊啟用的付款方式，含手續費與應付總額。信用卡類一律不加收。"""
    out = []
    for key, (label, _params, is_card) in payuni.METHODS.items():
        conf = (team.methods or {}).get(key) or {}
        if not conf.get("enabled"):
            continue
        fee = 0 if is_card else calc_fee(amount, conf.get("fee_type", "fixed"), conf.get("fee_value", 0))
        out.append({"key": key, "label": label, "is_card": is_card, "fee": fee, "total": amount + fee,
                    "fee_type": conf.get("fee_type", "fixed"), "fee_value": conf.get("fee_value", 0)})
    return out


def calc_fee(amount: int, fee_type: str, value) -> int:
    try:
        v = float(value or 0)
    except (TypeError, ValueError):
        return 0
    if v <= 0:
        return 0
    if fee_type == "percent":
        return int(math.ceil(amount * v / 100))
    return int(math.ceil(v))


def describe_fee(opt: dict) -> str:
    if opt["is_card"] or not opt["fee"]:
        return "免手續費"
    if opt["fee_type"] == "percent":
        return f"+{opt['fee_value']:g}%".replace(".0%", "%")
    return f"+NT${opt['fee']}"


def new_mer_trade_no(bill: Bill) -> str:
    # 長度 <= 25, [A-Za-z0-9_-]
    return f"B{bill.id}T{int(time.time()):x}{secrets.token_hex(2)}"[:25]


# ── 交易結果套用 (Notify / Return / 查詢 共用) ───────────────
def apply_result(db: Session, data: dict, source: str) -> Payment | None:
    mtn = data.get("MerTradeNo")
    if not mtn:
        return None
    pay = db.query(Payment).filter_by(mer_trade_no=mtn).first()
    if not pay:
        log.warning("unknown MerTradeNo %s from %s", mtn, source)
        return None

    prev_status = pay.status
    status = data.get("Status", "")
    trade_status = str(data.get("TradeStatus", ""))
    if trade_status in payuni.TRADE_STATUS:
        new_status = payuni.TRADE_STATUS[trade_status]
    elif status and status not in ("SUCCESS", "UNKNOWN", "UNAPPROVED", "Unapproved"):
        new_status = "failed"
    else:
        new_status = pay.status

    # 已付款不可被覆寫回其它狀態
    if prev_status == "paid":
        new_status = "paid"

    pay.status = new_status
    pay.trade_no = data.get("TradeNo") or pay.trade_no
    pay.payment_type = str(data.get("PaymentType") or pay.payment_type)
    pay.message = (data.get("Message") or pay.message or "")[:200]
    if data.get("PayNo"):
        pay.pay_no = data["PayNo"]
    if data.get("BankType"):
        pay.bank_type = data["BankType"]
    if data.get("ExpireDate"):
        pay.expire_date = data["ExpireDate"]
    pay.raw = {**(pay.raw or {}), source: data}

    # 金額檢查：回傳金額必須等於應付金額才算付款
    if new_status == "paid" and data.get("TradeAmt") and int(data["TradeAmt"]) != pay.total:
        log.error("amount mismatch %s: expect %s got %s", mtn, pay.total, data["TradeAmt"])
        pay.status = "mismatch"
        new_status = "mismatch"

    bill = pay.bill
    just_paid = False
    if new_status == "paid" and bill.status != "paid":
        bill.status = "paid"
        bill.paid_at = now()
        just_paid = True
    elif new_status == "issued" and bill.status == "unpaid":
        bill.status = "issued"
    db.commit()

    if just_paid:
        notify_discord(db, bill, pay, "paid")
    elif new_status == "issued" and prev_status != "issued":
        notify_discord(db, bill, pay, "issued")
    return pay


# ── Discord Webhook ────────────────────────────────────────
COLORS = {"paid": 0x22C55E, "issued": 0x5E6AD2, "created": 0x9CA3AF, "test": 0x5E6AD2}


def bill_url(db: Session, bill: Bill) -> str:
    base = get_settings(db)["base_url"].rstrip("/")
    return f"{base}/pay/{bill.token}"


def notify_discord(db: Session, bill: Bill, pay: Payment | None, event: str) -> None:
    url = (bill.webhook_url or bill.team.webhook_url or "").strip()
    if not url:
        return
    titles = {"paid": "帳單已付款", "issued": "已取號，等待繳費", "created": "新帳單已建立"}
    fields = [
        {"name": "團隊", "value": bill.team.name, "inline": True},
        {"name": "商品", "value": bill.product_name, "inline": True},
        {"name": "金額", "value": f"NT${bill.amount:,}", "inline": True},
    ]
    if pay:
        label = payuni.METHODS.get(pay.method, (pay.method,))[0]
        fields += [
            {"name": "付款方式", "value": label, "inline": True},
            {"name": "實付", "value": f"NT${pay.total:,}（手續費 {pay.fee}）", "inline": True},
            {"name": "訂單編號", "value": pay.mer_trade_no, "inline": True},
        ]
        if event == "issued" and pay.pay_no:
            fields.append({"name": "繳費資訊", "value": f"{pay.bank_type} {pay.pay_no}".strip(), "inline": False})
    payload = {"embeds": [{
        "title": f"{titles.get(event, event)}：{bill.product_name}",
        "url": bill_url(db, bill),
        "color": COLORS.get(event, 0x5E6AD2),
        "fields": fields,
        "timestamp": now().isoformat() + "Z",
    }]}
    send_webhook(url, payload)


def send_webhook(url: str, payload: dict) -> None:
    def _go():
        try:
            httpx.post(url, json=payload, timeout=10)
        except Exception as e:  # noqa: BLE001
            log.warning("discord webhook failed: %s", e)
    threading.Thread(target=_go, daemon=True).start()
