import asyncio
from datetime import date, datetime, time, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.models import BlockedTime, Service, Tenant
from app.services.availability import get_available_dates, get_specific_available_dates
from app.whatsapp import conversation


@pytest.fixture()
def db_session():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)
    db = TestingSessionLocal()
    try:
        yield db
    finally:
        db.close()


@pytest.fixture()
def sample_tenant(db_session):
    tenant = Tenant(
        name="Barbería Test",
        username="test_barber",
        password_hash="secret",
        wa_phone_number_id="123456",
        wa_access_token="token",
        owner_phone="5491112345678",
        working_days="[0, 1, 2, 3, 4, 5]",
    )
    db_session.add(tenant)
    db_session.commit()
    db_session.refresh(tenant)
    return tenant


def _freeze_availability_date(monkeypatch, frozen_date: date):
    ar_tz = timezone(timedelta(hours=-3))

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(
                frozen_date.year,
                frozen_date.month,
                frozen_date.day,
                12,
                0,
                0,
                tzinfo=tz or ar_tz,
            )

    monkeypatch.setattr("app.services.availability.datetime", FrozenDateTime)


def _freeze_conversation_date(monkeypatch, frozen_date: date):
    ar_tz = timezone(timedelta(hours=-3))

    class FrozenDateTime(conversation.datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return conversation.datetime.datetime(
                frozen_date.year,
                frozen_date.month,
                frozen_date.day,
                12,
                0,
                0,
                tzinfo=tz or ar_tz,
            )

    monkeypatch.setattr(conversation.datetime, "datetime", FrozenDateTime)


def test_normal_get_available_dates_keeps_7_days(db_session, sample_tenant, monkeypatch):
    _freeze_availability_date(monkeypatch, date(2026, 12, 10))
    dates = get_available_dates(db_session, sample_tenant.id, days_ahead=7)
    assert len(dates) == 7
    assert dates[0] == date(2026, 12, 10)
    assert dates[-1] == date(2026, 12, 17)


def test_get_specific_available_dates_for_holidays(db_session, sample_tenant, monkeypatch):
    _freeze_availability_date(monkeypatch, date(2026, 12, 10))
    dates = get_specific_available_dates(
        db_session, sample_tenant.id, conversation.HOLIDAY_BOOKING_DATES
    )
    assert dates == [
        date(2026, 12, 23),
        date(2026, 12, 24),
        date(2026, 12, 30),
        date(2026, 12, 31),
    ]

    # Si el dueño bloquea el 24/12, no se ofrece ese día
    db_session.add(
        BlockedTime(
            tenant_id=sample_tenant.id,
            date=date(2026, 12, 24),
            start_time=None,
            end_time=None,
            reason="Cerrado",
        )
    )
    db_session.commit()

    dates_with_block = get_specific_available_dates(
        db_session, sample_tenant.id, conversation.HOLIDAY_BOOKING_DATES
    )
    assert dates_with_block == [
        date(2026, 12, 23),
        date(2026, 12, 30),
        date(2026, 12, 31),
    ]

    # Pasada Navidad (26/12), solo quedan 30 y 31
    _freeze_availability_date(monkeypatch, date(2026, 12, 26))
    dates_after_christmas = get_specific_available_dates(
        db_session, sample_tenant.id, conversation.HOLIDAY_BOOKING_DATES
    )
    assert dates_after_christmas == [
        date(2026, 12, 30),
        date(2026, 12, 31),
    ]

    # En enero 2027 ya no hay fechas de fiestas
    _freeze_availability_date(monkeypatch, date(2027, 1, 2))
    assert (
        get_specific_available_dates(
            db_session, sample_tenant.id, conversation.HOLIDAY_BOOKING_DATES
        )
        == []
    )


def test_first_message_shows_holiday_option_and_reverts_in_january(
    db_session, sample_tenant, monkeypatch
):
    _freeze_availability_date(monkeypatch, date(2026, 12, 10))
    _freeze_conversation_date(monkeypatch, date(2026, 12, 10))
    conversation.conversations.clear()

    send_list_mock = AsyncMock()
    send_buttons_mock = AsyncMock()
    monkeypatch.setattr(conversation, "send_list", send_list_mock)
    monkeypatch.setattr(conversation, "send_reply_buttons", send_buttons_mock)

    phone = "5491199998888"
    asyncio.run(conversation.handle_message(phone, "Juan", "Hola", "m1", db_session, sample_tenant))

    assert send_list_mock.call_count == 1
    assert send_buttons_mock.call_count == 0
    rows = send_list_mock.call_args.args[3][0]["rows"]
    assert [r["id"] for r in rows] == [
        "sacar_turno",
        "sacar_turno_fiestas",
        "mis_turnos",
        "cancelar_turno",
    ]
    assert rows[1]["description"] == "23, 24, 30 y 31 de diciembre"
    assert len(rows[1]["title"]) <= 24

    # En enero 2027 vuelve automáticamente a los 3 botones originales
    conversation.conversations.clear()
    _freeze_availability_date(monkeypatch, date(2027, 1, 2))
    _freeze_conversation_date(monkeypatch, date(2027, 1, 2))
    asyncio.run(conversation.handle_message(phone, "Juan", "Hola", "m2", db_session, sample_tenant))
    assert send_buttons_mock.call_count == 1


def test_holiday_booking_flow_with_multiple_services_and_back_button(
    db_session, sample_tenant, monkeypatch
):
    _freeze_availability_date(monkeypatch, date(2026, 12, 10))
    _freeze_conversation_date(monkeypatch, date(2026, 12, 10))
    conversation.conversations.clear()

    s1 = Service(tenant_id=sample_tenant.id, name="Corte", duration_minutes=30, price=10000, active=True)
    s2 = Service(tenant_id=sample_tenant.id, name="Barba", duration_minutes=30, price=7000, active=True)
    db_session.add_all([s1, s2])
    db_session.commit()
    db_session.refresh(s1)

    send_list_mock = AsyncMock()
    monkeypatch.setattr(conversation, "send_list", send_list_mock)
    monkeypatch.setattr(
        conversation,
        "get_available_slots",
        lambda db, d, srv_id, tid: [time(10, 0), time(15, 0)],
    )

    phone = "5491199998888"

    # 1. Hola -> menú inicial con opción Fiestas
    asyncio.run(conversation.handle_message(phone, "Juan", "Hola", "m1", db_session, sample_tenant))
    # 2. Elegir Turno para Fiestas -> lista de servicios
    asyncio.run(conversation.handle_message(phone, "Juan", "sacar_turno_fiestas", "m2", db_session, sample_tenant))
    conv = conversation.get_conversation(db_session, sample_tenant.id, phone)
    assert conv["state"] == "CHOOSING_SERVICE"
    assert conv["data"]["holiday_mode"] is True

    # 3. Elegir servicio -> muestra exactamente 23, 24, 30, 31 de diciembre
    asyncio.run(conversation.handle_message(phone, "Juan", f"srv_{s1.id}", "m3", db_session, sample_tenant))
    date_rows = send_list_mock.call_args.args[3][0]["rows"]
    assert [r["id"] for r in date_rows] == [
        "date_2026-12-23",
        "date_2026-12-24",
        "date_2026-12-30",
        "date_2026-12-31",
        "cancel_flow",
    ]

    # 4. Elegir 31/12 -> pasa a elegir franja del día
    asyncio.run(conversation.handle_message(phone, "Juan", "date_2026-12-31", "m4", db_session, sample_tenant))
    conv = conversation.get_conversation(db_session, sample_tenant.id, phone)
    assert conv["state"] == "CHOOSING_PART_OF_DAY"
    assert conv["data"]["chosen_date"] == "2026-12-31"
    assert conv["data"]["holiday_mode"] is True

    # 5. Volver a elegir día mantiene las fechas de Fiestas (no vuelve a los próximos 7 días)
    asyncio.run(conversation.handle_message(phone, "Juan", "back_to_date", "m5", db_session, sample_tenant))
    back_rows = send_list_mock.call_args.args[3][0]["rows"]
    assert [r["id"] for r in back_rows] == [
        "date_2026-12-23",
        "date_2026-12-24",
        "date_2026-12-30",
        "date_2026-12-31",
        "cancel_flow",
    ]
