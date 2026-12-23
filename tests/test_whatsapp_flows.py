import base64
import datetime
import json
import os

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
from app.main import app
from app.models import Appointment, Service, Tenant
from app.whatsapp import conversation, flows


@pytest.fixture()
def db_session(monkeypatch):
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)
    monkeypatch.setattr(flows, "SessionLocal", TestingSessionLocal)
    db = TestingSessionLocal()
    try:
        yield db
    finally:
        db.close()


@pytest.fixture()
def rsa_keys():
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub = priv.public_key()
    priv_pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    return priv, pub, priv_pem


def _encrypt_like_meta(payload: dict, pub_key):
    aes_key = os.urandom(16)
    iv = os.urandom(16)
    encrypted_data = AESGCM(aes_key).encrypt(iv, json.dumps(payload).encode("utf-8"), None)
    encrypted_key = pub_key.encrypt(
        aes_key,
        padding.OAEP(
            mgf=padding.MGF1(algorithm=hashes.SHA256()),
            algorithm=hashes.SHA256(),
            label=None,
        ),
    )
    return (
        {
            "encrypted_aes_key": base64.b64encode(encrypted_key).decode("utf-8"),
            "encrypted_flow_data": base64.b64encode(encrypted_data).decode("utf-8"),
            "initial_vector": base64.b64encode(iv).decode("utf-8"),
        },
        aes_key,
        iv,
    )


def _decrypt_meta_response(resp_b64: str, aes_key: bytes, iv: bytes) -> dict:
    flipped_iv = bytes(b ^ 0xFF for b in iv)
    plaintext = AESGCM(aes_key).decrypt(flipped_iv, base64.b64decode(resp_b64), None)
    return json.loads(plaintext.decode("utf-8"))


def test_flow_endpoint_ping_init_refresh_and_confirm(db_session, rsa_keys, monkeypatch):
    _, pub, priv_pem = rsa_keys
    monkeypatch.setenv("WA_FLOW_PRIVATE_KEY", priv_pem.replace("\n", "\\n"))

    tenant = Tenant(
        id=4,
        name="TurnoFlow",
        username="demo",
        password_hash="secret",
        wa_phone_number_id="1262161203656774",
        wa_access_token="demo-token",
        address="Av. Demo 123",
        working_days="[0,1,2,3,4,5]",
        business_shifts=json.dumps([{"start": "09:30", "end": "12:30"}]),
        slot_duration_minutes=45,
    )
    db_session.add(tenant)
    db_session.flush()

    service = Service(
        tenant_id=tenant.id,
        name="Corte Clásico",
        duration_minutes=30,
        price=8000,
        active=True,
    )
    db_session.add(service)
    db_session.commit()

    sent_confirmations = []

    async def fake_send_message(phone, text, phone_number_id, access_token):
        sent_confirmations.append((phone, text, phone_number_id))
        return {"messages": [{"id": "wamid.ok"}]}

    monkeypatch.setattr(flows, "send_message", fake_send_message)

    client = TestClient(app)

    # 1. Ping
    body, aes_key, iv = _encrypt_like_meta({"version": "3.0", "action": "ping"}, pub)
    res = client.post("/whatsapp/flow", json=body)
    assert res.status_code == 200
    assert _decrypt_meta_response(res.text, aes_key, iv) == {
        "version": "3.0",
        "data": {"status": "active"},
    }

    # 2. INIT
    flow_token = f"t{tenant.id}|543329304923|Santino"
    body, aes_key, iv = _encrypt_like_meta(
        {"version": "3.0", "action": "INIT", "flow_token": flow_token}, pub
    )
    res = client.post("/whatsapp/flow", json=body)
    assert res.status_code == 200
    init_resp = _decrypt_meta_response(res.text, aes_key, iv)
    assert init_resp["screen"] == "BOOKING"
    assert init_resp["data"]["services"][0]["id"] == str(service.id)
    assert len(init_resp["data"]["dates"]) > 0
    assert init_resp["data"]["has_slots"] is True

    chosen_date = init_resp["data"]["dates"][0]["id"]
    chosen_slot = init_resp["data"]["slots"][0]["id"]

    # 3. Confirm booking via data_exchange
    body, aes_key, iv = _encrypt_like_meta(
        {
            "version": "3.0",
            "action": "data_exchange",
            "flow_token": flow_token,
            "data": {
                "step": "confirm",
                "selected_service": str(service.id),
                "selected_date": chosen_date,
                "selected_slot": chosen_slot,
            },
        },
        pub,
    )
    res = client.post("/whatsapp/flow", json=body)
    assert res.status_code == 200
    confirm_resp = _decrypt_meta_response(res.text, aes_key, iv)
    assert confirm_resp["screen"] == "SUCCESS"
    assert "Corte Clásico" in confirm_resp["data"]["summary"]

    apts = db_session.query(Appointment).filter(Appointment.tenant_id == tenant.id).all()
    assert len(apts) == 1
    assert apts[0].date == datetime.date.fromisoformat(chosen_date)
    assert apts[0].time == datetime.time.fromisoformat(chosen_slot)
    assert len(sent_confirmations) == 1
    assert sent_confirmations[0][0] == "543329304923"


def test_only_demo_tenant_uses_flow_when_configured(monkeypatch):
    monkeypatch.setenv("WA_DEMO_FLOW_ID", "123456789")
    demo_tenant = Tenant(id=4, name="TurnoFlow", username="demo", password_hash="x", wa_phone_number_id="1", wa_access_token="t")
    prod_tenant = Tenant(id=2, name="Benja", username="benja.navarro", password_hash="x", wa_phone_number_id="2", wa_access_token="t")

    assert conversation._get_demo_flow_id(demo_tenant) == "123456789"
    assert conversation._get_demo_flow_id(prod_tenant) is None
