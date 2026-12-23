import asyncio
import datetime
import json
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from pywebpush import WebPushException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.admin.router import get_admin_session, get_db, verify_json_csrf
from app.database import Base
from app.main import app
from app.models import Appointment, Client, ConversationState, PushSubscription, Service, Tenant
from app.services import push as push_service
from app.whatsapp import conversation, webhook


@pytest.fixture()
def db_session():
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
def multi_service_tenant(db_session):
    tenant = Tenant(
        name="Benja Test",
        username="benja_opt",
        password_hash="secret",
        wa_phone_number_id="1304736589387130",
        wa_access_token="token",
        owner_phone="5493329386920",
        working_days="[0, 1, 2, 3, 4, 5]",
        business_shifts=json.dumps([{"start": "09:00", "end": "20:00"}]),
        slot_duration_minutes=30,
    )
    db_session.add(tenant)
    db_session.flush()

    s_corte = Service(tenant_id=tenant.id, name="corte", duration_minutes=30, price=18000, active=True)
    s_combo = Service(tenant_id=tenant.id, name="Corte + Barba", duration_minutes=45, price=23000, active=True)
    db_session.add_all([s_corte, s_combo])
    db_session.commit()
    db_session.refresh(s_corte)
    db_session.refresh(s_combo)
    return tenant, s_corte, s_combo


def _freeze_dates(monkeypatch, frozen_dt: datetime.datetime):
    ar_tz = datetime.timezone(datetime.timedelta(hours=-3))

    class FrozenAvailDateTime(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return frozen_dt.astimezone(tz or ar_tz) if tz else frozen_dt.replace(tzinfo=None)

    class FrozenConvDateTime(conversation.datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return frozen_dt.astimezone(tz or ar_tz) if tz else frozen_dt.replace(tzinfo=None)

    monkeypatch.setattr("app.services.availability.datetime", FrozenAvailDateTime)
    monkeypatch.setattr(conversation.datetime, "datetime", FrozenConvDateTime)


def test_conversation_timeout_is_120_minutes(db_session, multi_service_tenant, monkeypatch):
    tenant, _, _ = multi_service_tenant
    conversation.conversations.clear()
    phone = "5491111112222"

    t0 = datetime.datetime(2026, 12, 10, 10, 0)
    monkeypatch.setattr(conversation, "_now_ar", lambda: t0)
    conversation.update_conversation(db_session, tenant.id, phone, "CHOOSING_DATE", {"service_id": 1})

    # A los 90 minutos sigue activa (tanto en memoria como al consultar DB tras cold start)
    t_90 = t0 + datetime.timedelta(minutes=90)
    monkeypatch.setattr(conversation, "_now_ar", lambda: t_90)
    assert conversation.get_conversation(db_session, tenant.id, phone)["state"] == "CHOOSING_DATE"
    conversation.conversations.clear()
    assert conversation.get_conversation(db_session, tenant.id, phone)["state"] == "CHOOSING_DATE"

    # A los 121 minutos vence y vuelve a IDLE
    t_121 = t0 + datetime.timedelta(minutes=121)
    monkeypatch.setattr(conversation, "_now_ar", lambda: t_121)
    assert conversation.get_conversation(db_session, tenant.id, phone)["state"] == "IDLE"


def test_corte_shortcut_and_direct_slots_when_9_or_fewer(db_session, multi_service_tenant, monkeypatch):
    tenant, s_corte, _ = multi_service_tenant
    ar_tz = datetime.timezone(datetime.timedelta(hours=-3))
    _freeze_dates(monkeypatch, datetime.datetime(2026, 12, 10, 10, 0, tzinfo=ar_tz))
    conversation.conversations.clear()

    send_list_mock = AsyncMock()
    send_buttons_mock = AsyncMock()
    send_msg_mock = AsyncMock()
    push_mock = AsyncMock(return_value=1)
    monkeypatch.setattr(conversation, "send_list", send_list_mock)
    monkeypatch.setattr(conversation, "send_reply_buttons", send_buttons_mock)
    monkeypatch.setattr(conversation, "send_message", send_msg_mock)
    monkeypatch.setattr(conversation, "notify_tenant_push", push_mock)

    # 8 horarios mezclados mañana y tarde (<= 9)
    slots_8 = [
        datetime.time(9, 0),
        datetime.time(10, 0),
        datetime.time(11, 0),
        datetime.time(14, 0),
        datetime.time(15, 0),
        datetime.time(16, 0),
        datetime.time(17, 0),
        datetime.time(18, 0),
    ]
    monkeypatch.setattr(conversation, "get_available_slots", lambda db, d, srv_id, tid: slots_8)

    phone = "5491155556666"
    # 1. Hola -> lista con atajo a Corte + Otro servicio + Fiestas + Mis turnos + Cancelar
    asyncio.run(conversation.handle_message(phone, "Lucas", "Hola", "m1", db_session, tenant))
    assert send_list_mock.call_count == 1
    menu_rows = send_list_mock.call_args.args[3][0]["rows"]
    assert [r["id"] for r in menu_rows] == [
        "sacar_turno_corte",
        "otro_servicio",
        "sacar_turno_fiestas",
        "mis_turnos",
        "cancelar_turno",
    ]
    assert all(len(r["title"]) <= 24 for r in menu_rows)

    # 2. Tocar atajo Corte -> saltea CHOOSING_SERVICE y va directo a CHOOSING_DATE con descripciones d/m/yyyy
    asyncio.run(conversation.handle_message(phone, "Lucas", "sacar_turno_corte", "m2", db_session, tenant))
    conv = conversation.get_conversation(db_session, tenant.id, phone)
    assert conv["state"] == "CHOOSING_DATE"
    assert conv["data"]["service_id"] == s_corte.id
    date_rows = send_list_mock.call_args.args[3][0]["rows"]
    assert date_rows[0]["description"] == "10/12/2026"

    # 3. Elegir día con 8 slots -> saltea CHOOSING_PART_OF_DAY y va directo a CHOOSING_TIME con secciones Mañana/Tarde + Volver
    chosen_date_id = date_rows[0]["id"]
    asyncio.run(conversation.handle_message(phone, "Lucas", chosen_date_id, "m3", db_session, tenant))
    conv = conversation.get_conversation(db_session, tenant.id, phone)
    assert conv["state"] == "CHOOSING_TIME"
    assert conv["data"]["direct_from_date"] is True
    time_sections = send_list_mock.call_args.args[3]
    assert [s["title"] for s in time_sections] == ["🌅 Mañana", "☀️ Tarde"]
    assert time_sections[-1]["rows"][-1] == {"id": "back_to_date", "title": "⬅️ Volver"}

    # 4. Escribir "volver" cuando vino directo -> vuelve a la lista de días (CHOOSING_DATE)
    asyncio.run(conversation.handle_message(phone, "Lucas", "volver", "m4", db_session, tenant))
    assert conversation.get_conversation(db_session, tenant.id, phone)["state"] == "CHOOSING_DATE"

    # 5. Volver a elegir día y confirmar un horario -> envía Push al dueño y NO manda plantilla WhatsApp
    asyncio.run(conversation.handle_message(phone, "Lucas", chosen_date_id, "m5", db_session, tenant))
    asyncio.run(conversation.handle_message(phone, "Lucas", "time_15:00:00", "m6", db_session, tenant))
    assert push_mock.call_count == 1
    assert "Nuevo turno: Lucas" in push_mock.call_args.kwargs["title"]

    # 6. Otro servicio -> abre CHOOSING_SERVICE
    asyncio.run(conversation.handle_message(phone, "Lucas", "otro_servicio", "m7", db_session, tenant))
    assert conversation.get_conversation(db_session, tenant.id, phone)["state"] == "CHOOSING_SERVICE"


def test_more_than_9_slots_still_uses_choosing_part_of_day(db_session, multi_service_tenant, monkeypatch):
    tenant, s_corte, _ = multi_service_tenant
    ar_tz = datetime.timezone(datetime.timedelta(hours=-3))
    _freeze_dates(monkeypatch, datetime.datetime(2026, 12, 10, 10, 0, tzinfo=ar_tz))
    conversation.conversations.clear()

    monkeypatch.setattr(conversation, "send_list", AsyncMock())
    slots_10 = [datetime.time(h, 0) for h in range(9, 19)]
    monkeypatch.setattr(conversation, "get_available_slots", lambda db, d, srv_id, tid: slots_10)

    phone = "5491177778888"
    asyncio.run(conversation.handle_message(phone, "Ana", "sacar_turno_corte", "m1", db_session, tenant))
    date_id = conversation.get_conversation(db_session, tenant.id, phone)["data"]["dates"][0]
    asyncio.run(conversation.handle_message(phone, "Ana", f"date_{date_id}", "m2", db_session, tenant))
    assert conversation.get_conversation(db_session, tenant.id, phone)["state"] == "CHOOSING_PART_OF_DAY"


def test_cancellation_and_handoff_send_push_without_whatsapp_template(db_session, multi_service_tenant, monkeypatch):
    tenant, s_corte, _ = multi_service_tenant
    ar_tz = datetime.timezone(datetime.timedelta(hours=-3))
    _freeze_dates(monkeypatch, datetime.datetime(2026, 12, 10, 10, 0, tzinfo=ar_tz))
    conversation.conversations.clear()

    send_msg_mock = AsyncMock()
    send_buttons_mock = AsyncMock()
    push_mock = AsyncMock(return_value=1)
    monkeypatch.setattr(conversation, "send_message", send_msg_mock)
    monkeypatch.setattr(conversation, "send_reply_buttons", send_buttons_mock)
    monkeypatch.setattr(conversation, "notify_tenant_push", push_mock)

    phone = "5493329123456"
    client = Client(tenant_id=tenant.id, phone=phone, name="Pedro")
    db_session.add(client)
    db_session.flush()
    apt = Appointment(
        tenant_id=tenant.id,
        client_id=client.id,
        service_id=s_corte.id,
        date=datetime.date(2026, 12, 28),
        time=datetime.time(15, 0),
        status="confirmed",
    )
    db_session.add(apt)
    db_session.commit()
    db_session.refresh(apt)

    # Cancelación por botón de recordatorio -> Push al dueño
    asyncio.run(conversation.handle_message(phone, "Pedro", f"cancel_apt_{apt.id}", "mc1", db_session, tenant))
    assert push_mock.call_count == 1
    assert "Turno cancelado" in push_mock.call_args.kwargs["title"]

    # Hablar con humano -> Push al dueño y estado HANDOFF guardado
    asyncio.run(conversation.handle_message(phone, "Pedro", "humano", "mh1", db_session, tenant))
    assert push_mock.call_count == 2
    assert "Cliente solicita hablar" in push_mock.call_args.kwargs["title"]
    assert conversation.get_conversation(db_session, tenant.id, phone)["state"] == "HANDOFF"


def test_webhook_deduplicates_message_id(db_session, multi_service_tenant, monkeypatch):
    tenant, _, _ = multi_service_tenant
    webhook.processed_message_ids.clear()
    monkeypatch.setattr(webhook, "WA_APP_SECRET", "")
    monkeypatch.setattr(webhook, "SessionLocal", lambda: db_session)

    process_mock = AsyncMock()
    monkeypatch.setattr(webhook, "process_message", process_mock)

    payload = {
        "entry": [{
            "changes": [{
                "value": {
                    "metadata": {"phone_number_id": tenant.wa_phone_number_id},
                    "contacts": [{"profile": {"name": "Juan"}}],
                    "messages": [{
                        "from": "5493329112233",
                        "id": "wamid.DUP123",
                        "type": "text",
                        "text": {"body": "Hola"},
                    }],
                }
            }]
        }]
    }

    client = TestClient(app)
    r1 = client.post("/webhook", json=payload)
    r2 = client.post("/webhook", json=payload)
    assert r1.status_code == 200
    assert r1.json() == {"status": "ok"}
    assert r2.status_code == 200
    assert r2.json() == {"status": "ok", "duplicate": True}
    assert process_mock.call_count == 1


def test_push_endpoints_and_expired_subscription_cleanup(db_session, multi_service_tenant, monkeypatch):
    tenant, _, _ = multi_service_tenant
    monkeypatch.setenv("VAPID_PUBLIC_KEY", "test-public-key")
    monkeypatch.setenv("VAPID_PRIVATE_KEY", "test-private-key")

    app.dependency_overrides[get_db] = lambda: db_session
    app.dependency_overrides[get_admin_session] = lambda: tenant
    app.dependency_overrides[verify_json_csrf] = lambda: None
    try:
        client = TestClient(app)

        sw = client.get("/sw.js")
        assert sw.status_code == 200
        assert "push" in sw.text

        vk = client.get("/admin/push/vapid-public-key")
        assert vk.status_code == 200
        assert vk.json() == {"public_key": "test-public-key"}

        sub_res = client.post(
            "/admin/push/subscribe",
            json={
                "endpoint": "https://push.example/sub/1",
                "keys": {"p256dh": "key1", "auth": "auth1"},
            },
        )
        assert sub_res.status_code == 200
        assert db_session.query(PushSubscription).filter(PushSubscription.tenant_id == tenant.id).count() == 1

        # Simular 410 Gone al enviar -> limpia automáticamente la suscripción expirada
        class DummyResp:
            status_code = 410

        def fake_send_single(sub_info, payload_str, priv, sub):
            return 410

        monkeypatch.setattr(push_service, "_send_single_webpush", fake_send_single)
        test_res = client.post("/admin/push/test")
        assert test_res.status_code == 200
        assert test_res.json()["sent_count"] == 0
        assert db_session.query(PushSubscription).filter(PushSubscription.tenant_id == tenant.id).count() == 0

        # Volver a suscribir y desuscribir manualmente
        client.post(
            "/admin/push/subscribe",
            json={
                "endpoint": "https://push.example/sub/2",
                "keys": {"p256dh": "key2", "auth": "auth2"},
            },
        )
        unsub = client.post("/admin/push/unsubscribe", json={"endpoint": "https://push.example/sub/2"})
        assert unsub.status_code == 200
        assert db_session.query(PushSubscription).filter(PushSubscription.tenant_id == tenant.id).count() == 0
    finally:
        app.dependency_overrides.clear()
