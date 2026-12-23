import os
import datetime
import logging
from sqlalchemy.orm import Session
from app.models import Appointment
from app.database import SessionLocal
from app.whatsapp.client import send_template_message
from app.whatsapp.conversation import DIAS, MESES

logger = logging.getLogger(__name__)

def format_date(d: datetime.date) -> str:
    return f"{DIAS[d.weekday()]} {d.day} {MESES[d.month - 1]}"

def format_time(t: datetime.time) -> str:
    return t.strftime("%H:%M")

def _should_skip_recent_appointment(
    created_at: datetime.datetime | None,
    now_ar: datetime.datetime,
    ar_tz: datetime.timezone,
) -> bool:
    """Omite turnos creados hoy en ART o con menos de 24 horas de anticipación respecto al cron."""
    if created_at is None:
        return False
    if created_at.tzinfo is None:
        created_ar = created_at.replace(tzinfo=datetime.timezone.utc).astimezone(ar_tz)
    else:
        created_ar = created_at.astimezone(ar_tz)
    if created_ar.date() >= now_ar.date():
        return True
    return (now_ar - created_ar) < datetime.timedelta(hours=24)

def _is_valid_whatsapp_phone(phone: str | None) -> bool:
    """Filtra teléfonos internos o inválidos (manual_..., fijo_..., vacíos)."""
    if not phone:
        return False
    cleaned = str(phone).strip()
    if cleaned.startswith(("manual_", "fijo_")):
        return False
    digits = "".join(ch for ch in cleaned if ch.isdigit())
    return len(digits) >= 8

async def send_tomorrow_reminders():
    db = SessionLocal()
    try:
        ar_tz = datetime.timezone(datetime.timedelta(hours=-3))
        now = datetime.datetime.now(ar_tz)
        tomorrow = now.date() + datetime.timedelta(days=1)
        
        # Buscar TODOS los turnos de mañana (ya que Vercel Hobby solo permite cron diario)
        appointments = db.query(Appointment).filter(
            Appointment.date == tomorrow,
            Appointment.status != 'cancelled'
        ).all()
        
        logger.info(f"Enviando {len(appointments)} recordatorios para {tomorrow}")
        
        TEST_PHONES = [p.strip() for p in os.getenv("EXCLUDED_REMINDER_PHONES", "3329606324").split(",") if p.strip()]

        for apt in appointments:
            if not apt.client or not apt.tenant:
                continue

            phone = apt.client.phone
            if not _is_valid_whatsapp_phone(phone):
                logger.info(f"Omitiendo recordatorio para teléfono interno o inválido {phone!r} (turno {apt.id})")
                continue

            if _should_skip_recent_appointment(apt.created_at, now, ar_tz):
                logger.info(f"Omitiendo recordatorio para turno reciente (<24h o creado hoy) (turno {apt.id})")
                continue
            
            # Omitir envio de recordatorio si el numero coincide con la lista de prueba/excluidos
            if any(phone.endswith(tp) for tp in TEST_PHONES):
                logger.info(f"Omitiendo recordatorio para el número de prueba {phone} (turno {apt.id})")
                continue

            service_name = apt.service.name if apt.service else "Corte de pelo"
            tenant = apt.tenant
            
            components = [
                {
                    "type": "body",
                    "parameters": [
                        {"type": "text", "text": format_date(apt.date)},
                        {"type": "text", "text": format_time(apt.time)},
                        {"type": "text", "text": service_name}
                    ]
                }
            ]
            
            try:
                await send_template_message(
                    phone=phone,
                    template_name="recordatorio_turno",
                    language_code="es_AR",
                    components=components,
                    phone_number_id=tenant.wa_phone_number_id,
                    access_token=tenant.wa_access_token
                )
                logger.info(f"Recordatorio con plantilla enviado a {phone} para turno {apt.id} ({tenant.name})")
            except Exception as e:
                logger.error(f"Error enviando recordatorio con plantilla a {phone}: {e}")
                
    except Exception as e:
        logger.error(f"Error general en send_tomorrow_reminders: {e}")
    finally:
        db.close()
