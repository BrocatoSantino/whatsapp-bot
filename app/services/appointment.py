from datetime import date, time, datetime, timedelta, timezone
from sqlalchemy.orm import Session
from app.models import Client, Appointment, Service
from app.services.availability import get_available_slots, get_effective_slot_duration

def get_or_create_client(db: Session, phone: str, name: str, tenant_id: int, commit: bool = True) -> Client:
    """Busca un cliente por teléfono y tenant, lo crea si no existe. Actualiza el nombre si cambió."""
    client = db.query(Client).filter(Client.phone == phone, Client.tenant_id == tenant_id).first()
    if not client:
        client = Client(phone=phone, name=name, tenant_id=tenant_id)
        db.add(client)
        if commit:
            db.commit()
            db.refresh(client)
        else:
            db.flush()
    elif name and client.name != name:
        client.name = name
        if commit:
            db.commit()
            db.refresh(client)
        else:
            db.flush()
    return client

def create_appointment(
    db: Session, 
    phone: str, 
    name: str, 
    service_id: int, 
    apt_date: date, 
    apt_time: time, 
    tenant_id: int, 
    status: str = "confirmed",
    allow_past: bool = False,
    allow_custom_time: bool = False,
) -> Appointment | None:
    """Crea un nuevo turno para el cliente de un tenant específico."""
    service = db.query(Service).filter(Service.id == service_id, Service.tenant_id == tenant_id).first()
    if not service:
        return None
        
    # Bloqueo pesimista: lockear el tenant durante esta transacción para evitar "doble reserva"
    from app.models import Tenant
    tenant = db.query(Tenant).filter(Tenant.id == tenant_id).with_for_update().first()
    if not tenant:
        return None
        
    if allow_custom_time:
        # Turno manual con hora personalizada desde el panel admin:
        # permitir horarios fuera de grilla, fuera de franja o sobre-turnos del barbero,
        # evitando únicamente duplicados accidentales por doble envío del mismo cliente y hora.
        normalized_name = (name or "").strip().lower()
        same_slot_appts = db.query(Appointment).filter(
            Appointment.tenant_id == tenant_id,
            Appointment.date == apt_date,
            Appointment.time == apt_time,
            Appointment.status.in_(['confirmed', 'pending', 'completed'])
        ).all()
        for existing in same_slot_appts:
            existing_name = (existing.client.name if existing.client and existing.client.name else "").strip().lower()
            if existing_name == normalized_name and existing.service_id == service_id:
                db.rollback()
                return None
    else:
        # Doble chequeo de concurrencia: verificar si el turno sigue disponible
        available_slots = get_available_slots(db, apt_date, service_id, tenant_id, include_past=allow_past)
        if apt_time not in available_slots:
            db.rollback() # Liberar el lock
            return None
            
        # Verificación estricta de solapamiento para evitar cualquier doble reserva concurrente
        duration = get_effective_slot_duration(tenant, apt_date, service)
        apt_start = datetime.combine(apt_date, apt_time)
        apt_end = apt_start + timedelta(minutes=duration)
        
        existing_conflicts = db.query(Appointment).filter(
            Appointment.tenant_id == tenant_id,
            Appointment.date == apt_date,
            Appointment.status.in_(['confirmed', 'pending'])
        ).all()
        
        for existing in existing_conflicts:
            e_dur = get_effective_slot_duration(tenant, apt_date, existing.service, appointment_id=existing.id)
            e_start = datetime.combine(existing.date, existing.time)
            e_end = e_start + timedelta(minutes=e_dur)
            if apt_start < e_end and e_start < apt_end:
                db.rollback()
                return None
        
    client = get_or_create_client(db, phone, name, tenant_id, commit=False)
    
    appointment = Appointment(
        tenant_id=tenant_id,
        client_id=client.id,
        service_id=service_id,
        date=apt_date,
        time=apt_time,
        status=status
    )
    db.add(appointment)
    db.commit()
    db.refresh(appointment)
    return appointment

def get_client_appointments(db: Session, phone: str, tenant_id: int) -> list[Appointment]:
    """Obtiene los turnos futuros confirmados de un cliente para un tenant específico."""
    client = db.query(Client).filter(Client.phone == phone, Client.tenant_id == tenant_id).first()
    if not client:
        return []
        
    ar_tz = timezone(timedelta(hours=-3))
    today = datetime.now(ar_tz).date()
    appointments = db.query(Appointment).filter(
        Appointment.tenant_id == tenant_id,
        Appointment.client_id == client.id,
        Appointment.status.in_(["confirmed", "pending"]),
        Appointment.date >= today
    ).order_by(Appointment.date, Appointment.time).all()
    
    now = datetime.now(ar_tz).replace(tzinfo=None)
    return [apt for apt in appointments if datetime.combine(apt.date, apt.time) >= now]

def cancel_appointment(db: Session, appointment_id: int, phone: str, tenant_id: int) -> bool:
    """Cancela un turno si pertenece al cliente y al tenant."""
    client = db.query(Client).filter(Client.phone == phone, Client.tenant_id == tenant_id).first()
    if not client:
        return False
        
    appointment = db.query(Appointment).filter(
        Appointment.id == appointment_id,
        Appointment.tenant_id == tenant_id,
        Appointment.client_id == client.id
    ).first()
    
    if appointment and appointment.status != "cancelled":
        ar_tz = timezone(timedelta(hours=-3))
        now = datetime.now(ar_tz).replace(tzinfo=None)
        if datetime.combine(appointment.date, appointment.time) < now:
            return False
            
        appointment.status = "cancelled"
        db.commit()
        return True
    return False

def get_appointments_by_date(db: Session, target_date: date, tenant_id: int) -> list[Appointment]:
    """Obtiene todos los turnos para una fecha específica de un tenant."""
    return db.query(Appointment).filter(
        Appointment.tenant_id == tenant_id,
        Appointment.date == target_date
    ).order_by(Appointment.time).all()

def get_all_services(db: Session, tenant_id: int) -> list[Service]:
    """Obtiene todos los servicios activos de un tenant."""
    return db.query(Service).filter(Service.tenant_id == tenant_id, Service.active == True).all()
