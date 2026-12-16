from __future__ import annotations

import csv
import io
import json
import re
import time
import unicodedata
import urllib.parse
import urllib.request
from datetime import date, datetime, time as datetime_time, timedelta
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from pydantic import BaseModel
from sqlalchemy import case, func, or_
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.responses import JSONResponse, RedirectResponse

from app import models
from app.inventory import meter_available
from app.meter_completion import complete_meter
from app.image_uploads import ensure_image, save_image, upload_transaction
from app.db import get_db
from app.dependencies import consume_flashes, flash, require_role
from app.planning_slots import occupies_slot
from app.workday_status import build_workday_status
from app.timeutils import copenhagen_today, utc_now

PHOTO_LABELS = {
    "both": "Begge målere",
    "new": "Ny måler",
    "old": "Gammel måler",
}

UPLOAD_DIR = Path("data") / "uploads"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

RESPONSE_LABELS = {
    "reschedule_request": "Tidspunkt passer ikke",
    "buffer_note": "Målerbrønd angivet",
    "combined": "Samlet beboersvar",
    "confirm_time": "Tidspunkt bekræftet",
}

router = APIRouter(prefix="/admin/addresses", tags=["admin"])


class CoordinatePayload(BaseModel):
    latitude: float | None = None
    longitude: float | None = None


STATUS_FILTERS = [
    {"value": "all", "label": "Alle"},
    {"value": "planned", "label": "Planlagt"},
    {"value": "informed", "label": "Beboer/kunde informeret"},
    {"value": "completed", "label": "Skiftet"},
    {"value": "closed", "label": "Afsluttet"},
    {"value": "not_home", "label": "Ikke hjemme (nuværende)"},
    {"value": "not_home_history", "label": "Ikke hjemme (historik)"},
    {"value": "needs_reschedule", "label": "Behov for ny dato"},
    {"value": "action_required", "label": "Kræver handling"},
    {"value": "unplanned", "label": "Ikke planlagt"},
    {"value": "blocked", "label": "Fejl ved stophane"},
    {"value": "buffer", "label": "Målerbrønd"},
    {"value": "unplanned_buffer", "label": "Ikke planlagt + målerbrønd"},
]


def geocode_query(query: str) -> tuple[float, float] | None:
    params = urllib.parse.urlencode({"q": query, "format": "json", "limit": 1})
    url = f"https://nominatim.openstreetmap.org/search?{params}"
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "MeterReplace/1.0 (admin dashboard)",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            payload = response.read().decode("utf-8")
    except Exception:
        return None

    try:
        data = json.loads(payload)
    except Exception:
        return None

    if not data:
        return None
    try:
        return float(data[0]["lat"]), float(data[0]["lon"])
    except Exception:
        return None


def geocode_address(
    street: str, house_no: str, zip_code: str, city: str
) -> tuple[float, float] | None:
    query = f"{street} {house_no}, {zip_code} {city}, Denmark"
    return geocode_query(query)


def latest_status_map(
    db: Session, address_ids: list[int]
) -> dict[int, models.AppointmentStatus]:
    if not address_ids:
        return {}
    appointments = (
        db.query(models.Appointment)
        .filter(
            models.Appointment.address_id.in_(address_ids),
            models.Appointment.status.in_(
                [
                    models.AppointmentStatus.SCHEDULED,
                    models.AppointmentStatus.NOT_SCHEDULED,
                    models.AppointmentStatus.INFORMED,
                    models.AppointmentStatus.COMPLETED,
                    models.AppointmentStatus.CLOSED,
                    models.AppointmentStatus.NOT_HOME,
                    models.AppointmentStatus.NEEDS_RESCHEDULE,
                ]
            ),
        )
        .order_by(models.Appointment.starts_at.desc())
        .all()
    )
    status_map: dict[int, models.AppointmentStatus] = {}
    notscheduled_map: dict[int, models.AppointmentStatus] = {}
    for appointment in appointments:
        if appointment.status == models.AppointmentStatus.NOT_SCHEDULED:
            if appointment.address_id not in notscheduled_map:
                notscheduled_map[appointment.address_id] = appointment.status
            continue
        if appointment.address_id in status_map:
            continue
        status_map[appointment.address_id] = appointment.status
    for address_id, status in notscheduled_map.items():
        if address_id not in status_map:
            status_map[address_id] = status
    register_closed_ids = {
        row[0]
        for row in db.query(models.Address.id)
        .filter(
            models.Address.id.in_(address_ids),
            models.Address.register_closed.is_(True),
        )
        .all()
    }
    for address_id in register_closed_ids:
        status_map[address_id] = models.AppointmentStatus.CLOSED
    return status_map


def street_priority_map(db: Session) -> dict[str, int]:
    rows = db.query(models.StreetPriority).all()
    return {row.street.lower(): row.priority for row in rows}


def address_sort_key(
    address: models.Address, priority_map: dict[str, int]
) -> tuple[int, str, int, str]:
    street = (address.street or "").lower()
    priority = priority_map.get(street, 0)
    house_no = (address.house_no or "").strip()
    match = re.match(r"(\d+)\s*(.*)", house_no)
    if match:
        number = int(match.group(1))
        suffix = match.group(2).strip().lower()
        return (-priority, street, number, suffix)
    return (-priority, street, 999999, house_no.lower())


def parse_datetime_local(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M")


def parse_date(value: str):
    return datetime.strptime(value, "%Y-%m-%d").date()


def parse_time_value(value: str):
    return datetime.strptime(value, "%H:%M").time()


def availability_for_user(db: Session, user_id: int, plan_date):
    return (
        db.query(models.VvsAvailability)
        .filter(
            models.VvsAvailability.user_id == user_id,
            models.VvsAvailability.date == plan_date,
        )
        .first()
    )


def has_appointment_conflict(
    db: Session,
    appointment_id: int | None,
    contractor_id: int,
    starts_at: datetime,
    ends_at: datetime,
) -> bool:
    query = db.query(models.Appointment).filter(
        models.Appointment.contractor_id == contractor_id,
        occupies_slot(),
        models.Appointment.starts_at < ends_at,
        models.Appointment.ends_at > starts_at,
    )
    if appointment_id:
        query = query.filter(models.Appointment.id != appointment_id)
    return query.first() is not None


def ensure_availability_for_upload(
    db: Session, contractor_id: int, starts_at: datetime, ends_at: datetime
) -> tuple[models.VvsAvailability, bool]:
    plan_date = starts_at.date()
    availability = availability_for_user(db, contractor_id, plan_date)
    if availability:
        return availability, False

    start_time = min(datetime_time(8, 0), starts_at.time())
    end_time = max(datetime_time(16, 0), ends_at.time())
    availability = models.VvsAvailability(
        user_id=contractor_id,
        date=plan_date,
        start_time=start_time,
        end_time=end_time,
        note="Oprettet fra adresse-upload",
    )
    db.add(availability)
    db.flush()
    return availability, True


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


def format_status_date(value: datetime, current_year: int) -> str:
    if value.year != current_year:
        return value.strftime("%d/%m/%Y")
    return value.strftime("%d/%m")


def status_label_and_key(
    appointment: models.Appointment | None, current_year: int, register_closed: bool
) -> tuple[str, str]:
    if register_closed:
        return "Afsluttet", "closed"
    if not appointment:
        return "Ikke planlagt", "unplanned"
    status = appointment.status
    status_date = format_status_date(appointment.meter_changed_on if status in {models.AppointmentStatus.COMPLETED, models.AppointmentStatus.CLOSED} else appointment.starts_at, current_year)
    if status == models.AppointmentStatus.COMPLETED:
        return "Skiftet " + status_date, "completed"
    if status == models.AppointmentStatus.CLOSED:
        return "Afsluttet " + status_date, "closed"
    if status == models.AppointmentStatus.INFORMED:
        return "Informeret, planlagt til den " + status_date, "informed"
    if status == models.AppointmentStatus.NOT_SCHEDULED:
        return "Ikke planlagt", "unplanned"
    if status == models.AppointmentStatus.NOT_HOME:
        return "Ikke hjemme", "not_home"
    if status == models.AppointmentStatus.NEEDS_RESCHEDULE:
        return "Planlagt til " + status_date + " • Behov for ny dato", "needs_reschedule"
    return "Planlagt " + status_date, "planned"


@router.get("")
@router.get("/")
def list_addresses(
    request: Request,
    q: str | None = None,
    status: str | None = None,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role(models.UserRole.ADMIN, models.UserRole.USER)),
):
    query = db.query(models.Address)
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

    addresses = query.all()
    priority_map = street_priority_map(db)
    addresses = sorted(addresses, key=lambda address: address_sort_key(address, priority_map))
    address_ids = [address.id for address in addresses]
    status_map: dict[int, str] = {}
    status_status_map: dict[int, models.AppointmentStatus] = {}

    allowed_filters = {item["value"] for item in STATUS_FILTERS}
    selected_status = status if status in allowed_filters else "all"

    not_home_history_map: dict[int, int] = {}
    photo_map: dict[int, int] = {}
    resident_response_map: dict[int, dict[str, str]] = {}
    letter_available_ids: set[int] = set()
    current_year = utc_now().year
    if address_ids:
        appointments = (
            db.query(models.Appointment)
            .filter(
                models.Appointment.address_id.in_(address_ids),
                models.Appointment.status.in_(
                    [
                        models.AppointmentStatus.SCHEDULED,
                        models.AppointmentStatus.NOT_SCHEDULED,
                        models.AppointmentStatus.INFORMED,
                        models.AppointmentStatus.COMPLETED,
                        models.AppointmentStatus.CLOSED,
                        models.AppointmentStatus.NOT_HOME,
                        models.AppointmentStatus.NEEDS_RESCHEDULE,
                    ]
                ),
            )
            .order_by(models.Appointment.starts_at.desc())
            .all()
        )
        notscheduled_candidates: dict[int, models.Appointment] = {}
        for appointment in appointments:
            if appointment.status == models.AppointmentStatus.NOT_SCHEDULED:
                if appointment.address_id not in notscheduled_candidates:
                    notscheduled_candidates[appointment.address_id] = appointment
                continue
            if appointment.address_id in status_map:
                continue
            status_status_map[appointment.address_id] = appointment.status
            status_date = format_status_date(appointment.meter_changed_on if appointment.status in {models.AppointmentStatus.COMPLETED, models.AppointmentStatus.CLOSED} else appointment.starts_at, current_year)
            if appointment.status == models.AppointmentStatus.COMPLETED:
                status_map[appointment.address_id] = "Skiftet " + status_date
            elif appointment.status == models.AppointmentStatus.CLOSED:
                status_map[appointment.address_id] = "Afsluttet " + status_date
            elif appointment.status == models.AppointmentStatus.INFORMED:
                status_map[appointment.address_id] = (
                    "Informeret, planlagt til den " + status_date
                )
            elif appointment.status == models.AppointmentStatus.NOT_HOME:
                status_map[appointment.address_id] = "Ikke hjemme"
            elif appointment.status == models.AppointmentStatus.NEEDS_RESCHEDULE:
                status_map[appointment.address_id] = (
                    "Planlagt til " + status_date + " • Behov for ny dato"
                )
            else:
                status_map[appointment.address_id] = "Planlagt " + status_date

        for address_id, appointment in notscheduled_candidates.items():
            if address_id in status_map:
                continue
            status_status_map[address_id] = appointment.status
            status_map[address_id] = "Ikke planlagt"

        register_closed_ids = {
            address.id for address in addresses if address.register_closed
        }
        for address_id in register_closed_ids:
            status_status_map[address_id] = models.AppointmentStatus.CLOSED
            status_map[address_id] = "Afsluttet"

        not_home_rows = (
            db.query(models.Appointment.address_id, func.count(models.Appointment.id))
            .filter(
                models.Appointment.address_id.in_(address_ids),
                models.Appointment.status == models.AppointmentStatus.NOT_HOME,
            )
            .group_by(models.Appointment.address_id)
            .all()
        )
        not_home_history_map = {address_id: count for address_id, count in not_home_rows}

        photo_rows = (
            db.query(models.AppointmentPhoto.address_id, func.count(models.AppointmentPhoto.id))
            .filter(models.AppointmentPhoto.address_id.in_(address_ids))
            .group_by(models.AppointmentPhoto.address_id)
            .all()
        )
        photo_map = {address_id: count for address_id, count in photo_rows}

        letter_rows = (
            db.query(models.Appointment.address_id)
            .filter(
                models.Appointment.address_id.in_(address_ids),
                models.Appointment.letter_required.is_(True),
                models.Appointment.status.in_(
                    [models.AppointmentStatus.SCHEDULED, models.AppointmentStatus.INFORMED]
                ),
            )
            .distinct()
            .all()
        )
        letter_available_ids = {address_id for address_id, in letter_rows}

        responses = (
            db.query(models.ResidentResponse)
            .filter(models.ResidentResponse.address_id.in_(address_ids))
            .order_by(models.ResidentResponse.created_at.desc())
            .all()
        )
        for response in responses:
            if response.address_id in resident_response_map:
                continue
            resident_response_map[response.address_id] = {
                "label": RESPONSE_LABELS.get(response.response_type, "Svar modtaget"),
                "date": response.created_at.strftime("%d/%m/%Y"),
            }


    if selected_status != "all":
        filter_map = {
            "planned": {models.AppointmentStatus.SCHEDULED},
            "informed": {models.AppointmentStatus.INFORMED},
            "completed": {models.AppointmentStatus.COMPLETED},
            "closed": {models.AppointmentStatus.CLOSED},
            "not_home": {models.AppointmentStatus.NOT_HOME},
            "needs_reschedule": {models.AppointmentStatus.NEEDS_RESCHEDULE},
        }
        allowed_statuses = filter_map.get(selected_status, set())
        if selected_status == "unplanned":
            addresses = [
                address
                for address in addresses
                if status_status_map.get(address.id) in {None, models.AppointmentStatus.NOT_SCHEDULED}
            ]
        elif selected_status == "blocked":
            addresses = [address for address in addresses if address.blocked_reason]
        elif selected_status == "buffer":
            addresses = [address for address in addresses if address.buffer_flag]
        elif selected_status == "unplanned_buffer":
            addresses = [
                address
                for address in addresses
                if address.buffer_flag
                and status_status_map.get(address.id)
                in {None, models.AppointmentStatus.NOT_SCHEDULED}
            ]
        elif selected_status == "not_home_history":
            addresses = [
                address for address in addresses if address.id in not_home_history_map
            ]
        else:
            addresses = [
                address
                for address in addresses
                if status_status_map.get(address.id) in allowed_statuses
            ]

    return request.app.state.templates.TemplateResponse(
        request, "admin_addresses.html",
        {
            "request": request,
            "addresses": addresses,
            "current_user": user,
            "flashes": consume_flashes(request),
            "status_map": status_map,
            "status_status_map": status_status_map,
            "search_query": search_value,
            "status_filters": STATUS_FILTERS,
            "selected_status": selected_status,
            "AppointmentStatus": models.AppointmentStatus,
            "letter_available_ids": letter_available_ids,
            "not_home_history_map": not_home_history_map,
            "photo_map": photo_map,
            "resident_response_map": resident_response_map,
        },
    )


@router.post("")
@router.post("/")
def create_address(
    request: Request,
    street: str = Form(""),
    house_no: str = Form(""),
    zip_code: str = Form("", alias="zip"),
    city: str = Form(""),
    customer_name: str | None = Form(None),
    customer_email: str | None = Form(None),
    customer_phone: str | None = Form(None),
    buffer_flag: bool = Form(False),
    buffer_note: str | None = Form(None),
    blocked_flag: bool = Form(False),
    blocked_note: str | None = Form(None),
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role(models.UserRole.ADMIN, models.UserRole.USER)),
):
    street = street.strip()
    house_no = house_no.strip()
    zip_code = zip_code.strip()
    city = city.strip()
    customer_name = (customer_name or "").strip() or None
    customer_email = (customer_email or "").strip() or None
    customer_phone = (customer_phone or "").strip() or None
    buffer_note = (buffer_note or "").strip() or None
    blocked_note = (blocked_note or "").strip() or None
    blocked_reason = blocked_note if blocked_flag else None
    if blocked_flag and not blocked_reason:
        blocked_reason = "Fejl ved stophane"

    if not all([street, house_no, zip_code, city]):
        flash(request, "Alle adressefelter skal udfyldes", "error")
        return RedirectResponse("/admin/addresses", status_code=303)

    address = models.Address(
        street=street,
        house_no=house_no,
        zip=zip_code,
        city=city,
        customer_name=customer_name,
        customer_email=customer_email,
        customer_phone=customer_phone,
        buffer_flag=buffer_flag,
        buffer_note=buffer_note,
        blocked_reason=blocked_reason,
    )
    coords = geocode_address(street, house_no, zip_code, city)
    if coords:
        address.latitude = coords[0]
        address.longitude = coords[1]
    db.add(address)
    db.commit()
    if not coords:
        flash(
            request,
            "Kunne ikke finde koordinater. Angiv dem manuelt, hvis adressen er ukorrekt.",
            "error",
        )
    flash(request, "Adresse oprettet", "success")
    return RedirectResponse("/admin/addresses", status_code=303)


@router.get("/{address_id}/edit")
def edit_address_form(
    request: Request,
    address_id: int,
    edit_photos: int | None = None,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role(models.UserRole.ADMIN, models.UserRole.USER)),
):
    address = db.query(models.Address).filter(models.Address.id == address_id).first()
    if not address:
        raise HTTPException(status_code=404, detail="Adresse ikke fundet")
    latest_appointment = (
        db.query(models.Appointment)
        .filter(
            models.Appointment.address_id == address_id,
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
        )
        .order_by(models.Appointment.starts_at.desc())
        .first()
    )
    if not latest_appointment:
        latest_appointment = (
            db.query(models.Appointment)
            .filter(
                models.Appointment.address_id == address_id,
                models.Appointment.status == models.AppointmentStatus.NOT_SCHEDULED,
            )
            .order_by(models.Appointment.starts_at.desc())
            .first()
        )
    current_year = utc_now().year
    status_label, status_key = status_label_and_key(
        latest_appointment, current_year, address.register_closed
    )
    periods = (
        db.query(models.AddressUnavailablePeriod)
        .filter(models.AddressUnavailablePeriod.address_id == address_id)
        .order_by(models.AddressUnavailablePeriod.starts_at.desc())
        .all()
    )
    not_home_rows = (
        db.query(models.Appointment, models.User)
        .join(models.User, models.User.id == models.Appointment.contractor_id)
        .filter(
            models.Appointment.address_id == address_id,
            models.Appointment.status == models.AppointmentStatus.NOT_HOME,
        )
        .order_by(models.Appointment.starts_at.desc())
        .all()
    )
    not_home_history = [
        {"appointment": appointment, "contractor": contractor}
        for appointment, contractor in not_home_rows
    ]
    letter_appointment = (
        db.query(models.Appointment)
        .filter(
            models.Appointment.address_id == address_id,
            models.Appointment.letter_required.is_(True),
            models.Appointment.status.in_(
                [models.AppointmentStatus.SCHEDULED, models.AppointmentStatus.INFORMED]
            ),
        )
        .order_by(models.Appointment.starts_at.desc())
        .first()
    )
    photos = (
        db.query(models.AppointmentPhoto)
        .filter(models.AppointmentPhoto.address_id == address_id)
        .order_by(models.AppointmentPhoto.created_at.desc())
        .all()
    )
    latest_appointment_duration_minutes = 30
    if latest_appointment:
        latest_appointment_duration_minutes = int(
            (latest_appointment.ends_at - latest_appointment.starts_at).total_seconds()
            // 60
        )
    vvs_users = (
        db.query(models.User)
        .filter(models.User.role == models.UserRole.VVS)
        .order_by(models.User.username)
        .all()
    )
    photo_types = {photo.photo_type for photo in photos}
    photos_complete = "both" in photo_types or ("new" in photo_types and "old" in photo_types)
    missing_replacement_date = address.register_closed
    missing_photos = address.register_closed and not photos_complete
    latest_response = (
        db.query(models.ResidentResponse)
        .filter(models.ResidentResponse.address_id == address_id)
        .order_by(models.ResidentResponse.created_at.desc())
        .first()
    )
    resident_response = None
    if latest_response:
        resident_response = {
            "label": RESPONSE_LABELS.get(latest_response.response_type, "Svar modtaget"),
            "date": latest_response.created_at.strftime("%d/%m/%Y"),
            "message": latest_response.message,
            "phone": latest_response.phone,
            "email": latest_response.email,
        }
    return request.app.state.templates.TemplateResponse(
        request, "admin_address_edit.html",
        {
            "request": request,
            "address": address,
            "current_user": user,
            "flashes": consume_flashes(request),
            "unavailable_periods": periods,
            "not_home_history": not_home_history,
            "meter_history": db.query(models.Appointment).filter(
                models.Appointment.address_id == address_id,
                models.Appointment.is_manual_task.is_(False),
                models.Appointment.status.in_([
                    models.AppointmentStatus.COMPLETED, models.AppointmentStatus.CLOSED,
                    models.AppointmentStatus.CANCELLED,
                ]),
            ).order_by(models.Appointment.starts_at.desc()).all(),
            "letter_available": bool(letter_appointment),
            "photos": photos,
            "photo_labels": PHOTO_LABELS,
            "vvs_users": vvs_users,
            "resident_response": resident_response,
            "status_label": status_label,
            "status_key": status_key,
            "has_appointment": bool(latest_appointment),
            "today": copenhagen_today(),
            "latest_appointment": latest_appointment,
            "latest_appointment_duration_minutes": latest_appointment_duration_minutes,
            "photos_complete": photos_complete,
            "show_photo_upload": bool(edit_photos) or not photos_complete,
            "missing_replacement_date": missing_replacement_date,
            "missing_photos": missing_photos,
        },
    )


@router.post("/{address_id}/complete")
def complete_address(
    request: Request,
    address_id: int,
    contractor_id: int = Form(...),
    actual_changed_on: str = Form(...),
    old_meter_no: str = Form(""),
    new_meter_no: str = Form(""),
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role(models.UserRole.ADMIN, models.UserRole.USER)),
):
    address = db.get(models.Address, address_id)
    if not address:
        raise HTTPException(status_code=404, detail="Adresse ikke fundet")
    target = f"/admin/addresses/{address_id}/edit"
    contractor = db.get(models.User, contractor_id)
    if not contractor or contractor.role != models.UserRole.VVS:
        flash(request, "Vælg en gyldig VVS", "error")
        return RedirectResponse(target, status_code=303)
    try:
        changed_on = date.fromisoformat(actual_changed_on)
        if changed_on > copenhagen_today():
            raise ValueError
    except ValueError:
        flash(request, "Vælg en gyldig skiftedato, som ikke ligger i fremtiden", "error")
        return RedirectResponse(target, status_code=303)
    if address.register_closed:
        flash(request, "Adressen er allerede afsluttet", "error")
        return RedirectResponse(target, status_code=303)
    # SQLite serializes writers here, before checking for an existing meter visit.
    # Two simultaneous submissions must not create two unplanned replacements.
    db.query(models.Address).filter(models.Address.id == address_id).update(
        {models.Address.updated_at: models.Address.updated_at}, synchronize_session=False
    )
    appointment = (
        db.query(models.Appointment)
        .filter(models.Appointment.address_id == address_id, models.Appointment.is_manual_task.is_(False), models.Appointment.status != models.AppointmentStatus.CANCELLED)
        .order_by(
            case((models.Appointment.status.in_([models.AppointmentStatus.COMPLETED, models.AppointmentStatus.CLOSED]), 0), else_=1),
            models.Appointment.starts_at.desc(), models.Appointment.id.desc(),
        )
        .first()
    )
    if appointment and appointment.status == models.AppointmentStatus.CLOSED:
        flash(request, "Adressen er allerede afsluttet", "error")
        return RedirectResponse(target, status_code=303)
    if not appointment:
        starts_at = datetime.combine(changed_on, datetime_time(8))
        appointment = models.Appointment(
            address_id=address_id, contractor_id=contractor_id,
            starts_at=starts_at, ends_at=starts_at + timedelta(minutes=30),
            status=models.AppointmentStatus.NOT_SCHEDULED,
            letter_required=False,
        )
        db.add(appointment)
        db.flush()
    try:
        complete_meter(db, appointment, user.id, changed_on)
    except ValueError as exc:
        db.rollback()
        flash(request, str(exc), "error")
        return RedirectResponse(target, status_code=303)
    appointment.contractor_id = contractor_id
    appointment.old_meter_no = old_meter_no.strip() or appointment.old_meter_no or address.old_meter_no
    appointment.new_meter_no = new_meter_no.strip() or appointment.new_meter_no or address.new_meter_no
    address.old_meter_no = appointment.old_meter_no
    address.new_meter_no = appointment.new_meter_no
    db.commit()
    flash(request, f"Måler markeret som skiftet {changed_on:%d/%m/%Y} – manglende fotos kan tilføjes senere", "success")
    return RedirectResponse(target, status_code=303)


@router.get("/{address_id}/edit/address")
def edit_address_fields_form(
    request: Request,
    address_id: int,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role(models.UserRole.ADMIN, models.UserRole.USER)),
):
    address = db.query(models.Address).filter(models.Address.id == address_id).first()
    if not address:
        raise HTTPException(status_code=404, detail="Adresse ikke fundet")
    return request.app.state.templates.TemplateResponse(
        request, "admin_address_fields_edit.html",
        {
            "request": request,
            "address": address,
            "current_user": user,
            "flashes": consume_flashes(request),
        },
    )


@router.post("/{address_id}/edit/address")
def update_address_fields(
    request: Request,
    address_id: int,
    street: str = Form(""),
    house_no: str = Form(""),
    zip_code: str = Form("", alias="zip"),
    city: str = Form(""),
    latitude: str | None = Form(None),
    longitude: str | None = Form(None),
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role(models.UserRole.ADMIN, models.UserRole.USER)),
):
    address = db.query(models.Address).filter(models.Address.id == address_id).first()
    if not address:
        raise HTTPException(status_code=404, detail="Adresse ikke fundet")

    street = street.strip()
    house_no = house_no.strip()
    zip_code = zip_code.strip()
    city = city.strip()

    if not all([street, house_no, zip_code, city]):
        flash(request, "Alle adressefelter skal udfyldes", "error")
        return RedirectResponse(
            f"/admin/addresses/{address_id}/edit/address", status_code=303
        )

    address.street = street
    address.house_no = house_no
    address.zip = zip_code
    address.city = city
    lat_value = (latitude or "").strip()
    lon_value = (longitude or "").strip()
    manual_coords: tuple[float, float] | None = None
    if lat_value or lon_value:
        try:
            manual_coords = (float(lat_value), float(lon_value))
        except ValueError:
            flash(request, "Ugyldige koordinater", "error")
            return RedirectResponse(
                f"/admin/addresses/{address_id}/edit/address", status_code=303
            )

    if manual_coords:
        address.latitude = manual_coords[0]
        address.longitude = manual_coords[1]
    else:
        coords = geocode_address(street, house_no, zip_code, city)
        if coords:
            address.latitude = coords[0]
            address.longitude = coords[1]
        else:
            address.latitude = None
            address.longitude = None
    db.commit()
    if not manual_coords and (address.latitude is None or address.longitude is None):
        flash(
            request,
            "Kunne ikke finde koordinater. Angiv dem manuelt, hvis adressen er ukorrekt.",
            "error",
        )
    flash(request, "Adressefelter opdateret", "success")
    return RedirectResponse(
        f"/admin/addresses/{address_id}/edit/address", status_code=303
    )


@router.get("/map")
def address_map(
    request: Request,
    date_query: str | None = None,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role(models.UserRole.ADMIN, models.UserRole.USER)),
):
    selected_date = None
    if date_query:
        try:
            selected_date = datetime.strptime(date_query, "%Y-%m-%d").date()
        except ValueError:
            selected_date = None

    availability_dates = [
        row[0]
        for row in db.query(models.VvsAvailability.date)
        .distinct()
        .order_by(models.VvsAvailability.date.desc())
        .all()
    ]
    workday_status = build_workday_status(db)
    today_day_status = [
        {
            **row,
            "map_href": f"/admin/addresses/map?date_query={row['date'].isoformat()}",
            "is_selected": bool(selected_date and row["date"] == selected_date),
        }
        for row in workday_status["today_day_status"]
    ]
    upcoming_day_status = [
        {
            **row,
            "map_href": f"/admin/addresses/map?date_query={row['date'].isoformat()}",
            "is_selected": bool(selected_date and row["date"] == selected_date),
        }
        for row in workday_status["upcoming_day_status"]
    ]
    recent_14_day_status = [
        {
            **row,
            "map_href": f"/admin/addresses/map?date_query={row['date'].isoformat()}",
            "is_selected": bool(selected_date and row["date"] == selected_date),
        }
        for row in sorted(
            [row for row in workday_status["day_status"] if -14 <= row["day_offset"] < 0],
            key=lambda row: row["date"],
            reverse=True,
        )
    ]
    return request.app.state.templates.TemplateResponse(
        request, "admin_address_map.html",
        {
            "request": request,
            "current_user": user,
            "flashes": consume_flashes(request),
            "status_filters": STATUS_FILTERS,
            "availability_dates": availability_dates,
            "selected_date": selected_date,
            "today_day_status": today_day_status,
            "upcoming_day_status": upcoming_day_status,
            "recent_14_day_status": recent_14_day_status,
        },
    )


@router.get("/map-data")
def address_map_data(
    q: str | None = None,
    status: list[str] | None = Query(None),
    date: str | None = None,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role(models.UserRole.ADMIN, models.UserRole.USER)),
):
    query = db.query(models.Address)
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
    addresses = query.all()
    if date:
        try:
            selected_date = datetime.strptime(date, "%Y-%m-%d").date()
        except ValueError:
            selected_date = None
        if selected_date:
            day_start = datetime.combine(selected_date, datetime.min.time())
            day_end = datetime.combine(selected_date, datetime.max.time())
            date_rows = (
                db.query(models.Appointment.address_id)
                .filter(
                    models.Appointment.starts_at >= day_start,
                    models.Appointment.starts_at <= day_end,
                )
                .distinct()
                .all()
            )
            date_ids = {row[0] for row in date_rows}
            addresses = [address for address in addresses if address.id in date_ids]
    address_ids = [address.id for address in addresses]
    status_map = latest_status_map(db, address_ids)
    current_year = utc_now().year
    appointment_map: dict[int, models.Appointment] = {}
    notscheduled_candidates: dict[int, models.Appointment] = {}
    contractor_map: dict[int, str] = {}
    if address_ids:
        appointments = (
            db.query(models.Appointment)
            .filter(
                models.Appointment.address_id.in_(address_ids),
                models.Appointment.status.in_(
                    [
                        models.AppointmentStatus.SCHEDULED,
                        models.AppointmentStatus.NOT_SCHEDULED,
                        models.AppointmentStatus.INFORMED,
                        models.AppointmentStatus.COMPLETED,
                        models.AppointmentStatus.CLOSED,
                        models.AppointmentStatus.NOT_HOME,
                        models.AppointmentStatus.NEEDS_RESCHEDULE,
                    ]
                ),
            )
            .order_by(models.Appointment.starts_at.desc())
            .all()
        )
        for appointment in appointments:
            if appointment.status == models.AppointmentStatus.NOT_SCHEDULED:
                if appointment.address_id not in notscheduled_candidates:
                    notscheduled_candidates[appointment.address_id] = appointment
                continue
            if appointment.address_id in appointment_map:
                continue
            appointment_map[appointment.address_id] = appointment
        for address_id, appointment in notscheduled_candidates.items():
            if address_id in appointment_map:
                continue
            appointment_map[address_id] = appointment
        contractor_ids = {
            appointment.contractor_id for appointment in appointment_map.values()
        }
        if contractor_ids:
            contractors = (
                db.query(models.User)
                .filter(models.User.id.in_(contractor_ids))
                .all()
            )
            contractor_map = {contractor.id: contractor.username for contractor in contractors}

    allowed_filters = {item["value"] for item in STATUS_FILTERS}
    selected_statuses: list[str] = []
    for value in status or []:
        if value in allowed_filters and value != "all" and value not in selected_statuses:
            selected_statuses.append(value)
    if selected_statuses:
        filter_map = {
            "planned": {models.AppointmentStatus.SCHEDULED},
            "informed": {models.AppointmentStatus.INFORMED},
            "completed": {models.AppointmentStatus.COMPLETED},
            "closed": {models.AppointmentStatus.CLOSED},
            "not_home": {models.AppointmentStatus.NOT_HOME},
            "needs_reschedule": {models.AppointmentStatus.NEEDS_RESCHEDULE},
        }
        not_home_ids: set[int] | None = None
        matching_ids: set[int] = set()
        for selected_status in selected_statuses:
            if selected_status == "unplanned":
                matching_ids.update(
                    address.id
                    for address in addresses
                    if status_map.get(address.id)
                    in {None, models.AppointmentStatus.NOT_SCHEDULED}
                )
            elif selected_status == "blocked":
                matching_ids.update(
                    address.id for address in addresses if address.blocked_reason
                )
            elif selected_status == "buffer":
                matching_ids.update(
                    address.id for address in addresses if address.buffer_flag
                )
            elif selected_status == "unplanned_buffer":
                matching_ids.update(
                    address.id
                    for address in addresses
                    if address.buffer_flag
                    and status_map.get(address.id)
                    in {None, models.AppointmentStatus.NOT_SCHEDULED}
                )
            elif selected_status == "not_home_history":
                if not_home_ids is None:
                    not_home_rows = (
                        db.query(models.Appointment.address_id)
                        .filter(models.Appointment.status == models.AppointmentStatus.NOT_HOME)
                        .distinct()
                        .all()
                    )
                    not_home_ids = {row[0] for row in not_home_rows}
                matching_ids.update(not_home_ids)
            elif selected_status == "action_required":
                matching_ids.update(
                    address.id
                    for address in addresses
                    if address.blocked_reason
                    or status_map.get(address.id)
                    in {
                        models.AppointmentStatus.NOT_HOME,
                        models.AppointmentStatus.NEEDS_RESCHEDULE,
                    }
                )
            else:
                allowed_statuses = filter_map.get(selected_status, set())
                matching_ids.update(
                    address.id
                    for address in addresses
                    if status_map.get(address.id) in allowed_statuses
                )

        addresses = [address for address in addresses if address.id in matching_ids]

    payload = []
    for address in addresses:
        status_value = status_map.get(address.id)
        appointment = appointment_map.get(address.id)
        status_label, status_key = status_label_and_key(
            appointment, current_year, address.register_closed
        )
        appointment_href = None
        if appointment and appointment.status != models.AppointmentStatus.NOT_SCHEDULED:
            appointment_date = appointment.starts_at.date().isoformat()
            appointment_href = (
                f"/admin/appointments?date_query={appointment_date}"
                f"#appointment-{appointment.id}"
            )
        action_required = bool(
            address.blocked_reason
            or status_value
            in {
                models.AppointmentStatus.NOT_HOME,
                models.AppointmentStatus.NEEDS_RESCHEDULE,
            }
        )
        action_reason = None
        if address.blocked_reason:
            action_reason = address.blocked_reason
        elif status_value == models.AppointmentStatus.NEEDS_RESCHEDULE:
            action_reason = "Behov for ny dato"
        elif status_value == models.AppointmentStatus.NOT_HOME:
            action_reason = "Ikke hjemme"
        payload.append(
            {
                "id": address.id,
                "street": address.street,
                "house_no": address.house_no,
                "zip": address.zip,
                "city": address.city,
                "latitude": float(address.latitude) if address.latitude is not None else None,
                "longitude": float(address.longitude) if address.longitude is not None else None,
                "has_buffer": bool(address.buffer_flag),
                "has_blocked": bool(address.blocked_reason),
                "status": status_key,
                "status_label": status_label,
                "status_value": status_value.value.lower() if status_value else "unplanned",
                "appointment_href": appointment_href,
                "appointment_time": (
                    f"{appointment.starts_at.strftime('%d/%m %H:%M')} - "
                    f"{appointment.ends_at.strftime('%H:%M')}"
                    if appointment else None
                ),
                "appointment_contractor": (
                    contractor_map.get(appointment.contractor_id)
                    if appointment else None
                ),
                "appointment_note": appointment.notes if appointment else None,
                "action_required": action_required,
                "action_reason": action_reason,
            }
        )
    return JSONResponse({"addresses": payload})


@router.get("/map-center")
def address_map_center(
    user: models.User = Depends(require_role(models.UserRole.ADMIN, models.UserRole.USER)),
):
    coords = geocode_query("Gadevand, Hillerod, Denmark")
    if not coords:
        return JSONResponse({"success": False})
    return JSONResponse({"success": True, "latitude": coords[0], "longitude": coords[1]})


@router.post("/{address_id}/coordinates")
def update_address_coordinates(
    address_id: int,
    payload: CoordinatePayload,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role(models.UserRole.ADMIN, models.UserRole.USER)),
):
    address = db.query(models.Address).filter(models.Address.id == address_id).first()
    if not address:
        raise HTTPException(status_code=404, detail="Adresse ikke fundet")

    address.latitude = payload.latitude
    address.longitude = payload.longitude
    db.commit()
    return JSONResponse({"success": True})


@router.post("/{address_id}/geocode")
def geocode_address_endpoint(
    address_id: int,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role(models.UserRole.ADMIN, models.UserRole.USER)),
):
    address = db.query(models.Address).filter(models.Address.id == address_id).first()
    if not address:
        raise HTTPException(status_code=404, detail="Adresse ikke fundet")

    coords = geocode_address(address.street, address.house_no, address.zip, address.city)
    if not coords:
        return JSONResponse({"success": False, "message": "Kunne ikke geokode"})

    address.latitude = coords[0]
    address.longitude = coords[1]
    db.commit()
    return JSONResponse(
        {
            "success": True,
            "latitude": float(coords[0]),
            "longitude": float(coords[1]),
        }
    )


@router.post("/{address_id}/edit")
def update_address(
    request: Request,
    address_id: int,
    customer_name: str | None = Form(None),
    customer_email: str | None = Form(None),
    customer_phone: str | None = Form(None),
    buffer_flag: bool = Form(False),
    buffer_note: str | None = Form(None),
    old_meter_no: str | None = Form(None),
    new_meter_no: str | None = Form(None),
    blocked_flag: bool = Form(False),
    blocked_note: str | None = Form(None),
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role(models.UserRole.ADMIN, models.UserRole.USER)),
):
    address = db.query(models.Address).filter(models.Address.id == address_id).first()
    if not address:
        raise HTTPException(status_code=404, detail="Adresse ikke fundet")

    customer_name = (customer_name or "").strip() or None
    customer_email = (customer_email or "").strip() or None
    customer_phone = (customer_phone or "").strip() or None
    buffer_note = (buffer_note or "").strip() or None
    old_meter_no = (old_meter_no or "").strip() or None
    new_meter_no = (new_meter_no or "").strip() or None
    blocked_note = (blocked_note or "").strip() or None
    blocked_reason = blocked_note if blocked_flag else None
    if blocked_flag and not blocked_reason:
        blocked_reason = "Fejl ved stophane"

    address.customer_name = customer_name
    address.customer_email = customer_email
    address.customer_phone = customer_phone
    address.buffer_flag = buffer_flag
    address.buffer_note = buffer_note
    address.old_meter_no = old_meter_no
    address.new_meter_no = new_meter_no
    address.blocked_reason = blocked_reason
    db.commit()
    flash(request, "Adresse opdateret", "success")
    return RedirectResponse("/admin/addresses", status_code=303)


@router.post("/{address_id}/photos")
def upload_address_photo(
    request: Request,
    address_id: int,
    photo_type: str = Form(""),
    contractor_id: int = Form(0),
    date_raw: str = Form(""),
    start_raw: str = Form(""),
    duration_minutes: int = Form(30),
    old_meter_no: str = Form(""),
    new_meter_no: str = Form(""),
    replacement_datetime: str | None = Form(None),
    force: int | None = Form(None),
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role(models.UserRole.ADMIN, models.UserRole.USER)),
):
    address = db.query(models.Address).filter(models.Address.id == address_id).first()
    if not address:
        flash(request, "Adresse ikke fundet", "error")
        return RedirectResponse("/admin/addresses", status_code=303)

    appointment = (
        db.query(models.Appointment)
        .filter(
            models.Appointment.address_id == address_id,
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
        )
        .order_by(models.Appointment.starts_at.desc())
        .first()
    )

    allowed_types = {"both", "new", "old"}
    if photo_type not in allowed_types:
        flash(request, "Vælg fototype", "error")
        return RedirectResponse(f"/admin/addresses/{address_id}/edit", status_code=303)

    if not ensure_image(file):
        flash(request, "Vælg et gyldigt JPEG-, PNG- eller WebP-billede (højst 10 MiB)", "error")
        return RedirectResponse(f"/admin/addresses/{address_id}/edit", status_code=303)

    contractor = None
    if contractor_id > 0:
        contractor = db.query(models.User).filter(models.User.id == contractor_id).first()
    if not contractor and appointment:
        contractor = db.query(models.User).filter(models.User.id == appointment.contractor_id).first()
    if not contractor or contractor.role != models.UserRole.VVS:
        flash(request, "Vælg en gyldig VVS", "error")
        return RedirectResponse(f"/admin/addresses/{address_id}/edit", status_code=303)

    try:
        if date_raw and start_raw:
            plan_date = parse_date(date_raw)
            start_time = parse_time_value(start_raw)
            starts_at = datetime.combine(plan_date, start_time)
        else:
            replacement_value = (replacement_datetime or "").strip()
            if replacement_value:
                starts_at = parse_datetime_local(replacement_value)
            elif appointment:
                starts_at = appointment.starts_at
            else:
                raise ValueError
    except ValueError:
        flash(request, "Dato eller tid for udskiftning er ugyldig", "error")
        return RedirectResponse(f"/admin/addresses/{address_id}/edit", status_code=303)

    if duration_minutes <= 0:
        duration_minutes = 30
    ends_at = starts_at + timedelta(minutes=duration_minutes)
    if ends_at.date() != starts_at.date():
        flash(request, "Sluttid skal være samme dag som starttid", "error")
        return RedirectResponse(f"/admin/addresses/{address_id}/edit", status_code=303)

    availability, created_availability = ensure_availability_for_upload(
        db, contractor.id, starts_at, ends_at
    )
    if not created_availability and (
        starts_at.time() < availability.start_time or ends_at.time() > availability.end_time
    ):
        flash(request, "Tidspunktet ligger udenfor VVS' arbejdsdag", "error")
        return RedirectResponse(f"/admin/addresses/{address_id}/edit", status_code=303)

    appointment_id = appointment.id if appointment else None
    if has_appointment_conflict(db, appointment_id, contractor.id, starts_at, ends_at):
        flash(request, "VVS er allerede planlagt på dette tidspunkt", "error")
        return RedirectResponse(f"/admin/addresses/{address_id}/edit", status_code=303)

    if not appointment:
        if not meter_available(db, address_id):
            db.rollback()
            flash(request, "Der er ingen måler på lager", "error")
            return RedirectResponse(f"/admin/addresses/{address_id}/edit", status_code=303)
        appointment = models.Appointment(
            address_id=address_id,
            contractor_id=contractor.id,
            starts_at=starts_at,
            ends_at=ends_at,
            status=models.AppointmentStatus.SCHEDULED,
            letter_required=not address.buffer_flag,
            changed_date=utc_now(),
            changed_by_user_id=user.id,
        )
        db.add(appointment)
        db.flush()
    else:
        appointment.contractor_id = contractor.id
        appointment.starts_at = starts_at
        appointment.ends_at = ends_at
        appointment.changed_date = utc_now()
        appointment.changed_by_user_id = user.id

    if force:
        db.query(models.AppointmentPhoto).filter(
            models.AppointmentPhoto.address_id == address_id
        ).delete(synchronize_session=False)
        db.flush()

    existing_photos = (
        db.query(models.AppointmentPhoto)
        .filter(models.AppointmentPhoto.appointment_id == appointment.id)
        .all()
    )
    existing_count = len(existing_photos)
    if existing_count >= 2:
        flash(request, "Der må kun uploades 2 billeder", "error")
        return RedirectResponse(f"/admin/addresses/{address_id}/edit", status_code=303)

    if photo_type == "both" and existing_count > 0:
        flash(request, "Der findes allerede fotos for opgaven", "error")
        return RedirectResponse(f"/admin/addresses/{address_id}/edit", status_code=303)

    if photo_type in {"new", "old"}:
        existing_types = {photo.photo_type for photo in existing_photos}
        if "both" in existing_types:
            flash(request, "Der findes allerede foto af begge målere", "error")
            return RedirectResponse(f"/admin/addresses/{address_id}/edit", status_code=303)
        if photo_type in existing_types:
            flash(request, "Foto af denne type er allerede uploadet", "error")
            return RedirectResponse(f"/admin/addresses/{address_id}/edit", status_code=303)

    old_meter_value = old_meter_no.strip() or None
    new_meter_value = new_meter_no.strip() or None
    if old_meter_value:
        appointment.old_meter_no = old_meter_value
        address.old_meter_no = old_meter_value
    if new_meter_value:
        appointment.new_meter_no = new_meter_value
        address.new_meter_no = new_meter_value

    if photo_type == "both" or len(existing_photos) == 1:
        try:
            complete_meter(db, appointment, user.id, appointment.actual_changed_on or appointment.starts_at.date())
        except ValueError as exc:
            db.rollback()
            flash(request, str(exc), "error")
            return RedirectResponse(f"/admin/addresses/{address_id}/edit", status_code=303)

    file_path = save_photo(address, photo_type, file)
    with upload_transaction(db, UPLOAD_DIR / file_path):
        photo = models.AppointmentPhoto(
            appointment_id=appointment.id,
            address_id=address.id,
            file_path=file_path,
            photo_type=photo_type,
            uploaded_by_user_id=user.id,
        )
        db.add(photo)
        db.flush()

        updated_photos = existing_photos + [photo]
        if photo_complete(updated_photos):
            db.flush()
            success_message = "Foto uploadet og status sat til skiftet"
        else:
            success_message = "Foto uploadet"

    flash(request, success_message, "success")

    return RedirectResponse(f"/admin/addresses/{address_id}/edit", status_code=303)


@router.post("/{address_id}/delete")
def delete_address(
    request: Request,
    address_id: int,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role(models.UserRole.ADMIN, models.UserRole.USER)),
):
    address = db.query(models.Address).filter(models.Address.id == address_id).first()
    if not address:
        flash(request, "Adresse ikke fundet", "error")
        return RedirectResponse("/admin/addresses", status_code=303)

    response_ids = db.query(models.ResidentResponse.id).filter(
        models.ResidentResponse.address_id == address_id
    )
    db.query(models.PushDelivery).filter(
        models.PushDelivery.resident_response_id.in_(response_ids)
    ).delete(synchronize_session=False)
    db.query(models.ResidentResponse).filter(
        models.ResidentResponse.address_id == address_id
    ).delete(synchronize_session=False)
    db.query(models.AppointmentPhoto).filter(
        models.AppointmentPhoto.address_id == address_id
    ).delete(synchronize_session=False)
    db.query(models.ResidentLink).filter(models.ResidentLink.address_id == address_id).delete(
        synchronize_session=False
    )
    db.query(models.Appointment).filter(models.Appointment.address_id == address_id).delete(
        synchronize_session=False
    )
    db.query(models.AddressUnavailablePeriod).filter(
        models.AddressUnavailablePeriod.address_id == address_id
    ).delete(synchronize_session=False)
    db.delete(address)
    db.commit()

    flash(request, "Adresse slettet", "success")
    return RedirectResponse("/admin/addresses", status_code=303)


@router.post("/{address_id}/unavailable")
def add_unavailable_period(
    request: Request,
    address_id: int,
    starts_at: str = Form(""),
    ends_at: str = Form(""),
    note: str = Form(""),
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role(models.UserRole.ADMIN, models.UserRole.USER)),
):
    address = db.query(models.Address).filter(models.Address.id == address_id).first()
    if not address:
        raise HTTPException(status_code=404, detail="Adresse ikke fundet")

    try:
        starts_value = parse_datetime_local(starts_at)
        ends_value = parse_datetime_local(ends_at)
    except ValueError:
        flash(request, "Dato eller tidspunkt er ugyldigt", "error")
        return RedirectResponse(f"/admin/addresses/{address_id}/edit", status_code=303)

    if ends_value < starts_value:
        flash(request, "Slut skal være efter start", "error")
        return RedirectResponse(f"/admin/addresses/{address_id}/edit", status_code=303)

    note_value = note.strip() or None
    db.add(
        models.AddressUnavailablePeriod(
            address_id=address.id,
            starts_at=starts_value,
            ends_at=ends_value,
            note=note_value,
        )
    )
    db.commit()
    flash(request, "Ikke tilgængelig periode tilføjet", "success")
    return RedirectResponse(f"/admin/addresses/{address_id}/edit", status_code=303)


@router.post("/{address_id}/unavailable/{period_id}/delete")
def delete_unavailable_period(
    request: Request,
    address_id: int,
    period_id: int,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role(models.UserRole.ADMIN, models.UserRole.USER)),
):
    period = (
        db.query(models.AddressUnavailablePeriod)
        .filter(
            models.AddressUnavailablePeriod.id == period_id,
            models.AddressUnavailablePeriod.address_id == address_id,
        )
        .first()
    )
    if not period:
        flash(request, "Periode ikke fundet", "error")
        return RedirectResponse(f"/admin/addresses/{address_id}/edit", status_code=303)

    db.delete(period)
    db.commit()
    flash(request, "Ikke tilgængelig periode slettet", "success")
    return RedirectResponse(f"/admin/addresses/{address_id}/edit", status_code=303)


@router.post("/{address_id}/needs-reschedule")
def mark_needs_reschedule(
    request: Request,
    address_id: int,
    note: str = Form(""),
    redirect: str = Form("/admin/addresses"),
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role(models.UserRole.ADMIN, models.UserRole.USER)),
):
    note_value = note.strip()
    if not note_value:
        flash(request, "Note er påkrævet", "error")
        return RedirectResponse(redirect, status_code=303)

    appointment = (
        db.query(models.Appointment)
        .filter(models.Appointment.address_id == address_id)
        .order_by(models.Appointment.starts_at.desc())
        .first()
    )
    if not appointment:
        flash(request, "Adresse er ikke planlagt endnu", "error")
        return RedirectResponse(redirect, status_code=303)

    if appointment.status == models.AppointmentStatus.NOT_HOME:
        reschedule_start = appointment.starts_at + timedelta(seconds=1)
        reschedule_end = appointment.ends_at + timedelta(seconds=1)
        db.add(
            models.Appointment(
                address_id=appointment.address_id,
                contractor_id=appointment.contractor_id,
                starts_at=reschedule_start,
                ends_at=reschedule_end,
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

    flash(request, "Status opdateret til behov for ny dato", "success")
    return RedirectResponse(redirect, status_code=303)


@router.post("/import")
@router.post("/import/")
def import_csv(
    request: Request,
    file: UploadFile = File(...),
    geocode: bool = Form(False),
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role(models.UserRole.ADMIN, models.UserRole.USER)),
):
    try:
        raw = file.file.read()
        content = raw.decode("utf-8-sig")
        reader = csv.DictReader(io.StringIO(content))
    except Exception:
        flash(request, "CSV-filen kunne ikke læses", "error")
        return RedirectResponse("/admin/addresses", status_code=303)

    required_fields = {"street", "house_no", "zip", "city"}
    if not reader.fieldnames or not required_fields.issubset(set(reader.fieldnames)):
        flash(request, "CSV skal indeholde street, house_no, zip, city", "error")
        return RedirectResponse("/admin/addresses", status_code=303)

    created = 0
    skipped = 0
    invalid_coords = 0
    missing_coords = 0
    try:
        for row in reader:
            street = (row.get("street") or "").strip()
            house_no = (row.get("house_no") or "").strip()
            zip_code = (row.get("zip") or "").strip()
            city = (row.get("city") or "").strip()
            customer_name = (row.get("customer_name") or "").strip() or None
            customer_email = (row.get("customer_email") or "").strip() or None
            customer_phone = (row.get("customer_phone") or "").strip() or None
            if not all([street, house_no, zip_code, city]):
                skipped += 1
                continue
            lat_value = (row.get("latitude") or row.get("lat") or "").strip()
            lon_value = (row.get("longitude") or row.get("lng") or "").strip()
            manual_coords: tuple[float, float] | None = None
            if lat_value or lon_value:
                try:
                    manual_coords = (float(lat_value), float(lon_value))
                except ValueError:
                    invalid_coords += 1
                    skipped += 1
                    continue

            address = models.Address(
                street=street,
                house_no=house_no,
                zip=zip_code,
                city=city,
                customer_name=customer_name,
                customer_email=customer_email,
                customer_phone=customer_phone,
            )
            if manual_coords:
                address.latitude = manual_coords[0]
                address.longitude = manual_coords[1]
            else:
                if geocode:
                    coords = geocode_address(street, house_no, zip_code, city)
                    if coords:
                        address.latitude = coords[0]
                        address.longitude = coords[1]
                    else:
                        missing_coords += 1
                    time.sleep(0.3)
                else:
                    missing_coords += 1
            db.add(address)
            created += 1
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        flash(request, "Der opstod en fejl under import", "error")
        return RedirectResponse("/admin/addresses", status_code=303)

    message = f"Importerede {created} adresser, {skipped} sprunget over"
    if invalid_coords:
        message += f". {invalid_coords} rækker havde ugyldige koordinater"
    if missing_coords:
        message += f". {missing_coords} adresser mangler koordinater"
    flash(request, message, "success")
    return RedirectResponse("/admin/addresses", status_code=303)
