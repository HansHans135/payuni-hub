"""平台紀錄寫入。"""
from __future__ import annotations

import logging

from fastapi import Request
from sqlalchemy.orm import Session

from .db import AuditLog, Team, User

log = logging.getLogger("payuni-hub.audit")

# action -> (顯示名稱, 等級)  等級用於前端著色：info / ok / warn / bad
ACTIONS: dict[str, tuple[str, str]] = {
    # system
    "setup": ("初始設定", "info"),
    "login": ("登入", "ok"),
    "login_denied": ("拒絕登入", "warn"),
    "login_failed": ("登入失敗", "bad"),
    "logout": ("登出", "info"),
    "settings_update": ("系統設定變更", "info"),
    "user_add": ("新增使用者", "info"),
    "user_admin": ("變更管理員權限", "warn"),
    "user_delete": ("刪除使用者", "warn"),
    "team_delete": ("刪除團隊", "bad"),
    "usdt_refresh": ("更新 OKX 收款地址", "info"),
    "usdt_unmatched": ("USDT 未配對入帳", "warn"),
    "usdt_assign": ("USDT 手動配對", "warn"),
    "usdt_ignore": ("USDT 入帳忽略", "info"),
    # team
    "team_create": ("建立團隊", "info"),
    "team_settings": ("團隊設定變更", "info"),
    "webhook_test": ("Webhook 測試", "info"),
    "member_add": ("加入成員", "info"),
    "member_remove": ("移除成員", "warn"),
    "member_role": ("變更成員角色", "info"),
    "bill_create": ("建立帳單", "info"),
    "bill_cancel": ("取消帳單", "warn"),
    "bill_sync": ("查詢交易", "info"),
    "checkout": ("前往付款", "info"),
    "payment_issued": ("取號成功", "info"),
    "payment_paid": ("付款成功", "ok"),
    "payment_failed": ("付款失敗", "bad"),
    "payment_mismatch": ("金額不符", "bad"),
    "payment_anomaly": ("付款異常", "bad"),
    "api_key": ("API 金鑰變更", "warn"),
    "api_webhook": ("API 通知設定", "info"),
    "api_webhook_failed": ("API 通知失敗", "bad"),
}


def client_ip(request: Request | None) -> str:
    if request is None or request.client is None:
        return ""
    return request.client.host or ""


def audit(db: Session, action: str, message: str = "", *, request: Request | None = None,
          actor: User | None = None, actor_label: str | None = None, team: Team | None = None,
          meta: dict | None = None, commit: bool = True) -> None:
    label = actor_label if actor_label is not None else (actor.username if actor else "")
    entry = AuditLog(scope="team" if team else "system", team_id=team.id if team else None,
                     actor_id=actor.id if actor else None, actor_label=label[:120], action=action,
                     message=message, ip=client_ip(request), meta=meta or {})
    db.add(entry)
    if commit:
        db.commit()
    log.info("[%s]%s %s %s %s", entry.scope, f" team={team.name}" if team else "", label or "-", action, message)
