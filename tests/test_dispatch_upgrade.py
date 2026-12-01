import json
import os
import tempfile
import unittest
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from business_routes import estimate
from delivery.couriers import access_allowed, request_access, update_access
from delivery.domain import Rejected
from delivery.service import DeliveryService
from telegram_delivery.store import BotStore


class DispatchUpgradeTests(unittest.TestCase):
    def test_approval_vehicle_match_and_ready_time(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "test.sqlite"
            clock = lambda: datetime(2026, 12, 1, 12, tzinfo=UTC)
            service = DeliveryService(database, clock)
            store = BotStore(service)
            service.add_business("shop")
            request_access(service, 123)
            self.assertFalse(access_allowed(service, 123, set()))
            update_access(service, "123", "approved")
            store.register(123, ["car", "bike"], "signed")
            service.add_courier("456", "car", True)
            data = json.loads(Path("example-delivery.json").read_text(encoding="utf-8-sig"))
            data.update(vehicles=["bike", "scooter"], prep_minutes=20, distance_m=None, eta_seconds=None)
            job = service.create_and_publish("shop", data)
            card = service.public_card(job)
            self.assertEqual(card["ready_at"], "2026-12-01T12:20:00+00:00")
            self.assertIsNone(card["distance_m"])
            self.assertNotIn("drop_address", card)
            with self.assertRaisesRegex(Rejected, "vehicle_ineligible"):
                service.claim(job, "456", 1)
            self.assertEqual(service.claim(job, "123", 1), 2)
            reopened = DeliveryService(database, clock)
            self.assertTrue(access_allowed(reopened, 123, set()))
            update_access(reopened, "123", "revoked")
            self.assertFalse(access_allowed(reopened, 123, {123}))
            with self.assertRaisesRegex(Rejected, "forbidden"):
                reopened.courier_details(job, "123")

    def test_free_route_provider_geocodes_and_returns_distance(self):
        payloads = [
            {"features": [{"properties": {"layer": "address"}, "geometry": {"coordinates": [34.8, 32.1]}}]},
            {"features": [{"properties": {"layer": "address"}, "geometry": {"coordinates": [34.9, 32.2]}}]},
            {"routes": [{"summary": {"distance": 4350, "duration": 601}}]},
        ]
        with patch.dict(os.environ, {"OPENROUTESERVICE_API_KEY": "test-key"}), patch(
            "business_routes.urlopen", side_effect=[BytesIO(json.dumps(item).encode()) for item in payloads]
        ) as mocked:
            result = estimate({
                "pickup_area": "רמת גן", "drop_area": "גבעתיים",
                "pickup_address": "הבונים 1", "drop_address": "ויצמן 3", "vehicles": ["bike"],
            }, {"רמת גן", "גבעתיים"})
        self.assertEqual(result, {"distance_m": 4350, "eta_minutes": 11, "mode": "BICYCLE"})
        self.assertIn("/cycling-regular", mocked.call_args.args[0].full_url)
