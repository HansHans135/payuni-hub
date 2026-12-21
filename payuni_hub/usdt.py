"""USDT 收款 (OKX)：報價、入帳比對、背景輪詢。

OKX 一般帳戶每條鏈只有固定的收款地址，所有帳單共用，因此以「唯一金額」辨識付款：
台幣總額 ÷ 匯率 無條件進位到 0.01 USDT，再加上 0.0001–0.0099 的尾數，同一條鏈上不與其它報價重複。
"""
from __future__ import annotations

import calendar
import json
import logging
import random
import threading
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import okx, services
from .db import Bill, OkxDeposit, Payment, SessionLocal, User, get_settings, now, set_settings

log = logging.getLogger("payuni-hub")

GRACE = timedelta(hours=24)      # 報價過期後仍接受入帳的寬限期；期間內尾數不重複使用
CLOCK_SKEW = timedelta(minutes=5)
BASE_STEP = 10_000               # 0.01 USDT
TAIL_STEP = 100                  # 0.0001 USDT
POLL_SECONDS = 20
NETWORK_REFRESH_SECONDS = 6 * 3600


def config(db: Session) -> okx.OkxConfig:
    s = get_settings(db)
    return okx.OkxConfig(api_key=s["okx_api_key"], secret=s["okx_secret"], passphrase=s["okx_passphrase"],
                         base_url=s["okx_base_url"] or okx.DEFAULT_BASE)


def selected_chains(db: Session) -> list[str]:
    return [c for c in get_settings(db)["okx_chains"].split(",") if c.strip()]


def networks(db: Session) -> dict[str, dict]:
    raw = get_settings(db)["okx_networks"]
    try:
        data = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def enabled_chains(db: Session) -> list[dict]:
    """付款人可選的鏈：總管理員勾選、OKX 有地址且目前可入金。"""
    if not config(db).ready:
        return []
    nets = networks(db)
    out = []
    for chain in selected_chains(db):
        n = nets.get(chain) or {}
        if n.get("addr") and n.get("can_dep", True):
            out.append({"chain": chain, "label": okx.chain_label(chain), "addr": n["addr"],
                        "memo": n.get("memo", ""), "min_dep": n.get("min_dep", "0")})
    return out


def refresh_networks(db: Session) -> dict[str, dict]:
    """向 OKX 讀取 USDT 各鏈的收款地址與入金狀態，存進設定。"""
    cfg = config(db)
    addrs = okx.deposit_addresses(cfg)
    try:
        info = okx.currency_chains(cfg)
    except okx.OkxError as e:  # 只缺最低入金資訊時仍可運作
        log.warning("okx currencies failed: %s", e)
        info = {}
    merged = {}
    for chain in sorted(set(addrs) | set(info)):
        if not chain.startswith("USDT-"):
            continue
        a, i = addrs.get(chain, {}), info.get(chain, {})
        merged[chain] = {"addr": a.get("addr", ""), "memo": a.get("memo", ""),
                         "can_dep": i.get("can_dep", bool(a)), "min_dep": i.get("min_dep", "0")}
    set_settings(db, {"okx_networks": json.dumps(merged, ensure_ascii=False),
                      "okx_networks_at": now().isoformat(timespec="seconds")})
    return merged


def current_rate(db: Session) -> tuple[Decimal, str]:
    """回傳 (1 USDT = ? TWD, 來源)。OKX 取不到或超出合理範圍時改用手動匯率。"""
    s = get_settings(db)

    def dec(v: str) -> Decimal | None:
        try:
            d = Decimal(str(v).strip())
        except (InvalidOperation, ValueError):
            return None
        return d if d > 0 else None

    lo, hi = dec(s["okx_rate_min"]) or Decimal(0), dec(s["okx_rate_max"]) or Decimal(10 ** 9)
    if s["okx_rate_source"] == "okx":
        try:
            rate = okx.usdt_twd_rate()
            if lo <= rate <= hi:
                return rate, "OKX"
            log.warning("okx rate %s out of range %s-%s", rate, lo, hi)
        except okx.OkxError as e:
            log.warning("%s", e)
    manual = dec(s["okx_manual_rate"])
    if manual:
        return manual, "手動"
    raise okx.OkxError("暫時無法取得匯率")


def quote_minutes(db: Session) -> int:
    try:
        return max(5, min(24 * 60, int(get_settings(db)["okx_quote_minutes"])))
    except ValueError:
        return 30


# ── 報價 ───────────────────────────────────────────────────
_quote_lock = threading.Lock()


def pick_amount(db: Session, chain: str, base: int) -> int:
    """在 base 上加一個同鏈、寬限期內沒被用過的尾數。"""
    cutoff = now() - GRACE
    taken = set(db.scalars(select(Payment.crypto_amount).where(
        Payment.method == "usdt", Payment.chain == chain, Payment.quote_expires_at > cutoff)))
    for step in range(50):
        tails = list(range(1, 100))
        random.shuffle(tails)
        for tail in tails:
            cand = base + step * BASE_STEP + tail * TAIL_STEP
            if cand not in taken:
                return cand
    raise okx.OkxError("同時進行中的 USDT 付款過多，請稍後再試")


def create_quote(db: Session, bill: Bill, opt: dict, chain: str) -> Payment:
    net = next((c for c in enabled_chains(db) if c["chain"] == chain), None)
    if not net:
        raise okx.OkxError("此網路目前無法使用")
    rate, source = current_rate(db)
    base = okx.ceil_micro(Decimal(opt["total"]) / rate, BASE_STEP)
    min_dep = okx.to_micro(net["min_dep"]) or 0
    if base < min_dep:
        raise okx.OkxError(f"金額低於 OKX 在 {net['label']} 的最低入金 {okx.fmt_micro(min_dep)} USDT")
    expires = now() + timedelta(minutes=quote_minutes(db))
    with _quote_lock:
        amount = pick_amount(db, chain, base)
        pay = Payment(
            bill_id=bill.id, mer_trade_no=services.new_mer_trade_no(bill), method="usdt", fee=opt["fee"],
            total=opt["total"], status="issued", chain=chain, address=net["addr"], crypto_amount=amount,
            rate=f"{rate:f}", quote_expires_at=expires,
            expire_date=expires.replace(tzinfo=timezone.utc).astimezone(services.TW).strftime("%Y-%m-%d %H:%M:%S"),
            raw={"quote": {"rate": f"{rate:f}", "source": source, "memo": net["memo"]}},
        )
        db.add(pay)
        if bill.status == "unpaid":
            bill.status = "issued"
        db.commit()
    return pay


# ── 入帳比對 ───────────────────────────────────────────────
_sync_lock = threading.Lock()


def _ms(dt: datetime) -> int:
    return calendar.timegm(dt.timetuple()) * 1000


def _from_ms(ms) -> datetime:
    return datetime.fromtimestamp(int(ms or 0) / 1000, timezone.utc).replace(tzinfo=None)


def open_payments(db: Session) -> list[Payment]:
    """仍可能收到款項的 USDT 報價：待付款、確認中，以及寬限期內已逾期的。"""
    return list(db.scalars(select(Payment).where(
        Payment.method == "usdt", Payment.status.in_(["issued", "pending", "expired"]),
        Payment.quote_expires_at > now() - GRACE)))


def has_open(db: Session, bill: Bill) -> bool:
    cutoff = now() - GRACE
    return any(p.method == "usdt" and p.status in ("issued", "pending", "expired") and p.quote_expires_at
               and p.quote_expires_at > cutoff for p in bill.payments)


def sync(db: Session) -> int:
    """讀取 OKX 入帳紀錄並套用到報價，回傳狀態有變化的筆數。"""
    cfg = config(db)
    if not cfg.ready:
        return 0
    with _sync_lock:
        pays = open_payments(db)
        if not pays:
            return 0
        since = min(p.created_at for p in pays) - CLOCK_SKEW
        rows = okx.deposit_history(cfg, _ms(since))
        return sum(apply_deposit(db, r, pays) for r in rows)


def _match(db: Session, pays: list[Payment], chain: str, amount: int | None, ts: datetime) -> Payment | None:
    if amount is None:
        return None
    for p in pays:
        if (p.chain == chain and p.crypto_amount == amount
                and p.created_at - CLOCK_SKEW <= ts <= p.quote_expires_at + GRACE
                and not db.scalar(select(OkxDeposit.id).where(OkxDeposit.payment_id == p.id))):
            return p
    return None


def apply_deposit(db: Session, row: dict, pays: list[Payment]) -> int:
    dep_id = str(row.get("depId") or "")
    if not dep_id:
        return 0
    dep = db.scalar(select(OkxDeposit).where(OkxDeposit.dep_id == dep_id))
    is_new = dep is None
    if is_new:
        dep = OkxDeposit(dep_id=dep_id, chain=row.get("chain", ""), amount=okx.to_micro(row.get("amt")) or 0,
                         from_addr=str(row.get("from") or "")[:120], to_addr=str(row.get("to") or "")[:120],
                         ts=_from_ms(row.get("ts")))
        db.add(dep)
    dep.state = str(row.get("state", ""))
    dep.tx_id = str(row.get("txId") or dep.tx_id or "")[:120]
    dep.raw = row
    if dep.payment_id is None and not dep.ignored:
        pay = _match(db, pays, dep.chain, okx.to_micro(row.get("amt")), dep.ts)
        if pay:
            dep.payment = pay
        elif is_new:
            from .audit import audit
            audit(db, "usdt_unmatched",
                  f"收到無法配對的 USDT 入帳 {okx.fmt_micro(dep.amount)} USDT（{okx.chain_label(dep.chain)}），"
                  f"請到「USDT 收款」手動處理", actor_label="OKX 入帳",
                  meta={"dep_id": dep_id, "tx_id": dep.tx_id, "chain": dep.chain}, commit=False)
    db.commit()
    if dep.payment is None:
        return 1 if is_new else 0
    return apply_to_payment(db, dep.payment, dep, "OKX 入帳")


def apply_to_payment(db: Session, pay: Payment, dep: OkxDeposit, actor_label: str) -> int:
    prev = pay.status
    if dep.state == okx.DEP_SUCCESS:
        new = "paid"
    elif dep.state in okx.DEP_PENDING or dep.state in okx.DEP_HELD:
        new = "pending"
        pay.message = (okx.DEP_PENDING.get(dep.state) or okx.DEP_HELD[dep.state])[:200]
    else:
        new = prev
    if prev == "paid":
        new = "paid"
    pay.tx_id = dep.tx_id or pay.tx_id
    if new == prev:
        db.commit()
        return 0
    if new == "paid":
        pay.message = ""
    pay.status = new
    pay.raw = {**(pay.raw or {}), "okx": dep.raw}
    services.transition(db, pay, prev, new, actor_label, meta={"dep_id": dep.dep_id})
    return 1


def assign_deposit(db: Session, dep: OkxDeposit, bill: Bill, user: User) -> Payment:
    """總管理員把未配對的入帳指定給帳單 (例如付款人被扣了提領手續費)。"""
    pay = Payment(
        bill_id=bill.id, mer_trade_no=services.new_mer_trade_no(bill), method="usdt", fee=0, total=bill.amount,
        status="issued", chain=dep.chain, address=dep.to_addr, crypto_amount=dep.amount, quote_expires_at=now(),
        message="總管理員手動配對", raw={"manual": {"by": user.username, "dep_id": dep.dep_id}},
    )
    db.add(pay)
    db.flush()
    dep.payment = pay
    dep.ignored = False
    db.commit()
    apply_to_payment(db, pay, dep, f"{user.username}（手動配對）")
    return pay


# ── 背景輪詢 ───────────────────────────────────────────────
_stop: threading.Event | None = None


def start_poller() -> None:
    global _stop
    if _stop is not None and not _stop.is_set():
        return
    stop = _stop = threading.Event()

    def loop():
        import time
        last_net = time.time()
        last_err = ""
        while not stop.wait(POLL_SECONDS):
            try:
                with SessionLocal() as db:
                    if not config(db).ready:
                        continue
                    sync(db)
                    if time.time() - last_net > NETWORK_REFRESH_SECONDS:
                        last_net = time.time()
                        refresh_networks(db)
                last_err = ""
            except okx.OkxError as e:  # 金鑰錯誤、網路中斷等：同樣的錯誤只記一次
                if str(e) != last_err:
                    log.warning("usdt poller: %s", e)
                last_err = str(e)
            except Exception:  # noqa: BLE001
                log.exception("usdt poller failed")

    threading.Thread(target=loop, name="usdt-poller", daemon=True).start()


def stop_poller() -> None:
    if _stop is not None:
        _stop.set()
