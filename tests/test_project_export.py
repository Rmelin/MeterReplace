import csv
import io
import unittest
from datetime import date, datetime

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app import models
from app.db import Base
from app.routes.admin_completed_import import export_project


class ProjectExportTests(unittest.TestCase):
    def test_project_includes_unfinished_and_register_only_addresses(self):
        engine = create_engine("sqlite:///:memory:")
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        with Session(engine) as db:
            admin = models.User(username="admin", password_hash="x", role=models.UserRole.ADMIN)
            addresses = [
                models.Address(street="Øvej", house_no=str(n), zip="4000", city="Roskilde")
                for n in range(1, 4)
            ]
            changed, closed, pending = addresses
            changed.buffer_flag = True
            changed.buffer_note = "Ved hækken; mod øst"
            changed.customer_phone = "+45 12345678"
            closed.register_closed = True
            closed.new_meter_no = "00012"
            pending.customer_name = "=1+2"
            db.add_all([admin, *addresses])
            db.flush()
            db.add(models.ResidentResponse(
                address_id=closed.id, response_type="combined", meter_pit_answer="no",
            ))
            for day in (5, 2):
                db.add(models.Appointment(
                    address_id=changed.id, contractor_id=admin.id,
                    starts_at=datetime(2026, 1, 1, 8), ends_at=datetime(2026, 1, 1, 9),
                    actual_changed_on=date(2026, 1, day), new_meter_no=f"M{day}",
                    status=models.AppointmentStatus.COMPLETED,
                ))
            db.commit()
            response = export_project(db, admin)
        text = response.body.decode("utf-8-sig")
        rows = list(csv.DictReader(io.StringIO(text), delimiter=";"))
        self.assertEqual([r["Status"] for r in rows], ["Skiftet", "Afsluttet", "Ikke skiftet"])
        self.assertEqual([r["Målerbrønd"] for r in rows], ["Ja", "Nej", "Ikke oplyst"])
        self.assertEqual([r["Nyt målernummer"] for r in rows], ["M5", "00012", ""])
        self.assertEqual(rows[0]["Skiftedato"], "2026-01-05")
        self.assertEqual(rows[0]["Placering af målerbrønd"], "Ved hækken; mod øst")
        self.assertEqual(rows[0]["Telefon"], "+45 12345678")
        self.assertEqual(rows[2]["Navn"], "'=1+2")
