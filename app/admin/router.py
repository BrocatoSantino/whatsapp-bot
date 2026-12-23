from fastapi import APIRouter, Request, Form, Depends, Cookie
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse, FileResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session
from datetime import datetime, date, timedelta, timezone

from app.database import get_db
from app.models import Appointment, Tenant, Service, RecurringAppointment, PushSubscription
from app.services.appointment import get_appointments_by_date, cancel_appointment
from app.services.push import get_vapid_public_key, notify_tenant_push

router = APIRouter()
import os
import re
import secrets
current_dir = os.path.dirname(os.path.realpath(__file__))
templates = Jinja2Templates(directory=os.path.join(current_dir, "templates"))
templates.env.globals["get_csrf_token"] = lambda request: request.session.get("csrf_token", "")

def get_mock_appointments(tenant_id, target_date=None, start_date=None, end_date=None):
    from app.models import Client, Service
    from datetime import time
    import random
    
    mock_apps = []
    num_apps = random.randint(20, 30) if start_date else random.randint(5, 8)
    
    mock_service = Service(id=999, name="Corte Clásico (Mock)", price=6500, duration_minutes=45)
    mock_client = Client(id=999, name="Cliente de Prueba", phone="5491100000000")
    
    if start_date and end_date:
        days_in_week = (end_date - start_date).days + 1
        for i in range(num_apps):
            day_offset = random.randint(0, days_in_week - 1)
            app_date = start_date + timedelta(days=day_offset)
            hour = random.randint(10, 19)
            minute = random.choice([0, 30])
            status = random.choices(['completed', 'cancelled', 'no_show'], weights=[0.8, 0.1, 0.1])[0]
            
            app = Appointment(id=1000+i, tenant_id=tenant_id, date=app_date, time=time(hour, minute), status=status)
            app.service = mock_service
            app.client = mock_client
            mock_apps.append(app)
    elif target_date:
        for i in range(num_apps):
            hour = random.randint(10, 19)
            minute = random.choice([0, 30])
            status = random.choices(['pending', 'completed', 'cancelled', 'no_show'], weights=[0.5, 0.3, 0.1, 0.1])[0]
            
            app = Appointment(id=1000+i, tenant_id=tenant_id, date=target_date, time=time(hour, minute), status=status)
            app.service = mock_service
            app.client = mock_client
            mock_apps.append(app)
            
    # Sort by date and time
    mock_apps.sort(key=lambda x: (x.date, x.time))
    return mock_apps

import secrets
from fastapi import HTTPException

def get_admin_session(request: Request, db: Session = Depends(get_db)) -> Tenant | None:
    if "csrf_token" not in request.session:
        request.session["csrf_token"] = secrets.token_hex(16)
        
    tenant_id = request.session.get("tenant_id")
    if not tenant_id:
        return None
    return db.query(Tenant).filter(Tenant.id == tenant_id).first()

def verify_csrf(request: Request, csrf_token: str = Form(...)):
    expected_token = request.session.get("csrf_token")
    if not expected_token or not secrets.compare_digest(expected_token, csrf_token):
        raise HTTPException(status_code=403, detail="Invalid CSRF Token")

def verify_json_csrf(request: Request):
    expected_token = request.session.get("csrf_token")
    header_token = request.headers.get("X-CSRF-Token", "")
    if not expected_token or not secrets.compare_digest(expected_token, header_token):
        raise HTTPException(status_code=403, detail="Invalid CSRF Token")

@router.get("/sw.js")
async def service_worker():
    sw_path = os.path.join(current_dir, "static", "sw.js")
    return FileResponse(sw_path, media_type="application/javascript", headers={"Cache-Control": "no-cache"})

@router.get("/admin/login", response_class=HTMLResponse)
async def login_get(request: Request, tenant: Tenant | None = Depends(get_admin_session)):
    if tenant:
        return RedirectResponse(url="/admin", status_code=303)
        
    csrf_token = secrets.token_hex(16)
    request.session["csrf_token"] = csrf_token
    
    return templates.TemplateResponse(
        request=request, name="login.html", context={"error": False, "business_name": "TurnoFlow", "hide_navbar": True, "csrf_token": csrf_token}
    )

login_attempts = {}
import time

@router.post("/admin/login", response_class=HTMLResponse)
async def login_post(request: Request, username: str = Form(...), password: str = Form(...), db: Session = Depends(get_db)):
    client_ip = request.client.host if request.client else "unknown"
    now = time.time()
    
    # Limpiar intentos viejos (último minuto)
    if client_ip in login_attempts:
        login_attempts[client_ip] = [t for t in login_attempts[client_ip] if now - t < 60]
    else:
        login_attempts[client_ip] = []
        
    if len(login_attempts[client_ip]) >= 5:
        csrf_token = secrets.token_hex(16)
        request.session["csrf_token"] = csrf_token
        return templates.TemplateResponse(
            request=request, name="login.html", context={"error": True, "error_msg": "Demasiados intentos fallidos. Esperá 1 minuto.", "business_name": "TurnoFlow", "hide_navbar": True, "csrf_token": csrf_token}
        )
        
    login_attempts[client_ip].append(now)

    # Note: verify_csrf is NOT used on login_post to avoid chicken/egg problem for users with expired sessions.
    # We just generate a new token on successful login.
    tenant = db.query(Tenant).filter(Tenant.username == username).first()
    if tenant and tenant.password_hash == password:
        request.session["tenant_id"] = tenant.id
        request.session["csrf_token"] = secrets.token_hex(16)
        # Limpiar intentos exitosos
        login_attempts.pop(client_ip, None)
        return RedirectResponse(url="/admin", status_code=303)
    
    # Generate new token for retry
    csrf_token = secrets.token_hex(16)
    request.session["csrf_token"] = csrf_token
    
    return templates.TemplateResponse(
        request=request, name="login.html", context={"error": True, "error_msg": "Usuario o contraseña incorrectos", "business_name": "TurnoFlow", "hide_navbar": True, "csrf_token": csrf_token}
    )

@router.get("/admin/logout")
async def logout(request: Request):
    request.session.clear()
    return RedirectResponse(url="/admin/login", status_code=303)

def get_owner_phone_local(phone: str | None) -> str:
    if not phone:
        return ""
    p = str(phone).strip()
    if p.startswith("549"):
        return p[3:]
    elif p.startswith("54"):
        return p[2:]
    return p

@router.get("/admin/cambiar-password", response_class=HTMLResponse)
@router.get("/admin/perfil", response_class=HTMLResponse)
async def cambiar_password_get(request: Request, tenant: Tenant | None = Depends(get_admin_session), db: Session = Depends(get_db)):
    if not tenant:
        return RedirectResponse(url="/admin/login", status_code=303)
    return templates.TemplateResponse(
        request=request, name="cambiar_password.html",
        context={
            "business_name": tenant.name,
            "current_username": tenant.username,
            "current_address": tenant.address or "",
            "owner_phone_local": get_owner_phone_local(tenant.owner_phone),
            "error": False,
            "success": False
        }
    )

@router.post("/admin/perfil/datos", response_class=HTMLResponse)
async def perfil_datos_post(
    request: Request,
    name: str = Form(...),
    address: str = Form(None),
    owner_phone: str = Form(None),
    tenant: Tenant | None = Depends(get_admin_session),
    db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf)
):
    if not tenant:
        return RedirectResponse(url="/admin/login", status_code=303)

    tenant.name = name.strip()
    tenant.address = address.strip() if address and address.strip() else None

    clean_phone = owner_phone.strip() if owner_phone and owner_phone.strip() else None
    if clean_phone:
        clean_phone = re.sub(r'[\s\-\+\(\)]', '', clean_phone)
        if clean_phone.startswith("549") and len(clean_phone) >= 12:
            clean_phone = clean_phone[3:]
        elif clean_phone.startswith("54") and len(clean_phone) >= 12:
            clean_phone = clean_phone[2:]
        if clean_phone.startswith("9") and len(clean_phone) == 11:
            clean_phone = clean_phone[1:]
        clean_phone = "54" + clean_phone
    tenant.owner_phone = clean_phone

    db.commit()

    return templates.TemplateResponse(
        request=request, name="cambiar_password.html",
        context={
            "business_name": tenant.name,
            "current_username": tenant.username,
            "current_address": tenant.address or "",
            "owner_phone_local": get_owner_phone_local(tenant.owner_phone),
            "error": False,
            "success": True,
            "success_msg": "¡Datos del negocio actualizados correctamente!"
        }
    )

@router.post("/admin/cambiar-password", response_class=HTMLResponse)
async def cambiar_password_post(
    request: Request,
    new_username: str = Form(...),
    current_password: str = Form(...),
    new_password: str = Form(None),
    confirm_password: str = Form(None),
    tenant: Tenant | None = Depends(get_admin_session),
    db: Session = Depends(get_db),
    _csrf: None = Depends(verify_csrf)
):
    if not tenant:
        return RedirectResponse(url="/admin/login", status_code=303)

    # Verificar contraseña actual
    if tenant.password_hash != current_password:
        return templates.TemplateResponse(
            request=request, name="cambiar_password.html",
            context={
                "business_name": tenant.name,
                "current_username": tenant.username,
                "current_address": tenant.address or "",
                "owner_phone_local": get_owner_phone_local(tenant.owner_phone),
                "error": True,
                "error_msg": "La contraseña actual es incorrecta.",
                "success": False
            }
        )

    # Validar nuevo usuario (que no esté en uso por otro tenant)
    if new_username != tenant.username:
        existing = db.query(Tenant).filter(Tenant.username == new_username).first()
        if existing:
            return templates.TemplateResponse(
                request=request, name="cambiar_password.html",
                context={
                    "business_name": tenant.name,
                    "current_username": tenant.username,
                    "current_address": tenant.address or "",
                    "owner_phone_local": get_owner_phone_local(tenant.owner_phone),
                    "error": True,
                    "error_msg": "Ese nombre de usuario ya está en uso.",
                    "success": False
                }
            )
        tenant.username = new_username

    # Validar y guardar nueva contraseña (si se especificó)
    if new_password:
        if new_password != confirm_password:
            return templates.TemplateResponse(
                request=request, name="cambiar_password.html",
                context={
                    "business_name": tenant.name,
                    "current_username": tenant.username,
                    "current_address": tenant.address or "",
                    "owner_phone_local": get_owner_phone_local(tenant.owner_phone),
                    "error": True,
                    "error_msg": "Las contraseñas nuevas no coinciden.",
                    "success": False
                }
            )
        if len(new_password) < 4:
            return templates.TemplateResponse(
                request=request, name="cambiar_password.html",
                context={
                    "business_name": tenant.name,
                    "current_username": tenant.username,
                    "current_address": tenant.address or "",
                    "owner_phone_local": get_owner_phone_local(tenant.owner_phone),
                    "error": True,
                    "error_msg": "La contraseña debe tener al menos 4 caracteres.",
                    "success": False
                }
            )
        tenant.password_hash = new_password

    db.commit()

    return templates.TemplateResponse(
        request=request, name="cambiar_password.html",
        context={
            "business_name": tenant.name,
            "current_username": tenant.username,
            "current_address": tenant.address or "",
            "owner_phone_local": get_owner_phone_local(tenant.owner_phone),
            "error": False,
            "success": True,
            "success_msg": "¡Credenciales actualizadas correctamente!"
        }
    )

MESES = ["Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio", "Julio", "Agosto", "Septiembre", "Octubre", "Noviembre", "Diciembre"]
DIAS = ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"]

ar_tz = timezone(timedelta(hours=-3))

@router.get("/admin", response_class=HTMLResponse)
async def dashboard(
    request: Request, 
    fecha: str | None = None,
    db: Session = Depends(get_db),
    tenant: Tenant | None = Depends(get_admin_session)
):
    if not tenant:
        return RedirectResponse(url="/admin/login", status_code=303)
    
    if fecha:
        try:
            target_date = datetime.strptime(fecha, "%Y-%m-%d").date()
        except ValueError:
            target_date = datetime.now(ar_tz).date()
    else:
        target_date = datetime.now(ar_tz).date()

    raw_appointments = get_appointments_by_date(db, target_date, tenant.id)
        
    # Auto-crear turnos de reglas recurrentes para este día (sin resucitar los cancelados/no_show)
    from app.services.availability import is_recurring_rule_cancelled_for_date
    all_recurring_rules = db.query(RecurringAppointment).filter(
        RecurringAppointment.tenant_id == tenant.id,
        RecurringAppointment.active == True
    ).all()
    recurring_rules = [r for r in all_recurring_rules if r.day_of_week == target_date.weekday()]
    
    created_recurring = False
    for rule in recurring_rules:
        has_active_at_time = any(
            apt.time == rule.time and apt.status in ('confirmed', 'pending', 'completed')
            for apt in raw_appointments
        )
        if has_active_at_time or is_recurring_rule_cancelled_for_date(rule, raw_appointments):
            continue

        from app.services.appointment import get_or_create_client
        phone = rule.client_phone if rule.client_phone else f"fijo_{rule.id}"
        client = get_or_create_client(db, phone, rule.client_name, tenant.id)
        auto_apt = Appointment(
            tenant_id=tenant.id,
            client_id=client.id,
            service_id=rule.service_id,
            date=target_date,
            time=rule.time,
            status="confirmed"
        )
        db.add(auto_apt)
        db.commit()
        created_recurring = True
    
    # Re-fetch appointments after auto-creation
    if created_recurring:
        raw_appointments = get_appointments_by_date(db, target_date, tenant.id)

    recaudacion = sum(app.service.price for app in raw_appointments if app.service and app.status in ['confirmed', 'pending', 'completed'])

    appointments = []
    now = datetime.now(ar_tz).replace(tzinfo=None)
    for app in raw_appointments:
        if app.status in ['cancelled', 'no_show']:
            continue
            
        if app.status != 'completed':
            app_datetime = datetime.combine(app.date, app.time)
            if now > app_datetime + timedelta(minutes=30):
                app.status = 'completed'
                db.commit()
                
        appointments.append(app)
        
    total_turnos = len(appointments)

    prev_date = target_date - timedelta(days=1)
    next_date = target_date + timedelta(days=1)
    
    is_today = target_date == datetime.now(ar_tz).date()
    fecha_format = f"{DIAS[target_date.weekday()]} {target_date.day} de {MESES[target_date.month - 1]} {target_date.year}"

    from collections import defaultdict
    today_date = datetime.now(ar_tz).date()
    week_end_date = today_date + timedelta(days=6)

    week_appts = db.query(Appointment).filter(
        Appointment.tenant_id == tenant.id,
        Appointment.date >= today_date,
        Appointment.date <= week_end_date,
    ).all()

    appts_times_by_date = defaultdict(list)
    inactive_appts_by_date = defaultdict(list)
    for apt in week_appts:
        if apt.status in ('confirmed', 'pending', 'completed'):
            appts_times_by_date[apt.date].append(apt.time)
        elif apt.status in ('cancelled', 'no_show'):
            inactive_appts_by_date[apt.date].append(apt)

    recurring_rules_by_weekday = defaultdict(list)
    for rule in all_recurring_rules:
        recurring_rules_by_weekday[rule.day_of_week].append(rule)

    week_dates = []
    # Generamos 7 días a partir de hoy (hoy y 6 días siguientes)
    for i in range(7):
        d = today_date + timedelta(days=i)
        day_times = appts_times_by_date[d]
        day_rules = recurring_rules_by_weekday[d.weekday()]
        active_recurring_times = {
            r.time
            for r in day_rules
            if not is_recurring_rule_cancelled_for_date(r, inactive_appts_by_date[d])
        }
        unmaterialized_recurring = active_recurring_times - set(day_times)
        turnos_count = len(day_times) + len(unmaterialized_recurring)
        week_dates.append({
            "date_str": d.strftime('%Y-%m-%d'),
            "day_name": DIAS[d.weekday()][:3],
            "day_number": d.day,
            "is_today": d == today_date,
            "is_target": d == target_date,
            "turnos_count": turnos_count
        })

    services = db.query(Service).filter(Service.tenant_id == tenant.id, Service.active == True).all()

    return templates.TemplateResponse(
        request=request, 
        name="dashboard.html", 
        context={
            "appointments": appointments,
            "target_date": target_date,
            "prev_date": prev_date,
            "next_date": next_date,
            "fecha_format": fecha_format,
            "is_today": is_today,
            "week_dates": week_dates,
            "total_turnos": total_turnos,
            "recaudacion": recaudacion,
            "business_name": tenant.name,
            "services": services
        }
    )

@router.post("/admin/estado/{appointment_id}")
async def update_appointment_status(
    appointment_id: int, 
    status: str = Form(...),
    db: Session = Depends(get_db),
    tenant: Tenant | None = Depends(get_admin_session),
    csrf: None = Depends(verify_csrf)
):
    if not tenant:
        return RedirectResponse(url="/admin/login", status_code=303)
    
    if status not in ['pending', 'completed', 'no_show', 'cancelled']:
        return RedirectResponse(url="/admin", status_code=303)
        
    try:
        appointment = db.query(Appointment).filter(Appointment.id == appointment_id, Appointment.tenant_id == tenant.id).first()
        if appointment:
            appointment.status = status
            db.commit()
    except Exception as e:
        db.rollback()
        print(f"Error updating status: {e}")
    
    return RedirectResponse(url=f"/admin?fecha={appointment.date.strftime('%Y-%m-%d')}" if 'appointment' in locals() and appointment else "/admin", status_code=303)

@router.get("/admin/historial", response_class=HTMLResponse)
async def historial(
    request: Request,
    offset: int = 0,
    mode: str = 'week',
    db: Session = Depends(get_db),
    tenant: Tenant | None = Depends(get_admin_session)
):
    if not tenant:
        return RedirectResponse(url="/admin/login", status_code=303)

    ar_tz = timezone(timedelta(hours=-3))
    now = datetime.now(ar_tz).date()

    import calendar
    if mode == 'month':
        target_month = now.month + offset
        target_year = now.year
        while target_month > 12:
            target_month -= 12
            target_year += 1
        while target_month < 1:
            target_month += 12
            target_year -= 1

        start_date = date(target_year, target_month, 1)
        _, last_day = calendar.monthrange(target_year, target_month)
        end_date = date(target_year, target_month, last_day)

        num_weeks = (last_day + 6) // 7
        daily_counts = [0] * num_weeks
        daily_dates = [f"Sem {i+1}" for i in range(num_weeks)]
        range_str = f"{MESES[target_month-1]} {target_year}"
    else:
        start_date = now - timedelta(days=now.weekday()) + timedelta(weeks=offset)
        end_date = start_date + timedelta(days=6)

        daily_counts = [0] * 7
        daily_dates = [(start_date + timedelta(days=i)).strftime('%d/%m') for i in range(7)]
        range_str = f"{start_date.day} {MESES[start_date.month-1][:3]} - {end_date.day} {MESES[end_date.month-1][:3]}"

    appointments = db.query(Appointment).filter(
        Appointment.tenant_id == tenant.id,
        Appointment.date >= start_date,
        Appointment.date <= end_date
    ).all()

    total_revenue = 0
    total_minutes = 0
    completed_cuts = 0
    recent_completed_cuts = []

    for app in appointments:
        if app.status == 'completed':
            completed_cuts += 1
            recent_completed_cuts.append(app)
            if app.service:
                total_revenue += app.service.price
                total_minutes += app.service.duration_minutes

            day_index = (app.date - start_date).days
            if mode == 'month':
                if 0 <= day_index < last_day:
                    week_index = day_index // 7
                    daily_counts[week_index] += 1
            else:
                if 0 <= day_index <= 6:
                    daily_counts[day_index] += 1

    recent_completed_cuts.sort(key=lambda x: (x.date, x.time), reverse=True)
    recent_completed_cuts = recent_completed_cuts[:5]

    hours = total_minutes // 60
    mins = total_minutes % 60
    if hours > 0 and mins > 0:
        time_str = f"{hours}h{mins}m"
    elif hours > 0:
        time_str = f"{hours}h"
    else:
        time_str = f"{mins}m"
    return templates.TemplateResponse(
        request=request,
        name="historial.html",
        context={
            "business_name": tenant.name,
            "appointments": appointments,
            "total_revenue": total_revenue,
            "completed_cuts": completed_cuts,
            "time_str": time_str,
            "daily_counts": daily_counts,
            "daily_dates": daily_dates,
            "range_str": range_str,
            "offset": offset,
            "mode": mode,
            "disable_next": offset >= 0,
            "recent_completed_cuts": recent_completed_cuts
        }
    )

from app.models import BlockedTime
from fastapi import Form
import json

@router.get("/admin/configuracion", response_class=HTMLResponse)
async def configuracion_get(
    request: Request,
    db: Session = Depends(get_db),
    tenant: Tenant | None = Depends(get_admin_session)
):
    if not tenant:
        return RedirectResponse(url="/admin/login", status_code=303)
        
    blocked_times = db.query(BlockedTime).filter(BlockedTime.tenant_id == tenant.id).order_by(BlockedTime.date.asc()).all()
    

    services = db.query(Service).filter(Service.tenant_id == tenant.id, Service.active == True).all()
    
    try:
        working_days = json.loads(tenant.working_days)
    except:
        working_days = [0, 1, 2, 3, 4, 5]
        
    try:
        business_shifts = json.loads(tenant.business_shifts)
    except:
        business_shifts = []

    try:
        day_overrides = json.loads(tenant.day_overrides or '{}')
    except:
        day_overrides = {}

    return templates.TemplateResponse(
        request=request,
        name="configuracion.html",
        context={
            "business_name": tenant.name,
            "working_days": working_days,
            "business_shifts": business_shifts,
            "day_overrides": day_overrides,
            "blocked_times": blocked_times,
            "slot_duration": tenant.slot_duration_minutes,
            "services": services
        }
    )

@router.post("/admin/configuracion/horarios")
async def update_horarios(
    request: Request,
    working_days: str = Form(...),
    business_shifts: str = Form(...),
    day_overrides: str = Form("{}"),
    slot_duration: int = Form(...),
    db: Session = Depends(get_db),
    tenant: Tenant | None = Depends(get_admin_session),
    csrf: None = Depends(verify_csrf)
):
    if not tenant:
        return RedirectResponse(url="/admin/login", status_code=303)
        
    try:
        # Validar JSON básico
        json.loads(working_days)
        json.loads(business_shifts)
        raw_overrides = json.loads(day_overrides)
        try:
            prev_overrides = json.loads(tenant.day_overrides or "{}")
            if not isinstance(prev_overrides, dict):
                prev_overrides = {}
        except (json.JSONDecodeError, TypeError):
            prev_overrides = {}

        clean_overrides = {}

        def _sanitize_shifts(raw_list):
            if not isinstance(raw_list, list):
                return []
            valid = []
            for item in raw_list:
                if isinstance(item, dict) and item.get("start") and item.get("end"):
                    valid.append({"start": str(item["start"]), "end": str(item["end"])})
            return valid

        if isinstance(raw_overrides, dict):
            for key, value in raw_overrides.items():
                if key in {"0", "1", "2", "3", "4", "5", "6"}:
                    shifts = _sanitize_shifts(value)
                    if shifts:
                        clean_overrides[key] = shifts
                else:
                    try:
                        target_d = datetime.strptime(key, "%Y-%m-%d").date()
                    except ValueError:
                        continue

                    entry = None
                    if isinstance(value, dict):
                        shifts = _sanitize_shifts(value.get("shifts"))
                        raw_dur = value.get("slot_duration")
                        parsed_dur = None
                        if raw_dur not in (None, ""):
                            try:
                                dur_val = int(raw_dur)
                                if dur_val >= 5:
                                    parsed_dur = dur_val
                            except (ValueError, TypeError):
                                parsed_dur = None
                        if shifts or parsed_dur is not None:
                            entry = {"shifts": shifts}
                            if parsed_dur is not None:
                                entry["slot_duration"] = parsed_dur
                    elif isinstance(value, list):
                        shifts = _sanitize_shifts(value)
                        if shifts:
                            entry = {"shifts": shifts}

                    if entry is not None:
                        prev_entry = prev_overrides.get(key)
                        prev_dur = (
                            int(prev_entry["slot_duration"])
                            if isinstance(prev_entry, dict) and prev_entry.get("slot_duration")
                            else (tenant.slot_duration_minutes or 45)
                        )
                        new_dur = entry.get("slot_duration") or (slot_duration if slot_duration >= 5 else prev_dur)

                        preserved = (
                            dict(prev_entry.get("preserved_durations") or {})
                            if isinstance(prev_entry, dict)
                            else {}
                        )
                        if new_dur != prev_dur:
                            existing_apts = db.query(Appointment).filter(
                                Appointment.tenant_id == tenant.id,
                                Appointment.date == target_d,
                                Appointment.status.in_(["confirmed", "pending", "completed"]),
                            ).all()
                            for apt in existing_apts:
                                apt_key = str(apt.id)
                                if apt_key not in preserved:
                                    if isinstance(prev_entry, dict) and prev_entry.get("slot_duration"):
                                        preserved[apt_key] = int(prev_entry["slot_duration"])
                                    elif apt.service and apt.service.duration_minutes:
                                        preserved[apt_key] = apt.service.duration_minutes
                                    else:
                                        preserved[apt_key] = prev_dur
                        if preserved:
                            entry["preserved_durations"] = preserved
                        clean_overrides[key] = entry

        tenant.working_days = working_days
        tenant.business_shifts = business_shifts
        tenant.day_overrides = json.dumps(clean_overrides)
        if slot_duration >= 5:
            tenant.slot_duration_minutes = slot_duration
            db.query(Service).filter(Service.tenant_id == tenant.id).update({"duration_minutes": slot_duration})
        db.commit()
    except Exception as e:
        db.rollback()
        print(f"Error parseando horarios: {e}")
        
    return RedirectResponse(url="/admin/configuracion", status_code=303)

@router.post("/admin/configuracion/block")
async def add_block(
    request: Request,
    fecha: str = Form(...),
    start_time: str = Form(None),
    end_time: str = Form(None),
    reason: str = Form(None),
    db: Session = Depends(get_db),
    tenant: Tenant | None = Depends(get_admin_session),
    csrf: None = Depends(verify_csrf)
):
    if not tenant:
        return RedirectResponse(url="/admin/login", status_code=303)
        
    try:
        target_date = datetime.strptime(fecha, "%Y-%m-%d").date()
        s_time = datetime.strptime(start_time, "%H:%M").time() if start_time else None
        e_time = datetime.strptime(end_time, "%H:%M").time() if end_time else None
        
        block = BlockedTime(
            tenant_id=tenant.id,
            date=target_date,
            start_time=s_time,
            end_time=e_time,
            reason=reason
        )
        db.add(block)
        db.commit()
    except Exception as e:
        db.rollback()
        print(f"Error guardando bloqueo: {e}")
        
    return RedirectResponse(url="/admin/configuracion", status_code=303)

@router.post("/admin/configuracion/block/{block_id}/delete")
async def delete_block(
    block_id: int,
    db: Session = Depends(get_db),
    tenant: Tenant | None = Depends(get_admin_session),
    csrf: None = Depends(verify_csrf)
):
    if not tenant:
        return RedirectResponse(url="/admin/login", status_code=303)
        
    try:
        block = db.query(BlockedTime).filter(BlockedTime.id == block_id, BlockedTime.tenant_id == tenant.id).first()
        if block:
            db.delete(block)
            db.commit()
    except Exception as e:
        db.rollback()
        print(f"Error deleting block: {e}")
        
    return RedirectResponse(url="/admin/configuracion", status_code=303)

from app.services.availability import get_available_slots
from app.services.appointment import create_appointment
from fastapi import Query, Form

@router.get("/admin/api/slots")
async def get_slots(
    date: str = Query(...), 
    service_id: int = Query(...),
    db: Session = Depends(get_db),
    tenant: Tenant | None = Depends(get_admin_session)
):
    if not tenant:
        return []
    
    try:
        target_date = datetime.strptime(date, "%Y-%m-%d").date()
        slots = get_available_slots(db, target_date, service_id, tenant.id, include_past=True)
        return [{"time": s.strftime("%H:%M")} for s in slots]
    except Exception as e:
        print(f"Error fetching slots: {e}")
        return []

@router.post("/admin/turnos/nuevo")
async def add_manual_appointment(
    client_name: str = Form(...),
    client_phone: str = Form(""),
    service_id: int = Form(...),
    date: str = Form(...),
    time: str = Form(...),
    is_custom_time: str = Form("false"),
    db: Session = Depends(get_db),
    tenant: Tenant | None = Depends(get_admin_session),
    csrf: None = Depends(verify_csrf)
):
    if not tenant:
        return RedirectResponse(url="/admin/login", status_code=303)
        
    try:
        from datetime import time as dt_time
        target_date = datetime.strptime(date.strip(), "%Y-%m-%d").date()
        time_parts = time.strip().split(":")
        target_time = dt_time(int(time_parts[0]), int(time_parts[1]))
        
        # Phone logic (use unique dummy if empty so two walk-in clients never overwrite each other)
        phone = client_phone.strip()
        if not phone:
            phone = f"manual_{int(datetime.now().timestamp() * 1000)}_{secrets.token_hex(3)}"
            
        custom_flag = str(is_custom_time).strip().lower() in ("true", "1", "yes", "on")
        create_appointment(
            db,
            phone,
            client_name.strip(),
            service_id,
            target_date,
            target_time,
            tenant.id,
            allow_past=True,
            allow_custom_time=custom_flag,
        )
    except Exception as e:
        db.rollback()
        print(f"Error creating manual appointment: {e}")
        
    return RedirectResponse(url=f"/admin?fecha={date}", status_code=303)

@router.get("/admin/servicios", response_class=HTMLResponse)
async def servicios_get(
    request: Request,
    db: Session = Depends(get_db),
    tenant: Tenant | None = Depends(get_admin_session)
):
    if not tenant:
        return RedirectResponse(url="/admin/login", status_code=303)
        
    services = db.query(Service).filter(Service.tenant_id == tenant.id).order_by(Service.active.desc(), Service.name.asc()).all()
    
    return templates.TemplateResponse(
        request=request,
        name="servicios.html",
        context={
            "business_name": tenant.name,
            "services": services
        }
    )

@router.post("/admin/servicios/nuevo")
async def add_service(
    name: str = Form(...),
    price: float = Form(...),
    db: Session = Depends(get_db),
    tenant: Tenant | None = Depends(get_admin_session),
    csrf: None = Depends(verify_csrf)
):
    if not tenant:
        return RedirectResponse(url="/admin/login", status_code=303)
        
    try:
        new_service = Service(
            tenant_id=tenant.id,
            name=name,
            price=price,
            duration_minutes=tenant.slot_duration_minutes,
            active=True
        )
        db.add(new_service)
        db.commit()
    except Exception as e:
        db.rollback()
        print(f"Error creating service: {e}")
        
    return RedirectResponse(url="/admin/servicios", status_code=303)

@router.post("/admin/servicios/{service_id}/editar")
async def edit_service(
    service_id: int,
    name: str = Form(...),
    price: float = Form(...),
    active: str = Form(None),
    db: Session = Depends(get_db),
    tenant: Tenant | None = Depends(get_admin_session),
    csrf: None = Depends(verify_csrf)
):
    if not tenant:
        return RedirectResponse(url="/admin/login", status_code=303)
        
    try:
        service = db.query(Service).filter(Service.id == service_id, Service.tenant_id == tenant.id).first()
        if service:
            service.name = name
            service.price = price
            service.duration_minutes = tenant.slot_duration_minutes
            service.active = active == "true"
            db.commit()
    except Exception as e:
        db.rollback()
        print(f"Error editing service: {e}")
        
    return RedirectResponse(url="/admin/servicios", status_code=303)

@router.post("/admin/servicios/{service_id}/eliminar")
async def delete_service(
    service_id: int,
    db: Session = Depends(get_db),
    tenant: Tenant | None = Depends(get_admin_session),
    csrf: None = Depends(verify_csrf)
):
    if not tenant:
        return RedirectResponse(url="/admin/login", status_code=303)
        
    try:
        service = db.query(Service).filter(Service.id == service_id, Service.tenant_id == tenant.id).first()
        if service:
            service.active = False
            db.commit()
    except Exception as e:
        db.rollback()
        print(f"Error deleting service: {e}")
        
    return RedirectResponse(url="/admin/servicios", status_code=303)


# ---------------------------------------------------------------------------
# Turnos Fijos (Recurrentes)
# ---------------------------------------------------------------------------

@router.get("/admin/turnos_fijos", response_class=HTMLResponse)
async def turnos_fijos_get(
    request: Request,
    db: Session = Depends(get_db),
    tenant: Tenant | None = Depends(get_admin_session)
):
    if not tenant:
        return RedirectResponse(url="/admin/login", status_code=303)
        
    recurring_appointments = db.query(RecurringAppointment).filter(
        RecurringAppointment.tenant_id == tenant.id
    ).order_by(RecurringAppointment.day_of_week, RecurringAppointment.time).all()
    
    services = db.query(Service).filter(Service.tenant_id == tenant.id, Service.active == True).all()
    
    # Calculate standard grid of available times
    import json
    from datetime import datetime, time, timedelta
    try:
        business_shifts = json.loads(tenant.business_shifts)
    except:
        business_shifts = []
        
    slot_duration = tenant.slot_duration_minutes
    available_times = []
    
    dummy_date = datetime.now().date()
    for shift in business_shifts:
        start_h, start_m = map(int, shift["start"].split(":"))
        end_h, end_m = map(int, shift["end"].split(":"))
        
        current = datetime.combine(dummy_date, time(start_h, start_m))
        end_dt = datetime.combine(dummy_date, time(end_h, end_m))
        
        while current < end_dt:
            available_times.append(current.strftime("%H:%M"))
            current += timedelta(minutes=slot_duration)
            
    # Remove duplicates and sort
    available_times = sorted(list(set(available_times)))
    
    return templates.TemplateResponse(
        request=request,
        name="turnos_fijos.html",
        context={
            "business_name": tenant.name,
            "recurring_appointments": recurring_appointments,
            "services": services,
            "available_times": available_times
        }
    )

@router.post("/admin/turnos/fijo")
async def add_recurring_appointment(
    client_name: str = Form(...),
    client_phone: str = Form(""),
    service_id: int = Form(...),
    day_of_week: int = Form(...),
    time: str = Form(...),
    db: Session = Depends(get_db),
    tenant: Tenant | None = Depends(get_admin_session),
    csrf: None = Depends(verify_csrf)
):
    if not tenant:
        return RedirectResponse(url="/admin/login", status_code=303)
    
    try:
        target_time = datetime.strptime(time, "%H:%M").time()
        
        recurring = RecurringAppointment(
            tenant_id=tenant.id,
            client_name=client_name.strip(),
            client_phone=client_phone.strip(),
            service_id=service_id,
            day_of_week=day_of_week,
            time=target_time,
            active=True
        )
        db.add(recurring)
        db.commit()
    except Exception as e:
        db.rollback()
        print(f"Error creando turno fijo: {e}")
    
    return RedirectResponse(url="/admin/turnos_fijos", status_code=303)


@router.post("/admin/turnos/fijo/{recurring_id}/toggle")
async def toggle_recurring_appointment(
    recurring_id: int,
    db: Session = Depends(get_db),
    tenant: Tenant | None = Depends(get_admin_session),
    csrf: None = Depends(verify_csrf)
):
    if not tenant:
        return RedirectResponse(url="/admin/login", status_code=303)
    
    try:
        recurring = db.query(RecurringAppointment).filter(
            RecurringAppointment.id == recurring_id,
            RecurringAppointment.tenant_id == tenant.id
        ).first()
        if recurring:
            recurring.active = not recurring.active
            db.commit()
    except Exception as e:
        db.rollback()
        print(f"Error toggling recurring appointment: {e}")
    
    return RedirectResponse(url="/admin/turnos_fijos", status_code=303)


@router.post("/admin/turnos/fijo/{recurring_id}/delete")
async def delete_recurring_appointment(
    recurring_id: int,
    db: Session = Depends(get_db),
    tenant: Tenant | None = Depends(get_admin_session),
    csrf: None = Depends(verify_csrf)
):
    if not tenant:
        return RedirectResponse(url="/admin/login", status_code=303)
    
    try:
        recurring = db.query(RecurringAppointment).filter(
            RecurringAppointment.id == recurring_id,
            RecurringAppointment.tenant_id == tenant.id
        ).first()
        if recurring:
            db.delete(recurring)
            db.commit()
    except Exception as e:
        db.rollback()
        print(f"Error deleting recurring appointment: {e}")
    
    return RedirectResponse(url="/admin/turnos_fijos", status_code=303)


@router.get("/admin/push/vapid-public-key")
async def push_vapid_public_key(tenant: Tenant | None = Depends(get_admin_session)):
    if not tenant:
        raise HTTPException(status_code=401, detail="Unauthorized")
    return {"public_key": get_vapid_public_key()}


@router.post("/admin/push/subscribe")
async def push_subscribe(
    request: Request,
    db: Session = Depends(get_db),
    tenant: Tenant | None = Depends(get_admin_session),
    csrf: None = Depends(verify_json_csrf),
):
    if not tenant:
        raise HTTPException(status_code=401, detail="Unauthorized")
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    endpoint = (payload.get("endpoint") or "").strip()
    keys = payload.get("keys") or {}
    p256dh = (keys.get("p256dh") or "").strip()
    auth = (keys.get("auth") or "").strip()
    if not endpoint or not p256dh or not auth:
        raise HTTPException(status_code=400, detail="Missing push subscription fields")

    user_agent = (request.headers.get("User-Agent") or "")[:255]
    existing = db.query(PushSubscription).filter(PushSubscription.endpoint == endpoint).first()
    if existing:
        existing.tenant_id = tenant.id
        existing.p256dh = p256dh
        existing.auth = auth
        existing.user_agent = user_agent
    else:
        db.add(
            PushSubscription(
                tenant_id=tenant.id,
                endpoint=endpoint,
                p256dh=p256dh,
                auth=auth,
                user_agent=user_agent,
            )
        )
    db.commit()
    return {"status": "subscribed"}


@router.post("/admin/push/unsubscribe")
async def push_unsubscribe(
    request: Request,
    db: Session = Depends(get_db),
    tenant: Tenant | None = Depends(get_admin_session),
    csrf: None = Depends(verify_json_csrf),
):
    if not tenant:
        raise HTTPException(status_code=401, detail="Unauthorized")
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    endpoint = (payload.get("endpoint") or "").strip()
    if endpoint:
        db.query(PushSubscription).filter(
            PushSubscription.tenant_id == tenant.id,
            PushSubscription.endpoint == endpoint,
        ).delete(synchronize_session=False)
        db.commit()
    return {"status": "unsubscribed"}


@router.post("/admin/push/test")
async def push_test(
    db: Session = Depends(get_db),
    tenant: Tenant | None = Depends(get_admin_session),
    csrf: None = Depends(verify_json_csrf),
):
    if not tenant:
        raise HTTPException(status_code=401, detail="Unauthorized")
    if not get_vapid_public_key():
        raise HTTPException(status_code=503, detail="VAPID keys not configured")
    sent_count = await notify_tenant_push(
        db,
        tenant.id,
        title=f"{tenant.name} — Prueba",
        body="Las notificaciones Push están activas en este dispositivo.",
        url="/admin",
    )
    return {"status": "sent", "sent_count": sent_count}
