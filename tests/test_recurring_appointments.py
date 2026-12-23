from datetime import date, datetime, time, timedelta, timezone
import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.admin.router import get_admin_session, get_db, verify_csrf
from app.database import Base
from app.main import app
from app.models import Appointment, RecurringAppointment, Service, Tenant
from app.services.appointment import create_appointment
from app.services.availability import get_available_slots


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
def setup_tenant_with_recurring(db_session):
    tenant = Tenant(
        name="Benja Test",
        username="benja_test",
        password_hash="secret",
        wa_phone_number_id="999888",
        wa_access_token="token",
        owner_phone="3329386920",
        working_days="[0, 1, 2, 3, 4, 5]",
        business_shifts=json.dumps([{"start": "09:00", "end": "12:00"}]),
        slot_duration_minutes=30,
    )
    db_session.add(tenant)
    db_session.commit()
    db_session.refresh(tenant)

    service = Service(
        tenant_id=tenant.id,
        name="Corte",
        duration_minutes=30,
        price=18000,
        active=True,
    )
    db_session.add(service)
    db_session.commit()
    db_session.refresh(service)

    recurring = RecurringAppointment(
        tenant_id=tenant.id,
        client_name="David Urquiza",
        client_phone="+54 9 3329 53-1464",
        service_id=service.id,
        day_of_week=3,  # Jueves
        time=time(10, 0),
        active=True,
    )
    db_session.add(recurring)
    db_session.commit()
    db_session.refresh(recurring)
    return tenant, service, recurring


def _freeze_dates(monkeypatch, frozen_date: date):
    ar_tz = timezone(timedelta(hours=-3))

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(
                frozen_date.year,
                frozen_date.month,
                frozen_date.day,
                9,
                0,
                0,
                tzinfo=tz or ar_tz,
            )

    monkeypatch.setattr("app.services.availability.datetime", FrozenDateTime)
    monkeypatch.setattr("app.admin.router.datetime", FrozenDateTime)


def test_cancel_single_recurring_occurrence_does_not_resurrect_and_frees_slot(
    db_session, setup_tenant_with_recurring, monkeypatch
):
    tenant, service, _ = setup_tenant_with_recurring
    _freeze_dates(monkeypatch, date(2026, 12, 22))  # Martes

    thursday_this_week = date(2026, 12, 24)
    thursday_next_week = date(2026, 12, 31)

    # Antes de cancelar: 10:00 está bloqueado ambos jueves por la regla fija
    assert time(10, 0) not in get_available_slots(db_session, thursday_this_week, service.id, tenant.id)
    assert time(10, 0) not in get_available_slots(db_session, thursday_next_week, service.id, tenant.id)

    app.dependency_overrides[get_db] = lambda: db_session
    app.dependency_overrides[get_admin_session] = lambda: tenant
    app.dependency_overrides[verify_csrf] = lambda: None
    try:
        client = TestClient(app)

        # 1. Al entrar al jueves 24/12 en el panel, se materializa el turno fijo de las 10:00
        res_open = client.get("/admin?fecha=2026-12-24")
        assert res_open.status_code == 200
        assert "David Urquiza" in res_open.text

        apt = (
            db_session.query(Appointment)
            .filter(
                Appointment.tenant_id == tenant.id,
                Appointment.date == thursday_this_week,
                Appointment.time == time(10, 0),
                Appointment.status == "confirmed",
            )
            .first()
        )
        assert apt is not None

        # 2. Cancelar ese turno puntual desde el panel
        res_cancel = client.post(
            f"/admin/estado/{apt.id}",
            data={"status": "cancelled"},
            follow_redirects=False,
        )
        assert res_cancel.status_code == 303

        # 3. Volver a cargar el panel para 2026-12-24 NO debe resucitar el turno fijo
        res_reload = client.get("/admin?fecha=2026-12-24")
        assert res_reload.status_code == 200
        assert "David Urquiza" not in res_reload.text

        active_at_10 = (
            db_session.query(Appointment)
            .filter(
                Appointment.tenant_id == tenant.id,
                Appointment.date == thursday_this_week,
                Appointment.time == time(10, 0),
                Appointment.status.in_(["confirmed", "pending", "completed"]),
            )
            .all()
        )
        assert active_at_10 == []

        # 4. El jueves siguiente (31/12) sigue manteniendo el turno fijo normalmente
        res_next = client.get("/admin?fecha=2026-12-31")
        assert res_next.status_code == 200
        assert "David Urquiza" in res_next.text
    finally:
        app.dependency_overrides.clear()

    # 5. El horario 10:00 queda disponible el 24/12, pero sigue ocupado el 31/12
    assert time(10, 0) in get_available_slots(db_session, thursday_this_week, service.id, tenant.id)
    assert time(10, 0) not in get_available_slots(db_session, thursday_next_week, service.id, tenant.id)

    # 6. Otro cliente puede reservar ese hueco liberado el 24/12
    other_apt = create_appointment(
        db_session,
        "543329112233",
        "Otro Cliente",
        service.id,
        thursday_this_week,
        time(10, 0),
        tenant.id,
    )
    assert other_apt is not None
    assert time(10, 0) not in get_available_slots(db_session, thursday_this_week, service.id, tenant.id)

    # 7. Si el nuevo cliente también cancela, David Urquiza sigue cancelado para el 24/12
    other_apt.status = "cancelled"
    db_session.commit()
    assert time(10, 0) in get_available_slots(db_session, thursday_this_week, service.id, tenant.id)


def test_cancel_recurring_without_phone_uses_fijo_fallback(db_session, setup_tenant_with_recurring, monkeypatch):
    tenant, service, recurring = setup_tenant_with_recurring
    recurring.client_phone = ""
    db_session.commit()
    _freeze_dates(monkeypatch, date(2026, 12, 22))

    app.dependency_overrides[get_db] = lambda: db_session
    app.dependency_overrides[get_admin_session] = lambda: tenant
    app.dependency_overrides[verify_csrf] = lambda: None
    try:
        client = TestClient(app)
        client.get("/admin?fecha=2026-12-24")
        apt = (
            db_session.query(Appointment)
            .filter(
                Appointment.tenant_id == tenant.id,
                Appointment.date == date(2026, 12, 24),
                Appointment.time == time(10, 0),
            )
            .first()
        )
        assert apt is not None

        client.post(f"/admin/estado/{apt.id}", data={"status": "cancelled"}, follow_redirects=False)
        res_reload = client.get("/admin?fecha=2026-12-24")
        assert "David Urquiza" not in res_reload.text
    finally:
        app.dependency_overrides.clear()

    assert time(10, 0) in get_available_slots(db_session, date(2026, 12, 24), service.id, tenant.id)
