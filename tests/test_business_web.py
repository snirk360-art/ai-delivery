import base64
import json
import os
import tempfile
import threading
import unittest
from contextlib import closing
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

with tempfile.TemporaryDirectory() as import_dir:
    with patch.dict(os.environ, {"DELIVERY_DB": str(Path(import_dir) / "initial.sqlite")}):
        import business_web as web

from delivery.service import DeliveryService
from web_accounts import Accounts


class WebTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.service = DeliveryService(Path(directory.name) / "test.sqlite")
        accounts = Accounts(cls.service)
        cls.credentials = {
            name: "Basic " + base64.b64encode(f"{name}:{accounts.create(name, role)}".encode()).decode()
            for name, role in (("first", "business"), ("second", "business"), ("operator", "admin"))
        }
        cls.service.add_courier("100", "car", True)
        server = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
        cls.port = server.server_port
        cls.origin = f"http://127.0.0.1:{cls.port}"
        cls.enterClassContext(patch.multiple(
            web, SERVICE=cls.service, ACCOUNTS=accounts, HOST=f"127.0.0.1:{cls.port}",
            ORIGIN=cls.origin,
        ))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        cls.addClassCleanup(server.server_close)
        cls.addClassCleanup(thread.join, 5)
        cls.addClassCleanup(server.shutdown)

    def request(self, path, who=None, form=None, origin=None, raw=None):
        headers = {}
        if who:
            headers["Authorization"] = self.credentials[who]
        body = None
        if form is not None:
            body = urlencode({"nonce": web.Handler.nonce(who), **form})
            headers.update({"Origin": origin or self.origin,
                            "Content-Type": "application/x-www-form-urlencoded"})
        if raw is not None:
            body = raw
            headers.update({"Origin": origin or self.origin, "Content-Type": "audio/webm",
                            "X-Delivery-Nonce": web.Handler.nonce(who)})
        with closing(HTTPConnection("127.0.0.1", self.port, timeout=5)) as client:
            client.request("GET" if body is None else "POST", path, body, headers)
            response = client.getresponse()
            return response.status, response.read()

    def test_publish_scope_ack_and_admin_only_proof(self):
        self.assertEqual(self.request("/")[0], 401)
        data = {
            "pickup_area": "רמת גן", "drop_area": "גבעתיים", "pickup_name": "Store",
            "pickup_address": "Pickup address", "drop_name": "Client",
            "drop_address": "Drop address", "vehicle": "bike", "size": "קטן",
            "boxes": "1", "distance_m": "100", "eta_minutes": "3", "price_ils": "20.50",
        }
        self.assertEqual(self.request("/publish", "first", data, "https://other.invalid")[0], 403)
        self.assertEqual(self.request("/publish", "operator", data)[0], 403)
        self.assertEqual(self.request("/publish", "first", data)[0], 303)
        with self.service._connection() as db:
            delivery = db.execute("SELECT id FROM deliveries").fetchone()[0]
        revision = self.service.public_card(delivery)["revision"]
        self.assertEqual(self.service.public_card(delivery)["price_agorot"], 2050)
        claimed = self.service.claim(delivery, "100", revision)
        self.assertIn(delivery.encode(), self.request("/deliveries", "first")[1])
        self.assertNotIn(delivery.encode(), self.request("/deliveries", "second")[1])
        self.assertEqual(self.request("/ack", "second", {"id": delivery, "revision": claimed})[0], 400)
        self.assertEqual(self.request("/ack", "first", {"id": delivery, "revision": claimed})[0], 303)
        arrived = self.service.arrive(delivery, "100", claimed + 1)
        picked = self.service.pick_up(delivery, "100", arrived)
        self.service.deliver(delivery, "100", picked, "photo", b"photo-fixture")
        self.assertEqual(self.request("/proof/" + delivery, "first")[0], 404)
        self.assertEqual(self.request("/proof/" + delivery, "operator"), (200, b"photo-fixture"))
        self.assertIn("₪20.50".encode(), self.request("/admin-data", "operator")[1])

    def test_voice_returns_transcript_to_business_without_publishing(self):
        with patch.object(web, "transcribe", return_value=(200, {"text": "ארגז אחד"})):
            code, body = self.request("/transcribe", "first", raw=b"voice")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["text"], "ארגז אחד")
        self.assertEqual(self.request("/transcribe", "operator", raw=b"voice")[0], 403)

    def test_courier_approval_is_admin_only(self):
        from delivery.couriers import access_allowed, request_access
        request_access(self.service, 777)
        data = {"courier_id": 777, "state": "approved"}
        self.assertEqual(self.request("/courier-access", "first", data)[0], 403)
        self.assertEqual(self.request("/courier-access", "operator", data)[0], 303)
        self.assertTrue(access_allowed(self.service, 777, set()))

    def test_browser_login_and_logout(self):
        credentials = base64.b64decode(self.credentials["operator"].split()[1]).decode()
        login, password = credentials.split(":", 1)
        with closing(HTTPConnection("127.0.0.1", self.port, timeout=5)) as client:
            client.request("POST", "/login", urlencode({"login": login, "password": password}),
                           {"Origin": self.origin, "Content-Type": "application/x-www-form-urlencoded"})
            response = client.getresponse()
            self.assertEqual(response.status, 303)
            cookie = response.getheader("Set-Cookie").split(";", 1)[0]
            response.read()
            client.request("GET", "/", headers={"Cookie": cookie})
            response = client.getresponse()
            self.assertIn("ניהול משלוחים".encode(), response.read())
            client.request("POST", "/logout", urlencode({"nonce": web.Handler.nonce(login)}),
                           {"Cookie": cookie, "Origin": self.origin})
            response = client.getresponse()
            self.assertEqual(response.status, 303)
            self.assertIn("Max-Age=0", response.getheader("Set-Cookie"))
            response.read()
