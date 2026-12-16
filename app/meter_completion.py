from datetime import date

from sqlalchemy import func
from sqlalchemy.orm import Session

from app import models
from app.inventory import meter_available
from app.timeutils import utc_now


def complete_meter(
    db: Session, appointment: models.Appointment, user_id: int, changed_on: date
) -> None:
    if appointment.is_manual_task or appointment.address_id is None:
        raise ValueError("Vælg en adresse for at registrere målerskift")
    if appointment.status == models.AppointmentStatus.CANCELLED:
        raise ValueError("Aftalen er bortfaldet, fordi måleren allerede er skiftet")
    if not meter_available(db, appointment.address_id):
        raise ValueError("Målerskift kan ikke registreres: der er ingen måler på lager")
    # Another writer may have cancelled this visit before we obtained the lock.
    db.refresh(appointment)
    if appointment.status == models.AppointmentStatus.CANCELLED:
        raise ValueError("Aftalen er bortfaldet, fordi måleren allerede er skiftet")
    appointment.status = models.AppointmentStatus.COMPLETED
    appointment.actual_changed_on = changed_on
    appointment.changed_date = utc_now()
    appointment.changed_by_user_id = user_id
    address = db.get(models.Address, appointment.address_id)
    address.blocked_reason = None
    cancel_future_meter_visits(db, appointment, user_id)


def cancel_future_meter_visits(
    db: Session, completed: models.Appointment, user_id: int | None
) -> None:
    """Retain redundant plans as history."""
    db.flush()
    pending = _pending_meter_visits(db, completed, completed.meter_changed_on)
    for appointment in pending:
        appointment.superseded_by_appointment_id = completed.id
        appointment.status = models.AppointmentStatus.CANCELLED
        appointment.letter_required = False
        appointment.changed_date = utc_now()
        appointment.changed_by_user_id = user_id


def _pending_meter_visits(
    db: Session, appointment: models.Appointment, changed_on: date
):
    return (
        db.query(models.Appointment)
        .filter(
            models.Appointment.address_id == appointment.address_id,
            models.Appointment.id != appointment.id,
            models.Appointment.is_manual_task.is_(False),
            models.Appointment.status.in_(
                [
                    models.AppointmentStatus.SCHEDULED,
                    models.AppointmentStatus.INFORMED,
                    models.AppointmentStatus.NEEDS_RESCHEDULE,
                    models.AppointmentStatus.NOT_SCHEDULED,
                ]
            ),
            func.date(models.Appointment.starts_at) >= changed_on.isoformat(),
        )
        .populate_existing()
        .all()
    )
