"""PAYUNi 統一金流 — 加解密與 API 呼叫。

規格：https://docs.payuni.com.tw/web/#/7/29 (加解密)、#/7/34 (UPP 2.0)、#/7/164 (交易查詢)
"""
from __future__ import annotations

import base64
import hashlib
import time
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlencode

import httpx
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

VERSION = "2.0"

UPP_URL = {
    True: "https://sandbox-api.payuni.com.tw/api/upp",
    False: "https://api.payuni.com.tw/api/upp",
}
QUERY_URL = {
    True: "https://sandbox-api.payuni.com.tw/api/trade/query",
    False: "https://api.payuni.com.tw/api/trade/query",
}


@dataclass
class PayuniConfig:
    mer_id: str
    hash_key: str
    hash_iv: str
    sandbox: bool = True

    @property
    def ready(self) -> bool:
        return bool(self.mer_id and len(self.hash_key.strip()) == 32 and len(self.hash_iv.strip()) == 16)


def encrypt(data: dict, key: str, iv: str) -> str:
    """等同 PHP: bin2hex(openssl_encrypt(http_build_query($data), aes-256-gcm) . ':::' . base64($tag))"""
    plain = urlencode({k: v for k, v in data.items() if v is not None and v != ""}).encode()
    out = AESGCM(key.strip().encode()).encrypt(iv.strip().encode(), plain, None)
    cipher, tag = out[:-16], out[-16:]
    return (base64.b64encode(cipher) + b":::" + base64.b64encode(tag)).hex()


def decrypt(encrypt_str: str, key: str, iv: str) -> dict:
    raw = bytes.fromhex(encrypt_str.strip())
    cipher_b64, tag_b64 = raw.split(b":::", 1)
    plain = AESGCM(key.strip().encode()).decrypt(
        iv.strip().encode(), base64.b64decode(cipher_b64) + base64.b64decode(tag_b64), None
    )
    return dict(parse_qsl(plain.decode(), keep_blank_values=True))


def decrypt_nested(encrypt_str: str, key: str, iv: str) -> dict:
    """查詢 API 回傳 Result[0][TradeNo]=... 這類 PHP 陣列格式，攤成巢狀 dict。"""
    flat = decrypt(encrypt_str, key, iv)
    out: dict = {}
    for k, v in flat.items():
        if "[" not in k:
            out[k] = v
            continue
        head, rest = k.split("[", 1)
        parts = [head] + [p.rstrip("]") for p in rest.split("[")]
        node = out
        for p in parts[:-1]:
            node = node.setdefault(p, {})
        node[parts[-1]] = v
    return out


def hash_info(encrypt_str: str, key: str, iv: str) -> str:
    return hashlib.sha256(f"{key.strip()}{encrypt_str}{iv.strip()}".encode()).hexdigest().upper()


def verify(encrypt_str: str, hash_str: str, cfg: PayuniConfig) -> bool:
    return hash_info(encrypt_str, cfg.hash_key, cfg.hash_iv) == (hash_str or "").upper()


def build_upp_form(cfg: PayuniConfig, fields: dict) -> tuple[str, dict]:
    """回傳 (action_url, form_fields)，前端以 Form Post 自動送出。"""
    data = {"MerID": cfg.mer_id, "Timestamp": int(time.time()), **fields}
    enc = encrypt(data, cfg.hash_key, cfg.hash_iv)
    return UPP_URL[cfg.sandbox], {
        "MerID": cfg.mer_id,
        "Version": VERSION,
        "EncryptInfo": enc,
        "HashInfo": hash_info(enc, cfg.hash_key, cfg.hash_iv),
    }


def query_trade(cfg: PayuniConfig, mer_trade_no: str) -> dict | None:
    """單筆交易查詢，回傳 Result 中第一筆；查無或失敗回傳 None。"""
    data = {"MerID": cfg.mer_id, "MerTradeNo": mer_trade_no, "Timestamp": int(time.time())}
    enc = encrypt(data, cfg.hash_key, cfg.hash_iv)
    resp = httpx.post(
        QUERY_URL[cfg.sandbox],
        data={"MerID": cfg.mer_id, "Version": VERSION, "EncryptInfo": enc,
              "HashInfo": hash_info(enc, cfg.hash_key, cfg.hash_iv)},
        headers={"User-Agent": "payuni"},
        timeout=15,
    )
    body = resp.json()
    if body.get("Status") != "SUCCESS" or not body.get("EncryptInfo"):
        return None
    if not verify(body["EncryptInfo"], body.get("HashInfo", ""), cfg):
        return None
    result = decrypt_nested(body["EncryptInfo"], cfg.hash_key, cfg.hash_iv).get("Result") or {}
    if isinstance(result, dict) and result:
        first = result.get("0") or next(iter(result.values()))
        return first if isinstance(first, dict) else None
    return None


# ── 付款方式 ───────────────────────────────────────────────
# key -> (顯示名稱, UPP 參數, 是否為信用卡類 (不可加收手續費))
METHODS: dict[str, tuple[str, dict, bool]] = {
    "credit": ("信用卡一次付清", {"Credit": 1}, True),
    "credit_inst": ("信用卡分期", {"CreditInst": "3,6,12"}, True),
    "unionpay": ("銀聯卡", {"CreditUnionPay": 1}, True),
    "applepay": ("Apple Pay", {"ApplePay": 1}, True),
    "googlepay": ("Google Pay", {"GooglePay": 1}, True),
    "samsungpay": ("Samsung Pay", {"SamsungPay": 1}, True),
    "atm": ("ATM 轉帳", {"ATM": 1}, False),
    "cvs": ("超商代碼", {"CVS": 1}, False),
    "linepay": ("LINE Pay", {"LinePay": 1}, False),
    "jkopay": ("街口支付", {"JKoPay": 1}, False),
    "icash": ("icash Pay", {"ICash": 1}, False),
    "aftee": ("AFTEE 先享後付", {"Aftee": 1}, False),
}

# 付款方式圖示在 static/pay-icons/{key}.svg；以下為只有字標的官方 logo，付款頁會加白底卡片
LOGO_TILED = frozenset({"samsungpay", "linepay", "jkopay", "icash", "aftee"})

PAYMENT_TYPE = {
    "1": "信用卡", "2": "ATM 轉帳", "3": "超商代碼", "5": "超商取貨付款", "6": "icash Pay",
    "7": "AFTEE", "9": "LINE Pay", "10": "宅配到付", "11": "街口支付", "13": "分期趣",
}

# TradeStatus -> 內部狀態
TRADE_STATUS = {
    "0": "issued",     # 取號成功 (ATM/CVS 等待繳費)
    "1": "paid",
    "2": "failed",
    "3": "cancelled",
    "4": "expired",
    "8": "pending",
    "9": "pending",
}
