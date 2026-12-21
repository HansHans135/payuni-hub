from __future__ import annotations

import logging
import math
import secrets
import threading
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy.orm import Session

from . import okx, payuni
from .db import Bill, Payment, Team, get_settings, now

log = logging.getLogger("payuni-hub")


def payuni_config(db: Session) -> payuni.PayuniConfig:
    s = get_settings(db)
    return payuni.PayuniConfig(
        mer_id=s["payuni_mer_id"], hash_key=s["payuni_hash_key"], hash_iv=s["payuni_hash_iv"],
        sandbox=s["payuni_sandbox"] == "1",
    )


# ── 付款方式與手續費 ─────────────────────────────────────────
# PAYUNi 付款方式 + USDT (OKX)；key -> (顯示名稱, UPP 參數, 是否為信用卡類)
ALL_METHODS: dict[str, tuple[str, dict, bool]] = {**payuni.METHODS, "usdt": ("USDT 虛擬貨幣", {}, False)}


def method_label(pay: Payment) -> str:
    if pay.method == "usdt":
        return f"USDT {okx.chain_label(pay.chain)}" if pay.chain else "USDT"
    return ALL_METHODS.get(pay.method, (pay.method,))[0]


def method_options(team: Team, amount: int) -> list[dict]:
    """回傳團隊啟用的付款方式，含手續費與應付總額。信用卡類一律不加收。"""
    out = []
    for key, (label, _params, is_card) in ALL_METHODS.items():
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
    if not math.isfinite(v) or v <= 0:  # 舊資料可能存了 inf / nan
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
    apply_pay_code(pay, data)
    pay.raw = {**(pay.raw or {}), source: data}

    # 金額檢查：回傳金額必須等於應付金額才算付款；缺少或無法解析的金額一律視為不符
    if new_status == "paid" and prev_status != "paid":
        try:
            got = int(str(data.get("TradeAmt", "")).strip())
        except ValueError:
            got = None
        if got != pay.total:
            log.error("amount mismatch %s: expect %s got %r", mtn, pay.total, data.get("TradeAmt"))
            pay.status = "mismatch"
            new_status = "mismatch"

    if new_status == "failed" and not pay.message:
        pay.message = str(data.get("Status", ""))[:200]
    received = f"收到 {data.get('TradeAmt')}"
    return transition(db, pay, prev_status, new_status, f"統一金流 ({source})", mismatch_detail=received)


def amount_text(pay: Payment) -> str:
    if pay.method == "usdt" and pay.crypto_amount is not None:
        return f"{okx.fmt_micro(pay.crypto_amount)} USDT（≈NT${pay.total:,}）"
    return f"NT${pay.total:,}"


def transition(db: Session, pay: Payment, prev_status: str, new_status: str, actor_label: str,
               mismatch_detail: str = "", meta: dict | None = None) -> Payment:
    """付款狀態改變後的共用處理：寫紀錄、偵測重複/取消後付款、更新帳單、Discord 通知。呼叫前 pay.status 已設定。"""
    bill = pay.bill
    label = method_label(pay)
    meta = {"bill_id": bill.id, "mer_trade_no": pay.mer_trade_no, "trade_no": pay.trade_no,
            **({"tx_id": pay.tx_id} if pay.tx_id else {}), **(meta or {})}
    if new_status != prev_status and new_status in ("issued", "paid", "failed", "mismatch", "cancelled", "expired"):
        from .audit import audit
        detail = {
            "issued": f"{label} 取號成功 {pay.bank_type} {pay.pay_no}".rstrip(),
            "paid": f"{label} 付款成功 {amount_text(pay)}",
            "failed": f"{label} 付款失敗：{pay.message}",
            "mismatch": f"金額不符：應付 {pay.total}，{mismatch_detail}",
            "cancelled": f"{label} 付款取消",
            "expired": f"{label} 交易逾期",
        }[new_status]
        action = {"cancelled": "payment_failed", "expired": "payment_failed"}.get(new_status, f"payment_{new_status}")
        audit(db, action, f"「{bill.product_name}」{detail}", actor_label=actor_label, team=bill.team, meta=meta,
              commit=False)
    just_paid = False
    anomaly = ""
    if new_status == "paid" and prev_status != "paid":
        # 帳單已被其它交易付清 → 重複付款；帳單已取消 → 取消後仍收到款項（已取號的代碼無法撤回）
        if bill.status == "paid":
            anomaly = "duplicate"
        elif bill.status == "cancelled":
            anomaly = "after_cancel"
    if anomaly:
        from .audit import audit
        msg = {"duplicate": "帳單已由其它交易付清，此筆為重複付款",
               "after_cancel": "帳單已取消，仍收到此筆付款"}[anomaly]
        audit(db, "payment_anomaly", f"「{bill.product_name}」{msg}（{pay.mer_trade_no}，{amount_text(pay)}），請確認是否退款",
              actor_label=actor_label, team=bill.team, meta={**meta, "anomaly": anomaly}, commit=False)
    if new_status == "paid" and bill.status != "paid":
        bill.status = "paid"  # 款項已實際入帳，取消的帳單也改為已付款，避免漏帳
        bill.paid_at = now()
        just_paid = True
    elif new_status in ("issued", "pending") and bill.status == "unpaid":
        bill.status = "issued"
    db.commit()

    from . import apihooks
    if anomaly:
        notify_discord(db, bill, pay, anomaly)
        apihooks.notify(db, bill, "bill.anomaly", {"anomaly": anomaly, "trade_no": pay.mer_trade_no})
    elif just_paid:
        notify_discord(db, bill, pay, "paid")
        apihooks.notify(db, bill, "bill.paid", {"trade_no": pay.mer_trade_no})
    elif new_status == "issued" and prev_status != "issued":
        notify_discord(db, bill, pay, "issued")
        apihooks.notify(db, bill, "bill.issued", {"trade_no": pay.mer_trade_no})
    return pay


# ── ATM / 超商代碼 繳費資訊 ─────────────────────────────────
def apply_pay_code(pay: Payment, data: dict) -> None:
    """UPP 回傳 (ReturnURL / NotifyURL) 用 PayNo / BankType / Store / ExpireDate；
    交易查詢 API 用 OffPayNo / OffChannel / OffExpireTime，兩種都要吃。"""
    if pay.payment_type not in ("2", "3") and pay.method not in ("atm", "cvs"):
        return
    is_cvs = pay.payment_type == "3" or (pay.payment_type not in ("2",) and pay.method == "cvs")
    pay_no = data.get("PayNo") or data.get("OffPayNo")
    if pay_no and pay_no != "-":
        pay.pay_no = pay_no[:60]
    channel = data.get("Store") if is_cvs else data.get("BankType")
    channel = channel or data.get("OffChannel")
    if channel and channel != "-":
        if is_cvs:
            pay.store = channel[:30]
        else:
            pay.bank_type = channel[:10]
    expire = data.get("ExpireDate") or data.get("OffExpireTime")
    if expire and expire != "-":
        pay.expire_date = expire[:30]


TW = ZoneInfo("Asia/Taipei")


def expire_at(pay: Payment) -> datetime | None:
    """繳費期限 (台灣時間) 轉成 UTC naive datetime；只有日期時視為當日 23:59:59。"""
    raw = (pay.expire_date or "").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(raw, fmt)
        except ValueError:
            continue
        if fmt == "%Y-%m-%d":
            dt = dt.replace(hour=23, minute=59, second=59)
        return dt.replace(tzinfo=TW).astimezone(timezone.utc).replace(tzinfo=None)
    return None


def expire_stale(db: Session, bill: Bill) -> bool:
    """把已過繳費期限、仍是「待繳費」的代碼標為逾期；沒有其它有效代碼時帳單退回未付款。"""
    changed = False
    current = now()
    for pay in bill.payments:
        if pay.status != "issued":
            continue
        deadline = expire_at(pay)
        if deadline and deadline < current:
            pay.status = "expired"
            changed = True
            from .audit import audit
            label = method_label(pay)
            what = "報價失效" if pay.method == "usdt" else "代碼失效"
            audit(db, "payment_failed", f"「{bill.product_name}」{label} 繳費期限 {pay.expire_date} 已過，{what}",
                  actor_label="系統", team=bill.team,
                  meta={"bill_id": bill.id, "mer_trade_no": pay.mer_trade_no}, commit=False)
    if changed:
        if bill.status == "issued" and not any(p.status == "issued" for p in bill.payments):
            bill.status = "unpaid"
        db.commit()
    return changed


def cancel_bill(db: Session, bill: Bill) -> None:
    """取消帳單並送出 API 通知。呼叫前需確認帳單未付款。"""
    from . import apihooks
    bill.status = "cancelled"
    db.commit()
    apihooks.notify(db, bill, "bill.cancelled")


# ── Discord Webhook ────────────────────────────────────────
COLORS = {"paid": 0x22C55E, "issued": 0x5E6AD2, "created": 0x9CA3AF, "test": 0x5E6AD2,
          "duplicate": 0xEF4444, "after_cancel": 0xEF4444}


def bill_url(db: Session, bill: Bill) -> str:
    base = get_settings(db)["base_url"].rstrip("/")
    return f"{base}/pay/{bill.token}"


def notify_discord(db: Session, bill: Bill, pay: Payment | None, event: str) -> None:
    url = (bill.webhook_url or bill.team.webhook_url or "").strip()
    if not url:
        return
    titles = {"paid": "帳單已付款", "issued": "已取號，等待繳費", "created": "新帳單已建立",
              "duplicate": "⚠️ 重複付款，請確認是否退款", "after_cancel": "⚠️ 已取消的帳單收到付款，請確認是否退款"}
    fields = [
        {"name": "團隊", "value": bill.team.name, "inline": True},
        {"name": "商品", "value": bill.product_name, "inline": True},
        {"name": "金額", "value": f"NT${bill.amount:,}", "inline": True},
    ]
    if pay:
        paid_text = (f"{okx.fmt_micro(pay.crypto_amount)} USDT（≈NT${pay.total:,}，匯率 {pay.rate}）"
                     if pay.method == "usdt" else f"NT${pay.total:,}（手續費 {pay.fee}）")
        fields += [
            {"name": "付款方式", "value": method_label(pay), "inline": True},
            {"name": "實付", "value": paid_text, "inline": True},
            {"name": "訂單編號", "value": pay.mer_trade_no, "inline": True},
        ]
        if pay.tx_id:
            link = okx.tx_url(pay.chain, pay.tx_id)
            fields.append({"name": "TxID", "value": f"[{pay.tx_id[:16]}…]({link})" if link else pay.tx_id,
                           "inline": False})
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
