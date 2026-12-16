import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from tempfile import TemporaryDirectory
from threading import Barrier
from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from starlette.requests import Request
from starlette.templating import Jinja2Templates

from app import models
from app.db import Base
from app.inventory import inventory
from app.models import AppointmentStatus as Status
from app.models import InventoryMovementType as Movement
from app.routes.admin_inventory import count_stock, inventory_dashboard
from app.routes.admin_planning import commit_plan, manual_planning_commit


def request():
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/admin/inventory",
            "headers": [],
            "session": {},
            "app": SimpleNamespace(
                state=SimpleNamespace(
                    templates=Jinja2Templates(directory="app/templates")
                )
            ),
        }
    )


class InventoryTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.engine = create_engine(f"sqlite:///{folder.name}/test.db")
        self.addCleanup(self.engine.dispose)
        Base.metadata.create_all(self.engine)
        self.db = Session(self.engine, autoflush=False, expire_on_commit=False)
        self.addCleanup(self.db.close)
        self.admin = models.User(
            username="admin", password_hash="test", role=models.UserRole.ADMIN
        )
        self.vvs = models.User(
            username="vvs", password_hash="test", role=models.UserRole.VVS
        )
        self.db.add_all([self.admin, self.vvs])
        self.db.flush()
        self.day = date(2030, 4, 8)
        self.db.add(
            models.VvsAvailability(
                user_id=self.vvs.id,
                date=self.day,
                start_time=time(8),
                end_time=time(16),
            )
        )

    def addresses(self, count):
        rows = [
            models.Address(
                street="Testvej", house_no=str(i + 1), zip="1000", city="Testby"
            )
            for i in range(count)
        ]
        self.db.add_all(rows)
        self.db.flush()
        return rows

    def visit(self, address, status):
        start = datetime.combine(self.day, time(8))
        visit = models.Appointment(
            address_id=address.id,
            contractor_id=self.vvs.id,
            starts_at=start,
            ends_at=start + timedelta(minutes=30),
            status=status,
        )
        self.db.add(visit)
        return visit

    def test_110_meters_for_100_addresses_with_revisits_and_legacy_movements(self):
        self.db.add_all(
            [
                models.StockMovement(movement_type=Movement.PURCHASE, quantity=110),
                models.StockMovement(movement_type=Movement.RESERVE, quantity=-120),
                models.StockMovement(movement_type=Movement.RELEASE, quantity=7),
            ]
        )
        addresses = self.addresses(100)
        visits = [self.visit(address, Status.INFORMED) for address in addresses]
        self.db.commit()
        self.assertEqual(inventory(self.db).available, 10)
        for visit in visits[:10]:
            visit.status = Status.NEEDS_RESCHEDULE
        for visit in visits[10:15]:
            visit.status = Status.NOT_HOME
        for visit in visits[15:]:
            visit.status = Status.COMPLETED
        self.db.commit()
        balance = inventory(self.db)
        self.assertEqual(
            (balance.physical, balance.reserved, balance.available), (25, 0, 25)
        )
        self.assertEqual(balance.projected, 10)

        commit_plan(request(), self.day.isoformat(), "", self.db, self.admin)
        self.assertEqual(inventory(self.db).reserved, 15)
        self.assertEqual(self.db.query(models.StockMovement).count(), 3)
        self.db.query(models.Appointment).filter_by(status=Status.SCHEDULED).update(
            {"status": Status.COMPLETED}
        )
        self.visit(addresses[0], Status.CLOSED)
        self.visit(addresses[0], Status.SCHEDULED)
        addresses[1].register_closed = True
        self.db.commit()
        balance = inventory(self.db)
        self.assertEqual(
            (balance.used, balance.reserved, balance.available), (100, 0, 10)
        )
        html = inventory_dashboard(request(), self.db, self.admin).body.decode()
        self.assertIn("Disponibelt til planlægning: 10", html)

    def test_count_reconciles_historical_import_and_rejects_stale_submission(self):
        first, second = self.addresses(2)
        first.register_closed = True
        self.visit(second, Status.SCHEDULED)
        self.db.commit()
        self.assertEqual(inventory(self.db).physical, -1)
        count_stock(request(), 7, -1, "Optælling", self.db, self.admin)
        count_stock(request(), 9, -1, "Gammel visning", self.db, self.admin)
        self.assertEqual(self.db.query(models.StockMovement).one().quantity, 8)
        self.assertEqual(inventory(self.db).available, 6)

    def test_two_planners_cannot_book_the_last_meter_twice(self):
        first, second = self.addresses(2)
        self.db.add(models.StockMovement(movement_type=Movement.PURCHASE, quantity=1))
        self.db.commit()
        ready = Barrier(2, timeout=5)

        def book(address_id, start):
            with Session(self.engine, autoflush=False) as db:
                admin = db.get(models.User, self.admin.id)
                self.assertEqual(inventory(db).available, 1)
                ready.wait()
                manual_planning_commit(
                    request(),
                    self.day.isoformat(),
                    address_id=address_id,
                    contractor_id=self.vvs.id,
                    start_raw=start,
                    notes="",
                    db=db,
                    user=admin,
                )

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(book, [first.id, second.id], ["08:00", "09:00"]))
        self.assertEqual(self.db.query(models.Appointment).count(), 1)
        self.assertEqual(inventory(self.db).available, 0)
