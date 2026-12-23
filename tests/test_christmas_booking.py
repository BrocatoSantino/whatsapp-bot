import asyncio
from datetime import date, datetime, time, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.models import Appointment, BlockedTime, Client, Service, Tenant
from app.services.appointment import create_appointment, get_appointments_by_date
from app.services.availability import (
    get_available_dates,
    get_available_slots,
    get_specific_available_dates,
)
from app.whatsapp import conversation


@pytest.fixture()
def db_session():
    from sqlalchemy.pool import StaticPool
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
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

    # 4. Elegir 31/12 (con 2 horarios <= 9) -> saltea franja y pasa directo a elegir hora
    asyncio.run(conversation.handle_message(phone, "Juan", "date_2026-12-31", "m4", db_session, sample_tenant))
    conv = conversation.get_conversation(db_session, sample_tenant.id, phone)
    assert conv["state"] == "CHOOSING_TIME"
    assert conv["data"]["chosen_date"] == "2026-12-31"
    assert conv["data"]["holiday_mode"] is True
    assert conv["data"]["direct_from_date"] is True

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


def test_specific_date_override_slot_duration_and_shifts(db_session, sample_tenant, monkeypatch):
    import json

    _freeze_availability_date(monkeypatch, date(2026, 12, 10))
    sample_tenant.slot_duration_minutes = 45
    sample_tenant.business_shifts = json.dumps([{"start": "09:00", "end": "12:00"}])
    sample_tenant.day_overrides = json.dumps({
        "2026-12-24": {"shifts": [{"start": "09:00", "end": "11:00"}], "slot_duration": 30},
        "2026-12-31": {"shifts": [], "slot_duration": 30},
    })
    db_session.commit()

    srv = Service(
        tenant_id=sample_tenant.id,
        name="Corte",
        duration_minutes=45,
        price=10000,
        active=True,
    )
    db_session.add(srv)
    db_session.commit()
    db_session.refresh(srv)

    # Día normal (17/12): mantiene 45 min
    slots_normal = get_available_slots(db_session, date(2026, 12, 17), srv.id, sample_tenant.id)
    assert slots_normal == [time(9, 0), time(9, 45), time(10, 30), time(11, 15)]

    # 24/12: franja 09:00-11:00 con turnos cada 30 min
    slots_24 = get_available_slots(db_session, date(2026, 12, 24), srv.id, sample_tenant.id)
    assert slots_24 == [time(9, 0), time(9, 30), time(10, 0), time(10, 30)]

    # 31/12: franjas habituales (09:00-12:00) con turnos cada 30 min
    slots_31 = get_available_slots(db_session, date(2026, 12, 31), srv.id, sample_tenant.id)
    assert slots_31 == [
        time(9, 0),
        time(9, 30),
        time(10, 0),
        time(10, 30),
        time(11, 0),
        time(11, 30),
    ]


def test_specific_date_override_safe_with_existing_appointments(db_session, sample_tenant, monkeypatch):
    import json

    _freeze_availability_date(monkeypatch, date(2026, 12, 10))
    sample_tenant.slot_duration_minutes = 45
    sample_tenant.business_shifts = json.dumps([{"start": "09:00", "end": "21:00"}])
    db_session.commit()

    srv = Service(
        tenant_id=sample_tenant.id,
        name="Corte",
        duration_minutes=45,
        price=10000,
        active=True,
    )
    client = Client(tenant_id=sample_tenant.id, phone="5491100001111", name="Carlos")
    db_session.add_all([srv, client])
    db_session.commit()
    db_session.refresh(srv)
    db_session.refresh(client)

    # Ya tenía turnos sacados con el esquema anterior de 45 min (10:00, 10:45 y uno tarde a las 20:00)
    db_session.add_all([
        Appointment(tenant_id=sample_tenant.id, client_id=client.id, service_id=srv.id, date=date(2026, 12, 24), time=time(10, 0), status="confirmed"),
        Appointment(tenant_id=sample_tenant.id, client_id=client.id, service_id=srv.id, date=date(2026, 12, 24), time=time(10, 45), status="confirmed"),
        Appointment(tenant_id=sample_tenant.id, client_id=client.id, service_id=srv.id, date=date(2026, 12, 24), time=time(20, 0), status="confirmed"),
    ])
    db_session.commit()

    # El dueño cambia el 24/12 a 09:00-13:00 cada 30 min
    sample_tenant.day_overrides = json.dumps({
        "2026-12-24": {"shifts": [{"start": "09:00", "end": "13:00"}], "slot_duration": 30},
    })
    db_session.commit()

    slots = get_available_slots(db_session, date(2026, 12, 24), srv.id, sample_tenant.id)
    assert slots == [
        time(9, 0),
        time(9, 30),
        # 10:00 ocupado, 10:30 no entra antes de las 10:45, 10:45 ocupado -> sigue 11:15
        time(11, 15),
        time(11, 45),
        time(12, 15),
    ]

    # Reservar 09:30 (justo antes del de 10:00) y consecutivos de 30 min (11:15 y 11:45) debe funcionar
    apt_0930 = create_appointment(db_session, "5491100002222", "Ana", srv.id, date(2026, 12, 24), time(9, 30), sample_tenant.id)
    apt_1115 = create_appointment(db_session, "5491100003333", "Luis", srv.id, date(2026, 12, 24), time(11, 15), sample_tenant.id)
    apt_1145 = create_appointment(db_session, "5491100004444", "Sofi", srv.id, date(2026, 12, 24), time(11, 45), sample_tenant.id)
    assert apt_0930 is not None
    assert apt_1115 is not None
    assert apt_1145 is not None

    # El turno previo de las 20:00 sigue existiendo intacto en la agenda del día
    all_day_apts = get_appointments_by_date(db_session, date(2026, 12, 24), sample_tenant.id)
    assert time(20, 0) in [a.time for a in all_day_apts]


def test_specific_date_opens_normally_closed_weekday(db_session, sample_tenant, monkeypatch):
    import json

    _freeze_availability_date(monkeypatch, date(2026, 12, 18))
    # Domingo (6) cerrado habitualmente, pero abierto especialmente el domingo 20/12
    sample_tenant.working_days = json.dumps([0, 1, 2, 3, 4, 5])
    sample_tenant.day_overrides = json.dumps({
        "2026-12-20": {"shifts": [{"start": "10:00", "end": "14:00"}], "slot_duration": 30},
    })
    db_session.commit()

    dates = get_available_dates(db_session, sample_tenant.id, days_ahead=5)
    assert date(2026, 12, 20) in dates


def test_admin_configuracion_saves_and_renders_specific_date_overrides(db_session, sample_tenant):
    import json
    from fastapi.testclient import TestClient
    from app.admin.router import get_admin_session, get_db, verify_csrf
    from app.main import app

    app.dependency_overrides[get_db] = lambda: db_session
    app.dependency_overrides[get_admin_session] = lambda: sample_tenant
    app.dependency_overrides[verify_csrf] = lambda: None
    try:
        client = TestClient(app)
        payload = {
            "0": [{"start": "09:00", "end": "13:00"}],
            "2026-12-24": {"shifts": [{"start": "09:00", "end": "18:00"}], "slot_duration": 30},
            "2026-12-31": {"shifts": [], "slot_duration": 30},
            "2026-12-25": {"shifts": []},  # vacía -> debe limpiarse
            "invalida": {"shifts": [{"start": "10:00", "end": "12:00"}]},  # clave inválida -> debe ignorarse
        }
        res = client.post(
            "/admin/configuracion/horarios",
            data={
                "working_days": "[0, 1, 2, 3, 4, 5]",
                "business_shifts": json.dumps([{"start": "09:30", "end": "20:00"}]),
                "day_overrides": json.dumps(payload),
                "slot_duration": "45",
            },
            follow_redirects=False,
        )
        assert res.status_code == 303

        db_session.refresh(sample_tenant)
        saved = json.loads(sample_tenant.day_overrides)
        assert saved == {
            "0": [{"start": "09:00", "end": "13:00"}],
            "2026-12-24": {"shifts": [{"start": "09:00", "end": "18:00"}], "slot_duration": 30},
            "2026-12-31": {"shifts": [], "slot_duration": 30},
        }
        assert sample_tenant.slot_duration_minutes == 45

        page = client.get("/admin/configuracion")
        assert page.status_code == 200
        assert "Horarios y Duración por Fecha Específica" in page.text
        assert "2026-12-24" in page.text
    finally:
        app.dependency_overrides.clear()


def test_preserved_durations_prevents_overbooking_when_shortening_slots(db_session, sample_tenant, monkeypatch):
    import json
    from fastapi.testclient import TestClient
    from app.admin.router import get_admin_session, get_db, verify_csrf
    from app.main import app

    _freeze_availability_date(monkeypatch, date(2026, 12, 10))
    sample_tenant.slot_duration_minutes = 45
    sample_tenant.business_shifts = json.dumps([{"start": "09:00", "end": "13:00"}])
    db_session.commit()

    srv = Service(
        tenant_id=sample_tenant.id,
        name="Corte",
        duration_minutes=45,
        price=10000,
        active=True,
    )
    db_session.add(srv)
    db_session.commit()
    db_session.refresh(srv)

    # Cliente previo sacó 09:45 cuando duraba 45 min (09:45 -> 10:30)
    prior = create_appointment(db_session, "5491100009999", "Previo", srv.id, date(2026, 12, 24), time(9, 45), sample_tenant.id)
    assert prior is not None

    # Ahora desde el panel cambian el 24/12 a turnos de 30 min
    app.dependency_overrides[get_db] = lambda: db_session
    app.dependency_overrides[get_admin_session] = lambda: sample_tenant
    app.dependency_overrides[verify_csrf] = lambda: None
    try:
        client = TestClient(app)
        res = client.post(
            "/admin/configuracion/horarios",
            data={
                "working_days": "[0, 1, 2, 3, 4, 5]",
                "business_shifts": json.dumps([{"start": "09:00", "end": "13:00"}]),
                "day_overrides": json.dumps({
                    "2026-12-24": {"shifts": [{"start": "09:00", "end": "13:00"}], "slot_duration": 30},
                }),
                "slot_duration": "45",
            },
            follow_redirects=False,
        )
        assert res.status_code == 303
    finally:
        app.dependency_overrides.clear()

    db_session.refresh(sample_tenant)
    slots = get_available_slots(db_session, date(2026, 12, 24), srv.id, sample_tenant.id)
    # 10:15 NO debe ofrecerse porque el turno previo de las 09:45 dura hasta las 10:30
    assert time(10, 15) not in slots
    assert slots == [time(9, 0), time(10, 30), time(11, 0), time(11, 30), time(12, 0), time(12, 30)]

    # Intentar forzar 10:15 debe fallar (cero sobre turnos)
    assert create_appointment(db_session, "5491100008888", "Choque", srv.id, date(2026, 12, 24), time(10, 15), sample_tenant.id) is None

    # Reservar 10:30 y luego 11:00 (cliente nuevo) debe funcionar cada 30 min
    a1 = create_appointment(db_session, "5491100007777", "Nuevo1", srv.id, date(2026, 12, 24), time(10, 30), sample_tenant.id)
    a2 = create_appointment(db_session, "5491100006666", "Nuevo2", srv.id, date(2026, 12, 24), time(11, 0), sample_tenant.id)
    assert a1 is not None
    assert a2 is not None
    # Intentar doble reserva exacta de 10:30 debe fallar
    assert create_appointment(db_session, "5491100005555", "Duplicado", srv.id, date(2026, 12, 24), time(10, 30), sample_tenant.id) is None


def test_admin_manual_appointment_with_custom_time(db_session, sample_tenant):
    from fastapi.testclient import TestClient
    from app.admin.router import get_admin_session, get_db, verify_csrf
    from app.main import app

    srv = Service(
        tenant_id=sample_tenant.id,
        name="Corte",
        duration_minutes=45,
        price=15000,
        active=True,
    )
    db_session.add(srv)
    db_session.commit()
    db_session.refresh(srv)

    app.dependency_overrides[get_db] = lambda: db_session
    app.dependency_overrides[get_admin_session] = lambda: sample_tenant
    app.dependency_overrides[verify_csrf] = lambda: None
    try:
        client = TestClient(app)

        # 1) Horario fuera de grilla / descanso del mediodía (14:20) con formato HH:MM:SS
        res1 = client.post(
            "/admin/turnos/nuevo",
            data={
                "date": "2026-12-18",
                "client_name": "Juan Presencial",
                "client_phone": "",
                "service_id": str(srv.id),
                "time": "14:20:00",
                "is_custom_time": "true",
            },
            follow_redirects=False,
        )
        assert res1.status_code == 303

        # 2) Doble envío accidental del mismo cliente y hora no debe duplicar
        res_dup = client.post(
            "/admin/turnos/nuevo",
            data={
                "date": "2026-12-18",
                "client_name": "Juan Presencial",
                "client_phone": "",
                "service_id": str(srv.id),
                "time": "14:20",
                "is_custom_time": "true",
            },
            follow_redirects=False,
        )
        assert res_dup.status_code == 303

        # 3) Sobre-turno manual del barbero (14:40, solapando con 14:20 de 45 min) y día domingo cerrado (2026-12-20)
        res2 = client.post(
            "/admin/turnos/nuevo",
            data={
                "date": "2026-12-18",
                "client_name": "Amigo SobreTurno",
                "client_phone": "5491199998888",
                "service_id": str(srv.id),
                "time": "14:40",
                "is_custom_time": "true",
            },
            follow_redirects=False,
        )
        assert res2.status_code == 303

        res_sunday = client.post(
            "/admin/turnos/nuevo",
            data={
                "date": "2026-12-20",
                "client_name": "Cliente Domingo",
                "client_phone": "",
                "service_id": str(srv.id),
                "time": "11:15",
                "is_custom_time": "true",
            },
            follow_redirects=False,
        )
        assert res_sunday.status_code == 303
    finally:
        app.dependency_overrides.clear()

    viernes_appts = get_appointments_by_date(db_session, date(2026, 12, 18), sample_tenant.id)
    assert len(viernes_appts) == 2
    assert [(a.client.name, a.time) for a in viernes_appts] == [
        ("Juan Presencial", time(14, 20)),
        ("Amigo SobreTurno", time(14, 40)),
    ]

    domingo_appts = get_appointments_by_date(db_session, date(2026, 12, 20), sample_tenant.id)
    assert len(domingo_appts) == 1
    assert domingo_appts[0].client.name == "Cliente Domingo"
    assert domingo_appts[0].time == time(11, 15)
