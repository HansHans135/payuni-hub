"""OKX API v5 — 收款地址、入帳紀錄、USDT/TWD 匯率。

規格：https://www.okx.com/docs-v5/en/#funding-account-rest-api
API Key 只需要「讀取」權限，建議綁定伺服器 IP。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from urllib.parse import urlencode

import httpx

DEFAULT_BASE = "https://www.okx.com"
MICRO = 10 ** 6  # USDT 金額一律以整數「百萬分之一 USDT」保存，避免浮點誤差

# 常用 USDT 鏈：OKX chain 名稱 -> (顯示名稱, 交易瀏覽器網址 {tx})
CHAINS: dict[str, tuple[str, str]] = {
    "USDT-TRC20": ("TRON (TRC20)", "https://tronscan.org/#/transaction/{tx}"),
    "USDT-ERC20": ("Ethereum (ERC20)", "https://etherscan.io/tx/{tx}"),
    "USDT-Polygon": ("Polygon", "https://polygonscan.com/tx/{tx}"),
    "USDT-Arbitrum One": ("Arbitrum One", "https://arbiscan.io/tx/{tx}"),
    "USDT-Optimism": ("Optimism", "https://optimistic.etherscan.io/tx/{tx}"),
    "USDT-Avalanche C-Chain": ("Avalanche C-Chain", "https://snowtrace.io/tx/{tx}"),
    "USDT-Solana": ("Solana", "https://solscan.io/tx/{tx}"),
    "USDT-The Open Network (TON)": ("TON", "https://tonviewer.com/transaction/{tx}"),
    "USDT-X Layer": ("X Layer", "https://www.oklink.com/xlayer/tx/{tx}"),
}
DEFAULT_CHAINS = "USDT-TRC20,USDT-ERC20,USDT-Polygon"

# deposit-history 的 state
DEP_SUCCESS = "2"
DEP_PENDING = {"0": "等待區塊確認", "1": "已入帳，等待確認", "8": "OKX 暫停入金，延後入帳"}
DEP_HELD = {"11": "命中地址黑名單", "12": "帳戶或入金被凍結", "13": "子帳戶入金攔截", "14": "KYC 限制"}


class OkxError(Exception):
    pass


@dataclass
class OkxConfig:
    api_key: str
    secret: str
    passphrase: str
    base_url: str = DEFAULT_BASE

    @property
    def ready(self) -> bool:
        return bool(self.api_key.strip() and self.secret.strip() and self.passphrase.strip())


def chain_label(chain: str) -> str:
    return CHAINS.get(chain, (chain.removeprefix("USDT-"),))[0]


def tx_url(chain: str, tx_id: str) -> str:
    # "USDT-X Layer (USDT0)" 這類變體沿用同一條鏈的瀏覽器
    tpl = (CHAINS.get(chain) or CHAINS.get(chain.split(" (")[0]) or (None, ""))[1]
    return tpl.format(tx=tx_id) if tpl and tx_id else ""


def to_micro(amount) -> int | None:
    """'30.6137' -> 30613700；無法精確表示到 6 位小數時回傳 None。"""
    try:
        d = Decimal(str(amount).strip()) * MICRO
    except (InvalidOperation, ValueError):
        return None
    if d != d.to_integral_value() or d < 0:
        return None
    return int(d)


def fmt_micro(micro: int | None) -> str:
    """30613700 -> '30.6137'，至少顯示兩位小數。"""
    if micro is None:
        return ""
    s = f"{Decimal(micro) / MICRO:.6f}".rstrip("0")
    whole, _, frac = s.partition(".")
    return f"{whole}.{frac.ljust(2, '0')}"


def ceil_micro(value: Decimal, step: int) -> int:
    """把 USDT 數量轉成 micro 並無條件進位到 step 的倍數。"""
    units = (value * MICRO / step).to_integral_value(rounding=ROUND_CEILING)
    return int(units) * step


# ── 簽章與請求 ─────────────────────────────────────────────
def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def sign(secret: str, ts: str, method: str, path: str, body: str = "") -> str:
    mac = hmac.new(secret.encode(), f"{ts}{method}{path}{body}".encode(), hashlib.sha256)
    return base64.b64encode(mac.digest()).decode()


def _get(cfg: OkxConfig, path: str, params: dict | None = None) -> list[dict]:
    q = {k: v for k, v in (params or {}).items() if v not in (None, "")}
    full = path + ("?" + urlencode(q) if q else "")
    ts = _timestamp()
    headers = {
        "OK-ACCESS-KEY": cfg.api_key.strip(),
        "OK-ACCESS-SIGN": sign(cfg.secret.strip(), ts, "GET", full),
        "OK-ACCESS-TIMESTAMP": ts,
        "OK-ACCESS-PASSPHRASE": cfg.passphrase.strip(),
        "Content-Type": "application/json",
    }
    try:
        resp = httpx.get((cfg.base_url or DEFAULT_BASE).rstrip("/") + full, headers=headers, timeout=15)
        body = resp.json()
    except Exception as e:  # noqa: BLE001
        raise OkxError(f"連線失敗：{type(e).__name__}") from e
    if str(body.get("code")) != "0":
        raise OkxError(f"OKX {body.get('code')}: {body.get('msg') or resp.status_code}")
    return body.get("data") or []


def deposit_addresses(cfg: OkxConfig, ccy: str = "USDT") -> dict[str, dict]:
    """每條鏈挑一個地址；有多個時優先 selected。
    入金帳戶 to=6 (資金) 或 18 (交易) 都接受：入帳紀錄兩者都查得到，依使用者在 OKX 的設定而定。"""
    out: dict[str, dict] = {}
    for row in _get(cfg, "/api/v5/asset/deposit-address", {"ccy": ccy}):
        chain = row.get("chain", "")
        if not chain or not row.get("addr"):
            continue
        if chain not in out or (row.get("selected") and not out[chain].get("selected")):
            out[chain] = {"addr": row["addr"], "selected": bool(row.get("selected")),
                          "memo": row.get("memo") or row.get("tag") or ""}
    return out


def currency_chains(cfg: OkxConfig, ccy: str = "USDT") -> dict[str, dict]:
    """各鏈是否可入金、最低入金額。"""
    out = {}
    for row in _get(cfg, "/api/v5/asset/currencies", {"ccy": ccy}):
        chain = row.get("chain", "")
        if chain:
            out[chain] = {"can_dep": bool(row.get("canDep")), "min_dep": row.get("minDep") or "0"}
    return out


def deposit_history(cfg: OkxConfig, since_ms: int, ccy: str = "USDT", max_pages: int = 10) -> list[dict]:
    """since_ms 之後的入帳紀錄 (由舊到新)。OKX 每頁最多 100 筆，由新到舊，用 after 往回翻。"""
    rows: list[dict] = []
    after = None
    for _ in range(max_pages):
        page = _get(cfg, "/api/v5/asset/deposit-history", {"ccy": ccy, "limit": 100, "after": after})
        rows.extend(r for r in page if int(r.get("ts") or 0) >= since_ms)
        if len(page) < 100:
            break
        oldest = min(int(r.get("ts") or 0) for r in page)
        if oldest < since_ms:
            break
        after = oldest
    rows.sort(key=lambda r: int(r.get("ts") or 0))
    return rows


# ── 匯率 ───────────────────────────────────────────────────
# OKX 官方 v5 沒有台幣報價，以下兩個是 okx.com 網站使用的公開端點 (非官方文件)：
#  1. 閃兌參考價 (okx.com/convert/usdt-to-twd 顯示的價格)，每分鐘一筆、帶時間戳 → 主要來源
#  2. 快捷買賣「賣出 USDT 換台幣」報價 → 備援
CONVERT_URL = "https://www.okx.com/priapi/v3/growth/convert/currency-pair-market-movement"
QUOTE_URL = "https://www.okx.com/v3/c2c/otc-ticker/quotedPrice"
RATE_MAX_AGE_MS = 15 * 60 * 1000
_rate_cache: dict[str, tuple[float, Decimal]] = {}
RATE_CACHE_SECONDS = 60


def _fetch_json(url: str, params: dict) -> dict:
    resp = httpx.get(url, params=params, headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
    return json.loads(resp.text, parse_float=Decimal)  # 保留價格精度


def _convert_rate() -> Decimal:
    body = _fetch_json(CONVERT_URL, {"baseCurrency": "USDT", "quoteCurrency": "TWD", "bar": "1m", "limit": 1})
    points = (body.get("data") or {}).get("datapointList") or []
    latest = max(points, key=lambda p: int(p.get("timestamp") or 0))
    if time.time() * 1000 - int(latest["timestamp"]) > RATE_MAX_AGE_MS:
        raise OkxError("OKX 閃兌報價過舊")
    return Decimal(str(latest["price"]))


def _quoted_rate() -> Decimal:
    body = _fetch_json(QUOTE_URL, {"side": "sell", "quoteCurrency": "TWD", "baseCurrency": "USDT"})
    return Decimal(str(body["data"][0]["price"]))


def usdt_twd_rate(force: bool = False) -> Decimal:
    """1 USDT = ? TWD，快取 60 秒。"""
    hit = _rate_cache.get("TWD")
    if hit and not force and time.time() - hit[0] < RATE_CACHE_SECONDS:
        return hit[1]
    errors = []
    for fetch in (_convert_rate, _quoted_rate):
        try:
            price = fetch()
        except Exception as e:  # noqa: BLE001
            errors.append(f"{fetch.__name__}: {type(e).__name__}")
            continue
        if price > 0:
            price = price.quantize(Decimal("0.0001"))
            _rate_cache["TWD"] = (time.time(), price)
            return price
    raise OkxError("無法取得 OKX 匯率（" + "；".join(errors) + "）")
