from __future__ import annotations

import os
import secrets
from datetime import datetime, timezone

from sqlalchemy import (JSON, BigInteger, Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint,
                        create_engine, select)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship, sessionmaker

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./data.db")

engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {},
    pool_pre_ping=True,
)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


def now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Base(DeclarativeBase):
    pass


class Setting(Base):
    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")


class User(Base):
    __tablename__ = "users"
    __table_args__ = {"sqlite_autoincrement": True}  # 新資料庫不重用已刪除的 id
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    discord_id: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    username: Mapped[str] = mapped_column(String(100))
    avatar: Mapped[str | None] = mapped_column(String(200), nullable=True)
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    # 由 Discord ID 預先加入的成員在第一次登入前為 None，登入後才補齊名稱/頭像
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)

    memberships: Mapped[list["TeamMember"]] = relationship(back_populates="user", cascade="all, delete-orphan")

    @property
    def registered(self) -> bool:
        return self.last_login_at is not None

    @property
    def display_name(self) -> str:
        return self.username if self.registered else f"未登入 · {self.discord_id}"

    @property
    def avatar_url(self) -> str:
        if self.avatar:
            return f"https://cdn.discordapp.com/avatars/{self.discord_id}/{self.avatar}.png?size=64"
        return f"https://cdn.discordapp.com/embed/avatars/{int(self.discord_id) % 5}.png"


class Team(Base):
    __tablename__ = "teams"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(60), unique=True)
    webhook_url: Mapped[str] = mapped_column(String(300), default="")
    # {"atm": {"enabled": true, "fee_type": "fixed"|"percent", "fee_value": 10}, ...}
    methods: Mapped[dict] = mapped_column(JSON, default=dict)
    inst_periods: Mapped[str] = mapped_column(String(40), default="3,6,12")
    # 對外 API：金鑰只存 SHA-256，明文只在產生當下顯示一次
    api_key_hash: Mapped[str] = mapped_column(String(64), default="", index=True)
    api_key_prefix: Mapped[str] = mapped_column(String(16), default="")
    api_key_created_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # 帳單狀態通知 (HTTP POST JSON，HMAC-SHA256 簽章)
    api_webhook_url: Mapped[str] = mapped_column(String(300), default="")
    api_webhook_secret: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)

    members: Mapped[list["TeamMember"]] = relationship(back_populates="team", cascade="all, delete-orphan")
    bills: Mapped[list["Bill"]] = relationship(back_populates="team", cascade="all, delete-orphan")


class TeamMember(Base):
    __tablename__ = "team_members"
    __table_args__ = (UniqueConstraint("team_id", "user_id"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    team_id: Mapped[int] = mapped_column(ForeignKey("teams.id", ondelete="CASCADE"))
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    role: Mapped[str] = mapped_column(String(10), default="member")  # owner | member

    team: Mapped[Team] = relationship(back_populates="members")
    user: Mapped[User] = relationship(back_populates="memberships")


def new_token() -> str:
    return secrets.token_urlsafe(12)


class Bill(Base):
    __tablename__ = "bills"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    token: Mapped[str] = mapped_column(String(32), unique=True, index=True, default=new_token)
    team_id: Mapped[int] = mapped_column(ForeignKey("teams.id", ondelete="CASCADE"), index=True)
    creator_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    product_name: Mapped[str] = mapped_column(String(200))
    amount: Mapped[int] = mapped_column(Integer)
    note: Mapped[str] = mapped_column(Text, default="")
    webhook_url: Mapped[str] = mapped_column(String(300), default="")  # 個別覆寫，空 = 使用團隊預設
    source: Mapped[str] = mapped_column(String(8), default="web")  # web | api
    order_id: Mapped[str] = mapped_column(String(64), default="", index=True)  # 串接方自己的訂單編號 (團隊內唯一)
    notify_url: Mapped[str] = mapped_column(String(300), default="")  # API 狀態通知，個別覆寫，空 = 團隊預設
    extra: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # API metadata，原樣回傳
    status: Mapped[str] = mapped_column(String(16), default="unpaid")  # unpaid | issued | paid | cancelled
    paid_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)

    team: Mapped[Team] = relationship(back_populates="bills")
    creator: Mapped[User | None] = relationship()
    payments: Mapped[list["Payment"]] = relationship(
        back_populates="bill", cascade="all, delete-orphan", order_by="Payment.id.desc()"
    )


class Payment(Base):
    """每次按下付款就建立一筆 (對應一個 MerTradeNo)。"""
    __tablename__ = "payments"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    bill_id: Mapped[int] = mapped_column(ForeignKey("bills.id", ondelete="CASCADE"), index=True)
    mer_trade_no: Mapped[str] = mapped_column(String(25), unique=True, index=True)
    method: Mapped[str] = mapped_column(String(20))
    fee: Mapped[int] = mapped_column(Integer, default=0)
    total: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16), default="created")
    trade_no: Mapped[str] = mapped_column(String(40), default="")
    payment_type: Mapped[str] = mapped_column(String(4), default="")
    pay_no: Mapped[str] = mapped_column(String(60), default="")       # ATM 帳號 / 超商代碼
    bank_type: Mapped[str] = mapped_column(String(10), default="")    # ATM 銀行代碼
    store: Mapped[str] = mapped_column(String(30), default="")        # 超商代碼繳費通路，例 7-ELEVEN
    expire_date: Mapped[str] = mapped_column(String(30), default="")
    message: Mapped[str] = mapped_column(String(200), default="")
    raw: Mapped[dict] = mapped_column(JSON, default=dict)
    # USDT (OKX)：鏈、收款地址、應付數量 (百萬分之一 USDT)、鎖定匯率、報價期限、鏈上交易 ID
    chain: Mapped[str] = mapped_column(String(40), default="")
    address: Mapped[str] = mapped_column(String(120), default="")
    crypto_amount: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    rate: Mapped[str] = mapped_column(String(20), default="")
    quote_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    tx_id: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now, onupdate=now)

    bill: Mapped[Bill] = relationship(back_populates="payments")


class OkxDeposit(Base):
    """從 OKX 讀到的 USDT 入帳。payment_id 為空 = 未配對 (金額不符、逾時等)，由總管理員手動處理。"""
    __tablename__ = "okx_deposits"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    dep_id: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    payment_id: Mapped[int | None] = mapped_column(ForeignKey("payments.id", ondelete="SET NULL"), nullable=True,
                                                   index=True)
    chain: Mapped[str] = mapped_column(String(40), default="")
    amount: Mapped[int] = mapped_column(BigInteger, default=0)  # 百萬分之一 USDT
    tx_id: Mapped[str] = mapped_column(String(120), default="")
    from_addr: Mapped[str] = mapped_column(String(120), default="")
    to_addr: Mapped[str] = mapped_column(String(120), default="")
    state: Mapped[str] = mapped_column(String(4), default="")
    ts: Mapped[datetime] = mapped_column(DateTime, default=now)
    ignored: Mapped[bool] = mapped_column(Boolean, default=False)
    note: Mapped[str] = mapped_column(String(200), default="")
    raw: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)

    payment: Mapped["Payment | None"] = relationship()


class WebhookDelivery(Base):
    """API 狀態通知的送出紀錄。"""
    __tablename__ = "webhook_deliveries"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    event_id: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    team_id: Mapped[int] = mapped_column(ForeignKey("teams.id", ondelete="CASCADE"), index=True)
    bill_id: Mapped[int | None] = mapped_column(ForeignKey("bills.id", ondelete="SET NULL"), nullable=True)
    event: Mapped[str] = mapped_column(String(40))
    url: Mapped[str] = mapped_column(String(300))
    body: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(10), default="pending")  # pending | ok | failed
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    response_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error: Mapped[str] = mapped_column(String(300), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now, onupdate=now)

    bill: Mapped["Bill | None"] = relationship()


class AuditLog(Base):
    """平台紀錄。scope=system 給總管理員 (登入、系統設定、使用者)；scope=team 給團隊 (帳單、付款、成員、設定)。"""
    __tablename__ = "audit_logs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now, index=True)
    scope: Mapped[str] = mapped_column(String(10), index=True)
    team_id: Mapped[int | None] = mapped_column(ForeignKey("teams.id", ondelete="CASCADE"), nullable=True, index=True)
    actor_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    actor_label: Mapped[str] = mapped_column(String(120), default="")  # 當下的名稱快照，使用者刪除後仍可讀
    action: Mapped[str] = mapped_column(String(40), index=True)
    message: Mapped[str] = mapped_column(Text, default="")
    ip: Mapped[str] = mapped_column(String(64), default="")
    meta: Mapped[dict] = mapped_column(JSON, default=dict)

    team: Mapped["Team | None"] = relationship()


def init_db() -> None:
    Base.metadata.create_all(engine)
    add_missing_columns()


def add_missing_columns() -> None:
    """簡易遷移：舊資料庫缺少的新欄位自動 ALTER TABLE ADD COLUMN (只加不刪)。"""
    from sqlalchemy import inspect, text

    insp = inspect(engine)
    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            existing = {c["name"] for c in insp.get_columns(table.name)}
            for col in table.columns:
                if col.name in existing:
                    continue
                ddl = f'ALTER TABLE {table.name} ADD COLUMN {col.name} {col.type.compile(engine.dialect)}'
                default = getattr(col.default, "arg", None)
                if isinstance(default, bool):
                    ddl += f" DEFAULT {int(default)}"
                elif isinstance(default, (int, float)):
                    ddl += f" DEFAULT {default}"
                elif isinstance(default, str):
                    ddl += " DEFAULT '" + default.replace("'", "''") + "'"
                elif not col.nullable:
                    ddl += " DEFAULT ''"
                conn.execute(text(ddl))


# ── 設定 (全部存 DB，WebUI 編輯) ─────────────────────────────
DEFAULTS = {
    "site_name": "PAYUNi Hub",
    "base_url": "",
    "discord_client_id": "",
    "discord_client_secret": "",
    "payuni_mer_id": "",
    "payuni_hash_key": "",
    "payuni_hash_iv": "",
    "payuni_sandbox": "1",
    "allow_user_create_team": "0",
    # USDT 收款 (OKX)
    "okx_api_key": "",
    "okx_secret": "",
    "okx_passphrase": "",
    "okx_base_url": "https://www.okx.com",
    "okx_chains": "USDT-TRC20,USDT-ERC20,USDT-Polygon",  # OKX 沒有 BSC 網路
    "okx_rate_source": "okx",      # okx | manual
    "okx_manual_rate": "",         # 手動匯率；OKX 取不到或超出範圍時的備援
    "okx_rate_min": "25",
    "okx_rate_max": "45",
    "okx_quote_minutes": "30",
    "okx_networks": "",            # JSON 快取：{chain: {addr, memo, can_dep, min_dep}}
    "okx_networks_at": "",
    "session_secret": "",
    "setup_token": "",
}


def get_settings(db: Session) -> dict[str, str]:
    rows = {s.key: s.value for s in db.scalars(select(Setting))}
    return {k: rows.get(k, v) for k, v in DEFAULTS.items()}


def set_settings(db: Session, values: dict[str, str]) -> None:
    for k, v in values.items():
        row = db.get(Setting, k)
        if row is None:
            db.add(Setting(key=k, value=v))
        else:
            row.value = v
    db.commit()
