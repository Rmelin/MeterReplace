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
from app.inventory import RESERVED, USED, meter_available
from app.meter_completion import complete_meter
from app.image_uploads import ensure_image, save_image, upload_transaction
from app.db import get_db
from app.dependencies import consume_flashes, flash, require_role
from app.planning_slots import (
    PLANNING_DAY_END,
    PLANNING_DAY_START,
    occupies_slot,
)
from app.timeutils import copenhagen_today, utc_now

router = APIRouter(prefix="/vvs/tasks", tags=["vvs"])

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

STATUS_KEYS = {
    models.AppointmentStatus.SCHEDULED: "planned",
    models.AppointmentStatus.INFORMED: "informed",
    models.AppointmentStatus.COMPLETED: "completed",
    models.AppointmentStatus.CLOSED: "closed",
    models.AppointmentStatus.NOT_HOME: "not_home",
    models.AppointmentStatus.NEEDS_RESCHEDULE: "needs_reschedule",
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


def availability_dates(db: Session, user_id: int) -> list[date]:
    rows = (
        db.query(models.VvsAvailability.date)
        .filter(models.VvsAvailability.user_id == user_id)
        .distinct()
        .order_by(models.VvsAvailability.date)
        .all()
    )
    changed_dates = db.query(work_date()).filter(
        models.Appointment.contractor_id == user_id,
        models.Appointment.is_manual_task.is_(False),
        models.Appointment.status.in_([models.AppointmentStatus.COMPLETED, models.AppointmentStatus.CLOSED]),
    ).distinct().all()
    return sorted({row[0] for row in rows} | {date.fromisoformat(str(row[0])) for row in changed_dates})


def closest_date(dates: list[date]) -> date | None:
    if not dates:
        return None
    today = date.today()
    return min(dates, key=lambda day: (abs((day - today).days), 1 if day > today else 0))


def parse_time(raw: str) -> time:
    return datetime.strptime(raw, "%H:%M").time()


def duration_minutes_between(starts_at: datetime, ends_at: datetime) -> int:
    return int((ends_at - starts_at).total_seconds() // 60)


def period_label_for(starts_at: datetime) -> str:
    return "Formiddag" if starts_at.time() < time(12, 0) else "Eftermiddag"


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


def visible_task_rows(
    rows: list[tuple[models.Appointment, models.Address | None]],
) -> list[tuple[models.Appointment, models.Address | None]]:
    latest_meter_issue_by_address: dict[int, tuple[models.Appointment, models.Address | None]] = {}
    for appointment, address in rows:
        if not is_meter_issue_row(appointment, address):
            continue
        if address is None:
            continue
        current = latest_meter_issue_by_address.get(address.id)
        if not current or appointment.starts_at > current[0].starts_at:
            latest_meter_issue_by_address[address.id] = (appointment, address)

    visible_rows = []
    for appointment, address in rows:
        if address and not appointment.is_manual_task and address.id in latest_meter_issue_by_address:
            latest_appointment, _latest_address = latest_meter_issue_by_address[address.id]
            if appointment.id == latest_appointment.id:
                visible_rows.append((appointment, address))
            continue
        visible_rows.append((appointment, address))
    return visible_rows


def availability_for_date(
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


def selected_vvs_task_date(
    request: Request,
    db: Session,
    user_id: int,
    date_query: str | None,
    show_all: int | None = None,
    redirect_base: str = "/vvs/tasks",
) -> tuple[list[date], bool, date | None] | RedirectResponse:
    dates = availability_dates(db, user_id)
    show_all_dates = bool(show_all)
    cutoff_date = date.today() - timedelta(days=5)
    filtered_dates = [day for day in dates if day >= cutoff_date]
    selected_date = None
    if date_query:
        try:
            selected_date = datetime.strptime(date_query, "%Y-%m-%d").date()
        except ValueError:
            flash(request, "Dato er ugyldig", "error")
            return RedirectResponse(redirect_base, status_code=303)
    elif filtered_dates:
        selected_date = closest_date(filtered_dates)
    elif dates:
        selected_date = closest_date(dates)

    available_dates = dates if show_all_dates else filtered_dates

    if selected_date and not show_all_dates and selected_date < cutoff_date:
        return RedirectResponse(
            f"{redirect_base}?date_query={selected_date.isoformat()}&show_all=1",
            status_code=303,
        )

    if selected_date and selected_date not in dates:
        flash(request, "Vælg en arbejdsdag", "error")
        return RedirectResponse(redirect_base, status_code=303)

    return available_dates, show_all_dates, selected_date


def task_rows_for_date(
    db: Session, user_id: int, selected_date: date | None
) -> list[tuple[models.Appointment, models.Address | None]]:
    if not selected_date:
        return []
    rows = (
        db.query(models.Appointment, models.Address)
        .outerjoin(models.Address, models.Address.id == func.coalesce(models.Appointment.task_address_id, models.Appointment.address_id))
        .filter(
            models.Appointment.contractor_id == user_id,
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
    return visible_task_rows(rows)


def build_task_overview(
    rows: list[tuple[models.Appointment, models.Address | None]],
) -> tuple[list[dict[str, object]], list[dict[str, object]], list[dict[str, object]]]:
    morning_overview = []
    afternoon_overview = []
    buffer_overview = []
    for appointment, address in rows:
        if appointment.is_manual_task:
            continue
        if not address:
            continue
        if appointment.status == models.AppointmentStatus.NEEDS_RESCHEDULE and not is_meter_issue_row(
            appointment, address
        ):
            continue
        entry = {
            "appointment_id": appointment.id,
            "street": address.street,
            "house_no": address.house_no,
            "buffer_note": address.buffer_note,
            "is_done": is_done_for_day(appointment.status),
            "is_meter_issue": is_meter_issue_row(appointment, address),
            "has_note": bool((appointment.notes or "").strip()),
        }
        if address.buffer_flag:
            buffer_overview.append(entry)
        elif period_label_for(appointment.starts_at) == "Formiddag":
            morning_overview.append(entry)
        else:
            afternoon_overview.append(entry)
    return morning_overview, afternoon_overview, buffer_overview


def build_day_checklist(
    appointments: list[models.Appointment],
    addresses: dict[int, models.Address | None],
    photos: dict[int, list[models.AppointmentPhoto]],
    period_labels: dict[int, str],
) -> tuple[dict[str, int], list[dict[str, object]]]:
    items = []
    done_count = 0
    missing_photo_count = 0
    note_count = 0
    meter_issue_count = 0
    for appointment in appointments:
        address = addresses.get(appointment.id)
        photo_list = photos.get(appointment.id, [])
        has_note = bool((appointment.notes or "").strip())
        has_address = address is not None
        is_meter_issue = is_meter_issue_row(appointment, address)
        is_done = is_done_for_day(appointment.status) and not is_meter_issue
        missing_photos = (
            has_address
            and not appointment.is_manual_task
            and appointment.status != models.AppointmentStatus.NOT_HOME
            and not is_meter_issue
            and not photo_complete(photo_list)
        )
        if is_done:
            done_count += 1
        if missing_photos:
            missing_photo_count += 1
        if has_note and not appointment.is_manual_task:
            note_count += 1
        if is_meter_issue:
            meter_issue_count += 1

        badges = []
        if missing_photos:
            badges.append("Mangler fotos")
        if has_note and not appointment.is_manual_task:
            badges.append("Note")
        if appointment.is_manual_task:
            badges.append("VVS-opgave")
        if is_meter_issue:
            badges.append("Fejl ved måler")
        if address and address.buffer_flag and not appointment.is_manual_task:
            badges.append("Brønd")

        items.append(
            {
                "appointment_id": appointment.id,
                "address_label": (
                    f"{appointment.notes} · {address.street} {address.house_no}"
                    if address and appointment.is_manual_task else
                    (appointment.notes or "VVS-opgave") if appointment.is_manual_task else
                    f"{address.street} {address.house_no}, {address.zip} {address.city}"
                    if address else "Opgave uden adresse"
                ),
                "time_label": (
                    f"{appointment.starts_at.strftime('%H:%M')} - "
                    f"{appointment.ends_at.strftime('%H:%M')}"
                ),
                "period_label": period_labels.get(appointment.id, ""),
                "status_label": STATUS_LABELS.get(appointment.status, appointment.status.value),
                "state": "done" if is_done else "attention" if is_meter_issue else "todo",
                "badges": badges,
                "href": f"#appointment-{appointment.id}",
            }
        )

    total_count = len(appointments)
    remaining_count = total_count - done_count
    return (
        {
            "total": total_count,
            "done": done_count,
            "remaining": remaining_count,
            "missing_photos": missing_photo_count,
            "notes": note_count,
            "meter_issues": meter_issue_count,
            "progress": round((done_count / total_count) * 100) if total_count else 0,
        },
        items,
    )


@router.get("")
def vvs_tasks(
    request: Request,
    date_query: str | None = None,
    show_all: int | None = None,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role(models.UserRole.VVS)),
):
    selection = selected_vvs_task_date(request, db, user.id, date_query, show_all)
    if isinstance(selection, RedirectResponse):
        return selection
    available_dates, show_all_dates, selected_date = selection
    rows = task_rows_for_date(db, user.id, selected_date)

    appointments = [row[0] for row in rows]
    addresses = {row[0].id: row[1] for row in rows}
    photos = appointment_photos(db, [appointment.id for appointment in appointments])
    morning_overview, afternoon_overview, buffer_overview = build_task_overview(rows)
    period_labels = {
        appointment.id: (
            {"all_day": "Hele dagen", "morning": "Formiddag", "afternoon": "Eftermiddag"}.get(appointment.time_window, f"Kl. {appointment.starts_at:%H:%M}")
            if appointment.is_manual_task else period_label_for(appointment.starts_at)
        ) for appointment in appointments
    }
    checklist_summary, checklist_items = build_day_checklist(
        appointments, addresses, photos, period_labels
    )
    meter_issue_tasks = [
        appt
        for appt in appointments
        if is_meter_issue_row(appt, addresses.get(appt.id))
    ]
    todo = [
        appt
        for appt in appointments
        if appt.status in {models.AppointmentStatus.SCHEDULED, models.AppointmentStatus.INFORMED}
    ]
    done = [
        appt
        for appt in appointments
        if appt.status
        not in {
            models.AppointmentStatus.SCHEDULED,
            models.AppointmentStatus.INFORMED,
        }
        and not is_meter_issue_row(appt, addresses.get(appt.id))
    ]

    return request.app.state.templates.TemplateResponse(
        request, "vvs_tasks.html",
        {
            "request": request,
            "current_user": user,
            "flashes": consume_flashes(request),
            "appointments": appointments,
            "addresses": addresses,
            "photos": photos,
            "morning_overview": morning_overview,
            "afternoon_overview": afternoon_overview,
            "buffer_overview": buffer_overview,
            "period_labels": period_labels,
            "checklist_summary": checklist_summary,
            "checklist_items": checklist_items,
            "todo": todo,
            "meter_issue_tasks": meter_issue_tasks,
            "done": done,
            "availability_dates": available_dates,
            "show_all_dates": show_all_dates,
            "selected_date": selected_date,
            "photo_labels": PHOTO_LABELS,
            "status_labels": STATUS_LABELS,
            "done_count": len(done),
            "total_count": len(todo) + len(done) + len(meter_issue_tasks),
        },
    )


@router.get("/map")
def vvs_tasks_map(
    request: Request,
    date_query: str | None = None,
    show_all: int | None = None,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role(models.UserRole.VVS)),
):
    selection = selected_vvs_task_date(
        request, db, user.id, date_query, show_all, redirect_base="/vvs/tasks/map"
    )
    if isinstance(selection, RedirectResponse):
        return selection
    available_dates, show_all_dates, selected_date = selection
    return request.app.state.templates.TemplateResponse(
        request, "vvs_tasks_map.html",
        {
            "request": request,
            "current_user": user,
            "flashes": consume_flashes(request),
            "availability_dates": available_dates,
            "show_all_dates": show_all_dates,
            "selected_date": selected_date,
        },
    )


@router.get("/map-data")
def vvs_tasks_map_data(
    q: str | None = None,
    status: str | None = None,
    buffer: int | None = None,
    date: str | None = None,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role(models.UserRole.VVS)),
):
    if not date:
        return JSONResponse({"addresses": []})
    try:
        selected_date = datetime.strptime(date, "%Y-%m-%d").date()
    except ValueError:
        return JSONResponse({"addresses": []})

    query = (
        db.query(models.Appointment, models.Address)
        .outerjoin(models.Address, models.Address.id == func.coalesce(models.Appointment.task_address_id, models.Appointment.address_id))
        .filter(
            models.Appointment.contractor_id == user.id,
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
    )

    search_value = (q or "").strip().lower()
    if search_value:
        pattern = f"%{search_value}%"
        query = query.filter(
            or_(
                func.lower(models.Address.street).like(pattern),
                func.lower(models.Address.house_no).like(pattern),
                func.lower(models.Address.zip).like(pattern),
                func.lower(models.Address.city).like(pattern),
                func.lower(models.Address.customer_name).like(pattern),
                func.lower(models.Address.customer_email).like(pattern),
                func.lower(models.Address.customer_phone).like(pattern),
            )
        )

    status_filter = {
        "planned": models.AppointmentStatus.SCHEDULED,
        "informed": models.AppointmentStatus.INFORMED,
        "completed": models.AppointmentStatus.COMPLETED,
        "closed": models.AppointmentStatus.CLOSED,
        "not_home": models.AppointmentStatus.NOT_HOME,
    }
    if status in status_filter:
        query = query.filter(models.Appointment.status == status_filter[status])

    if buffer:
        query = query.filter(models.Address.buffer_flag.is_(True))

    payload = []
    for appointment, address in visible_task_rows(query.all()):
        if not address:
            continue
        if appointment.status == models.AppointmentStatus.NEEDS_RESCHEDULE and not is_meter_issue_row(
            appointment, address
        ):
            continue
        status_key = STATUS_KEYS.get(appointment.status, "planned")
        payload.append(
            {
                "id": address.id,
                "appointment_id": appointment.id,
                "street": address.street,
                "house_no": address.house_no,
                "zip": address.zip,
                "city": address.city,
                "latitude": float(address.latitude) if address.latitude is not None else None,
                "longitude": float(address.longitude) if address.longitude is not None else None,
                "has_buffer": bool(address.buffer_flag),
                "status": status_key,
                "status_label": BLOCKED_REASON
                if is_meter_issue_row(appointment, address)
                else STATUS_LABELS.get(appointment.status, appointment.status.value),
                "period_label": period_label_for(appointment.starts_at),
                "starts_at": appointment.starts_at.strftime("%H:%M"),
                "ends_at": appointment.ends_at.strftime("%H:%M"),
            }
        )

    return JSONResponse({"addresses": payload})


@router.post("/{appointment_id}/photos")
def upload_photo(
    request: Request,
    appointment_id: int,
    photo_type: str = Form(""),
    date_query: str = Form(""),
    old_meter_no: str = Form(""),
    new_meter_no: str = Form(""),
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role(models.UserRole.VVS)),
):
    appointment = (
        db.query(models.Appointment)
        .filter(
            models.Appointment.id == appointment_id,
            models.Appointment.contractor_id == user.id,
        )
        .first()
    )
    if not appointment:
        raise HTTPException(status_code=404, detail="Opgave ikke fundet")
    if appointment.status == models.AppointmentStatus.CANCELLED:
        raise HTTPException(status_code=409, detail="Aftalen er bortfaldet: måleren er allerede skiftet")

    old_meter_value = old_meter_no.strip() or None
    new_meter_value = new_meter_no.strip() or None
    if old_meter_value:
        appointment.old_meter_no = old_meter_value
    if new_meter_value:
        appointment.new_meter_no = new_meter_value

    redirect_url = "/vvs/tasks"
    if date_query:
        redirect_url = f"{redirect_url}?date_query={date_query}"

    if appointment.address_id is None:
        flash(request, "Opgave uden adresse kan ikke få fotos", "error")
        return RedirectResponse(redirect_url, status_code=303)

    allowed_types = {"both", "new", "old"}
    if photo_type not in allowed_types:
        flash(request, "Vælg fototype", "error")
        return RedirectResponse(redirect_url, status_code=303)

    existing_photos = (
        db.query(models.AppointmentPhoto)
        .filter(models.AppointmentPhoto.appointment_id == appointment_id)
        .all()
    )
    existing_count = len(existing_photos)
    if existing_count >= 2:
        flash(request, "Der må kun uploades 2 billeder", "error")
        return RedirectResponse(redirect_url, status_code=303)

    if photo_type == "both" and existing_count > 0:
        flash(request, "Der findes allerede fotos for opgaven", "error")
        return RedirectResponse(redirect_url, status_code=303)

    if photo_type in {"new", "old"}:
        existing_types = {photo.photo_type for photo in existing_photos}
        if "both" in existing_types:
            flash(request, "Der findes allerede foto af begge målere", "error")
            return RedirectResponse(redirect_url, status_code=303)
        if photo_type in existing_types:
            flash(request, "Foto af denne type er allerede uploadet", "error")
            return RedirectResponse(redirect_url, status_code=303)

    if not ensure_image(file):
        flash(request, "Vælg et gyldigt JPEG-, PNG- eller WebP-billede (højst 10 MiB)", "error")
        return RedirectResponse(redirect_url, status_code=303)

    address = db.query(models.Address).filter(models.Address.id == appointment.address_id).first()
    if not address:
        flash(request, "Adresse ikke fundet", "error")
        return RedirectResponse(redirect_url, status_code=303)

    if photo_type == "both" or len(existing_photos) == 1:
        try:
            complete_meter(db, appointment, user.id, appointment.actual_changed_on or appointment.starts_at.date())
        except ValueError as exc:
            db.rollback()
            flash(request, str(exc), "error")
            return RedirectResponse(redirect_url, status_code=303)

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

    return RedirectResponse(redirect_url, status_code=303)


def task_edit_context(
    db: Session, appointment_id: int, user_id: int
) -> dict[str, object] | None:
    row = (
        db.query(models.Appointment, models.Address)
        .outerjoin(models.Address, models.Address.id == func.coalesce(models.Appointment.task_address_id, models.Appointment.address_id))
        .filter(
            models.Appointment.id == appointment_id,
            models.Appointment.contractor_id == user_id,
        )
        .first()
    )
    if not row:
        return None
    appointment, address = row
    availability = availability_for_date(db, user_id, appointment.starts_at.date())
    return {
        "appointment": appointment,
        "address": address,
        "availability": availability,
        "duration_minutes": duration_minutes_between(appointment.starts_at, appointment.ends_at),
    }


@router.get("/{appointment_id}/edit")
def edit_task(
    request: Request,
    appointment_id: int,
    inline: int | None = None,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role(models.UserRole.VVS)),
):
    context = task_edit_context(db, appointment_id, user.id)
    if not context:
        raise HTTPException(status_code=404, detail="Opgave ikke fundet")

    photos = appointment_photos(db, [appointment_id])
    template_name = "partials/vvs_task_form.html" if inline else "vvs_task_edit.html"
    base_context = {
        "request": request,
        "current_user": user,
        "appointment": context["appointment"],
        "address": context["address"],
        "availability": context["availability"],
        "duration_minutes": context["duration_minutes"],
        "inline": bool(inline),
        "errors": [],
        "photos": photos.get(appointment_id, []),
        "photo_labels": PHOTO_LABELS,
    }
    if not inline:
        base_context["flashes"] = consume_flashes(request)

    return request.app.state.templates.TemplateResponse(
        request, template_name,
        base_context,
    )


@router.post("/{appointment_id}/edit")
def update_task(
    request: Request,
    appointment_id: int,
    status: str = Form(""),
    start_raw: str = Form(""),
    end_raw: str = Form(""),
    duration_minutes: int = Form(0),
    old_meter_no: str = Form(""),
    new_meter_no: str = Form(""),
    inline: bool = Form(False),
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role(models.UserRole.VVS)),
):
    appointment = (
        db.query(models.Appointment)
        .filter(
            models.Appointment.id == appointment_id,
            models.Appointment.contractor_id == user.id,
        )
        .first()
    )
    if not appointment:
        raise HTTPException(status_code=404, detail="Opgave ikke fundet")
    if appointment.status == models.AppointmentStatus.CANCELLED:
        raise HTTPException(status_code=409, detail="Aftalen er bortfaldet: måleren er allerede skiftet")

    def inline_error(messages: list[str]):
        if not inline:
            return None
        context = task_edit_context(db, appointment_id, user.id)
        if not context:
            raise HTTPException(status_code=404, detail="Opgave ikke fundet")
        return request.app.state.templates.TemplateResponse(
            request, "partials/vvs_task_form.html",
            {
                "request": request,
                "current_user": user,
                "appointment": context["appointment"],
                "address": context["address"],
                "availability": context["availability"],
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
        return RedirectResponse(f"/vvs/tasks/{appointment_id}/edit", status_code=303)

    status_map = {
        "notscheduled": models.AppointmentStatus.NOT_SCHEDULED,
        "scheduled": models.AppointmentStatus.SCHEDULED,
        "informed": models.AppointmentStatus.INFORMED,
        "completed": models.AppointmentStatus.COMPLETED,
        "closed": models.AppointmentStatus.CLOSED,
        "not_home": models.AppointmentStatus.NOT_HOME,
    }
    if status not in status_map:
        return handle_error("Vælg en gyldig status")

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

    if calculated_minutes < 5 or calculated_minutes > 480:
        return handle_error("Planlagt varighed skal være mellem 5 og 480 minutter")

    if not (PLANNING_DAY_START <= start_time < PLANNING_DAY_END):
        return handle_error("Tid skal være mellem 06:00 og 20:00")

    if ends_at.time() > PLANNING_DAY_END:
        return handle_error("Sluttid skal være senest 20:00")

    appointment.old_meter_no = old_meter_no.strip() or None
    appointment.new_meter_no = new_meter_no.strip() or None

    availability = availability_for_date(db, user.id, plan_date)
    if status_map[status] == models.AppointmentStatus.SCHEDULED:
        if not availability:
            return handle_error("Ingen arbejdsdag registreret på dagen")
        if not (availability.start_time <= start_time < availability.end_time):
            return handle_error("Tid ligger udenfor arbejdsdag")
        if ends_at.time() > availability.end_time:
            return handle_error("Slot slutter udenfor arbejdsdag")
        if has_conflict(db, appointment.id, user.id, starts_at, ends_at):
            return handle_error("Du er allerede planlagt på dette tidspunkt")

    if status_map[status] == models.AppointmentStatus.COMPLETED:
        try:
            complete_meter(db, appointment, user.id, copenhagen_today())
        except ValueError as exc:
            return handle_error(str(exc))
    elif (
        not appointment.is_manual_task
        and status_map[status] in RESERVED + USED
        and not meter_available(db, appointment.address_id)
    ):
        return handle_error("Der er ingen måler på lager")
    appointment.status = status_map[status]
    appointment.starts_at = starts_at
    appointment.ends_at = ends_at
    appointment.changed_date = utc_now()
    appointment.changed_by_user_id = user.id
    db.commit()

    if inline:
        return JSONResponse({"success": True})

    flash(request, "Opgave opdateret", "success")
    return RedirectResponse("/vvs/tasks", status_code=303)


@router.post("/{appointment_id}/close")
def close_task(
    request: Request,
    appointment_id: int,
    date_query: str | None = Form(None),
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role(models.UserRole.VVS)),
):
    appointment = (
        db.query(models.Appointment)
        .filter(
            models.Appointment.id == appointment_id,
            models.Appointment.contractor_id == user.id,
        )
        .first()
    )
    if not appointment:
        raise HTTPException(status_code=404, detail="Opgave ikke fundet")
    if appointment.status == models.AppointmentStatus.CANCELLED:
        raise HTTPException(status_code=409, detail="Aftalen er bortfaldet: måleren er allerede skiftet")

    if not appointment.is_manual_task and not meter_available(db, appointment.address_id):
        flash(request, "Der er ingen måler på lager", "error")
        return RedirectResponse("/vvs/tasks", status_code=303)
    appointment.status = models.AppointmentStatus.CLOSED
    appointment.changed_date = utc_now()
    appointment.changed_by_user_id = user.id
    db.commit()

    redirect_target = "/vvs/tasks"
    if date_query:
        redirect_target = f"/vvs/tasks?date_query={date_query}"

    flash(request, "Opgave afsluttet", "success")
    return RedirectResponse(redirect_target, status_code=303)


@router.post("/{appointment_id}/complete")
def mark_completed(
    request: Request,
    appointment_id: int,
    date_query: str | None = Form(None),
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role(models.UserRole.VVS)),
):
    appointment = (
        db.query(models.Appointment)
        .filter(
            models.Appointment.id == appointment_id,
            models.Appointment.contractor_id == user.id,
        )
        .first()
    )
    if not appointment:
        raise HTTPException(status_code=404, detail="Opgave ikke fundet")
    if appointment.status == models.AppointmentStatus.CANCELLED:
        raise HTTPException(status_code=409, detail="Aftalen er bortfaldet: måleren er allerede skiftet")
    if appointment.is_manual_task:
        raise HTTPException(status_code=400, detail="Brug Udført til VVS-opgaver")

    photos = (
        db.query(models.AppointmentPhoto)
        .filter(models.AppointmentPhoto.appointment_id == appointment.id)
        .all()
    )
    try:
        complete_meter(db, appointment, user.id, copenhagen_today())
    except ValueError as exc:
        flash(request, str(exc), "error")
        return RedirectResponse("/vvs/tasks", status_code=303)
    db.commit()

    redirect_target = "/vvs/tasks"
    if date_query:
        redirect_target = f"/vvs/tasks?date_query={date_query}"

    message = "Opgave markeret som skiftet"
    if not photo_complete(photos):
        message += " – opgaven mangler stadig fotos"
    flash(request, message, "success")
    return RedirectResponse(redirect_target, status_code=303)


@router.post("/{appointment_id}/complete-address")
def complete_task_address(
    request: Request,
    appointment_id: int,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role(models.UserRole.VVS)),
):
    task = db.query(models.Appointment).filter(
        models.Appointment.id == appointment_id,
        models.Appointment.contractor_id == user.id,
        models.Appointment.is_manual_task.is_(True),
    ).first()
    if not task or task.task_address_id is None:
        raise HTTPException(status_code=404, detail="VVS-opgave med adresse ikke fundet")
    # Reuse the address registration rules; ownership was checked above.
    from app.routes.admin_addresses import complete_address
    complete_address(
        request=request, address_id=task.task_address_id, contractor_id=user.id,
        actual_changed_on=copenhagen_today().isoformat(), old_meter_no="", new_meter_no="",
        db=db, user=user,
    )
    return RedirectResponse("/vvs/tasks", status_code=303)


@router.post("/{appointment_id}/not-home")
def mark_not_home(
    request: Request,
    appointment_id: int,
    date_query: str | None = Form(None),
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role(models.UserRole.VVS)),
):
    appointment = (
        db.query(models.Appointment)
        .filter(
            models.Appointment.id == appointment_id,
            models.Appointment.contractor_id == user.id,
        )
        .first()
    )
    if not appointment:
        raise HTTPException(status_code=404, detail="Opgave ikke fundet")
    if appointment.status == models.AppointmentStatus.CANCELLED:
        raise HTTPException(status_code=409, detail="Aftalen er bortfaldet: måleren er allerede skiftet")

    appointment.status = models.AppointmentStatus.NOT_HOME
    appointment.changed_date = utc_now()
    appointment.changed_by_user_id = user.id
    db.commit()

    redirect_target = "/vvs/tasks"
    if date_query:
        redirect_target = f"/vvs/tasks?date_query={date_query}"

    flash(request, "Opgave markeret som ikke hjemme", "success")
    return RedirectResponse(redirect_target, status_code=303)


@router.post("/{appointment_id}/blocked")
def mark_blocked(
    request: Request,
    appointment_id: int,
    date_query: str | None = Form(None),
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role(models.UserRole.VVS)),
):
    appointment = (
        db.query(models.Appointment)
        .filter(
            models.Appointment.id == appointment_id,
            models.Appointment.contractor_id == user.id,
        )
        .first()
    )
    if not appointment:
        raise HTTPException(status_code=404, detail="Opgave ikke fundet")
    if appointment.status == models.AppointmentStatus.CANCELLED:
        raise HTTPException(status_code=409, detail="Aftalen er bortfaldet: måleren er allerede skiftet")
    if appointment.address_id is None:
        flash(request, "Opgave uden adresse kan ikke markeres som fejl ved måler", "error")
        return RedirectResponse("/vvs/tasks", status_code=303)

    address = (
        db.query(models.Address)
        .filter(models.Address.id == appointment.address_id)
        .first()
    )
    if not address:
        flash(request, "Adresse ikke fundet", "error")
        return RedirectResponse("/vvs/tasks", status_code=303)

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

    redirect_target = "/vvs/tasks"
    if date_query:
        redirect_target = f"/vvs/tasks?date_query={date_query}"

    flash(request, "Adresse markeret som fejl ved måler og sendt til ny plan", "success")
    return RedirectResponse(redirect_target, status_code=303)


@router.post("/{appointment_id}/blocked/undo")
def undo_blocked(
    request: Request,
    appointment_id: int,
    date_query: str | None = Form(None),
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role(models.UserRole.VVS)),
):
    appointment = (
        db.query(models.Appointment)
        .filter(
            models.Appointment.id == appointment_id,
            models.Appointment.contractor_id == user.id,
        )
        .first()
    )
    if not appointment:
        raise HTTPException(status_code=404, detail="Opgave ikke fundet")
    if appointment.status == models.AppointmentStatus.CANCELLED:
        raise HTTPException(status_code=409, detail="Aftalen er bortfaldet: måleren er allerede skiftet")
    if appointment.address_id is None:
        flash(request, "Opgave uden adresse kan ikke fortrydes", "error")
        return RedirectResponse("/vvs/tasks", status_code=303)

    address = (
        db.query(models.Address)
        .filter(models.Address.id == appointment.address_id)
        .first()
    )
    if not address:
        flash(request, "Adresse ikke fundet", "error")
        return RedirectResponse("/vvs/tasks", status_code=303)

    if address.blocked_reason == BLOCKED_REASON:
        address.blocked_reason = None

    restored = False
    previous_not_home = (
        db.query(models.Appointment)
        .filter(
            models.Appointment.id != appointment.id,
            models.Appointment.address_id == appointment.address_id,
            models.Appointment.contractor_id == appointment.contractor_id,
            models.Appointment.status == models.AppointmentStatus.NOT_HOME,
            models.Appointment.starts_at == appointment.starts_at - timedelta(seconds=1),
            models.Appointment.ends_at == appointment.ends_at - timedelta(seconds=1),
        )
        .first()
    )
    if previous_not_home and appointment.status == models.AppointmentStatus.NEEDS_RESCHEDULE:
        previous_not_home.status = models.AppointmentStatus.SCHEDULED
        previous_not_home.changed_date = utc_now()
        previous_not_home.changed_by_user_id = user.id
        if previous_not_home.notes == BLOCKED_REASON:
            previous_not_home.notes = None
        db.delete(appointment)
        restored = True
    else:
        appointment.status = models.AppointmentStatus.SCHEDULED
        appointment.changed_date = utc_now()
        appointment.changed_by_user_id = user.id
        if appointment.notes == BLOCKED_REASON:
            appointment.notes = None
        restored = True

    db.commit()

    redirect_target = "/vvs/tasks"
    if date_query:
        redirect_target = f"/vvs/tasks?date_query={date_query}"

    if restored:
        flash(request, "Fejl ved måler er fortrudt og opgaven er planlagt igen", "success")
    else:
        flash(request, "Kunne ikke fortryde fejl ved måler", "error")
    return RedirectResponse(redirect_target, status_code=303)
