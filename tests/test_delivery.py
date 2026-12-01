import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier

from delivery.domain import Rejected, Status
from delivery.service import CARD_FIELDS, DeliveryService

DETAILS = {
    "pickup_area": "Ramat Gan", "drop_area": "Givatayim",
    "pickup_name": "Private Shop", "drop_name": "Private Customer",
    "pickup_address": "Private Pickup Address", "drop_address": "Private Drop Address",
    "boxes": 2, "size": "medium", "vehicle": "scooter",
    "distance_m": 3500, "eta_seconds": 600, "price_agorot": 4000,
}


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "delivery.sqlite"
        self.now = datetime(2026, 12, 1, tzinfo=UTC)
        self.service = DeliveryService(self.path, lambda: self.now)
        for business in ("shop", "other"):
            self.service.add_business(business)
        for courier, vehicle, active in (
            ("a", "scooter", True), ("b", "car", True),
            ("bike", "bike", True), ("inactive", "car", False),
        ):
            self.service.add_courier(courier, vehicle, active)
        self.service.add_admin("admin")
        self.delivery = self.service.create_draft("shop")

    def publish(self):
        return self.service.publish(self.delivery, "shop", DETAILS, 60)

    def start_trip(self):
        claimed = self.service.claim(self.delivery, "a", self.publish())
        en_route = self.service.acknowledge(self.delivery, "shop", claimed)
        arrived = self.service.arrive(self.delivery, "a", en_route)
        return self.service.pick_up(self.delivery, "a", arrived)

    def test_atomic_claim_with_competing_connections(self):
        published = self.publish()
        contenders = [f"courier-{index}" for index in range(16)]
        for courier in contenders:
            self.service.add_courier(courier, "car", True)
        gate = Barrier(len(contenders), timeout=10)

        def claim(courier):
            gate.wait()
            try:
                return courier, self.service.claim(self.delivery, courier, published)
            except Rejected as error:
                return courier, str(error)

        with ThreadPoolExecutor(max_workers=len(contenders)) as pool:
            results = dict(pool.map(claim, contenders))
        winners = [courier for courier, result in results.items() if result == 2]
        self.assertEqual(len(winners), 1)
        self.assertEqual(list(results.values()).count("already_claimed"), 15)
        with closing(sqlite3.connect(self.path)) as db, db:
            self.assertEqual(db.execute(
                "SELECT courier_id FROM deliveries WHERE id = ?", (self.delivery,),
            ).fetchone(), (winners[0],))
            self.assertEqual(db.execute(
                "SELECT count(*) FROM events WHERE action = 'claim'",
            ).fetchone(), (1,))

    def test_views_and_business_isolation(self):
        published = self.publish()
        card = self.service.public_card(self.delivery)
        self.assertEqual(set(card), {"id", "revision", *CARD_FIELDS})
        with self.assertRaisesRegex(Rejected, "forbidden"):
            self.service.courier_details(self.delivery, "a")
        self.service.claim(self.delivery, "a", published)
        self.assertEqual(self.service.courier_details(self.delivery, "a")["drop_address"],
                         DETAILS["drop_address"])
        with self.assertRaisesRegex(Rejected, "forbidden"):
            self.service.courier_details(self.delivery, "b")
        with self.assertRaisesRegex(Rejected, "not_found"):
            self.service.business_status(self.delivery, "other")
        self.assertNotIn("courier_id", self.service.business_status(self.delivery, "shop"))

    def test_release_new_revision_and_owner(self):
        first_card = self.publish()
        first_claim = self.service.claim(self.delivery, "a", first_card)
        with self.assertRaisesRegex(Rejected, "forbidden"):
            self.service.release(self.delivery, "b", first_claim, 60)
        new_card = self.service.release(self.delivery, "a", first_claim, 60)
        with self.assertRaisesRegex(Rejected, "forbidden"):
            self.service.courier_details(self.delivery, "a")
        with self.assertRaisesRegex(Rejected, "stale_revision"):
            self.service.claim(self.delivery, "b", first_card)
        self.service.claim(self.delivery, "b", new_card)

    def test_hand_delivery_requires_pickup_and_cannot_repeat(self):
        revision = self.start_trip()
        with self.assertRaisesRegex(Rejected, "invalid_status"):
            self.service.release(self.delivery, "a", revision, 60)
        with self.assertRaisesRegex(Rejected, "invalid_proof"):
            self.service.deliver(self.delivery, "a", revision, "photo")
        with self.assertRaisesRegex(Rejected, "forbidden"):
            self.service.deliver(self.delivery, "b", revision, "handed")
        self.service.deliver(self.delivery, "a", revision, "handed")
        with self.assertRaisesRegex(Rejected, "invalid_status"):
            self.service.deliver(self.delivery, "a", revision, "handed")
        self.assertEqual(self.service.business_status(self.delivery, "shop")["status"],
                         Status.DELIVERED)

    def test_photo_proof_persists_across_reopen(self):
        revision = self.start_trip()
        photo_fixture = b"verified-image-fixture"
        self.service.deliver(self.delivery, "a", revision, "photo", photo_fixture)
        reopened = DeliveryService(self.path)
        self.assertEqual(reopened.business_status(self.delivery, "shop")["proof_kind"], "photo")
        with closing(sqlite3.connect(self.path)) as db, db:
            self.assertEqual(db.execute("SELECT proof_photo FROM deliveries").fetchone(),
                             (photo_fixture,))

    def test_database_rejects_missing_proof(self):
        self.start_trip()
        with closing(sqlite3.connect(self.path)) as db, db, self.assertRaises(sqlite3.IntegrityError):
            db.execute("UPDATE deliveries SET status = ?", (Status.DELIVERED,))

    def test_expiration_at_deadline_and_repeat_sweep(self):
        published = self.publish()
        self.now += timedelta(seconds=60)
        with self.assertRaisesRegex(Rejected, "claim_expired"):
            self.service.claim(self.delivery, "a", published)
        self.assertEqual(self.service.expire_unclaimed(), 1)
        self.assertEqual(self.service.expire_unclaimed(), 0)
        self.assertEqual(self.service.business_status(self.delivery, "shop")["status"],
                         Status.UNCLAIMED)

    def test_skip_ack_and_status_rejected(self):
        claimed = self.service.claim(self.delivery, "a", self.publish())
        with self.assertRaisesRegex(Rejected, "not_found"):
            self.service.acknowledge(self.delivery, "other", claimed)
        for action in (self.service.arrive, self.service.pick_up):
            with self.assertRaisesRegex(Rejected, "invalid_status"):
                action(self.delivery, "a", claimed)
        with self.assertRaisesRegex(Rejected, "invalid_status"):
            self.service.deliver(self.delivery, "a", claimed, "handed")

    def test_courier_eligibility_and_confirmation(self):
        with self.assertRaisesRegex(Rejected, "invalid_details"):
            self.service.publish(self.delivery, "shop", {**DETAILS, "drop_address": ""}, 60)
        revision = self.publish()
        with self.assertRaisesRegex(Rejected, "vehicle_ineligible"):
            self.service.claim(self.delivery, "bike", revision)
        with self.assertRaisesRegex(Rejected, "forbidden"):
            self.service.claim(self.delivery, "inactive", revision)
        self.service.claim(self.delivery, "a", revision)

    def test_exception_requires_admin_and_is_logged(self):
        published = self.publish()
        with self.assertRaisesRegex(Rejected, "forbidden"):
            self.service.flag_exception(self.delivery, "shop", published, "cancelled")
        self.service.flag_exception(self.delivery, "admin", published, "cancelled")
        with self.assertRaisesRegex(Rejected, "invalid_status"):
            self.service.claim(self.delivery, "a", published)
        with closing(sqlite3.connect(self.path)) as db, db:
            self.assertEqual(db.execute(
                "SELECT status, reason FROM events ORDER BY sequence DESC LIMIT 1",
            ).fetchone(), (Status.EXCEPTION, "cancelled"))

    def test_history_failure_rolls_back_assignment(self):
        published = self.publish()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript("""
                CREATE TRIGGER reject_claim BEFORE INSERT ON events
                WHEN NEW.action = 'claim'
                BEGIN SELECT RAISE(ABORT, 'test rollback'); END;
            """)
        with self.assertRaises(sqlite3.IntegrityError):
            self.service.claim(self.delivery, "a", published)
        self.assertEqual(self.service.public_card(self.delivery)["revision"], published)
        with self.assertRaisesRegex(Rejected, "forbidden"):
            self.service.courier_details(self.delivery, "a")
