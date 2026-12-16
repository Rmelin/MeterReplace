from __future__ import annotations

from datetime import date, datetime, time, timedelta
from pathlib import Path
from uuid import uuid4
import re
import unicodedata

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from sqlalchemy import func, or_
from sqlalchemy.orm import Session
from starlette.responses import JSONResponse, RedirectResponse

from app import models
from app.appointment_dates import work_date
from app.inventory import RESERVED, USED, inventory, lock_inventory, meter_accounted_for, meter_available
from app.meter_completion import complete_meter
from app.image_uploads import ensure_image, save_image, upload_transaction
from app.db import get_db
from app.day_agenda import day_agenda
from app.dependencies import consume_flashes, flash, require_role
from app.planning_slots import (
    PLANNING_DAY_END,
    PLANNING_DAY_START,
    occupies_slot,
)
from app.workday_status import build_workday_status
from app.timeutils import utc_now, copenhagen_today

router = APIRouter(prefix="/admin/appointments", tags=["admin"])

UPLOAD_DIR = Path("data") / "uploads"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

PHOTO_LABELS = {
    "both": "Begge målere",
    "new": "Ny måler",
    "old": "Gammel måler",
}

BLOCKED_REASON = "Fejl ved måler"

STATUS_LABELS = {
    models.AppointmentStatus.NOT_SCHEDULED: "Ikke planlagt",
    models.AppointmentStatus.SCHEDULED: "Planlagt",
    models.AppointmentStatus.INFORMED: "Beboer/kunde informeret",
    models.AppointmentStatus.COMPLETED: "Skiftet",
    models.AppointmentStatus.CLOSED: "Afsluttet",
    models.AppointmentStatus.NOT_HOME: "Ikke hjemme",
    models.AppointmentStatus.NEEDS_RESCHEDULE: "Behov for ny dato",
}

def appointment_photos(
    db: Session, appointment_ids: list[int]
) -> dict[int, list[models.AppointmentPhoto]]:
    photos = (
        db.query(models.AppointmentPhoto)
        .filter(models.AppointmentPhoto.appointment_id.in_(appointment_ids))
        .order_by(models.AppointmentPhoto.created_at.desc())
        .all()
    )
    grouped: dict[int, list[models.AppointmentPhoto]] = {}
    for photo in photos:
        grouped.setdefault(photo.appointment_id, []).append(photo)
    return grouped


def latest_reschedule_responses(
    db: Session, appointment_ids: list[int]
) -> dict[int, models.ResidentResponse]:
    if not appointment_ids:
        return {}
    responses = (
        db.query(models.ResidentResponse)
        .filter(
            models.ResidentResponse.appointment_id.in_(appointment_ids),
            models.ResidentResponse.response_type == "reschedule_request",
        )
        .order_by(
            models.ResidentResponse.created_at.desc(),
            models.ResidentResponse.id.desc(),
        )
        .all()
    )
    latest: dict[int, models.ResidentResponse] = {}
    for response in responses:
        latest.setdefault(response.appointment_id, response)
    return latest


def photo_complete(photos: list[models.AppointmentPhoto]) -> bool:
    types = {photo.photo_type for photo in photos}
    return "both" in types or ("new" in types and "old" in types)


def slugify_address(address: models.Address) -> str:
    value = f"{address.street}{address.house_no}".strip().lower()
    value = value.replace("æ", "ae").replace("ø", "oe").replace("å", "aa")
    value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]", "", value) or "adresse"


def save_photo(address: models.Address, photo_type: str, file: UploadFile) -> str:
    return save_image(file, UPLOAD_DIR / slugify_address(address), UPLOAD_DIR)


def availability_dates(db: Session) -> list[date]:
    rows = (
        db.query(models.VvsAvailability.date)
        .distinct()
        .order_by(models.VvsAvailability.date)
        .all()
    )
    completed_dates = db.query(work_date()).filter(
        models.Appointment.status.in_([models.AppointmentStatus.COMPLETED, models.AppointmentStatus.CLOSED]),
        models.Appointment.is_manual_task.is_(False),
    ).distinct().all()
    return sorted({row[0] for row in rows} | {date.fromisoformat(str(row[0])) for row in completed_dates})



def closest_date(dates: list[date]) -> date | None:
    if not dates:
        return None
    today = date.today()
    return min(dates, key=lambda day: (abs((day - today).days), 1 if day > today else 0))


def parse_time(raw: str) -> time:
    return datetime.strptime(raw, "%H:%M").time()


def duration_minutes_between(starts_at: datetime, ends_at: datetime) -> int:
    return int((ends_at - starts_at).total_seconds() // 60)


def is_done_for_day(status: models.AppointmentStatus) -> bool:
    return status in {
        models.AppointmentStatus.COMPLETED,
        models.AppointmentStatus.CLOSED,
        models.AppointmentStatus.NOT_HOME,
    }


def is_meter_issue_row(
    appointment: models.Appointment, address: models.Address | None
) -> bool:
    return bool(
        address
        and not appointment.is_manual_task
        and appointment.status == models.AppointmentStatus.NEEDS_RESCHEDULE
        and address.blocked_reason == BLOCKED_REASON
    )


def availability_for_user(
    db: Session, user_id: int, plan_date: date
) -> models.VvsAvailability | None:
    return (
        db.query(models.VvsAvailability)
        .filter(
            models.VvsAvailability.user_id == user_id,
            models.VvsAvailability.date == plan_date,
        )
        .first()
    )


def available_vvs_for_date(db: Session, plan_date: date) -> list[models.User]:
    return (
        db.query(models.User)
        .join(models.VvsAvailability, models.VvsAvailability.user_id == models.User.id)
        .filter(
            models.User.role == models.UserRole.VVS,
            models.VvsAvailability.date == plan_date,
        )
        .order_by(models.User.username)
        .all()
    )


def has_conflict(
    db: Session,
    appointment_id: int,
    contractor_id: int,
    starts_at: datetime,
    ends_at: datetime,
) -> bool:
    return (
        db.query(models.Appointment)
        .filter(
            models.Appointment.id != appointment_id,
            models.Appointment.contractor_id == contractor_id,
            occupies_slot(),
            or_(models.Appointment.is_manual_task.is_(False), models.Appointment.time_window == "exact"),
            models.Appointment.starts_at < ends_at,
            models.Appointment.ends_at > starts_at,
        )
        .first()
        is not None
    )


def has_conflict_for_user(
    db: Session,
    contractor_id: int,
    starts_at: datetime,
    ends_at: datetime,
) -> bool:
    return (
        db.query(models.Appointment)
        .filter(
            models.Appointment.contractor_id == contractor_id,
            occupies_slot(),
            or_(models.Appointment.is_manual_task.is_(False), models.Appointment.time_window == "exact"),
            models.Appointment.starts_at < ends_at,
            models.Appointment.ends_at > starts_at,
        )
        .first()
        is not None
    )


@router.get("")
def appointment_overview(
    request: Request,
    date_query: str | None = None,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role(models.UserRole.ADMIN, models.UserRole.USER)),
):
    dates = availability_dates(db)
    selected_date = None
    if date_query:
        try:
            selected_date = datetime.strptime(date_query, "%Y-%m-%d").date()
        except ValueError:
            flash(request, "Dato er ugyldig", "error")
            return RedirectResponse("/admin/appointments", status_code=303)
    elif dates:
        selected_date = closest_date(dates)

    if selected_date and selected_date not in dates:
        flash(request, "Vælg en arbejdsdag", "error")
        return RedirectResponse("/admin/appointments", status_code=303)

    rows = []
    if selected_date:
        rows = (
            db.query(models.Appointment, models.Address, models.User)
            .outerjoin(models.Address, models.Address.id == func.coalesce(models.Appointment.task_address_id, models.Appointment.address_id))
            .join(models.User, models.User.id == models.Appointment.contractor_id)
            .filter(
                models.Appointment.status.in_(
                    [
                        models.AppointmentStatus.SCHEDULED,
                        models.AppointmentStatus.INFORMED,
                        models.AppointmentStatus.COMPLETED,
                        models.AppointmentStatus.CLOSED,
                        models.AppointmentStatus.NOT_HOME,
                        models.AppointmentStatus.NEEDS_RESCHEDULE,
                    ]
                ),
                work_date() == selected_date.isoformat(),
            )
            .order_by(models.Appointment.starts_at)
            .all()
        )

    appointments = [row[0] for row in rows]
    addresses = {row[0].id: row[1] for row in rows}
    contractors = {row[0].id: row[2] for row in rows}
    photos = appointment_photos(db, [appointment.id for appointment in appointments])
    vvs_users = available_vvs_for_date(db, selected_date) if selected_date else []
    todo = [
        appt
        for appt in appointments
        if appt.status in {models.AppointmentStatus.SCHEDULED, models.AppointmentStatus.INFORMED}
    ]
    needs_reschedule = [
        appt
        for appt in appointments
        if appt.status == models.AppointmentStatus.NEEDS_RESCHEDULE
    ]
    reschedule_responses = latest_reschedule_responses(
        db, [appointment.id for appointment in needs_reschedule]
    )
    done = [
        appt
        for appt in appointments
        if appt.status
        not in {
            models.AppointmentStatus.SCHEDULED,
            models.AppointmentStatus.INFORMED,
            models.AppointmentStatus.NEEDS_RESCHEDULE,
        }
    ]
    workday_status = build_workday_status(db)
    today_day_status = [
        {
            **row,
            "appointments_href": f"/admin/appointments?date_query={row['date'].isoformat()}",
            "is_selected": bool(selected_date and row["date"] == selected_date),
        }
        for row in workday_status["today_day_status"]
    ]
    upcoming_day_status = [
        {
            **row,
            "appointments_href": f"/admin/appointments?date_query={row['date'].isoformat()}",
            "is_selected": bool(selected_date and row["date"] == selected_date),
        }
        for row in workday_status["upcoming_day_status"]
    ]
    recent_day_status = [
        {
            **row,
            "appointments_href": f"/admin/appointments?date_query={row['date'].isoformat()}",
            "is_selected": bool(selected_date and row["date"] == selected_date),
        }
        for row in workday_status["recent_day_status"]
    ]
    older_day_status = [
        {
            **row,
            "appointments_href": f"/admin/appointments?date_query={row['date'].isoformat()}",
            "is_selected": bool(selected_date and row["date"] == selected_date),
        }
        for row in workday_status["older_day_status"]
    ]

    return request.app.state.templates.TemplateResponse(
        request, "admin_appointments.html",
        {
            "request": request,
            "current_user": user,
            "flashes": consume_flashes(request),
            "appointments": appointments,
            "agenda": day_agenda(db, selected_date) if selected_date else [],
            "agenda_date": selected_date,
            "addresses": addresses,
            "contractors": contractors,
            "photos": photos,
            "todo": todo,
            "remaining_address_count": sum(
                1 for appointment in todo if addresses.get(appointment.id) is not None and not appointment.is_manual_task
            ),
            "needs_reschedule": needs_reschedule,
            "reschedule_responses": reschedule_responses,
            "done": done,
            "availability_dates": dates,
            "selected_date": selected_date,
            "today": copenhagen_today(),
            "vvs_users": vvs_users,
            "task_addresses": db.query(models.Address).order_by(models.Address.street, models.Address.house_no).all(),
            "photo_labels": PHOTO_LABELS,
            "status_labels": STATUS_LABELS,
            "today_day_status": today_day_status,
            "upcoming_day_status": upcoming_day_status,
            "recent_day_status": recent_day_status,
            "older_day_status": older_day_status,
        },
    )


@router.post("/manual-task")
def create_manual_task(
    request: Request,
    date_raw: str = Form(""),
    contractor_id: int = Form(0),
    start_raw: str = Form(""),
    duration_minutes: int = Form(30),
    time_window: str = Form("exact"),
    address_id: int = Form(0),
    notes: str = Form(""),
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role(models.UserRole.ADMIN, models.UserRole.USER)),
):
    if not date_raw:
        flash(request, "Vælg en dato", "error")
        return RedirectResponse("/admin/appointments", status_code=303)

    try:
        plan_date = datetime.strptime(date_raw, "%Y-%m-%d").date()
    except ValueError:
        flash(request, "Dato eller tid er ugyldig", "error")
        return RedirectResponse(
            f"/admin/appointments?date_query={date_raw}", status_code=303
        )

    note_value = notes.strip()
    if not note_value:
        flash(request, "Skriv en opgave", "error")
        return RedirectResponse(
            f"/admin/appointments?date_query={date_raw}", status_code=303
        )

    if contractor_id <= 0:
        flash(request, "Vælg VVS", "error")
        return RedirectResponse(
            f"/admin/appointments?date_query={date_raw}", status_code=303
        )

    contractor = db.query(models.User).filter(models.User.id == contractor_id).first()
    if not contractor or contractor.role != models.UserRole.VVS:
        flash(request, "Ugyldig VVS", "error")
        return RedirectResponse(
            f"/admin/appointments?date_query={date_raw}", status_code=303
        )

    availability = availability_for_user(db, contractor_id, plan_date)
    if not availability:
        flash(request, "VVS har ingen arbejdsdag på datoen", "error")
        return RedirectResponse(
            f"/admin/appointments?date_query={date_raw}", status_code=303
        )

    if address_id:
        address = db.query(models.Address).filter(models.Address.id == address_id).first()
        if not address:
            flash(request, "Vælg en gyldig adresse", "error")
            return RedirectResponse(f"/admin/appointments?date_query={date_raw}", status_code=303)

    if time_window not in {"all_day", "morning", "afternoon", "exact"}:
        flash(request, "Vælg et gyldigt tidspunkt", "error")
        return RedirectResponse(
            f"/admin/appointments?date_query={date_raw}", status_code=303
        )
    if time_window == "exact":
        try:
            start_time = parse_time(start_raw)
        except ValueError:
            flash(request, "Angiv et gyldigt klokkeslæt", "error")
            return RedirectResponse(f"/admin/appointments?date_query={date_raw}", status_code=303)
        if duration_minutes < 5 or duration_minutes > 480:
            flash(request, "Planlagt varighed skal være mellem 5 og 480 minutter", "error")
            return RedirectResponse(f"/admin/appointments?date_query={date_raw}", status_code=303)
        slot_start = datetime.combine(plan_date, start_time)
        slot_end = slot_start + timedelta(minutes=duration_minutes)
        if not (max(availability.start_time, PLANNING_DAY_START) <= start_time < min(availability.end_time, PLANNING_DAY_END)) or slot_end.date() != plan_date or slot_end.time() > min(availability.end_time, PLANNING_DAY_END):
            flash(request, "Tid ligger udenfor arbejdsdagen", "error")
            return RedirectResponse(f"/admin/appointments?date_query={date_raw}", status_code=303)
        if has_conflict_for_user(db, contractor_id, slot_start, slot_end):
            flash(request, "VVS er allerede planlagt på dette tidspunkt", "error")
            return RedirectResponse(f"/admin/appointments?date_query={date_raw}", status_code=303)
    else:
        window_start = max(availability.start_time, PLANNING_DAY_START)
        window_end = min(availability.end_time, PLANNING_DAY_END)
        if time_window == "morning":
            window_end = min(window_end, time(12, 0))
        elif time_window == "afternoon":
            window_start = max(window_start, time(12, 0))
        if window_start >= window_end:
            flash(request, "VVS arbejder ikke i den valgte del af dagen", "error")
            return RedirectResponse(f"/admin/appointments?date_query={date_raw}", status_code=303)
        slot_start = datetime.combine(plan_date, window_start)
        slot_end = datetime.combine(plan_date, window_end)

    db.add(
        models.Appointment(
            address_id=None,
            task_address_id=address_id or None,
            contractor_id=contractor.id,
            starts_at=slot_start,
            ends_at=slot_end,
            status=models.AppointmentStatus.SCHEDULED,
            is_manual_task=True,
            time_window=time_window,
            letter_required=False,
            notes=note_value,
            changed_date=utc_now(),
            changed_by_user_id=user.id,
        )
    )
    db.commit()

    flash(request, "Opgave oprettet", "success")
    return RedirectResponse(
        f"/admin/appointments?date_query={plan_date.isoformat()}", status_code=303
    )


@router.post("/{appointment_id}/photos")
def upload_photo(
    request: Request,
    appointment_id: int,
    photo_type: str = Form(""),
    date_query: str | None = Form(None),
    redirect: str | None = Form(None),
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role(models.UserRole.ADMIN, models.UserRole.USER)),
):
    appointment = db.query(models.Appointment).filter(models.Appointment.id == appointment_id).first()
    if not appointment:
        raise HTTPException(status_code=404, detail="Opgave ikke fundet")
    if appointment.status == models.AppointmentStatus.CANCELLED:
        raise HTTPException(status_code=409, detail="Aftalen er bortfaldet: måleren er allerede skiftet")

    redirect_target = "/admin/appointments"
    if redirect and redirect.startswith("/"):
        redirect_target = redirect
    elif date_query:
        redirect_target = f"/admin/appointments?date_query={date_query}"

    if appointment.address_id is None:
        flash(request, "Opgave uden adresse kan ikke få fotos", "error")
        return RedirectResponse(redirect_target, status_code=303)

    allowed_types = {"both", "new", "old"}
    if photo_type not in allowed_types:
        flash(request, "Vælg fototype", "error")
        return RedirectResponse(redirect_target, status_code=303)

    existing_photos = (
        db.query(models.AppointmentPhoto)
        .filter(models.AppointmentPhoto.appointment_id == appointment_id)
        .all()
    )
    existing_count = len(existing_photos)
    if existing_count >= 2:
        flash(request, "Der må kun uploades 2 billeder", "error")
        return RedirectResponse(redirect_target, status_code=303)

    if photo_type == "both" and existing_count > 0:
        flash(request, "Der findes allerede fotos for opgaven", "error")
        return RedirectResponse(redirect_target, status_code=303)

    if photo_type in {"new", "old"}:
        existing_types = {photo.photo_type for photo in existing_photos}
        if "both" in existing_types:
            flash(request, "Der findes allerede foto af begge målere", "error")
            return RedirectResponse(redirect_target, status_code=303)
        if photo_type in existing_types:
            flash(request, "Foto af denne type er allerede uploadet", "error")
            return RedirectResponse(redirect_target, status_code=303)

    if not ensure_image(file):
        flash(request, "Vælg et gyldigt JPEG-, PNG- eller WebP-billede (højst 10 MiB)", "error")
        return RedirectResponse(redirect_target, status_code=303)

    address = db.query(models.Address).filter(models.Address.id == appointment.address_id).first()
    if not address:
        flash(request, "Adresse ikke fundet", "error")
        return RedirectResponse(redirect_target, status_code=303)

    if photo_type == "both" or len(existing_photos) == 1:
        try:
            complete_meter(db, appointment, user.id, appointment.actual_changed_on or appointment.starts_at.date())
        except ValueError as exc:
            db.rollback()
            flash(request, str(exc), "error")
            return RedirectResponse(redirect_target, status_code=303)

    file_path = save_photo(address, photo_type, file)
    with upload_transaction(db, UPLOAD_DIR / file_path):
        photo = models.AppointmentPhoto(
            appointment_id=appointment.id,
            address_id=appointment.address_id,
            file_path=file_path,
            photo_type=photo_type,
            uploaded_by_user_id=user.id,
        )
        db.add(photo)
        db.flush()

        updated_photos = existing_photos + [photo]
        if photo_complete(updated_photos):
            appointment.status = models.AppointmentStatus.COMPLETED
            appointment.changed_date = utc_now()
            appointment.changed_by_user_id = user.id
            db.flush()
            success_message = "Foto uploadet og status sat til skiftet"
        else:
            success_message = "Foto uploadet"

    flash(request, success_message, "success")

    return RedirectResponse(redirect_target, status_code=303)


@router.post("/{appointment_id}/note")
def update_appointment_note(
    request: Request,
    appointment_id: int,
    note: str = Form(""),
    date_query: str | None = Form(None),
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role(models.UserRole.ADMIN, models.UserRole.USER)),
):
    appointment = db.query(models.Appointment).filter(models.Appointment.id == appointment_id).first()
    if not appointment:
        raise HTTPException(status_code=404, detail="Opgave ikke fundet")
    if appointment.status == models.AppointmentStatus.CANCELLED:
        raise HTTPException(status_code=409, detail="Aftalen er bortfaldet: måleren er allerede skiftet")

    appointment.notes = note.strip() or None
    appointment.changed_date = utc_now()
    appointment.changed_by_user_id = user.id
    db.commit()

    redirect_target = "/admin/appointments"
    if date_query:
        redirect_target = f"/admin/appointments?date_query={date_query}"

    flash(request, "Note gemt", "success")
    return RedirectResponse(redirect_target, status_code=303)


def appointment_edit_context(
    db: Session, appointment_id: int
) -> dict[str, object] | None:
    row = (
        db.query(models.Appointment, models.Address, models.User)
        .outerjoin(models.Address, models.Address.id == func.coalesce(models.Appointment.task_address_id, models.Appointment.address_id))
        .join(models.User, models.User.id == models.Appointment.contractor_id)
        .filter(models.Appointment.id == appointment_id)
        .first()
    )
    if not row:
        return None
    appointment, address, contractor = row
    availability = availability_for_user(db, contractor.id, appointment.starts_at.date())
    vvs_users = available_vvs_for_date(db, appointment.starts_at.date())
    if contractor not in vvs_users:
        vvs_users = [contractor] + vvs_users
    return {
        "appointment": appointment,
        "address": address,
        "contractor": contractor,
        "availability": availability,
        "vvs_users": vvs_users,
        "duration_minutes": duration_minutes_between(appointment.starts_at, appointment.ends_at),
    }


@router.get("/{appointment_id}/edit")
def edit_appointment(
    request: Request,
    appointment_id: int,
    inline: int | None = None,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role(models.UserRole.ADMIN, models.UserRole.USER)),
):
    context = appointment_edit_context(db, appointment_id)
    if not context:
        raise HTTPException(status_code=404, detail="Opgave ikke fundet")

    template_name = (
        "partials/admin_appointment_form.html" if inline else "admin_appointment_edit.html"
    )
    base_context = {
        "request": request,
        "current_user": user,
        "appointment": context["appointment"],
        "address": context["address"],
        "contractor": context["contractor"],
        "availability": context["availability"],
        "vvs_users": context["vvs_users"],
        "duration_minutes": context["duration_minutes"],
        "inline": bool(inline),
        "errors": [],
    }
    if not inline:
        base_context["flashes"] = consume_flashes(request)

    return request.app.state.templates.TemplateResponse(
        request, template_name,
        base_context,
    )


@router.post("/{appointment_id}/edit")
def update_appointment(
    request: Request,
    appointment_id: int,
    status: str = Form(""),
    actual_changed_on: str = Form(""),
    start_raw: str = Form(""),
    end_raw: str = Form(""),
    duration_minutes: int = Form(0),
    contractor_id: int = Form(0),
    old_meter_no: str = Form(""),
    new_meter_no: str = Form(""),
    notes: str = Form(""),
    inline: bool = Form(False),
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role(models.UserRole.ADMIN, models.UserRole.USER)),
):
    appointment = db.query(models.Appointment).filter(models.Appointment.id == appointment_id).first()
    if not appointment:
        raise HTTPException(status_code=404, detail="Opgave ikke fundet")
    if appointment.status == models.AppointmentStatus.CANCELLED:
        raise HTTPException(status_code=409, detail="Aftalen er bortfaldet: måleren er allerede skiftet")

    def inline_error(messages: list[str]):
        if not inline:
            return None
        context = appointment_edit_context(db, appointment_id)
        if not context:
            raise HTTPException(status_code=404, detail="Opgave ikke fundet")
        return request.app.state.templates.TemplateResponse(
            request, "partials/admin_appointment_form.html",
            {
                "request": request,
                "appointment": context["appointment"],
                "address": context["address"],
                "contractor": context["contractor"],
                "availability": context["availability"],
                "vvs_users": context["vvs_users"],
                "duration_minutes": context["duration_minutes"],
                "inline": True,
                "errors": messages,
            },
            status_code=400,
        )

    def handle_error(message: str):
        if inline:
            return inline_error([message])
        flash(request, message, "error")
        return RedirectResponse(f"/admin/appointments/{appointment_id}/edit", status_code=303)

    status_map = {
        "notscheduled": models.AppointmentStatus.NOT_SCHEDULED,
        "scheduled": models.AppointmentStatus.SCHEDULED,
        "informed": models.AppointmentStatus.INFORMED,
        "completed": models.AppointmentStatus.COMPLETED,
        "closed": models.AppointmentStatus.CLOSED,
        "not_home": models.AppointmentStatus.NOT_HOME,
        "needs_reschedule": models.AppointmentStatus.NEEDS_RESCHEDULE,
    }
    if status not in status_map:
        return handle_error("Vælg en gyldig status")
    if appointment.is_manual_task and status not in {"scheduled", "closed", "notscheduled"}:
        return handle_error("Vælg en gyldig status for VVS-opgaven")

    changed_on = None
    if status == "completed":
        raw_date = actual_changed_on if isinstance(actual_changed_on, str) else ""
        try:
            changed_on = date.fromisoformat(raw_date) if raw_date else appointment.meter_changed_on
            if changed_on > copenhagen_today():
                raise ValueError
        except ValueError:
            return handle_error("Vælg en gyldig skiftedato, som ikke ligger i fremtiden")

    contractor = db.query(models.User).filter(models.User.id == contractor_id).first()
    if not contractor or contractor.role != models.UserRole.VVS:
        return handle_error("Ugyldig VVS")

    try:
        start_time = parse_time(start_raw)
    except ValueError:
        return handle_error("Tid er ugyldig")

    end_time = None
    if end_raw:
        try:
            end_time = parse_time(end_raw)
        except ValueError:
            return handle_error("Tid er ugyldig")

    if end_time is None and duration_minutes <= 0:
        return handle_error("Angiv sluttid eller planlagt varighed")

    plan_date = appointment.starts_at.date()
    starts_at = datetime.combine(plan_date, start_time)
    if end_time is None:
        ends_at = starts_at + timedelta(minutes=duration_minutes)
    else:
        ends_at = datetime.combine(plan_date, end_time)

    if ends_at <= starts_at:
        return handle_error("Sluttid skal være efter start")

    calculated_minutes = duration_minutes_between(starts_at, ends_at)
    if duration_minutes > 0 and calculated_minutes != duration_minutes:
        return handle_error("Sluttid matcher ikke planlagt varighed")

    max_minutes = 840 if appointment.is_manual_task and appointment.time_window != "exact" else 480
    if calculated_minutes < 5 or calculated_minutes > max_minutes:
        return handle_error(f"Planlagt varighed skal være mellem 5 og {max_minutes} minutter")

    if not (PLANNING_DAY_START <= start_time < PLANNING_DAY_END):
        return handle_error("Tid skal være mellem 06:00 og 20:00")

    if ends_at.time() > PLANNING_DAY_END:
        return handle_error("Sluttid skal være senest 20:00")

    availability = availability_for_user(db, contractor.id, plan_date)
    if status_map[status] == models.AppointmentStatus.SCHEDULED:
        if not availability:
            return handle_error("Ingen arbejdsdag registreret på dagen")
        if not (availability.start_time <= start_time < availability.end_time):
            return handle_error("Tid ligger udenfor arbejdsdag")
        if ends_at.time() > availability.end_time:
            return handle_error("Slot slutter udenfor arbejdsdag")
        if (not appointment.is_manual_task or appointment.time_window == "exact") and has_conflict(db, appointment.id, contractor.id, starts_at, ends_at):
            return handle_error("VVS er allerede planlagt på dette tidspunkt")

    if status_map[status] == models.AppointmentStatus.COMPLETED:
        try:
            complete_meter(db, appointment, user.id, changed_on)
        except ValueError as exc:
            return handle_error(str(exc))
    elif (
        not appointment.is_manual_task
        and status_map[status] in RESERVED + USED
        and not meter_available(db, appointment.address_id)
    ):
        return handle_error("Der er ingen måler på lager")
    appointment.status = status_map[status]
    appointment.actual_changed_on = changed_on
    appointment.contractor_id = contractor.id
    appointment.starts_at = starts_at
    appointment.ends_at = ends_at
    appointment.old_meter_no = old_meter_no.strip() or None
    appointment.new_meter_no = new_meter_no.strip() or None
    appointment.notes = notes.strip() or None
    appointment.changed_date = utc_now()
    appointment.changed_by_user_id = user.id
    db.commit()

    if inline:
        return JSONResponse({"success": True})

    flash(request, "Opgave opdateret", "success")
    return RedirectResponse("/admin/appointments", status_code=303)


@router.post("/{appointment_id}/close")
def close_appointment(
    request: Request,
    appointment_id: int,
    date_query: str | None = Form(None),
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role(models.UserRole.ADMIN, models.UserRole.USER)),
):
    appointment = db.query(models.Appointment).filter(models.Appointment.id == appointment_id).first()
    if not appointment:
        raise HTTPException(status_code=404, detail="Opgave ikke fundet")
    if appointment.status == models.AppointmentStatus.CANCELLED:
        raise HTTPException(status_code=409, detail="Aftalen er bortfaldet: måleren er allerede skiftet")

    if not appointment.is_manual_task and not meter_available(db, appointment.address_id):
        flash(request, "Der er ingen måler på lager", "error")
        return RedirectResponse("/admin/appointments", status_code=303)
    appointment.status = models.AppointmentStatus.CLOSED
    appointment.changed_date = utc_now()
    appointment.changed_by_user_id = user.id
    db.commit()

    redirect_target = "/admin/appointments"
    if date_query:
        redirect_target = f"/admin/appointments?date_query={date_query}"

    flash(request, "Opgave afsluttet", "success")
    return RedirectResponse(redirect_target, status_code=303)


@router.post("/complete-remaining")
def complete_remaining(
    request: Request,
    date_query: str = Form(""),
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role(models.UserRole.ADMIN, models.UserRole.USER)),
):
    try:
        selected_date = datetime.strptime(date_query, "%Y-%m-%d").date()
    except ValueError:
        flash(request, "Vælg en gyldig arbejdsdag", "error")
        return RedirectResponse("/admin/appointments", status_code=303)

    if selected_date > copenhagen_today():
        flash(request, "En fremtidig arbejdsdag kan ikke markeres som skiftet. Angiv faktisk skiftedato på hver opgave", "error")
        return RedirectResponse(f"/admin/appointments?date_query={selected_date.isoformat()}", status_code=303)

    appointments = (
        db.query(models.Appointment)
        .filter(
            func.date(models.Appointment.starts_at) == selected_date,
            models.Appointment.address_id.isnot(None),
            models.Appointment.is_manual_task.is_(False),
            models.Appointment.status.in_(
                [
                    models.AppointmentStatus.SCHEDULED,
                    models.AppointmentStatus.INFORMED,
                ]
            ),
        )
        .all()
    )
    try:
        for appointment in appointments:
            if appointment.status != models.AppointmentStatus.CANCELLED:
                complete_meter(db, appointment, user.id, selected_date)
    except ValueError as exc:
        db.rollback()
        flash(request, str(exc), "error")
        return RedirectResponse(f"/admin/appointments?date_query={selected_date.isoformat()}", status_code=303)
    db.commit()

    count = sum(appointment.status == models.AppointmentStatus.COMPLETED for appointment in appointments)
    if count:
        flash(
            request,
            f"{count} resterende opgave{'r' if count != 1 else ''} markeret som skiftet",
            "success",
        )
    else:
        flash(request, "Ingen resterende opgaver at markere som skiftet", "info")
    return RedirectResponse(
        f"/admin/appointments?date_query={selected_date.isoformat()}",
        status_code=303,
    )


@router.post("/{appointment_id}/complete")
def mark_completed(
    request: Request,
    appointment_id: int,
    date_query: str | None = Form(None),
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role(models.UserRole.ADMIN, models.UserRole.USER)),
    actual_changed_on: str = Form(""),
):
    appointment = db.query(models.Appointment).filter(models.Appointment.id == appointment_id).first()
    if not appointment:
        raise HTTPException(status_code=404, detail="Opgave ikke fundet")
    if appointment.status == models.AppointmentStatus.CANCELLED:
        raise HTTPException(status_code=409, detail="Aftalen er bortfaldet: måleren er allerede skiftet")

    if appointment.is_manual_task:
        raise HTTPException(status_code=400, detail="VVS-opgaver kan ikke markeres som målerskift")

    # Keep compatibility with old forms; the new form always sends an explicit date.
    raw_date = actual_changed_on if isinstance(actual_changed_on, str) else ""
    try:
        changed_on = date.fromisoformat(raw_date) if raw_date else appointment.meter_changed_on
        if changed_on > copenhagen_today():
            raise ValueError
    except ValueError:
        flash(request, "Vælg en gyldig skiftedato, som ikke ligger i fremtiden", "error")
        return RedirectResponse(f"/admin/appointments?date_query={appointment.starts_at.date().isoformat()}", status_code=303)

    photos = (
        db.query(models.AppointmentPhoto)
        .filter(models.AppointmentPhoto.appointment_id == appointment.id)
        .all()
    )
    try:
        complete_meter(db, appointment, user.id, changed_on)
    except ValueError as exc:
        flash(request, str(exc), "error")
        return RedirectResponse(f"/admin/appointments?date_query={appointment.starts_at.date().isoformat()}", status_code=303)
    db.commit()

    redirect_target = "/admin/appointments"
    if date_query:
        redirect_target = f"/admin/appointments?date_query={date_query}"

    message = f"Måler markeret som skiftet {changed_on:%d/%m/%Y}"
    if not photo_complete(photos):
        message += " – opgaven mangler stadig fotos"
    flash(request, message, "success")
    return RedirectResponse(redirect_target, status_code=303)


@router.post("/{appointment_id}/keep-scheduled")
def keep_scheduled(
    request: Request,
    appointment_id: int,
    date_query: str | None = Form(None),
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role(models.UserRole.ADMIN, models.UserRole.USER)),
):
    redirect_target = "/admin/appointments"
    if date_query:
        redirect_target = f"/admin/appointments?date_query={date_query}"

    lock_inventory(db)
    appointment = (
        db.query(models.Appointment)
        .filter(models.Appointment.id == appointment_id)
        .first()
    )
    if not appointment:
        raise HTTPException(status_code=404, detail="Opgave ikke fundet")
    if appointment.status == models.AppointmentStatus.CANCELLED:
        raise HTTPException(status_code=409, detail="Aftalen er bortfaldet: måleren er allerede skiftet")
    if appointment.status != models.AppointmentStatus.NEEDS_RESCHEDULE:
        flash(request, "Opgaven afventer ikke en ny tid", "error")
        return RedirectResponse(redirect_target, status_code=303)

    resident_response = latest_reschedule_responses(db, [appointment.id]).get(
        appointment.id
    )
    if not resident_response:
        flash(request, "Opgaven har ikke et tidsønske fra beboeren", "error")
        return RedirectResponse(redirect_target, status_code=303)

    if meter_accounted_for(db, appointment.address_id):
        flash(request, "Adressen er allerede planlagt eller afsluttet", "error")
        return RedirectResponse(redirect_target, status_code=303)
    if inventory(db).available <= 0:
        flash(request, "Opgaven kan ikke beholdes: der er ingen måler på lager", "error")
        return RedirectResponse(redirect_target, status_code=303)

    appointment.status = models.AppointmentStatus.SCHEDULED
    appointment.changed_date = utc_now()
    appointment.changed_by_user_id = user.id

    if resident_response.answer in {"new_day", "no"}:
        day = appointment.starts_at.date()
        starts_at = datetime.combine(day, time(8, 0))
        ends_at = datetime.combine(day, time(16, 0))
        period = (
            db.query(models.AddressUnavailablePeriod)
            .filter(
                models.AddressUnavailablePeriod.address_id == appointment.address_id,
                models.AddressUnavailablePeriod.starts_at == starts_at,
                models.AddressUnavailablePeriod.ends_at == ends_at,
                models.AddressUnavailablePeriod.note
                == (resident_response.message or "Beboer har ikke tid denne dag"),
            )
            .first()
        )
        if period:
            db.delete(period)

    db.commit()
    flash(request, "Opgaven er beholdt på den planlagte dag", "success")
    return RedirectResponse(redirect_target, status_code=303)


@router.post("/{appointment_id}/not-home")
def mark_not_home(
    request: Request,
    appointment_id: int,
    date_query: str | None = Form(None),
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role(models.UserRole.ADMIN, models.UserRole.USER)),
):
    appointment = db.query(models.Appointment).filter(models.Appointment.id == appointment_id).first()
    if not appointment:
        raise HTTPException(status_code=404, detail="Opgave ikke fundet")
    if appointment.status == models.AppointmentStatus.CANCELLED:
        raise HTTPException(status_code=409, detail="Aftalen er bortfaldet: måleren er allerede skiftet")

    appointment.status = models.AppointmentStatus.NOT_HOME
    appointment.changed_date = utc_now()
    appointment.changed_by_user_id = user.id
    db.commit()

    redirect_target = "/admin/appointments"
    if date_query:
        redirect_target = f"/admin/appointments?date_query={date_query}"

    flash(request, "Opgave markeret som ikke hjemme", "success")
    return RedirectResponse(redirect_target, status_code=303)


@router.post("/{appointment_id}/blocked")
def mark_blocked(
    request: Request,
    appointment_id: int,
    date_query: str | None = Form(None),
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role(models.UserRole.ADMIN, models.UserRole.USER)),
):
    redirect_target = "/admin/appointments"
    if date_query:
        redirect_target = f"/admin/appointments?date_query={date_query}"

    appointment = db.query(models.Appointment).filter(models.Appointment.id == appointment_id).first()
    if not appointment:
        raise HTTPException(status_code=404, detail="Opgave ikke fundet")
    if appointment.status == models.AppointmentStatus.CANCELLED:
        raise HTTPException(status_code=409, detail="Aftalen er bortfaldet: måleren er allerede skiftet")
    if appointment.address_id is None:
        flash(request, "Opgave uden adresse kan ikke markeres som fejl ved måler", "error")
        return RedirectResponse(redirect_target, status_code=303)

    address = db.query(models.Address).filter(models.Address.id == appointment.address_id).first()
    if not address:
        flash(request, "Adresse ikke fundet", "error")
        return RedirectResponse(redirect_target, status_code=303)

    address.blocked_reason = BLOCKED_REASON
    note_value = appointment.notes or BLOCKED_REASON
    if appointment.status == models.AppointmentStatus.NOT_HOME:
        db.add(
            models.Appointment(
                address_id=appointment.address_id,
                contractor_id=appointment.contractor_id,
                starts_at=appointment.starts_at + timedelta(seconds=1),
                ends_at=appointment.ends_at + timedelta(seconds=1),
                status=models.AppointmentStatus.NEEDS_RESCHEDULE,
                letter_required=appointment.letter_required,
                notes=note_value,
                changed_date=utc_now(),
                changed_by_user_id=user.id,
            )
        )
    else:
        appointment.status = models.AppointmentStatus.NEEDS_RESCHEDULE
        appointment.notes = note_value
        appointment.changed_date = utc_now()
        appointment.changed_by_user_id = user.id
    db.commit()

    flash(request, "Adresse markeret som fejl ved måler og sendt til ny plan", "success")
    return RedirectResponse(redirect_target, status_code=303)
