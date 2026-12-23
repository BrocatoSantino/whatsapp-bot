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


def test_send_tomorrow_reminders_skips_recent_and_invalid_phones(db_session, monkeypatch):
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
    c_less_24h = Client(tenant_id=tenant.id, phone="543329222222", name="Ayer Noche")
    c_over_24h = Client(tenant_id=tenant.id, phone="543329333333", name="Ayer Tarde")
    c_old = Client(tenant_id=tenant.id, phone="543329444444", name="Anteayer")
    c_manual = Client(tenant_id=tenant.id, phone="manual_1798047433508_31f73e", name="Manual")
    c_fijo = Client(tenant_id=tenant.id, phone="fijo_99", name="Fijo")
    c_invalid = Client(tenant_id=tenant.id, phone="123", name="Invalido")
    db_session.add_all([c_today, c_less_24h, c_over_24h, c_old, c_manual, c_fijo, c_invalid])
    db_session.flush()

    tomorrow = datetime.date(2026, 12, 24)
    # 1) Creado hoy 14:44 ART (17:44 UTC) -> omitido
    apt_today = Appointment(
        tenant_id=tenant.id, client_id=c_today.id, service_id=service.id,
        date=tomorrow, time=datetime.time(10, 0), status="confirmed",
        created_at=datetime.datetime(2026, 12, 23, 17, 44),
    )
    # 2) Creado ayer 22:30 ART (2026-12-23 01:30 UTC -> hace 21.5h < 24h) -> omitido
    apt_less_24h = Appointment(
        tenant_id=tenant.id, client_id=c_less_24h.id, service_id=service.id,
        date=tomorrow, time=datetime.time(11, 0), status="confirmed",
        created_at=datetime.datetime(2026, 12, 23, 1, 30),
    )
    # 3) Creado ayer 19:00 ART (2026-12-22 22:00 UTC -> hace 25h >= 24h) -> enviado
    apt_over_24h = Appointment(
        tenant_id=tenant.id, client_id=c_over_24h.id, service_id=service.id,
        date=tomorrow, time=datetime.time(11, 30), status="confirmed",
        created_at=datetime.datetime(2026, 12, 22, 22, 0),
    )
    # 4) Creado anteayer -> enviado
    apt_old = Appointment(
        tenant_id=tenant.id, client_id=c_old.id, service_id=service.id,
        date=tomorrow, time=datetime.time(12, 0), status="confirmed",
        created_at=datetime.datetime(2026, 12, 21, 15, 0),
    )
    # 5-7) Teléfonos internos/inválidos aunque creados hace días -> omitidos
    apt_manual = Appointment(
        tenant_id=tenant.id, client_id=c_manual.id, service_id=service.id,
        date=tomorrow, time=datetime.time(13, 0), status="confirmed",
        created_at=datetime.datetime(2026, 12, 20, 15, 0),
    )
    apt_fijo = Appointment(
        tenant_id=tenant.id, client_id=c_fijo.id, service_id=service.id,
        date=tomorrow, time=datetime.time(14, 0), status="confirmed",
        created_at=datetime.datetime(2026, 12, 20, 15, 0),
    )
    apt_invalid = Appointment(
        tenant_id=tenant.id, client_id=c_invalid.id, service_id=service.id,
        date=tomorrow, time=datetime.time(15, 0), status="confirmed",
        created_at=datetime.datetime(2026, 12, 20, 15, 0),
    )
    db_session.add_all([apt_today, apt_less_24h, apt_over_24h, apt_old, apt_manual, apt_fijo, apt_invalid])
    db_session.commit()

    sent_phones = []

    async def fake_send_template_message(phone, **kwargs):
        sent_phones.append(phone)
        return {"messages": [{"id": "wamid.test"}]}

    monkeypatch.setattr(reminders, "send_template_message", fake_send_template_message)

    asyncio.run(reminders.send_tomorrow_reminders())

    assert sent_phones == ["543329333333", "543329444444"]
