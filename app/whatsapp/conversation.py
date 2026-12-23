import os
import re
import datetime
import logging
import json as json_module
from sqlalchemy.orm import Session
from app.whatsapp.client import send_message, send_reply_buttons, send_list, send_template_message, send_flow_message
from app.services.appointment import (
    get_or_create_client,
    create_appointment,
    get_client_appointments,
    cancel_appointment,
    get_all_services
)
from app.services.availability import get_available_dates, get_available_slots, get_specific_available_dates
from app.models import Tenant, ConversationState, Appointment
from app.database import SessionLocal

ar_tz = datetime.timezone(datetime.timedelta(hours=-3))

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Estado de conversaciones en memoria
# ---------------------------------------------------------------------------
from cachetools import TTLCache
conversations = TTLCache(maxsize=10000, ttl=600)

DIAS = ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"]
MESES = ["Ene", "Feb", "Mar", "Abr", "May", "Jun", "Jul", "Ago", "Sep", "Oct", "Nov", "Dic"]

HUMAN_KEYWORDS = {'humano', 'persona', 'hablar', 'ayuda', 'recepcion', 'dueño', 'encargado'}
MENU_KEYWORDS = {'menu', 'menú', 'hola', 'inicio', 'volver', 'empezar'}

HOLIDAY_BOOKING_DATES = [
    datetime.date(2026, 12, 23),
    datetime.date(2026, 12, 24),
    datetime.date(2026, 12, 30),
    datetime.date(2026, 12, 31),
]
HOLIDAY_TRIGGER_VALUES = ("sacar_turno_fiestas", "fiestas", "4")

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def format_date(d: datetime.date) -> str:
    return f"{DIAS[d.weekday()]} {d.day} {MESES[d.month - 1]}"

def format_time(t: datetime.time) -> str:
    return t.strftime("%H:%M")

def parse_user_time(text: str) -> datetime.time | None:
    """Interpreta texto libre del usuario como un horario.
    Soporta: '16', '16:30', '16.30', 'a las 16 hs', etc."""
    text = text.strip().lower()
    text = re.sub(r'\b(a las|hs|horas|hrs|h)\b', '', text).strip()

    # HH:MM o HH.MM
    match = re.match(r'^(\d{1,2})[:\.](\d{2})$', text)
    if match:
        h, m = int(match.group(1)), int(match.group(2))
        if 0 <= h <= 23 and 0 <= m <= 59:
            return datetime.time(h, m)

    # Solo HH
    match = re.match(r'^(\d{1,2})$', text)
    if match:
        h = int(match.group(1))
        if 0 <= h <= 23:
            return datetime.time(h, 0)

    return None

# ---------------------------------------------------------------------------
# Gestión de estado (persistido en base de datos)
# ---------------------------------------------------------------------------

def _get_db_state(db: Session, tenant_id: int, phone: str) -> ConversationState | None:
    """Busca el estado de conversación en la base de datos."""
    return db.query(ConversationState).filter(
        ConversationState.tenant_id == tenant_id,
        ConversationState.phone == phone
    ).first()

def get_conversation(db: Session, tenant_id: int, phone: str) -> dict:
    now = datetime.datetime.now(ar_tz).replace(tzinfo=None)
    
    # 1) Intentar leer de caché en memoria (rápido)
    key = (tenant_id, phone)
    if key in conversations:
        conv = conversations[key]
        if now - conv["last_activity"] > datetime.timedelta(minutes=10):
            reset_conversation(db, tenant_id, phone)
        else:
            conv["last_activity"] = now
            return conv
    
    # 2) Si no está en memoria, buscar en la base de datos
    try:
        db_state = _get_db_state(db, tenant_id, phone)
        if db_state and (now - db_state.last_activity) <= datetime.timedelta(minutes=10):
            conv = {
                "state": db_state.state,
                "data": json_module.loads(db_state.data_json) if db_state.data_json else {},
                "last_activity": db_state.last_activity
            }
            conversations[key] = conv
            return conv
    except Exception as e:
        logger.error(f"Error leyendo estado de base de datos: {e}")
    
    # 3) Si no existe en ningún lado, crear nuevo
    conversations[key] = {
        "state": "IDLE",
        "data": {},
        "last_activity": now
    }
    return conversations[key]

def update_conversation(db: Session, tenant_id: int, phone: str, state: str, data: dict = None):
    now = datetime.datetime.now(ar_tz).replace(tzinfo=None)
    key = (tenant_id, phone)
    
    # Actualizar caché en memoria
    if key not in conversations:
        conversations[key] = {"state": state, "data": data or {}, "last_activity": now}
    else:
        conversations[key]["state"] = state
        if data is not None:
            conversations[key]["data"] = data
        conversations[key]["last_activity"] = now
    
    # Persistir en base de datos
    try:
        db_state = _get_db_state(db, tenant_id, phone)
        if db_state:
            db_state.state = state
            if data is not None:
                db_state.data_json = json_module.dumps(data)
            db_state.last_activity = now
        else:
            db_state = ConversationState(
                tenant_id=tenant_id,
                phone=phone,
                state=state,
                data_json=json_module.dumps(data or {}),
                last_activity=now
            )
            db.add(db_state)
        db.commit()
    except Exception as e:
        logger.error(f"Error persistiendo estado de conversación: {e}")
        db.rollback()

def reset_conversation(db: Session, tenant_id: int, phone: str):
    now = datetime.datetime.now(ar_tz).replace(tzinfo=None)
    key = (tenant_id, phone)
    
    # Resetear caché en memoria
    if key in conversations:
        del conversations[key]
    
    # Resetear en base de datos
    try:
        db_state = _get_db_state(db, tenant_id, phone)
        if db_state:
            db_state.state = "IDLE"
            db_state.data_json = "{}"
            db_state.last_activity = now
            db.commit()
    except Exception as e:
        logger.error(f"Error reseteando estado de conversación: {e}")
        db.rollback()

# ---------------------------------------------------------------------------
# Handler principal
# ---------------------------------------------------------------------------

async def handle_message(phone: str, name: str, message: str, message_id: str, db: Session, tenant: Tenant):
    try:
        if message == "FLOW_COMPLETED":
            reset_conversation(db, tenant.id, phone)
            return

        msg = message.strip().lower()

        # --- Manejo de audios/imágenes ---
        if msg == "unsupported_media":
            await send_message(phone, "Lo siento, soy un bot y todavía no sé escuchar audios ni ver fotos 😅\nPor favor, escribime por texto o escribí *menu*.", tenant.wa_phone_number_id, tenant.wa_access_token)
            return

        # --- Hablar con humano (funciona desde cualquier estado) ---
        if msg in HUMAN_KEYWORDS:
            await _handle_human_handoff(phone, name, tenant)
            return

        # --- Volver al menú (funciona desde cualquier estado) ---
        if msg in MENU_KEYWORDS:
            reset_conversation(db, tenant.id, phone)

        # --- Acciones directas (botones de recordatorio / cancelar flujo) ---
        if msg == "cancel_flow" or msg == "cancelar reserva":
            await send_message(phone, "🚫 Reserva cancelada. Escribí *menu* si necesitás algo más.", tenant.wa_phone_number_id, tenant.wa_access_token)
            reset_conversation(db, tenant.id, phone)
            return

        if msg.startswith("confirm_apt_"):
            await send_message(phone, "✅ ¡Genial! Te esperamos mañana. ¡Gracias por confirmar! 💈", tenant.wa_phone_number_id, tenant.wa_access_token)
            reset_conversation(db, tenant.id, phone)
            return

        if msg.startswith("cancel_apt_"):
            try:
                apt_id = int(msg.split("_")[2])
                apt = db.query(Appointment).filter(Appointment.id == apt_id, Appointment.tenant_id == tenant.id).first()
                success = cancel_appointment(db, apt_id, phone, tenant.id)
                if success:
                    await send_message(phone, "❌ Turno cancelado correctamente. ¡Gracias por avisar!", tenant.wa_phone_number_id, tenant.wa_access_token)
                    if apt:
                        await _notify_owner_cancellation(tenant, apt, name)
                else:
                    await send_message(phone, "No pudimos cancelar el turno 😕 Escribí *menu*.", tenant.wa_phone_number_id, tenant.wa_access_token)
            except Exception as e:
                logger.error(f"Error procesando cancel_apt_: {e}")
            reset_conversation(db, tenant.id, phone)
            return

        if msg.startswith("reschedule_apt_"):
            try:
                apt_id = int(msg.split("_")[2])
                apt = db.query(Appointment).filter(Appointment.id == apt_id, Appointment.tenant_id == tenant.id).first()
                success = cancel_appointment(db, apt_id, phone, tenant.id)
                if success:
                    await send_message(phone, "🔄 Ok, cancelamos el de mañana. Vamos a reprogramarlo:", tenant.wa_phone_number_id, tenant.wa_access_token)
                    if apt:
                        await _notify_owner_cancellation(tenant, apt, name)
                    update_conversation(db, tenant.id, phone, "MENU")
                    await _handle_menu(phone, "sacar_turno", get_conversation(db, tenant.id, phone), db, tenant)
                    return
                else:
                    await send_message(phone, "No pudimos reprogramar el turno 😕 Escribí *menu*.", tenant.wa_phone_number_id, tenant.wa_access_token)
            except Exception as e:
                logger.error(f"Error procesando reschedule_apt_: {e}")
            reset_conversation(db, tenant.id, phone)
            return

        conv = get_conversation(db, tenant.id, phone)
        state = conv["state"]
        
        if state == "HANDOFF":
            return

        get_or_create_client(db, phone, name, tenant.id)

        if state == "IDLE":
            # Aceptar acciones directas desde botones de confirmación previos
            if msg in ("sacar_turno", "1", *HOLIDAY_TRIGGER_VALUES):
                update_conversation(db, tenant.id, phone, "MENU")
                await _handle_menu(phone, msg, get_conversation(db, tenant.id, phone), db, tenant)
            elif msg in ("mis_turnos", "2"):
                update_conversation(db, tenant.id, phone, "MENU")
                await _handle_menu(phone, msg, get_conversation(db, tenant.id, phone), db, tenant)
            elif msg in ("cancelar_turno", "cancelar", "3"):
                update_conversation(db, tenant.id, phone, "MENU")
                await _handle_menu(phone, msg, get_conversation(db, tenant.id, phone), db, tenant)
            else:
                await _handle_idle(phone, name, db, tenant)

        elif state == "MENU":
            await _handle_menu(phone, msg, conv, db, tenant)
        elif state == "CHOOSING_SERVICE":
            await _handle_choosing_service(phone, msg, conv, db, tenant)
        elif state == "CHOOSING_DATE":
            await _handle_choosing_date(phone, msg, conv, db, tenant)
        elif state == "CHOOSING_PART_OF_DAY":
            await _handle_choosing_part_of_day(phone, msg, conv, db, tenant)
        elif state == "CHOOSING_TIME":
            await _handle_choosing_time(phone, name, msg, conv, db, tenant)
        elif state == "CANCEL_CHOOSING":
            await _handle_cancel(phone, msg, conv, db, tenant)
        else:
            reset_conversation(db, tenant.id, phone)
            await _handle_idle(phone, name, db, tenant)

    except Exception as e:
        logger.error(f"Error handling message for {phone}: {e}")
        try:
            await send_message(phone, "❌ ¡Ups! Hubo un error. Escribí *menu* para volver a empezar.", tenant.wa_phone_number_id, tenant.wa_access_token)
        except Exception:
            logger.error(f"No se pudo enviar mensaje de error a {phone}")
        reset_conversation(db, tenant.id, phone)

# ---------------------------------------------------------------------------
# IDLE → Mostrar menú con botones
# ---------------------------------------------------------------------------

def _get_demo_flow_id(tenant: Tenant) -> str | None:
    if getattr(tenant, "username", None) != "demo":
        return None
    flow_id = os.getenv("WA_DEMO_FLOW_ID", "").strip()
    return flow_id or None


async def _send_demo_booking_flow(phone: str, name: str, tenant: Tenant, flow_id: str) -> bool:
    greeting = f"¡Hola {name}!" if name else "¡Hola!"
    body = (
        f"💈 {greeting} Soy el asistente de *{tenant.name}*.\n\n"
        f"Tocá el botón para sacar turno sin salir de WhatsApp 👇\n\n"
        f"_(También podés escribir *mis turnos* o *cancelar*)_"
    )
    try:
        await send_flow_message(
            phone=phone,
            body=body,
            flow_id=flow_id,
            flow_cta="📅 Sacar turno",
            flow_token=f"t{tenant.id}|{phone}|{name or ''}",
            phone_number_id=tenant.wa_phone_number_id,
            access_token=tenant.wa_access_token,
            mode=os.getenv("WA_DEMO_FLOW_MODE", "draft"),
        )
        return True
    except Exception as exc:
        logger.warning(f"No se pudo enviar WhatsApp Flow en demo (fallback a menú clásico): {exc}")
        return False


async def _handle_idle(phone: str, name: str, db: Session, tenant: Tenant):
    demo_flow_id = _get_demo_flow_id(tenant)
    if demo_flow_id:
        if await _send_demo_booking_flow(phone, name, tenant, demo_flow_id):
            update_conversation(db, tenant.id, phone, "MENU")
            return

    greeting = f"¡Hola {name}!" if name else "¡Hola!"
    display_phone = tenant.owner_phone
    if display_phone and display_phone.startswith("549"):
        display_phone = display_phone[3:]
    address_line = f"\n📍 {tenant.address}" if getattr(tenant, "address", None) else ""
    contact_msg = f"\n📞 Si necesitás contactar a un humano, podés hablar al: {display_phone}" if display_phone else ""
    body = (f"💈 {greeting} Soy el asistente de *{tenant.name}*{address_line}{contact_msg}\n\n"
            f"¿Qué necesitás?")

    holiday_dates = get_specific_available_dates(db, tenant.id, HOLIDAY_BOOKING_DATES)
    if holiday_dates:
        if len(holiday_dates) == 1:
            holiday_desc = f"{holiday_dates[0].day} de diciembre"
        else:
            days_prefix = ", ".join(str(d.day) for d in holiday_dates[:-1])
            holiday_desc = f"{days_prefix} y {holiday_dates[-1].day} de diciembre"

        sections = [{
            "title": "Opciones disponibles",
            "rows": [
                {"id": "sacar_turno", "title": "📅 Sacar turno"},
                {"id": "sacar_turno_fiestas", "title": "🎄 Turno para Fiestas", "description": holiday_desc},
                {"id": "mis_turnos", "title": "📋 Mis turnos"},
                {"id": "cancelar_turno", "title": "❌ Cancelar turno"},
            ]
        }]
        await send_list(phone, body, "Ver opciones", sections, tenant.wa_phone_number_id, tenant.wa_access_token)
    else:
        buttons = [
            {"id": "sacar_turno", "title": "📅 Sacar turno"},
            {"id": "mis_turnos", "title": "📋 Mis turnos"},
            {"id": "cancelar_turno", "title": "❌ Cancelar turno"},
        ]
        await send_reply_buttons(phone, body, buttons, tenant.wa_phone_number_id, tenant.wa_access_token)

    update_conversation(db, tenant.id, phone, "MENU")

# ---------------------------------------------------------------------------
# MENU → Elegir acción
# ---------------------------------------------------------------------------

async def _handle_menu(phone: str, message: str, conv: dict, db: Session, tenant: Tenant):

    # ---- SACAR TURNO ----
    if message in ("sacar_turno", "1", *HOLIDAY_TRIGGER_VALUES):
        demo_flow_id = _get_demo_flow_id(tenant)
        if demo_flow_id:
            if await _send_demo_booking_flow(phone, "", tenant, demo_flow_id):
                return
        holiday_mode = message in HOLIDAY_TRIGGER_VALUES
        services = get_all_services(db, tenant.id)
        if not services:
            await send_message(phone, "No hay servicios disponibles ahora mismo 😕\nEscribí *menu* para volver.", tenant.wa_phone_number_id, tenant.wa_access_token)
            reset_conversation(db, tenant.id, phone)
            return

        if len(services) == 1:
            # Si hay solo un servicio, salteamos la selección
            default_service = services[0]
            service_id = default_service.id
            service_name = default_service.name
            price_fmt = f"${default_service.price:,.0f}".replace(",", ".")

            await _send_date_list(phone, service_id, service_name, price_fmt, db, tenant, holiday_mode=holiday_mode)
        else:
            # Si hay 2 o más servicios, mostramos lista para elegir
            rows = []
            services_data = []
            for s in services[:10]: # Máximo 10 servicios en la lista
                price_fmt = f"${s.price:,.0f}".replace(",", ".")
                rows.append({
                    "id": f"srv_{s.id}",
                    "title": s.name[:24], # WhatsApp limita a 24 chars
                    "description": price_fmt
                })
                services_data.append({"id": s.id, "name": s.name, "price_fmt": price_fmt})
                
            rows.append({
                "id": "cancel_flow",
                "title": "⬅️ Volver"
            })
            
            sections = [{"title": "Servicios disponibles", "rows": rows}]
            await send_list(
                phone,
                "💈 *¿Qué servicio estás buscando?*\n\nElegí una opción de la lista:",
                "Ver servicios",
                sections,
                tenant.wa_phone_number_id,
                tenant.wa_access_token
            )
            update_conversation(db, tenant.id, phone, "CHOOSING_SERVICE", {"services": services_data, "holiday_mode": holiday_mode})

    # ---- MIS TURNOS ----
    elif message in ("mis_turnos", "2"):
        appointments = get_client_appointments(db, phone, tenant.id)
        if not appointments:
            await send_message(phone, "No tenés turnos agendados 📭\n\n_Escribí *menu* para volver._", tenant.wa_phone_number_id, tenant.wa_access_token)
        else:
            lines = ["📅 *Tus próximos turnos:*\n"]
            for apt in appointments:
                lines.append(f"• {format_date(apt.date)} a las {format_time(apt.time)} - {apt.service.name}")
            lines.append("\n_Escribí *menu* para volver._")
            await send_message(phone, "\n".join(lines), tenant.wa_phone_number_id, tenant.wa_access_token)
        reset_conversation(db, tenant.id, phone)

    # ---- CANCELAR ----
    elif message in ("cancelar_turno", "cancelar", "3"):
        appointments = get_client_appointments(db, phone, tenant.id)
        if not appointments:
            await send_message(phone, "No tenés turnos para cancelar 📭\n\n_Escribí *menu* para volver._", tenant.wa_phone_number_id, tenant.wa_access_token)
            reset_conversation(db, tenant.id, phone)
            return

        rows = []
        cancel_data = []
        for apt in appointments:
            title = f"{apt.date.day} {MESES[apt.date.month - 1]} - {format_time(apt.time)}"
            rows.append({
                "id": f"apt_{apt.id}",
                "title": title,
                "description": apt.service.name if apt.service else ""
            })
            cancel_data.append(apt.id)

        sections = [{"title": "Tus turnos", "rows": rows}]
        await send_list(phone, "❌ *¿Cuál turno querés cancelar?*", "Ver turnos", sections, tenant.wa_phone_number_id, tenant.wa_access_token)
        update_conversation(db, tenant.id, phone, "CANCEL_CHOOSING", {"appointments": cancel_data})

    else:
        await send_message(phone, "No entendí 🤔 Tocá un botón o escribí *menu* para ver las opciones.", tenant.wa_phone_number_id, tenant.wa_access_token)

# ---------------------------------------------------------------------------
# CHOOSING_SERVICE → Elegir servicio
# ---------------------------------------------------------------------------

async def _handle_choosing_service(phone: str, message: str, conv: dict, db: Session, tenant: Tenant):
    services_data = conv["data"].get("services", [])
    chosen_service = None

    # Intentar por ID interactivo (srv_X)
    if message.startswith("srv_"):
        try:
            srv_id = int(message[4:])
            for s in services_data:
                if s["id"] == srv_id:
                    chosen_service = s
                    break
        except ValueError:
            pass

    # Fallback: por número de posición
    if chosen_service is None:
        try:
            idx = int(message) - 1
            if 0 <= idx < len(services_data):
                chosen_service = services_data[idx]
        except ValueError:
            pass

    if chosen_service is None:
        await send_message(phone, "No entendí 🤔 Elegí un servicio de la lista o escribí *menu* para volver.", tenant.wa_phone_number_id, tenant.wa_access_token)
        return

    # Mostrar fechas disponibles
    holiday_mode = conv["data"].get("holiday_mode", False)
    await _send_date_list(phone, chosen_service["id"], chosen_service["name"], chosen_service["price_fmt"], db, tenant, holiday_mode=holiday_mode)

# ---------------------------------------------------------------------------
# Helper para mandar lista de días
# ---------------------------------------------------------------------------
async def _send_date_list(
    phone: str,
    service_id: int,
    service_name: str,
    service_price_fmt: str,
    db: Session,
    tenant: Tenant,
    holiday_mode: bool = False,
):
    if holiday_mode:
        dates = get_specific_available_dates(db, tenant.id, HOLIDAY_BOOKING_DATES)
    else:
        dates = get_available_dates(db, tenant.id, days_ahead=7)

    if not dates:
        empty_msg = (
            "No hay fechas disponibles para las Fiestas 😕\nEscribí *menu* para volver."
            if holiday_mode
            else "No hay fechas disponibles en los próximos días 😕\nEscribí *menu* para volver."
        )
        await send_message(phone, empty_msg, tenant.wa_phone_number_id, tenant.wa_access_token)
        reset_conversation(db, tenant.id, phone)
        return

    today = datetime.datetime.now(ar_tz).date()
    tomorrow = today + datetime.timedelta(days=1)

    rows = []
    dates_data = []
    for d in dates:
        if d == today:
            title = "Hoy"
        elif d == tomorrow:
            title = "Mañana"
        else:
            title = format_date(d)

        rows.append({
            "id": f"date_{d.isoformat()}",
            "title": title,
            "description": f"{d.day}/{d.month}/{d.year}"
        })
        dates_data.append(d.isoformat())

    rows.append({
        "id": "cancel_flow",
        "title": "⬅️ Volver"
    })

    sections = [{"title": "Días disponibles", "rows": rows}]
    body_text = (
        f"🎄 *Turnos para las Fiestas*\n✂️ Valor: *{service_price_fmt}*\n\n📅 ¿Qué día te queda bien?"
        if holiday_mode
        else f"✂️ Valor: *{service_price_fmt}*\n\n📅 ¿Qué día te queda bien?"
    )
    await send_list(
        phone,
        body_text,
        "Ver días",
        sections,
        tenant.wa_phone_number_id,
        tenant.wa_access_token
    )

    data = {
        "service_id": service_id,
        "service_name": service_name,
        "service_price": service_price_fmt,
        "dates": dates_data,
        "holiday_mode": holiday_mode,
    }
    update_conversation(db, tenant.id, phone, "CHOOSING_DATE", data)

# ---------------------------------------------------------------------------
# CHOOSING_DATE → Elegir día
# ---------------------------------------------------------------------------

async def _handle_choosing_date(phone: str, message: str, conv: dict, db: Session, tenant: Tenant):
    dates_data = conv["data"].get("dates", [])
    chosen_date_iso = None

    # Intentar por ID interactivo (date_YYYY-MM-DD)
    if message.startswith("date_"):
        date_str = message[5:]
        if date_str in dates_data:
            chosen_date_iso = date_str

    # Fallback: por número de posición
    if chosen_date_iso is None:
        try:
            idx = int(message) - 1
            if 0 <= idx < len(dates_data):
                chosen_date_iso = dates_data[idx]
        except ValueError:
            pass

    if chosen_date_iso is None:
        await send_message(phone, "No entendí 🤔 Elegí un día de la lista o escribí *menu* para volver.", tenant.wa_phone_number_id, tenant.wa_access_token)
        return

    chosen_date = datetime.date.fromisoformat(chosen_date_iso)
    service_id = conv["data"]["service_id"]

    slots = get_available_slots(db, chosen_date, service_id, tenant.id)
    if not slots:
        await send_message(phone,
            f"No hay horarios disponibles para el {format_date(chosen_date)} 😕\n"
            f"Elegí otro día o escribí *menu* para volver.", tenant.wa_phone_number_id, tenant.wa_access_token)
        return

    slots_data = [t.isoformat() for t in slots]

    # Mañana: antes de las 14:00. Tarde: a partir de las 14:00 (contiguo para evitar perder horarios).
    manana = [t for t in slots if t.hour < 14]
    tarde = [t for t in slots if t.hour >= 14]

    rows = []
    
    def add_part(part_list, base_id, title_prefix, icon):
        if len(part_list) > 10:
            mid = len(part_list) // 2
            part1 = part_list[:mid]
            part2 = part_list[mid:]
            
            s_fmt1 = format_time(min(part1))
            e_fmt1 = format_time(max(part1))
            rows.append({
                "id": f"part_{base_id}_1",
                "title": f"{icon} {title_prefix} 1",
                "description": f"De {s_fmt1} a {e_fmt1}"
            })
            
            s_fmt2 = format_time(min(part2))
            e_fmt2 = format_time(max(part2))
            rows.append({
                "id": f"part_{base_id}_2",
                "title": f"{icon} {title_prefix} 2",
                "description": f"De {s_fmt2} a {e_fmt2}"
            })
        elif part_list:
            s_fmt = format_time(min(part_list))
            e_fmt = format_time(max(part_list))
            rows.append({
                "id": f"part_{base_id}",
                "title": f"{icon} {title_prefix}",
                "description": f"De {s_fmt} a {e_fmt}"
            })

    add_part(manana, "manana", "Mañana", "🌅")
    add_part(tarde, "tarde", "Tarde", "☀️")

    if not rows:
        await send_message(phone,
            f"No hay horarios disponibles para el {format_date(chosen_date)} 😕\n"
            f"Elegí otro día o escribí *menu* para volver.", tenant.wa_phone_number_id, tenant.wa_access_token)
        return
        
    rows.append({
        "id": "back_to_date",
        "title": "⬅️ Volver"
    })
    
    sections = [{"title": "Franjas horarias", "rows": rows}]

    data = conv["data"].copy()
    data.update({
        "chosen_date": chosen_date_iso,
        "slots": slots_data
    })
    
    update_conversation(db, tenant.id, phone, "CHOOSING_PART_OF_DAY", data)
    await send_list(
        phone, 
        f"📅 *{format_date(chosen_date)}*\n\n¿En qué momento del día preferís el turno?", 
        "Ver franjas",
        sections, 
        tenant.wa_phone_number_id, 
        tenant.wa_access_token
    )

# ---------------------------------------------------------------------------
# CHOOSING_PART_OF_DAY → Elegir franja del día
# ---------------------------------------------------------------------------

async def _handle_choosing_part_of_day(phone: str, message: str, conv: dict, db: Session, tenant: Tenant):
    if message == "back_to_date":
        service_id = conv["data"].get("service_id")
        service_name = conv["data"].get("service_name")
        service_price = conv["data"].get("service_price", "")
        holiday_mode = conv["data"].get("holiday_mode", False)
        if service_id:
            await _send_date_list(phone, service_id, service_name, service_price, db, tenant, holiday_mode=holiday_mode)
        return

    # Si el usuario tocó otra fecha desde un mensaje anterior, procesar esa fecha
    if message.startswith("date_"):
        update_conversation(db, tenant.id, phone, "CHOOSING_DATE", conv["data"])
        await _handle_choosing_date(phone, message, conv, db, tenant)
        return

    if message not in ["part_manana", "part_manana_1", "part_manana_2", "part_tarde", "part_tarde_1", "part_tarde_2"]:
        await send_message(phone, "Por favor, elegí tocando uno de los botones de arriba.", tenant.wa_phone_number_id, tenant.wa_access_token)
        return

    slots_data = conv["data"].get("slots", [])
    slots_time = [datetime.time.fromisoformat(s) for s in slots_data]
    
    manana = [t for t in slots_time if t.hour < 14]
    tarde = [t for t in slots_time if t.hour >= 14]
    
    filtered_slots = []
    
    if message == "part_manana":
        filtered_slots = [t.isoformat() for t in manana]
    elif message == "part_manana_1":
        filtered_slots = [t.isoformat() for t in manana[:len(manana)//2]]
    elif message == "part_manana_2":
        filtered_slots = [t.isoformat() for t in manana[len(manana)//2:]]
    elif message == "part_tarde":
        filtered_slots = [t.isoformat() for t in tarde]
    elif message == "part_tarde_1":
        filtered_slots = [t.isoformat() for t in tarde[:len(tarde)//2]]
    elif message == "part_tarde_2":
        filtered_slots = [t.isoformat() for t in tarde[len(tarde)//2:]]

    if not filtered_slots:
        await send_message(phone, "No hay horarios disponibles en esa franja 😕\nElegí otra opción:", tenant.wa_phone_number_id, tenant.wa_access_token)
        chosen_date_iso = conv["data"].get("chosen_date")
        if chosen_date_iso:
            await _handle_choosing_date(phone, f"date_{chosen_date_iso}", conv, db, tenant)
        return

    # Enviar lista de horarios para esa franja
    rows = []
    for slot_iso in filtered_slots[:10]:
        t = datetime.time.fromisoformat(slot_iso)
        rows.append({
            "id": f"time_{slot_iso}",
            "title": format_time(t)
        })

    text_suffix = ""
    # Si hay 10 horarios, no entra el botón volver. Se le avisa por texto.
    if len(rows) < 10:
        rows.append({"id": "back_to_part_of_day", "title": "⬅️ Volver"})
    else:
        text_suffix = "\n\n_Si querés volver a la selección de horario, escribí *volver*._"

    sections = [{"title": "Horarios disponibles", "rows": rows}]
    chosen_date_iso = conv["data"].get("chosen_date")
    chosen_date = datetime.date.fromisoformat(chosen_date_iso)
    
    data = conv["data"].copy()
    data["filtered_slots"] = filtered_slots
    update_conversation(db, tenant.id, phone, "CHOOSING_TIME", data)

    await send_list(
        phone,
        f"🕐 *Horarios para el {format_date(chosen_date)}*\n\nElegí el horario que prefieras:{text_suffix}",
        "Ver horarios",
        sections,
        tenant.wa_phone_number_id,
        tenant.wa_access_token
    )


# ---------------------------------------------------------------------------
# CHOOSING_TIME → Elegir horario (lista interactiva O texto libre)
# ---------------------------------------------------------------------------

async def _handle_choosing_time(phone: str, name: str, message: str, conv: dict, db: Session, tenant: Tenant):
    if message == "back_to_part_of_day" or message.strip().lower() == "volver":
        chosen_date_iso = conv["data"].get("chosen_date")
        if chosen_date_iso:
            await _handle_choosing_date(phone, f"date_{chosen_date_iso}", conv, db, tenant)
        return

    # Si el usuario tocó otra fecha desde un mensaje anterior, volver a procesarla
    if message.startswith("date_"):
        update_conversation(db, tenant.id, phone, "CHOOSING_DATE", conv["data"])
        await _handle_choosing_date(phone, message, conv, db, tenant)
        return

    # Si el usuario tocó otra franja horaria desde un mensaje anterior, volver a procesarla
    part_of_day_options = ["part_manana", "part_manana_1", "part_manana_2", "part_tarde", "part_tarde_1", "part_tarde_2"]
    if message in part_of_day_options:
        update_conversation(db, tenant.id, phone, "CHOOSING_PART_OF_DAY", conv["data"])
        await _handle_choosing_part_of_day(phone, message, conv, db, tenant)
        return

    slots_data = conv["data"].get("filtered_slots", conv["data"].get("slots", []))
    chosen_time = None

    # Intentar por ID interactivo (time_HH:MM)
    if message.startswith("time_"):
        for slot_iso in slots_data:
            if message == f"time_{slot_iso}":
                chosen_time = datetime.time.fromisoformat(slot_iso)
                break

    # Fallback: interpretar texto libre escrito por el usuario (ej: "11", "11:30", "11.30")
    if chosen_time is None:
        user_time = parse_user_time(message)
        if user_time:
            for slot_iso in slots_data:
                t = datetime.time.fromisoformat(slot_iso)
                if t.hour == user_time.hour and t.minute == user_time.minute:
                    chosen_time = t
                    break

    if chosen_time is None:
        await send_message(phone, "No entendí la hora 🤔\nPor favor, seleccioná una de las opciones del menú interactivo.", tenant.wa_phone_number_id, tenant.wa_access_token)
        return

    # --- Crear el turno ---
    chosen_date = datetime.date.fromisoformat(conv["data"]["chosen_date"])
    service_id = conv["data"]["service_id"]
    service_name = conv["data"]["service_name"]
    service_price = conv["data"].get("service_price", "")

    appointment = create_appointment(db, phone, name, service_id, chosen_date, chosen_time, tenant.id)

    if appointment:
        price_line = f"\n💰 {service_price}" if service_price else ""
        address_line = f"\n📍 {tenant.address}" if getattr(tenant, "address", None) else ""
        msg = (f"✅ *¡Listo, turno confirmado!*\n\n"
               f"📅 {format_date(chosen_date)}\n"
               f"🕐 {format_time(chosen_time)}\n"
               f"✂️ {service_name}{price_line}{address_line}\n\n"
               f"Te esperamos en *{tenant.name}* 💈")

        buttons = [
            {"id": "sacar_turno", "title": "📅 Sacar otro"},
            {"id": "mis_turnos", "title": "📋 Mis turnos"},
        ]
        await send_reply_buttons(phone, msg, buttons, tenant.wa_phone_number_id, tenant.wa_access_token)
        
        owner_phone = tenant.owner_phone or os.getenv("OWNER_PHONE")
        logger.info(f"Notificando al dueño: owner_phone={repr(owner_phone)}")
        if owner_phone:
            client_name = name if name else "Un cliente"
            try:
                components = [
                    {
                        "type": "body",
                        "parameters": [
                            {"type": "text", "text": client_name},
                            {"type": "text", "text": format_date(chosen_date)},
                            {"type": "text", "text": format_time(chosen_time)},
                            {"type": "text", "text": service_name}
                        ]
                    }
                ]
                logger.info(f"Enviando plantilla nuevo_turno a {owner_phone}")
                res = await send_template_message(
                    phone=owner_phone,
                    template_name="nuevo_turno",
                    language_code="es_AR",
                    components=components,
                    phone_number_id=tenant.wa_phone_number_id,
                    access_token=tenant.wa_access_token
                )
                logger.info(f"Plantilla nuevo_turno enviada correctamente")
            except Exception as e:

                logger.error(f"No se pudo notificar al dueño del nuevo turno mediante plantilla: {e}")
                # Fallback por si la plantilla falla por idioma o configuración
                try:
                    owner_msg = (
                        f"🔔 *Nuevo Turno Reservado*\n\n"
                        f"👤 Cliente: {client_name} ({phone})\n"
                        f"📅 Fecha: {format_date(chosen_date)}\n"
                        f"🕐 Hora: {format_time(chosen_time)}\n"
                        f"✂️ Servicio: {service_name}"
                    )
                    await send_message(owner_phone, owner_msg, tenant.wa_phone_number_id, tenant.wa_access_token)
                except Exception as ex:
                    logger.error(f"Fallback de mensaje a dueño también falló: {ex}")
        else:
            logger.warning("owner_phone está vacío. No se envía notificación al dueño.")
                
        reset_conversation(db, tenant.id, phone)
    else:
        await send_message(phone, "¡Uy! 😅 Alguien reservó ese mismo horario recién.\nElegí otro horario de esta franja por favor.", tenant.wa_phone_number_id, tenant.wa_access_token)
        update_conversation(db, tenant.id, phone, "CHOOSING_PART_OF_DAY", conv["data"])
        chosen_date_iso = conv["data"].get("chosen_date")
        if chosen_date_iso:
            await _handle_choosing_date(phone, f"date_{chosen_date_iso}", conv, db, tenant)

# ---------------------------------------------------------------------------
# CANCEL_CHOOSING → Cancelar un turno
# ---------------------------------------------------------------------------

async def _handle_cancel(phone: str, message: str, conv: dict, db: Session, tenant: Tenant):
    appointments_ids = conv["data"].get("appointments", [])
    apt_id = None

    # Intentar por ID interactivo (apt_X)
    if message.startswith("apt_"):
        try:
            cid = int(message.split("_")[1])
            if cid in appointments_ids:
                apt_id = cid
        except (ValueError, IndexError):
            pass

    # Fallback: por número de posición
    if apt_id is None:
        try:
            idx = int(message) - 1
            if 0 <= idx < len(appointments_ids):
                apt_id = appointments_ids[idx]
        except ValueError:
            pass

    if apt_id is None:
        await send_message(phone, "No entendí 🤔 Elegí un turno de la lista o escribí *menu* para volver.", tenant.wa_phone_number_id, tenant.wa_access_token)
        return

    apt = db.query(Appointment).filter(Appointment.id == apt_id, Appointment.tenant_id == tenant.id).first()
    success = cancel_appointment(db, apt_id, phone, tenant.id)

    if success:
        buttons = [
            {"id": "sacar_turno", "title": "📅 Sacar turno"},
            {"id": "mis_turnos", "title": "📋 Mis turnos"},
        ]
        await send_reply_buttons(phone, "❌ Turno cancelado.\n\n¿Querés hacer algo más?", buttons, tenant.wa_phone_number_id, tenant.wa_access_token)
        if apt:
            await _notify_owner_cancellation(tenant, apt)
    else:
        await send_message(phone, "No se pudo cancelar el turno 😕\nEscribí *menu* para volver.", tenant.wa_phone_number_id, tenant.wa_access_token)

    reset_conversation(db, tenant.id, phone)

# ---------------------------------------------------------------------------
# CANCELLATION NOTIFICATION → Avisar al dueño cuando un cliente cancela
# ---------------------------------------------------------------------------

async def _notify_owner_cancellation(tenant: Tenant, appointment: Appointment, client_name: str | None = None):
    """Notifica al barbero/dueño que un cliente canceló su turno mediante la plantilla turno_cancelado."""
    owner_phone = tenant.owner_phone or os.getenv("OWNER_PHONE")
    if not owner_phone:
        return

    try:
        display_name = client_name
        if not display_name and appointment.client and appointment.client.name:
            display_name = appointment.client.name
        if not display_name:
            display_name = "Un cliente"

        service_name = appointment.service.name if appointment.service else "Corte"
        components = [
            {
                "type": "body",
                "parameters": [
                    {"type": "text", "text": display_name},
                    {"type": "text", "text": format_date(appointment.date)},
                    {"type": "text", "text": format_time(appointment.time)},
                    {"type": "text", "text": service_name}
                ]
            }
        ]
        logger.info(f"Enviando plantilla turno_cancelado a {owner_phone} para turno #{appointment.id}")
        await send_template_message(
            phone=owner_phone,
            template_name="turno_cancelado",
            language_code="es_AR",
            components=components,
            phone_number_id=tenant.wa_phone_number_id,
            access_token=tenant.wa_access_token
        )
        logger.info(f"Plantilla turno_cancelado enviada correctamente a {owner_phone}")
    except Exception as e:
        logger.error(f"No se pudo notificar al dueño de la cancelación: {e}")

# ---------------------------------------------------------------------------
# HUMAN HANDOFF → Avisar al dueño
# ---------------------------------------------------------------------------

async def _handle_human_handoff(phone: str, name: str, tenant: Tenant):
    await send_message(phone, "👤 ¡Dale! Le aviso al equipo que querés hablar.\nTe van a contestar a la brevedad 🙌", tenant.wa_phone_number_id, tenant.wa_access_token)

    if tenant.owner_phone:
        client_name = name if name else "Un cliente"
        
        # Limpiar prefijo 549/54 del teléfono si existe
        clean_phone = phone
        if clean_phone.startswith("549"):
            clean_phone = clean_phone[3:]
        elif clean_phone.startswith("54"):
            clean_phone = clean_phone[2:]
            
        try:
            components = [
                {
                    "type": "body",
                    "parameters": [
                        {"type": "text", "text": client_name},
                        {"type": "text", "text": clean_phone}
                    ]
                }
            ]
            await send_template_message(
                phone=tenant.owner_phone,
                template_name="solicitud_contacto",
                language_code="es_AR",
                components=components,
                phone_number_id=tenant.wa_phone_number_id,
                access_token=tenant.wa_access_token
            )
        except Exception as e:
            logger.error(f"No se pudo notificar al dueño con plantilla solicitud_contacto: {e}")
            try:
                await send_message(
                    tenant.owner_phone,
                    f"🔔 *Atención*\n\n{client_name} (tel: {clean_phone}) quiere hablar con vos desde el bot de WhatsApp.",
                    tenant.wa_phone_number_id,
                    tenant.wa_access_token
                )
            except Exception as ex:
                logger.error(f"Fallback texto a dueño falló: {ex}")

    update_conversation(db, tenant.id, phone, "HANDOFF")
