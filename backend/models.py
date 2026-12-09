"""資料表定義。金額欄位一律為整數（台幣元）。"""

import os
from datetime import date, datetime, timezone
from pathlib import Path
from typing import List, Optional
from urllib.parse import urlparse

from sqlalchemy import (
    CheckConstraint, Date, DateTime, ForeignKey, Index, Integer, String, Text,
    UniqueConstraint, create_engine, event, inspect, text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker
from sqlalchemy.dialects.postgresql import ARRAY


def now() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(50), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)

    memberships: Mapped[List["Member"]] = relationship(back_populates="user")
    line_user_id: Mapped[Optional[str]] = mapped_column(String(64), unique=True, nullable=True, index=True)
    line_bound_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class Group(Base):
    __tablename__ = "groups"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    # 管理員 = 建立者。用 user_id 而非 member_id，避免 group 與 member 互相依賴。
    created_by_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)

    members: Mapped[List["Member"]] = relationship(
        back_populates="group", cascade="all, delete-orphan"
    )


class Member(Base):
    """一個 User 在一個 Group 內的身分。

    status:
      active      — 正常
      deactivated — 搬走了，不可選入新支出，但既有欠款照算
      removed     — 被管理員移出，不再看得到此群組；歷史紀錄保留
    """

    __tablename__ = "members"
    __table_args__ = (UniqueConstraint("group_id", "user_id", name="uq_member_group_user"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    group_id: Mapped[int] = mapped_column(ForeignKey("groups.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    status: Mapped[str] = mapped_column(String(20), default="active")
    joined_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    # 最近一次被移出的時間（不帶時區的 UTC）。只有之後才產生的邀請連結能讓他重新加入。
    removed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    group: Mapped["Group"] = relationship(back_populates="members")
    user: Mapped["User"] = relationship(back_populates="memberships")


class Invite(Base):
    """邀請連結。7 天內可重複使用，不限一次一人。"""

    __tablename__ = "invites"

    id: Mapped[int] = mapped_column(primary_key=True)
    group_id: Mapped[int] = mapped_column(ForeignKey("groups.id", ondelete="CASCADE"), index=True)
    token: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    created_by_member_id: Mapped[int] = mapped_column(ForeignKey("members.id"))
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class Settlement(Base):
    """一次結算：把數筆未結支出一起算清的紀錄。"""

    __tablename__ = "settlements"

    id: Mapped[int] = mapped_column(primary_key=True)
    group_id: Mapped[int] = mapped_column(ForeignKey("groups.id", ondelete="CASCADE"), index=True)
    initiated_by_member_id: Mapped[int] = mapped_column(ForeignKey("members.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)

    transfers: Mapped[List["SettlementTransfer"]] = relationship(
        back_populates="settlement", cascade="all, delete-orphan"
    )
    expenses: Mapped[List["Expense"]] = relationship(back_populates="settlement")


class SettlementTransfer(Base):
    """結算算出的「誰付誰多少」。刻意存下來凍結結果，日後改分帳規則也不影響舊紀錄。"""

    __tablename__ = "settlement_transfers"

    id: Mapped[int] = mapped_column(primary_key=True)
    settlement_id: Mapped[int] = mapped_column(
        ForeignKey("settlements.id", ondelete="CASCADE"), index=True
    )
    from_member_id: Mapped[int] = mapped_column(ForeignKey("members.id"))
    to_member_id: Mapped[int] = mapped_column(ForeignKey("members.id"))
    amount: Mapped[int] = mapped_column(Integer)
    due_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    # 結算只算出「該付」；收款人確認收到才算真的付了
    paid_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    settlement: Mapped["Settlement"] = relationship(back_populates="transfers")


class Expense(Base):
    """一筆共同支出。settlement_id 有值即為已結，鎖定不可改。"""

    __tablename__ = "expenses"

    id: Mapped[int] = mapped_column(primary_key=True)
    group_id: Mapped[int] = mapped_column(ForeignKey("groups.id", ondelete="CASCADE"), index=True)
    payer_member_id: Mapped[int] = mapped_column(ForeignKey("members.id"))
    amount: Mapped[int] = mapped_column(Integer)
    description: Mapped[str] = mapped_column(String(200))
    spent_on: Mapped[date] = mapped_column(Date)
    due_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    settlement_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("settlements.id", ondelete="SET NULL"), nullable=True, index=True
    )
    created_by_member_id: Mapped[int] = mapped_column(ForeignKey("members.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now, onupdate=now)

    shares: Mapped[List["ExpenseShare"]] = relationship(
        back_populates="expense", cascade="all, delete-orphan", lazy="selectin"
    )
    settlement: Mapped[Optional["Settlement"]] = relationship(back_populates="expenses")

    @property
    def is_settled(self) -> bool:
        return self.settlement_id is not None


class ExpenseShare(Base):
    """某位成員在某筆支出中應負擔的金額。所有 share 加總 = expense.amount。"""

    __tablename__ = "expense_shares"
    __table_args__ = (UniqueConstraint("expense_id", "member_id", name="uq_share_expense_member"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    expense_id: Mapped[int] = mapped_column(ForeignKey("expenses.id", ondelete="CASCADE"), index=True)
    member_id: Mapped[int] = mapped_column(ForeignKey("members.id"), index=True)
    amount: Mapped[int] = mapped_column(Integer)

    expense: Mapped["Expense"] = relationship(back_populates="shares")


class Notification(Base):
    """站內通知。summary 存下當時的文字快照，來源被刪掉也還讀得懂。"""

    __tablename__ = "notifications"
    __table_args__ = (
        Index(
            "uq_notification_due_reminder",
            "recipient_member_id", "expense_id", "reminder_due_on", unique=True,
        ),
        Index("uq_notification_transfer_reminder", "transfer_id", unique=True),
        Index(
            "uq_notification_garbage_uncovered",
            "recipient_member_id", "garbage_schedule_id", unique=True,
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    group_id: Mapped[int] = mapped_column(ForeignKey("groups.id", ondelete="CASCADE"), index=True)
    recipient_member_id: Mapped[int] = mapped_column(ForeignKey("members.id"), index=True)
    actor_member_id: Mapped[int] = mapped_column(ForeignKey("members.id"))
    event_type: Mapped[str] = mapped_column(String(30))
    summary: Mapped[str] = mapped_column(Text)
    expense_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("expenses.id", ondelete="SET NULL"), nullable=True
    )
    settlement_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("settlements.id", ondelete="CASCADE"), nullable=True
    )
    transfer_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("settlement_transfers.id", ondelete="CASCADE"), nullable=True
    )
    # 沒有任何室友趕得上的垃圾車班；車班刪除時通知一併刪除。
    garbage_schedule_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("garbage_schedules.id", ondelete="CASCADE"), nullable=True
    )
    is_read: Mapped[bool] = mapped_column(default=False)
    reminder_due_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class Availability(Base):
    __tablename__ = "availabilities"
    __table_args__ = (CheckConstraint("starts_at < ends_at", name="availability_time_order"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    group_id: Mapped[int] = mapped_column(ForeignKey("groups.id", ondelete="CASCADE"), index=True)
    member_id: Mapped[int] = mapped_column(ForeignKey("members.id"))
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class GarbageSchedule(Base):
    __tablename__ = "garbage_schedules"

    id: Mapped[int] = mapped_column(primary_key=True)
    group_id: Mapped[int] = mapped_column(ForeignKey("groups.id", ondelete="CASCADE"), index=True)
    arrives_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    location: Mapped[str] = mapped_column(String(200))


class Chore(Base):
    __tablename__ = "chores"

    id: Mapped[int] = mapped_column(primary_key=True)
    group_id: Mapped[int] = mapped_column(ForeignKey("groups.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(200))
    scheduled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_by_member_id: Mapped[int] = mapped_column(ForeignKey("members.id"))
    assigned_member_id: Mapped[int] = mapped_column(ForeignKey("members.id"))
    garbage_schedule_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("garbage_schedules.id", ondelete="SET NULL"), nullable=True
    )
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    rotation_member_ids: Mapped[Optional[List[int]]] = mapped_column(ARRAY(Integer), nullable=True)


class LineBindCode(Base):
    """一次性 LINE 帳號綁定碼，預設 10 分鐘內有效。"""

    __tablename__ = "line_bind_codes"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    code: Mapped[str] = mapped_column(String(20), unique=True, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    used_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class LinePushLog(Base):
    """LINE 推播去重紀錄，避免同一筆通知或提醒重複推送。"""

    __tablename__ = "line_push_logs"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    dedupe_key: Mapped[str] = mapped_column(String(160), unique=True, index=True)
    event_type: Mapped[str] = mapped_column(String(40))
    summary: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


def _load_env_file(path: Path) -> None:
    """不依賴額外套件讀取 .env / .env.local，且不覆蓋既有環境變數。"""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        if key.startswith("export "):
            key = key[7:].strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key:
            os.environ.setdefault(key, val)


_BACKEND_DIR = Path(__file__).resolve().parent
_ROOT_DIR = _BACKEND_DIR.parent
_load_env_file(_BACKEND_DIR / ".env")
_load_env_file(_BACKEND_DIR / ".env.local")
_load_env_file(_ROOT_DIR / ".env")
_load_env_file(_ROOT_DIR / ".env.local")


def _normalize_pg_url(url: str) -> str:
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url[len("postgresql://"):]
    return url


def _is_pooled_neon_url(url: str) -> bool:
    return "-pooler." in (urlparse(url).hostname or "")


def _same_database(url_a: str, url_b: str) -> bool:
    pa, pb = urlparse(url_a), urlparse(url_b)
    ha = (pa.hostname or "").replace("-pooler.", ".")
    hb = (pb.hostname or "").replace("-pooler.", ".")
    return bool(ha) and ha == hb and pa.path == pb.path


# 本機預設連 docker-compose 的 PostgreSQL；部署時由 DATABASE_URL（與選用的 DATABASE_URL_UNPOOLED）指向雲端
DATABASE_URL = _normalize_pg_url(
    os.getenv("DATABASE_URL", "postgresql+psycopg://postgres@127.0.0.1:5432/housemate")
)
_raw_unpooled = os.getenv("DATABASE_URL_UNPOOLED")
if _raw_unpooled and _same_database(DATABASE_URL, _raw_unpooled):
    DATABASE_URL_UNPOOLED = _normalize_pg_url(_raw_unpooled)
else:
    DATABASE_URL_UNPOOLED = DATABASE_URL

_pooled_connect_args = {"prepare_threshold": None} if _is_pooled_neon_url(DATABASE_URL) else {}
engine = create_engine(
    DATABASE_URL,
    pool_pre_ping=True,
    pool_recycle=300,
    connect_args=_pooled_connect_args,
)
migration_engine = (
    engine
    if DATABASE_URL_UNPOOLED == DATABASE_URL
    else create_engine(DATABASE_URL_UNPOOLED, pool_pre_ping=True, pool_recycle=300)
)
SessionLocal = sessionmaker(bind=engine, autoflush=False)


def install_inbox_trigger(conn) -> None:
    conn.execute(text("""
        CREATE OR REPLACE FUNCTION housemate_inbox_changed() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                PERFORM pg_notify('housemate_inbox',
                    json_build_array(TG_TABLE_SCHEMA, OLD.group_id, OLD.recipient_member_id)::text);
                RETURN OLD;
            END IF;
            PERFORM pg_notify('housemate_inbox',
                json_build_array(TG_TABLE_SCHEMA, NEW.group_id, NEW.recipient_member_id)::text);
            RETURN NEW;
        END;
        $$
    """))
    conn.execute(text("""
        CREATE OR REPLACE TRIGGER housemate_inbox_changed
        AFTER INSERT OR UPDATE OF is_read OR DELETE ON notifications
        FOR EACH ROW EXECUTE FUNCTION housemate_inbox_changed()
    """))


@event.listens_for(Notification.__table__, "after_create")
def install_inbox_trigger_on_create(table, connection, **kwargs) -> None:
    # seed.py recreates the table even if the API is already running.
    install_inbox_trigger(connection)


def lock_schema(conn) -> None:
    conn.execute(text("SELECT pg_advisory_xact_lock(36417301)"))


def init_db() -> None:
    with migration_engine.begin() as conn:
        # Serialize startup schema upgrades when multiple workers start together.
        lock_schema(conn)
        Base.metadata.create_all(conn)
        conn.execute(text("ALTER TABLE expenses ADD COLUMN IF NOT EXISTS due_on DATE"))
        conn.execute(text("ALTER TABLE notifications ADD COLUMN IF NOT EXISTS reminder_due_on DATE"))
        if "due_on" not in {column["name"] for column in inspect(conn).get_columns("settlement_transfers")}:
            conn.execute(text("ALTER TABLE settlement_transfers ADD COLUMN due_on DATE"))
            conn.execute(text("""
                UPDATE settlement_transfers AS transfer
                SET due_on = (
                    SELECT MIN(expense.due_on)
                    FROM expenses AS expense
                    JOIN expense_shares AS share ON share.expense_id = expense.id
                    WHERE expense.settlement_id = transfer.settlement_id
                      AND expense.payer_member_id = transfer.to_member_id
                      AND share.member_id = transfer.from_member_id
                      AND share.amount > 0
                )
            """))
        conn.execute(text("""
            ALTER TABLE notifications ADD COLUMN IF NOT EXISTS transfer_id INTEGER
                REFERENCES settlement_transfers (id) ON DELETE CASCADE
        """))
        conn.execute(text("ALTER TABLE chores ADD COLUMN IF NOT EXISTS rotation_member_ids INTEGER[]"))
        conn.execute(text("""
            CREATE UNIQUE INDEX IF NOT EXISTS uq_notification_due_reminder
            ON notifications (recipient_member_id, expense_id, reminder_due_on)
        """))
        conn.execute(text("""
            CREATE UNIQUE INDEX IF NOT EXISTS uq_notification_transfer_reminder
            ON notifications (transfer_id)
        """))
        if "removed_at" not in {column["name"] for column in inspect(conn).get_columns("members")}:
            conn.execute(text("ALTER TABLE members ADD COLUMN removed_at TIMESTAMP"))
            # 舊資料不知道何時移出，視為現在移出：既有的連結都不能再用，之後新產生的才行。
            conn.execute(text("""
                UPDATE members SET removed_at = (now() AT TIME ZONE 'UTC') WHERE status = 'removed'
            """))
        conn.execute(text("""
            ALTER TABLE notifications ADD COLUMN IF NOT EXISTS garbage_schedule_id INTEGER
                REFERENCES garbage_schedules (id) ON DELETE CASCADE
        """))
        conn.execute(text("""
            CREATE UNIQUE INDEX IF NOT EXISTS uq_notification_garbage_uncovered
            ON notifications (recipient_member_id, garbage_schedule_id)
        """))
        conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS line_user_id VARCHAR(64)"))
        conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS line_bound_at TIMESTAMP"))
        conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_users_line_user_id ON users (line_user_id)"))
        install_inbox_trigger(conn)


if __name__ == "__main__":
    init_db()
