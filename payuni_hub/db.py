from __future__ import annotations

import os
import secrets
from datetime import datetime, timezone

from sqlalchemy import (JSON, Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint,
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
    bank_type: Mapped[str] = mapped_column(String(10), default="")
    expire_date: Mapped[str] = mapped_column(String(30), default="")
    message: Mapped[str] = mapped_column(String(200), default="")
    raw: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now, onupdate=now)

    bill: Mapped[Bill] = relationship(back_populates="payments")


def init_db() -> None:
    Base.metadata.create_all(engine)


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
