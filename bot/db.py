from __future__ import annotations
import os
import enum
from typing import Optional

from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy import (
    String, Boolean, BigInteger, DateTime, ForeignKey,
    func, text, Index, UniqueConstraint
)
from sqlalchemy import event, Column, Integer, Date, Text
from datetime import timedelta, datetime, timezone

# === РќР°СЃС‚СЂРѕР№РєРё РїРѕРґРєР»СЋС‡РµРЅРёСЏ ===
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite+aiosqlite:///./bot.db")



# === Р‘Р°Р·Р° ===
class Base(DeclarativeBase):
    pass

# === РњРѕРґРµР»Рё ===
class User(Base):
    __tablename__ = "users"

    tg_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    lang: Mapped[str] = mapped_column(String(2), default="ru")
    full_name: Mapped[Optional[str]] = mapped_column(String(200), index=True)
    company: Mapped[Optional[str]] = mapped_column(String(200), index=True)
    country: Mapped[Optional[str]] = mapped_column(String(80))
    position: Mapped[Optional[str]] = mapped_column(String(200))
    industry: Mapped[Optional[str]] = mapped_column(String(120))
    photo_file_id: Mapped[Optional[str]] = mapped_column(String(256))
    notify_enabled: Mapped[bool] = mapped_column(Boolean, default=True)

    # Р”Р»СЏ SQLite РєРѕСЂСЂРµРєС‚РЅРµРµ РёСЃРїРѕР»СЊР·РѕРІР°С‚СЊ CURRENT_TIMESTAMP
    created_at: Mapped[str] = mapped_column(
        DateTime(timezone=True),
        server_default=text("CURRENT_TIMESTAMP")
    )
    updated_at: Mapped[str] = mapped_column(
        DateTime(timezone=True),
        server_default=text("CURRENT_TIMESTAMP"),
        onupdate=func.current_timestamp(),
    )


class SessionItem(Base):
    __tablename__ = "sessions"

    id        = Column(Integer, primary_key=True)
    day       = Column(Date, nullable=False)                      # локальная дата (МСК)
    room      = Column(String(160), nullable=False, index=True)   # "Манеж | Импульс"
    title_ru  = Column(String(500))
    title_en  = Column(String(500))
    starts_at = Column(DateTime(timezone=True), nullable=False, index=True)
    ends_at   = Column(DateTime(timezone=True), nullable=False, index=True)
    status    = Column(String(32), nullable=False, default="scheduled")

    # ВАЖНО: закрытая скобка и отдельные поля details_*
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )

    # Дополнительный текст (описание/спикеры/модераторы)
    details_ru = Column(Text, nullable=True)
    details_en = Column(Text, nullable=True)

    __table_args__ = (
        UniqueConstraint("starts_at", "ends_at", "room", name="uq_sessions_time_room"),
    )

class MeetingStatus(str, enum.Enum):
    pending = "pending"
    confirmed = "confirmed"
    declined = "declined"
    cancelled = "cancelled"

class Meeting(Base):
    __tablename__ = "meetings"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    initiator_user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("users.tg_id", ondelete="CASCADE"),
        index=True
    )
    target_user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("users.tg_id", ondelete="CASCADE"),
        index=True
    )
    place_text: Mapped[Optional[str]] = mapped_column(String(200))
    starts_at_utc: Mapped[Optional[str]] = mapped_column(DateTime(timezone=True))
    ends_at_utc: Mapped[Optional[str]] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(16), default=MeetingStatus.pending.value, index=True)

    created_at: Mapped[str] = mapped_column(
        DateTime(timezone=True),
        server_default=text("CURRENT_TIMESTAMP")
    )

# РљРѕРјРїРѕР·РёС‚РЅС‹Р№ РёРЅРґРµРєСЃ вЂ” Р±С‹СЃС‚СЂРµРµ РёСЃРєР°С‚СЊ В«РїРѕСЃР»РµРґРЅСЋСЋВ» РІСЃС‚СЂРµС‡Сѓ РјРµР¶РґСѓ РґРІСѓРјСЏ РїРѕР»СЊР·РѕРІР°С‚РµР»СЏРјРё СЃРѕ СЃС‚Р°С‚СѓСЃРѕРј
Index("ix_meetings_pair_status", Meeting.initiator_user_id, Meeting.target_user_id, Meeting.status)

# === Engine / Session ===
engine = create_async_engine(
    DATABASE_URL,
    echo=False,
    pool_pre_ping=True,
)

# Р’РєР»СЋС‡Р°РµРј FK Рё РѕРїС‚РёРјР°Р»СЊРЅС‹Р№ СЂРµР¶РёРј WAL РґР»СЏ SQLite
if DATABASE_URL.startswith("sqlite"):
    @event.listens_for(engine.sync_engine, "connect")
    def _sqlite_pragma_on_connect(dbapi_conn, _):
        cur = dbapi_conn.cursor()
        try:
            cur.execute("PRAGMA foreign_keys=ON")
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA synchronous=NORMAL")
        finally:
            cur.close()

Session: async_sessionmaker[AsyncSession] = async_sessionmaker(engine, expire_on_commit=False)

async def init_db() -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

        # существующий блок для users.country
        res = await conn.exec_driver_sql("PRAGMA table_info(users)")
        cols = [r[1] for r in res.fetchall()]
        if "country" not in cols:
            await conn.exec_driver_sql("ALTER TABLE users ADD COLUMN country VARCHAR(80)")

        # НОВОЕ: гарантируем наличие details_ru/details_en
        res = await conn.exec_driver_sql("PRAGMA table_info(sessions)")
        s_cols = [r[1] for r in res.fetchall()]
        if "details_ru" not in s_cols:
            await conn.exec_driver_sql("ALTER TABLE sessions ADD COLUMN details_ru TEXT")
        if "details_en" not in s_cols:
            await conn.exec_driver_sql("ALTER TABLE sessions ADD COLUMN details_en TEXT")


class SessionSubscription(Base):
    __tablename__ = "session_subs"
    id = Column(Integer, primary_key=True)
    session_id = Column(ForeignKey("sessions.id", ondelete="CASCADE"))
    tg_id = Column(BigInteger)                 # кто подписан на апдейты

class SessionChangeLog(Base):
    __tablename__ = "session_changes"
    id = Column(Integer, primary_key=True)
    session_id = Column(Integer)
    admin_id = Column(BigInteger)
    field = Column(String(50))                 # starts_at|room|status|...
    old_value = Column(String(200))
    new_value = Column(String(200))
    created_at = Column(DateTime)

class SessionNotice(Base):
    __tablename__ = "session_notices"
    id = mapped_column(Integer, primary_key=True)
    session_id = mapped_column(ForeignKey("sessions.id", ondelete="CASCADE"), index=True)
    kind = mapped_column(String(16))  # '15m'
    created_at = mapped_column(DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP"))

    __table_args__ = (UniqueConstraint("session_id", "kind", name="uq_session_kind"),)

from sqlalchemy import select

async def was_session_notified(session_id: int, kind: str) -> bool:
    async with Session() as s:
        q = select(SessionNotice).where(SessionNotice.session_id == session_id,
                                        SessionNotice.kind == kind)
        return (await s.execute(q)).scalar_one_or_none() is not None

async def mark_session_notified(session_id: int, kind: str) -> None:
    async with Session() as s:
        s.add(SessionNotice(session_id=session_id, kind=kind))
        try:
            await s.commit()
        except Exception:
            await s.rollback()

async def shift_session_time(session_id: int, delta_min: int, admin_id: int) -> SessionItem:
    """Сдвиг времени сессии на delta_min минут. Пишем лог и возвращаем обновлённый item."""
    async with Session() as s:
        item = await s.get(SessionItem, session_id)
        if not item:
            raise ValueError("Сессия не найдена")

        # валидация
        if not item.starts_at or not item.ends_at:
            raise ValueError("У сессии не задано время")

        old_start = item.starts_at
        old_end   = item.ends_at

        delta = timedelta(minutes=int(delta_min))
        item.starts_at = old_start + delta
        item.ends_at   = old_end + delta
        item.updated_at = func.current_timestamp()

        # логируем изменение
        log = SessionChangeLog(
            session_id=item.id,
            admin_id=admin_id,
            field="time",
            old_value=f"{old_start.isoformat()}–{old_end.isoformat()}",
            new_value=f"{item.starts_at.isoformat()}–{item.ends_at.isoformat()}",
            created_at=func.current_timestamp(),
        )
        s.add(log)
        await s.merge(item)
        await s.commit()
        return item