"""對外 API 共用：金鑰、帳單 JSON、狀態通知 (HMAC-SHA256 簽章的 HTTP Webhook)。"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import secrets
import socket
import threading
import time
from datetime import datetime
from typing import Callable
from urllib.parse import urlsplit, urlunsplit

import httpx
from sqlalchemy.orm import Session

from . import okx
from .db import Bill, Payment, SessionLocal, Team, WebhookDelivery, get_settings, now

log = logging.getLogger("payuni-hub.api")

KEY_PREFIX = "phk_"
SIGNATURE_HEADER = "X-Hub-Signature"
TIMESTAMP_HEADER = "X-Hub-Timestamp"
EVENT_HEADER = "X-Hub-Event"
DELIVERY_HEADER = "X-Hub-Delivery"
# 第一次立即送；失敗後依序等待再重送 (秒)
RETRY_DELAYS = (10, 60, 300, 1800)
TIMEOUT = 10
EVENTS = {
    "bill.issued": "已取號 / 產生報價，等待付款人繳費",
    "bill.paid": "帳單已付款（金額已驗證）",
    "bill.cancelled": "帳單已取消",
    "bill.anomaly": "異常入帳：重複付款或取消後付款，需人工確認是否退款",
    "ping": "測試通知（在 API 設定頁按「傳送測試通知」）",
}


# ── 金鑰 ──────────────────────────────────────────────────
def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def new_api_key(team: Team) -> str:
    key = KEY_PREFIX + secrets.token_urlsafe(32)
    team.api_key_hash = hash_key(key)
    team.api_key_prefix = key[:12]
    team.api_key_created_at = now()
    return key


def new_webhook_secret() -> str:
    return "whsec_" + secrets.token_urlsafe(32)


def team_for_key(db: Session, key: str) -> Team | None:
    if not key.startswith(KEY_PREFIX) or len(key) < 20:
        return None
    digest = hash_key(key)
    team = db.query(Team).filter(Team.api_key_hash == digest).first()
    # 比對用 compare_digest，避免時間差攻擊
    if team and hmac.compare_digest(team.api_key_hash, digest):
        return team
    return None


# ── 簽章 ──────────────────────────────────────────────────
def sign(secret: str, timestamp: str, body: str) -> str:
    """簽章 = HMAC-SHA256(secret, f"{timestamp}.{body}")，十六進位小寫。"""
    mac = hmac.new(secret.encode(), f"{timestamp}.{body}".encode(), hashlib.sha256).hexdigest()
    return f"sha256={mac}"


def verify(secret: str, timestamp: str, body: str, signature: str, tolerance: int = 300) -> bool:
    """接收端驗證範例 (也給測試用)。"""
    try:
        if abs(time.time() - int(timestamp)) > tolerance:
            return False
    except ValueError:
        return False
    return hmac.compare_digest(sign(secret, timestamp, body), signature)


# ── 網址檢查 ───────────────────────────────────────────────
def valid_notify_url(url: str) -> bool:
    url = (url or "").strip()
    if not url:
        return True
    if len(url) > 300:
        return False
    parts = urlsplit(url)
    return parts.scheme == "https" and bool(parts.hostname) and not parts.username and not parts.password


def public_ip(host: str) -> str | None:
    """解析主機並回傳一個可連線的公開 IP；任一解析結果是內網 / 本機位址就回傳 None (SSRF 防護)。"""
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError:
        return None
    ips = []
    for info in infos:
        ip = ipaddress.ip_address(str(info[4][0]).split("%", 1)[0])
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if not ip.is_global or ip.is_multicast:
            return None
        ips.append(ip)
    return str(ips[0]) if ips else None


def is_public_host(host: str) -> bool:
    return public_ip(host) is not None


def pinned_url(url: str, ip: str) -> str:
    """把網址的主機換成已檢查過的 IP，連線時就不會再查一次 DNS (避免 DNS rebinding 繞過檢查)。"""
    parts = urlsplit(url)
    netloc = f"[{ip}]" if ":" in ip else ip
    if parts.port:
        netloc += f":{parts.port}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, ""))


def post_pinned(url: str, content: bytes, headers: dict, host: str, ip: str) -> httpx.Response:
    """連到固定的 IP，但 Host 與 TLS SNI / 憑證驗證仍用原本的主機名稱。每次用新的連線，不共用連線池。"""
    parts = urlsplit(url)
    host_header = host + (f":{parts.port}" if parts.port else "")
    with httpx.Client(timeout=TIMEOUT, follow_redirects=False, trust_env=False) as client:
        return client.post(pinned_url(url, ip), content=content, headers={**headers, "Host": host_header},
                           extensions={"sni_hostname": host})


# ── 帳單 JSON ──────────────────────────────────────────────
def iso(d: datetime | None) -> str | None:
    return d.replace(microsecond=0).isoformat() + "Z" if d else None


def payment_json(p: Payment) -> dict:
    from .services import method_label
    out = {
        "trade_no": p.mer_trade_no,
        "method": p.method,
        "method_label": method_label(p),
        "status": p.status,
        "fee": p.fee,
        "total": p.total,
        "payuni_trade_no": p.trade_no or None,
        "message": p.message or None,
        "created_at": iso(p.created_at),
        "updated_at": iso(p.updated_at),
    }
    if p.method in ("atm", "cvs") or p.pay_no:
        out["pay_code"] = {"pay_no": p.pay_no or None, "bank_type": p.bank_type or None,
                           "store": p.store or None, "expire_date": p.expire_date or None}
    if p.method == "usdt":
        out["usdt"] = {"chain": p.chain or None, "address": p.address or None,
                       "amount": okx.fmt_micro(p.crypto_amount) if p.crypto_amount is not None else None,
                       "rate": p.rate or None, "expire_date": p.expire_date or None, "tx_id": p.tx_id or None}
    return out


def bill_json(db: Session, bill: Bill) -> dict:
    base = get_settings(db)["base_url"].rstrip("/")
    return {
        "id": bill.token,
        "order_id": bill.order_id or None,
        "product_name": bill.product_name,
        "amount": bill.amount,
        "currency": "TWD",
        "status": bill.status,
        "note": bill.note or "",
        "metadata": bill.extra or {},
        "pay_url": f"{base}/pay/{bill.token}",
        "source": bill.source or "web",
        "paid_at": iso(bill.paid_at),
        "created_at": iso(bill.created_at),
        "payments": [payment_json(p) for p in bill.payments],
    }


# ── 送出通知 ───────────────────────────────────────────────
def run_bg(fn: Callable[[], None]) -> None:
    threading.Thread(target=fn, daemon=True).start()


def target_url(bill: Bill) -> str:
    return (bill.notify_url or bill.team.api_webhook_url or "").strip()


def notify(db: Session, bill: Bill, event: str, extra: dict | None = None) -> WebhookDelivery | None:
    """帳單狀態改變時呼叫；團隊 (或帳單) 有設定通知網址才送。"""
    url = target_url(bill)
    if not url or not bill.team.api_webhook_secret:
        return None
    db.refresh(bill)
    data = {"bill": bill_json(db, bill), **(extra or {})}
    return enqueue(db, bill.team, url, event, data, bill)


def enqueue(db: Session, team: Team, url: str, event: str, data: dict, bill: Bill | None = None) -> WebhookDelivery:
    event_id = "evt_" + secrets.token_hex(12)
    body = json.dumps({"id": event_id, "type": event, "created_at": iso(now()), "data": data},
                      ensure_ascii=False, separators=(",", ":"))
    d = WebhookDelivery(event_id=event_id, team_id=team.id, bill_id=bill.id if bill else None, event=event,
                        url=url, body=body)
    db.add(d)
    db.commit()
    delivery_id = d.id
    run_bg(lambda: deliver(delivery_id))
    return d


def deliver(delivery_id: int) -> None:
    """背景執行：送出並依 RETRY_DELAYS 重試。每次嘗試都用新的時間戳記重新簽章。"""
    for i in range(len(RETRY_DELAYS) + 1):
        with SessionLocal() as db:
            d = db.get(WebhookDelivery, delivery_id)
            if d is None or d.status == "ok":
                return
            team = db.get(Team, d.team_id)
            if team is None:
                return
            ok, code, err = attempt(team.api_webhook_secret, d)
            d.attempts += 1
            d.response_code, d.error = code, err[:300]
            final = ok or i == len(RETRY_DELAYS)
            d.status = "ok" if ok else ("failed" if final else "pending")
            db.commit()
            if final and not ok:
                from .audit import audit
                audit(db, "api_webhook_failed",
                      f"{d.event} 通知送出失敗（{d.attempts} 次）：{err or code}", actor_label="系統", team=team,
                      meta={"event_id": d.event_id, "bill_id": d.bill_id, "url": d.url})
            if final:
                return
        time.sleep(RETRY_DELAYS[i])


def attempt(secret: str, d: WebhookDelivery) -> tuple[bool, int | None, str]:
    host = urlsplit(d.url).hostname or ""
    ip = public_ip(host)
    if not ip:
        return False, None, "目標主機不是公開網路位址"
    ts = str(int(time.time()))
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "User-Agent": "PAYUNi-Hub-Webhook/1",
        EVENT_HEADER: d.event,
        DELIVERY_HEADER: d.event_id,
        TIMESTAMP_HEADER: ts,
        SIGNATURE_HEADER: sign(secret, ts, d.body),
    }
    try:
        r = post_pinned(d.url, d.body.encode(), headers, host, ip)
    except Exception as e:  # noqa: BLE001
        log.warning("api webhook %s failed: %s", d.event_id, e)
        return False, None, type(e).__name__
    if 200 <= r.status_code < 300:
        return True, r.status_code, ""
    return False, r.status_code, f"HTTP {r.status_code}"
