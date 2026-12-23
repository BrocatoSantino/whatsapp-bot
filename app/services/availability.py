from datetime import date, time, datetime, timedelta, timezone
import json
from sqlalchemy.orm import Session
from app.models import Appointment, Service, Tenant, BlockedTime, RecurringAppointment
from app.whatsapp.client import normalize_phone


def appointment_matches_recurring_rule(apt: Appointment, rule: RecurringAppointment) -> bool:
    """Indica si un turno pertenece al cliente de una regla fija recurrente."""
    if not apt.client:
        return False

    rule_phone = (rule.client_phone or "").strip()
    apt_phone = (apt.client.phone or "").strip()
    if rule_phone:
        if apt_phone == rule_phone:
            return True
        norm_rule = normalize_phone(rule_phone)
        norm_apt = normalize_phone(apt_phone)
        if norm_rule and norm_apt and norm_rule == norm_apt:
            return True
    elif apt_phone == f"fijo_{rule.id}":
        return True

    rule_name = (rule.client_name or "").strip().lower()
    apt_name = (apt.client.name or "").strip().lower()
    return bool(rule_name and apt_name == rule_name)


def is_recurring_rule_cancelled_for_date(
    rule: RecurringAppointment,
    day_appointments: list[Appointment],
) -> bool:
    """Indica si la ocurrencia de un turno fijo fue cancelada o marcada inasistencia en la fecha."""
    return any(
        apt.time == rule.time
        and apt.status in ("cancelled", "no_show")
        and appointment_matches_recurring_rule(apt, rule)
        for apt in day_appointments
    )

def _get_tenant_schedule_rules(tenant: Tenant) -> tuple[list[int], dict]:
    """Extrae días laborables y excepciones de horario del tenant."""
    try:
        working_days = json.loads(tenant.working_days)
    except (json.JSONDecodeError, TypeError):
        working_days = [0, 1, 2, 3, 4, 5]

    try:
        overrides = json.loads(tenant.day_overrides or '{}')
    except (json.JSONDecodeError, TypeError):
        overrides = {}

    return working_days, overrides


def _parse_date_override(raw_override) -> tuple[list[dict], int | None]:
    """Normaliza una excepción por fecha específica (dict con shifts y/o slot_duration)."""
    if isinstance(raw_override, dict):
        raw_shifts = raw_override.get("shifts") or []
        shifts = raw_shifts if isinstance(raw_shifts, list) else []
        raw_dur = raw_override.get("slot_duration")
        try:
            slot_duration = int(raw_dur) if raw_dur is not None and raw_dur != "" else None
            if slot_duration is not None and slot_duration < 5:
                slot_duration = None
        except (ValueError, TypeError):
            slot_duration = None
        return shifts, slot_duration
    if isinstance(raw_override, list):
        return raw_override, None
    return [], None


def _is_weekday_open(target_date: date, working_days: list[int], overrides: dict) -> bool:
    """Indica si el día de la semana corresponde a un día de atención del tenant."""
    day_str = str(target_date.weekday())
    is_working_day = target_date.weekday() in working_days
    has_override = day_str in overrides

    if has_override and isinstance(overrides[day_str], list) and overrides[day_str]:
        return len(overrides[day_str]) > 0
    return is_working_day


def _is_date_open(target_date: date, working_days: list[int], overrides: dict) -> bool:
    """Indica si una fecha puntual está abierta (prioriza excepción por fecha sobre día de semana)."""
    date_str = target_date.isoformat()
    if date_str in overrides:
        date_shifts, _ = _parse_date_override(overrides[date_str])
        if date_shifts:
            return True
    return _is_weekday_open(target_date, working_days, overrides)


def _get_preserved_durations(raw_override) -> dict[str, int]:
    """Devuelve duraciones preservadas por ID de turno previo al cambio de duración de esa fecha."""
    if not isinstance(raw_override, dict):
        return {}
    raw_preserved = raw_override.get("preserved_durations")
    if not isinstance(raw_preserved, dict):
        return {}
    preserved = {}
    for k, v in raw_preserved.items():
        try:
            dur = int(v)
            if dur >= 5:
                preserved[str(k)] = dur
        except (ValueError, TypeError):
            continue
    return preserved


def get_effective_slot_duration(
    tenant: Tenant,
    target_date: date,
    service: Service | None = None,
    appointment_id: int | None = None,
) -> int:
    """Devuelve la duración efectiva del turno para esa fecha, priorizando excepciones por fecha
    y respetando la duración original de turnos previos al cambio."""
    try:
        overrides = json.loads(tenant.day_overrides or '{}')
    except (json.JSONDecodeError, TypeError):
        overrides = {}

    date_str = target_date.isoformat()
    if date_str in overrides:
        raw_override = overrides[date_str]
        if appointment_id is not None:
            preserved = _get_preserved_durations(raw_override)
            if str(appointment_id) in preserved:
                return preserved[str(appointment_id)]
        _, date_slot_duration = _parse_date_override(raw_override)
        if date_slot_duration is not None:
            return date_slot_duration

    if service and service.duration_minutes:
        return service.duration_minutes
    return tenant.slot_duration_minutes or 45


def get_available_dates(db: Session, tenant_id: int, days_ahead: int = 7) -> list[date]:
    """Retorna los próximos días hábiles basándose en los horarios del tenant y excepciones."""
    available_dates = []
    
    tenant = db.query(Tenant).filter(Tenant.id == tenant_id).first()
    if not tenant:
        return []
    
    working_days, overrides = _get_tenant_schedule_rules(tenant)
        
    # Hora local de Argentina (UTC-3)
    ar_tz = timezone(timedelta(hours=-3))
    current_date = datetime.now(ar_tz).date()
    
    while len(available_dates) < days_ahead:
        if _is_date_open(current_date, working_days, overrides):
            # Check if there is a full day block
            full_block = db.query(BlockedTime).filter(
                BlockedTime.tenant_id == tenant_id,
                BlockedTime.date == current_date,
                BlockedTime.start_time.is_(None),
                BlockedTime.end_time.is_(None)
            ).first()
            
            if not full_block:
                available_dates.append(current_date)
        current_date += timedelta(days=1)
        
    return available_dates


def get_specific_available_dates(db: Session, tenant_id: int, candidate_dates: list[date]) -> list[date]:
    """Filtra una lista fija de fechas (ej. Fiestas) manteniendo solo fechas futuras abiertas y no bloqueadas."""
    tenant = db.query(Tenant).filter(Tenant.id == tenant_id).first()
    if not tenant or not candidate_dates:
        return []

    working_days, overrides = _get_tenant_schedule_rules(tenant)
    ar_tz = timezone(timedelta(hours=-3))
    today = datetime.now(ar_tz).date()

    upcoming_dates = sorted({d for d in candidate_dates if d >= today})
    if not upcoming_dates:
        return []

    blocked_dates = {
        row[0]
        for row in db.query(BlockedTime.date).filter(
            BlockedTime.tenant_id == tenant_id,
            BlockedTime.date.in_(upcoming_dates),
            BlockedTime.start_time.is_(None),
            BlockedTime.end_time.is_(None),
        ).all()
    }

    return [
        d
        for d in upcoming_dates
        if _is_date_open(d, working_days, overrides) and d not in blocked_dates
    ]

def get_available_slots(db: Session, target_date: date, service_id: int, tenant_id: int, include_past: bool = False) -> list[time]:
    """
    Obtiene los horarios disponibles para un servicio en una fecha específica para un tenant.
    Soporta turnos cortados, horarios de corrido, solapamiento real de intervalos
    y filtrado por excepciones (BlockedTime).
    """
    tenant = db.query(Tenant).filter(Tenant.id == tenant_id).first()
    if not tenant:
        return []
        
    service = db.query(Service).filter(Service.id == service_id, Service.tenant_id == tenant_id).first()
    if not service:
        return []
    
    # Chequeo de bloqueo de día completo
    full_block = db.query(BlockedTime).filter(
        BlockedTime.tenant_id == tenant_id,
        BlockedTime.date == target_date,
        BlockedTime.start_time.is_(None),
        BlockedTime.end_time.is_(None)
    ).first()
    if full_block:
        return []

    date_str = target_date.isoformat()
    day_str = str(target_date.weekday())
    try:
        overrides = json.loads(tenant.day_overrides or '{}')
    except (json.JSONDecodeError, TypeError):
        overrides = {}

    raw_date_override = overrides.get(date_str)
    date_shifts, date_slot_duration = _parse_date_override(raw_date_override)
    preserved_durations = _get_preserved_durations(raw_date_override)

    slot_duration_minutes = tenant.slot_duration_minutes or 45
    if date_slot_duration is not None:
        duration = date_slot_duration
        step_minutes = date_slot_duration
    else:
        duration = service.duration_minutes
        step_minutes = max(duration, slot_duration_minutes)

    if date_shifts:
        business_shifts = date_shifts
    elif day_str in overrides and isinstance(overrides[day_str], list) and overrides[day_str]:
        business_shifts = overrides[day_str]
    else:
        try:
            business_shifts = json.loads(tenant.business_shifts or '[]')
        except (json.JSONDecodeError, TypeError):
            business_shifts = []
            
    if not business_shifts:
        return []
    
    # Parsear y ordenar las franjas horarias del día
    parsed_shifts = []
    for shift in business_shifts:
        try:
            sh, sm = map(int, shift["start"].split(":"))
            eh, em = map(int, shift["end"].split(":"))
            s_dt = datetime.combine(target_date, time(sh, sm))
            e_dt = datetime.combine(target_date, time(eh, em))
            if s_dt < e_dt:
                parsed_shifts.append((s_dt, e_dt))
        except (ValueError, KeyError, AttributeError):
            continue

    if not parsed_shifts:
        return []

    parsed_shifts.sort(key=lambda x: x[0])

    # Unir franjas laborales contiguas o solapadas si existieran
    merged_shifts = []
    for s_start, s_end in parsed_shifts:
        if not merged_shifts:
            merged_shifts.append((s_start, s_end))
        else:
            last_s, last_e = merged_shifts[-1]
            if s_start <= last_e:
                merged_shifts[-1] = (last_s, max(last_e, s_end))
            else:
                merged_shifts.append((s_start, s_end))

    # Recopilar todos los intervalos ocupados (busy_start, busy_end) para target_date
    busy_intervals = []

    # 1. Turnos del día (activos bloquean horario; cancelados/no_show evitan re-bloquear fijos anulados ese día)
    day_appointments = db.query(Appointment).filter(
        Appointment.tenant_id == tenant_id,
        Appointment.date == target_date,
    ).all()
    
    for apt in day_appointments:
        if apt.status not in ('confirmed', 'pending', 'completed'):
            continue
        if str(apt.id) in preserved_durations:
            apt_duration = preserved_durations[str(apt.id)]
        elif date_slot_duration is not None:
            apt_duration = date_slot_duration
        else:
            apt_service = db.query(Service).filter(Service.id == apt.service_id).first()
            apt_duration = apt_service.duration_minutes if apt_service else slot_duration_minutes
        apt_start = datetime.combine(target_date, apt.time)
        apt_end = apt_start + timedelta(minutes=apt_duration)
        busy_intervals.append((apt_start, apt_end))
                
    # 2. Slots ocupados por turnos fijos recurrentes (omitir si fue cancelado puntualmente para esta fecha)
    recurring = db.query(RecurringAppointment).filter(
        RecurringAppointment.tenant_id == tenant_id,
        RecurringAppointment.day_of_week == target_date.weekday(),
        RecurringAppointment.active == True
    ).all()
    for rec in recurring:
        if is_recurring_rule_cancelled_for_date(rec, day_appointments):
            continue
        if date_slot_duration is not None:
            rec_duration = date_slot_duration
        else:
            rec_service = db.query(Service).filter(Service.id == rec.service_id).first()
            rec_duration = rec_service.duration_minutes if rec_service else slot_duration_minutes
        rec_start = datetime.combine(target_date, rec.time)
        rec_end = rec_start + timedelta(minutes=rec_duration)
        busy_intervals.append((rec_start, rec_end))
                
    # 3. Bloqueos parciales para el día
    partial_blocks = db.query(BlockedTime).filter(
        BlockedTime.tenant_id == tenant_id,
        BlockedTime.date == target_date,
        BlockedTime.start_time.isnot(None),
        BlockedTime.end_time.isnot(None)
    ).all()
    for block in partial_blocks:
        b_start = datetime.combine(target_date, block.start_time)
        b_end = datetime.combine(target_date, block.end_time)
        busy_intervals.append((b_start, b_end))
    
    ar_tz = timezone(timedelta(hours=-3))
    now = datetime.now(ar_tz).replace(tzinfo=None)
    
    available_slots = []

    for shift_start, shift_end in merged_shifts:
        # Filtrar y recortar intervalos ocupados que toquen esta franja
        clipped_busy = []
        for bs, be in busy_intervals:
            if be <= shift_start or bs >= shift_end:
                continue
            clipped_busy.append((max(bs, shift_start), min(be, shift_end)))
        
        clipped_busy.sort(key=lambda x: x[0])
        
        # Unir intervalos ocupados solapados o contiguos dentro de la franja
        merged_busy = []
        for bs, be in clipped_busy:
            if not merged_busy:
                merged_busy.append((bs, be))
            else:
                last_s, last_e = merged_busy[-1]
                if bs <= last_e:
                    merged_busy[-1] = (last_s, max(last_e, be))
                else:
                    merged_busy.append((bs, be))
                    
        # Extraer intervalos libres continuos dentro de la franja
        free_intervals = []
        curr_free = shift_start
        for bs, be in merged_busy:
            if bs > curr_free:
                free_intervals.append((curr_free, bs))
            curr_free = max(curr_free, be)
        if curr_free < shift_end:
            free_intervals.append((curr_free, shift_end))
            
        # Generar slots en cada ventana libre respetando la cadencia de atención
        for fs, fe in free_intervals:
            curr = fs
            while curr + timedelta(minutes=duration) <= fe:
                if include_past or target_date != now.date() or curr > now:
                    available_slots.append(curr.time())
                curr += timedelta(minutes=step_minutes)

    # Evitar posibles duplicados preservando orden cronológico
    seen = set()
    unique_slots = []
    for s in available_slots:
        if s not in seen:
            seen.add(s)
            unique_slots.append(s)

    return unique_slots
