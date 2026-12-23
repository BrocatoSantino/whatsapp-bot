import base64
import datetime
import json
import logging
import os

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import APIRouter, HTTPException, Request, Response

from app.database import SessionLocal
from app.models import Tenant
from app.services.appointment import create_appointment, get_all_services
from app.services.availability import get_available_dates, get_available_slots
from app.whatsapp.client import send_message
from app.whatsapp.conversation import DIAS, MESES, format_date, format_time

router = APIRouter()
logger = logging.getLogger(__name__)

AR_TZ = datetime.timezone(datetime.timedelta(hours=-3))

FLOW_JSON_DEFINITION = {
    "version": "7.3",
    "data_api_version": "3.0",
    "routing_model": {
        "BOOKING": ["SUCCESS"],
        "SUCCESS": [],
    },
    "screens": [
        {
            "id": "BOOKING",
            "title": "Sacar turno",
            "data": {
                "services": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "title": {"type": "string"},
                        },
                    },
                    "__example__": [{"id": "9", "title": "Corte Clásico ($8.000)"}],
                },
                "dates": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "title": {"type": "string"},
                        },
                    },
                    "__example__": [{"id": "2026-12-24", "title": "Jueves 24 Dic"}],
                },
                "slots": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "title": {"type": "string"},
                        },
                    },
                    "__example__": [{"id": "10:00:00", "title": "10:00"}],
                },
                "has_slots": {"type": "boolean", "__example__": True},
                "status_text": {"type": "string", "__example__": "Elegí servicio y fecha para ver horarios."},
                "selected_service": {"type": "string", "__example__": "9"},
                "selected_date": {"type": "string", "__example__": "2026-12-24"},
            },
            "layout": {
                "type": "SingleColumnLayout",
                "children": [
                    {
                        "type": "Form",
                        "name": "booking_form",
                        "init-values": {
                            "selected_service": "${data.selected_service}",
                            "selected_date": "${data.selected_date}",
                        },
                        "children": [
                            {"type": "TextHeading", "text": "Reservá tu lugar"},
                            {"type": "TextCaption", "text": "${data.status_text}"},
                            {
                                "type": "Dropdown",
                                "label": "Servicio",
                                "name": "selected_service",
                                "required": True,
                                "data-source": "${data.services}",
                                "on-select-action": {
                                    "name": "data_exchange",
                                    "payload": {
                                        "step": "refresh_slots",
                                        "selected_service": "${form.selected_service}",
                                        "selected_date": "${form.selected_date}",
                                    },
                                },
                            },
                            {
                                "type": "Dropdown",
                                "label": "Día",
                                "name": "selected_date",
                                "required": True,
                                "data-source": "${data.dates}",
                                "on-select-action": {
                                    "name": "data_exchange",
                                    "payload": {
                                        "step": "refresh_slots",
                                        "selected_service": "${form.selected_service}",
                                        "selected_date": "${form.selected_date}",
                                    },
                                },
                            },
                            {
                                "type": "Dropdown",
                                "label": "Horario disponible",
                                "name": "selected_slot",
                                "required": True,
                                "enabled": "${data.has_slots}",
                                "data-source": "${data.slots}",
                            },
                            {
                                "type": "Footer",
                                "label": "Confirmar turno",
                                "enabled": "${data.has_slots}",
                                "on-click-action": {
                                    "name": "data_exchange",
                                    "payload": {
                                        "step": "confirm",
                                        "selected_service": "${form.selected_service}",
                                        "selected_date": "${form.selected_date}",
                                        "selected_slot": "${form.selected_slot}",
                                    },
                                },
                            },
                        ],
                    }
                ],
            },
        },
        {
            "id": "SUCCESS",
            "title": "¡Turno confirmado!",
            "terminal": True,
            "data": {
                "summary": {
                    "type": "string",
                    "__example__": "Corte Clásico - Jueves 24 Dic a las 10:00",
                }
            },
            "layout": {
                "type": "SingleColumnLayout",
                "children": [
                    {"type": "TextHeading", "text": "✅ ¡Listo, turno confirmado!"},
                    {"type": "TextBody", "text": "${data.summary}"},
                    {
                        "type": "Footer",
                        "label": "Cerrar",
                        "on-click-action": {
                            "name": "complete",
                            "payload": {"status": "confirmed"},
                        },
                    },
                ],
            },
        },
    ],
}


def _load_private_key():
    raw_key = os.getenv("WA_FLOW_PRIVATE_KEY", "").strip().strip('"').strip("'")
    if not raw_key:
        raise RuntimeError("WA_FLOW_PRIVATE_KEY no está configurada")
    # Soportar clave PEM con '\n' escapados en variables de entorno
    pem_bytes = raw_key.replace("\\n", "\n").encode("utf-8")
    return serialization.load_pem_private_key(pem_bytes, password=None)


def decrypt_flow_request(body: dict, private_key=None) -> tuple[dict, bytes, bytes]:
    """Descifra el sobre RSA-OAEP + AES-GCM enviado por Meta Flows."""
    if private_key is None:
        private_key = _load_private_key()

    encrypted_aes_key = base64.b64decode(body["encrypted_aes_key"])
    encrypted_flow_data = base64.b64decode(body["encrypted_flow_data"])
    iv = base64.b64decode(body["initial_vector"])

    aes_key = private_key.decrypt(
        encrypted_aes_key,
        padding.OAEP(
            mgf=padding.MGF1(algorithm=hashes.SHA256()),
            algorithm=hashes.SHA256(),
            label=None,
        ),
    )
    plaintext = AESGCM(aes_key).decrypt(iv, encrypted_flow_data, None)
    return json.loads(plaintext.decode("utf-8")), aes_key, iv


def encrypt_flow_response(payload: dict, aes_key: bytes, iv: bytes) -> str:
    """Cifra la respuesta usando AES-GCM con el IV invertido bit a bit."""
    flipped_iv = bytes(b ^ 0xFF for b in iv)
    plaintext = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    encrypted = AESGCM(aes_key).encrypt(flipped_iv, plaintext, None)
    return base64.b64encode(encrypted).decode("utf-8")


def _parse_flow_token(flow_token: str | None) -> tuple[int, str, str]:
    """Extrae (tenant_id, phone, name) de flow_token='t<id>|<phone>|<name>', con fallback al tenant demo."""
    if flow_token and flow_token.startswith("t") and "|" in flow_token:
        parts = flow_token.split("|", 2)
        if len(parts) >= 2 and parts[0][1:].isdigit():
            tid = int(parts[0][1:])
            phone = parts[1]
            name = parts[2] if len(parts) > 2 else ""
            return tid, phone, name
    return 4, "", ""


def _build_booking_data(db, tenant_id: int, selected_service_id: int | None = None, selected_date_iso: str | None = None) -> dict:
    services = get_all_services(db, tenant_id)
    service_items = []
    for s in services:
        price_fmt = f"${s.price:,.0f}".replace(",", ".")
        service_items.append({"id": str(s.id), "title": f"{s.name[:16]} ({price_fmt})"[:30]})

    if not services:
        return {
            "services": [],
            "dates": [],
            "slots": [],
            "has_slots": False,
            "status_text": "No hay servicios disponibles por el momento.",
            "selected_service": "",
            "selected_date": "",
        }

    svc_id = selected_service_id or services[0].id
    if not any(s.id == svc_id for s in services):
        svc_id = services[0].id

    all_dates = get_available_dates(db, tenant_id, days_ahead=14)
    today = datetime.datetime.now(AR_TZ).date()
    tomorrow = today + datetime.timedelta(days=1)

    dates_with_slots = []
    for d in all_dates:
        slots_for_day = get_available_slots(db, d, svc_id, tenant_id)
        if slots_for_day:
            dates_with_slots.append((d, slots_for_day))

    if not dates_with_slots:
        return {
            "services": service_items,
            "dates": [],
            "slots": [],
            "has_slots": False,
            "status_text": "No hay horarios disponibles en las próximas 2 semanas.",
            "selected_service": str(svc_id),
            "selected_date": "",
        }

    date_items = []
    slots_by_iso = {}
    for d, slots_for_day in dates_with_slots:
        if d == today:
            label = f"Hoy ({d.day}/{d.month})"
        elif d == tomorrow:
            label = f"Mañana ({d.day}/{d.month})"
        else:
            label = f"{DIAS[d.weekday()]} {d.day} {MESES[d.month - 1]}"
        iso = d.isoformat()
        date_items.append({"id": iso, "title": label[:30]})
        slots_by_iso[iso] = slots_for_day

    chosen_iso = selected_date_iso if selected_date_iso in slots_by_iso else date_items[0]["id"]
    chosen_date = datetime.date.fromisoformat(chosen_iso)
    slots = slots_by_iso[chosen_iso]
    slot_items = [{"id": t.isoformat(), "title": format_time(t)} for t in slots]

    status_text = f"Elegí horario para el {format_date(chosen_date)}:"

    return {
        "services": service_items,
        "dates": date_items,
        "slots": slot_items,
        "has_slots": bool(slot_items),
        "status_text": status_text,
        "selected_service": str(svc_id),
        "selected_date": chosen_iso,
    }


async def process_flow_payload(decrypted: dict, db) -> dict:
    action = decrypted.get("action")
    version = decrypted.get("version", "3.0")

    if action == "ping":
        return {"version": version, "data": {"status": "active"}}

    flow_token = decrypted.get("flow_token")
    tenant_id, phone, client_name = _parse_flow_token(flow_token)
    tenant = db.query(Tenant).filter(Tenant.id == tenant_id).first()
    if not tenant:
        tenant = db.query(Tenant).filter(Tenant.username == "demo").first()
    if not tenant:
        return {"version": version, "screen": "BOOKING", "data": {"services": [], "dates": [], "slots": [], "has_slots": False, "status_text": "Barbería no encontrada.", "selected_service": "", "selected_date": ""}}

    data = decrypted.get("data") or {}

    if action == "INIT":
        booking_data = _build_booking_data(db, tenant.id)
        return {"version": version, "screen": "BOOKING", "data": booking_data}

    if action == "data_exchange":
        step = data.get("step", "refresh_slots")
        svc_raw = data.get("selected_service")
        svc_id = int(svc_raw) if svc_raw and str(svc_raw).isdigit() else None
        date_iso = data.get("selected_date")

        if step == "confirm":
            slot_iso = data.get("selected_slot")
            if svc_id and date_iso and slot_iso:
                chosen_date = datetime.date.fromisoformat(date_iso)
                chosen_time = datetime.time.fromisoformat(slot_iso)
                client_phone = phone or "demo_preview"
                appointment = create_appointment(
                    db,
                    client_phone,
                    client_name,
                    svc_id,
                    chosen_date,
                    chosen_time,
                    tenant.id,
                )
                if appointment:
                    svc = appointment.service
                    svc_name = svc.name if svc else "Turno"
                    price_fmt = f"${svc.price:,.0f}".replace(",", ".") if svc and svc.price else ""
                    summary = f"{svc_name} — {format_date(chosen_date)} a las {format_time(chosen_time)}"

                    if phone:
                        price_line = f"\n💰 {price_fmt}" if price_fmt else ""
                        address_line = f"\n📍 {tenant.address}" if getattr(tenant, "address", None) else ""
                        msg = (
                            f"✅ *¡Listo, turno confirmado!*\n\n"
                            f"📅 {format_date(chosen_date)}\n"
                            f"🕐 {format_time(chosen_time)}\n"
                            f"✂️ {svc_name}{price_line}{address_line}\n\n"
                            f"Te esperamos en *{tenant.name}* 💈"
                        )
                        try:
                            await send_message(phone, msg, tenant.wa_phone_number_id, tenant.wa_access_token)
                        except Exception as exc:
                            logger.error(f"Error enviando confirmación tras Flow a {phone}: {exc}")

                    return {"version": version, "screen": "SUCCESS", "data": {"summary": summary}}

            booking_data = _build_booking_data(db, tenant.id, svc_id, date_iso)
            booking_data["status_text"] = "Ese horario se ocupó recién. Elegí otro por favor:"
            return {"version": version, "screen": "BOOKING", "data": booking_data}

        booking_data = _build_booking_data(db, tenant.id, svc_id, date_iso)
        return {"version": version, "screen": "BOOKING", "data": booking_data}

    return {"version": version, "data": {"status": "active"}}


@router.post("/whatsapp/flow")
async def whatsapp_flow_endpoint(request: Request):
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    try:
        decrypted, aes_key, iv = decrypt_flow_request(body)
    except Exception as exc:
        logger.error(f"Error descifrando payload de Flow: {exc}")
        raise HTTPException(status_code=421, detail="Decryption failed")

    db = SessionLocal()
    try:
        response_payload = await process_flow_payload(decrypted, db)
    finally:
        db.close()

    encrypted_b64 = encrypt_flow_response(response_payload, aes_key, iv)
    return Response(content=encrypted_b64, media_type="text/plain")
