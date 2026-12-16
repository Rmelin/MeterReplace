from dataclasses import dataclass

from sqlalchemy import case, false, func, select, update
from sqlalchemy.orm import Session

from app.models import (
    Address,
    Appointment,
    AppointmentStatus,
    InventoryMovementType,
    StockMovement,
)

RESERVED = (AppointmentStatus.SCHEDULED, AppointmentStatus.INFORMED)
USED = (AppointmentStatus.COMPLETED, AppointmentStatus.CLOSED)
BALANCE_TYPES = (InventoryMovementType.PURCHASE, InventoryMovementType.ADJUST)


@dataclass(frozen=True)
class Inventory:
    purchased: int
    adjustments: int
    addresses: int
    used: int
    reserved: int

    @property
    def physical(self) -> int:
        return self.purchased + self.adjustments - self.used

    @property
    def available(self) -> int:
        return self.physical - self.reserved

    @property
    def unplanned(self) -> int:
        return self.addresses - self.used - self.reserved

    @property
    def projected(self) -> int:
        return self.available - self.unplanned


def inventory(db: Session) -> Inventory:
    # One project meter per address. A completed change takes precedence
    # over any duplicate plans still present in historical data.
    state = (
        select(
            func.max(
                case(
                    (Address.register_closed.is_(True), 2),
                    (Appointment.status.in_(USED), 2),
                    (Appointment.status.in_(RESERVED), 1),
                    else_=0,
                )
            ).label("state")
        )
        .select_from(Address)
        .outerjoin(
            Appointment,
            (Appointment.address_id == Address.id)
            & Appointment.is_manual_task.is_(False),
        )
        .group_by(Address.id)
        .subquery()
    )

    def total(kind: InventoryMovementType):
        return (
            select(func.coalesce(func.sum(StockMovement.quantity), 0))
            .where(StockMovement.movement_type == kind)
            .scalar_subquery()
        )

    row = db.execute(
        select(
            total(InventoryMovementType.PURCHASE),
            total(InventoryMovementType.ADJUST),
            func.count(state.c.state),
            func.count().filter(state.c.state == 2),
            func.count().filter(state.c.state == 1),
        )
    ).one()
    return Inventory(*row)


def lock_inventory(db: Session) -> None:
    # SQLite obtains its writer lock even for an empty UPDATE. Hold it
    # from the capacity check through the caller's commit or rollback.
    db.flush()
    db.execute(
        update(StockMovement).where(false()).values(quantity=StockMovement.quantity)
    )


def meter_accounted_for(db: Session, address_id: int) -> bool:
    if db.scalar(select(Address.register_closed).where(Address.id == address_id)):
        return True
    existing = db.scalar(
        select(Appointment.id)
        .where(
            Appointment.address_id == address_id,
            Appointment.is_manual_task.is_(False),
            Appointment.status.in_(RESERVED + USED),
        )
        .limit(1)
    )
    return existing is not None


def meter_available(db: Session, address_id: int) -> bool:
    """An existing reservation or change needs no additional free meter."""
    lock_inventory(db)
    return meter_accounted_for(db, address_id) or inventory(db).available > 0
