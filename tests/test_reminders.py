import asyncio
import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
from app.models import Appointment, Client, Service, Tenant
from app.services import reminders


@pytest.fixture()
def db_session(monkeypatch):
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)
    db = TestingSessionLocal()
    monkeypatch.setattr(reminders, "SessionLocal", lambda: db)
    try:
        yield db
    finally:
        db.close()


def _freeze_cron_now(monkeypatch, frozen_art_dt: datetime.datetime):
    real_datetime = datetime.datetime

    class FrozenDateTime(real_datetime):
        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return frozen_art_dt.replace(tzinfo=None)
            return frozen_art_dt.astimezone(tz)

    monkeypatch.setattr(reminders.datetime, "datetime", FrozenDateTime)


def test_send_tomorrow_reminders_skips_appointments_created_today_art(db_session, monkeypatch):
    ar_tz = datetime.timezone(datetime.timedelta(hours=-3))
    # Cron corre el 2026-12-23 a las 20:00 ART
    _freeze_cron_now(monkeypatch, datetime.datetime(2026, 12, 23, 20, 0, tzinfo=ar_tz))

    tenant = Tenant(
        name="Benja Test",
        username="benja_rem_test",
        password_hash="secret",
        wa_phone_number_id="1304736589387130",
        wa_access_token="token",
    )
    db_session.add(tenant)
    db_session.flush()

    service = Service(tenant_id=tenant.id, name="Corte", duration_minutes=30, price=18000, active=True)
    db_session.add(service)
    db_session.flush()

    c_today = Client(tenant_id=tenant.id, phone="543329111111", name="Hoy")
    c_yesterday_late = Client(tenant_id=tenant.id, phone="543329222222", name="Ayer Noche")
    c_old = Client(tenant_id=tenant.id, phone="543329333333", name="Anteayer")
    db_session.add_all([c_today, c_yesterday_late, c_old])
    db_session.flush()

    tomorrow = datetime.date(2026, 12, 24)
    # 1) Creado hoy 2026-12-23 14:44 ART (17:44 UTC) -> debe omitirse
    apt_today = Appointment(
        tenant_id=tenant.id,
        client_id=c_today.id,
        service_id=service.id,
        date=tomorrow,
        time=datetime.time(10, 0),
        status="confirmed",
        created_at=datetime.datetime(2026, 12, 23, 17, 44),
    )
    # 2) Creado ayer 2026-12-22 22:30 ART (2026-12-23 01:30 UTC) -> debe enviarse
    apt_yesterday_late = Appointment(
        tenant_id=tenant.id,
        client_id=c_yesterday_late.id,
        service_id=service.id,
        date=tomorrow,
        time=datetime.time(11, 0),
        status="confirmed",
        created_at=datetime.datetime(2026, 12, 23, 1, 30),
    )
    # 3) Creado anteayer -> debe enviarse
    apt_old = Appointment(
        tenant_id=tenant.id,
        client_id=c_old.id,
        service_id=service.id,
        date=tomorrow,
        time=datetime.time(12, 0),
        status="confirmed",
        created_at=datetime.datetime(2026, 12, 21, 15, 0),
    )
    db_session.add_all([apt_today, apt_yesterday_late, apt_old])
    db_session.commit()

    sent_phones = []

    async def fake_send_template_message(phone, **kwargs):
        sent_phones.append(phone)
        return {"messages": [{"id": "wamid.test"}]}

    monkeypatch.setattr(reminders, "send_template_message", fake_send_template_message)

    asyncio.run(reminders.send_tomorrow_reminders())

    assert sent_phones == ["543329222222", "543329333333"]
