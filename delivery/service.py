import json
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from .domain import BEFORE_PICKUP, OPEN, VEHICLES, Rejected, Status, eligible

CARD_FIELDS = (
    "pickup_area", "drop_area", "boxes", "size", "vehicle",
    "distance_m", "eta_seconds", "price_agorot",
)
ADDRESS_FIELDS = ("pickup_name", "pickup_address", "drop_name", "drop_address")
TEXT_FIELDS = ("pickup_area", "drop_area", "size", *ADDRESS_FIELDS)
DETAIL_FIELDS = (*CARD_FIELDS, *ADDRESS_FIELDS)
OPTIONAL_FIELDS = ("vehicles", "prep_minutes", "ready_at")


def confirmed_details(fields):
    if not isinstance(fields, dict) or not set(DETAIL_FIELDS) <= set(fields) <= set((*DETAIL_FIELDS, *OPTIONAL_FIELDS)):
        raise Rejected("invalid_details")
    cleaned = fields.copy()
    for key in TEXT_FIELDS:
        value = fields[key]
        if not isinstance(value, str) or not value.strip():
            raise Rejected("invalid_details")
        cleaned[key] = value.strip()
    if fields["vehicle"] not in VEHICLES:
        raise Rejected("invalid_vehicle")
    if "vehicles" in fields:
        vehicles = fields["vehicles"]
        if not isinstance(vehicles, list) or not vehicles or any(v not in VEHICLES for v in vehicles):
            raise Rejected("invalid_vehicle")
        cleaned["vehicles"] = [v for v in VEHICLES if v in vehicles]
        cleaned["vehicle"] = cleaned["vehicles"][0]
    if "prep_minutes" in fields:
        minutes = fields["prep_minutes"]
        if type(minutes) is not int or not 0 <= minutes <= 1440:
            raise Rejected("invalid_details")
    if "ready_at" in fields:
        raise Rejected("invalid_details")
    for key in ("boxes", "distance_m", "eta_seconds", "price_agorot"):
        if key in ("distance_m", "eta_seconds") and fields[key] is None:
            continue
        minimum = 1 if key == "boxes" else 0
        if type(fields[key]) is not int or fields[key] < minimum:
            raise Rejected("invalid_details")
    return cleaned


class DeliveryService:
    """File-backed application service. Call only from trusted server code."""

    def __init__(self, database, clock=None):
        self.database = database
        self.clock = clock or (lambda: datetime.now(UTC))
        if database == "postgres":
            from .postgres import initialize_schema
            initialize_schema()
        with self._connection() as connection:
            connection.executescript(Path(__file__).with_name("schema.sql").read_text())

    @contextmanager
    def _connection(self):
        if self.database == "postgres":
            from .postgres import connect
            with connect() as connection:
                yield connection
            return
        connection = sqlite3.connect(self.database, timeout=10)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            yield connection
        finally:
            connection.close()

    @contextmanager
    def _write(self):
        with self._connection() as connection, connection:
            # Acquire the write lock before reading state. Every worker uses
            # a separate connection and commits state and history together.
            connection.execute("BEGIN IMMEDIATE")
            now = self.clock().astimezone(UTC)
            yield connection, now

    def add_business(self, business):
        with self._write() as (db, _):
            db.execute("INSERT INTO businesses VALUES (?)", (business,))

    def add_admin(self, admin):
        with self._write() as (db, _):
            db.execute("INSERT INTO admins VALUES (?)", (admin,))

    def add_courier(self, courier, vehicle, active=False):
        with self._write() as (db, _):
            db.execute("INSERT INTO couriers VALUES (?, ?, ?)", (courier, vehicle, active))

    def create_draft(self, business, details=None):
        if details is not None and (
            not isinstance(details, dict) or set(details) - set(DETAIL_FIELDS)
        ):
            raise Rejected("invalid_details")
        with self._write() as (db, now):
            if not db.execute("SELECT 1 FROM businesses WHERE id = ?", (business,)).fetchone():
                raise Rejected("forbidden")
            delivery = uuid4().hex
            db.execute(
                """INSERT INTO deliveries (id, business_id, status, updated_at, details)
                   VALUES (?, ?, ?, ?, ?)""",
                (delivery, business, Status.DRAFT, now.isoformat(), json.dumps(details or {})),
            )
            self._event(db, delivery, 0, "create", Status.DRAFT, "business", business, now)
            return delivery

    def create_and_publish(self, business, details):
        details = confirmed_details(details)
        with self._write() as (db, now):
            if not db.execute("SELECT 1 FROM businesses WHERE id = ?", (business,)).fetchone():
                raise Rejected("forbidden")
            delivery = uuid4().hex
            db.execute(
                """INSERT INTO deliveries (id, business_id, status, updated_at, details)
                   VALUES (?, ?, ?, ?, ?)""",
                (delivery, business, Status.DRAFT, now.isoformat(), "{}"),
            )
            self._event(db, delivery, 0, "create", Status.DRAFT, "business", business, now)
            row = self._get(db, delivery, business=business)
            self._publish_row(db, row, now, business, details, 600)
            return delivery

    def publish(self, delivery, business, details, ttl_seconds):
        if type(ttl_seconds) is not int or not 1 <= ttl_seconds <= 86400:
            raise Rejected("invalid_claim_window")
        details = confirmed_details(details)
        with self._write() as (db, now):
            row = self._get(db, delivery, business=business)
            self._require(row, (Status.DRAFT,))
            return self._publish_row(db, row, now, business, details, ttl_seconds)

    def _publish_row(self, db, row, now, business, details, ttl_seconds):
        deadline = now + timedelta(seconds=ttl_seconds)
        if "prep_minutes" in details:
            details = {**details, "ready_at": (now + timedelta(minutes=details["prep_minutes"])).isoformat()}
        return self._transition(
            db, row, now, Status.PUBLISHED, "publish", "business", business,
            details=json.dumps(details), claim_deadline=deadline.isoformat(timespec="microseconds"),
        )

    def claim(self, delivery, courier, revision):
        with self._write() as (db, now):
            profile = self._active_courier(db, courier)
            row = self._get(db, delivery)
            if row["courier_id"] is not None:
                raise Rejected("already_claimed")
            self._require(row, (Status.PUBLISHED,), revision)
            if datetime.fromisoformat(row["claim_deadline"]) <= now:
                raise Rejected("claim_expired")
            details = json.loads(row["details"])
            registered = {item["vehicle"] for item in db.execute(
                "SELECT vehicle FROM courier_vehicles WHERE courier_id = ?", (courier,)
            )} or {profile["vehicle"]}
            matches = (bool(registered.intersection(details["vehicles"])) if "vehicles" in details
                       else any(eligible(vehicle, details["vehicle"]) for vehicle in registered))
            if not matches:
                raise Rejected("vehicle_ineligible")
            return self._transition(
                db, row, now, Status.CLAIMED, "claim", "courier", courier,
                courier_id=courier,
            )

    def acknowledge(self, delivery, business, revision):
        with self._write() as (db, now):
            row = self._get(db, delivery, business=business)
            self._require(row, (Status.CLAIMED,), revision)
            return self._transition(
                db, row, now, Status.EN_ROUTE, "acknowledge", "business", business,
            )

    def release(self, delivery, courier, revision, ttl_seconds):
        if type(ttl_seconds) is not int or not 1 <= ttl_seconds <= 86400:
            raise Rejected("invalid_claim_window")
        with self._write() as (db, now):
            row = self._assignment(db, delivery, courier)
            self._require(row, BEFORE_PICKUP, revision)
            deadline = now + timedelta(seconds=ttl_seconds)
            return self._transition(
                db, row, now, Status.PUBLISHED, "release", "courier", courier,
                courier_id=None, claim_deadline=deadline.isoformat(timespec="microseconds"),
            )

    def arrive(self, delivery, courier, revision):
        return self._advance(delivery, courier, revision, Status.EN_ROUTE, Status.ARRIVED, "arrive")

    def pick_up(self, delivery, courier, revision):
        return self._advance(
            delivery, courier, revision, Status.ARRIVED, Status.IN_TRANSIT, "pick_up",
        )

    def deliver(self, delivery, courier, revision, kind, photo=None):
        valid_handoff = kind == "handed" and photo is None
        valid_photo = kind == "photo" and isinstance(photo, bytes) and 0 < len(photo) <= 5_242_880
        if not (valid_handoff or valid_photo):
            raise Rejected("invalid_proof")
        return self._advance(
            delivery, courier, revision, Status.IN_TRANSIT, Status.DELIVERED, "deliver",
            proof_kind=kind, proof_photo=photo,
        )

    def flag_exception(self, delivery, admin, revision, reason):
        """Trusted management adapter supplies an authenticated admin identity."""
        if reason not in ("cancelled", "delay"):
            raise Rejected("invalid_reason")
        with self._write() as (db, now):
            row = self._get(db, delivery)
            if not db.execute("SELECT 1 FROM admins WHERE id = ?", (admin,)).fetchone():
                raise Rejected("forbidden")
            self._require(row, (Status.DRAFT, *OPEN), revision)
            return self._transition(
                db, row, now, Status.EXCEPTION, "flag_exception", "admin", admin, reason=reason,
            )

    def expire_unclaimed(self):
        with self._write() as (db, now):
            rows = db.execute(
                """SELECT * FROM deliveries WHERE status = ? AND claim_deadline <= ?""",
                (Status.PUBLISHED, now.isoformat(timespec="microseconds")),
            ).fetchall()
            for row in rows:
                self._transition(
                    db, row, now, Status.UNCLAIMED, "expire", "system", None,
                    reason="claim_timeout",
                )
            return len(rows)

    def public_card(self, delivery):
        with self._connection() as db:
            row = self._get(db, delivery)
            self._require(row, (Status.PUBLISHED,))
            details = json.loads(row["details"])
            return {"id": delivery, "revision": row["revision"],
                    **{key: details[key] for key in (*CARD_FIELDS, "vehicles", "ready_at") if key in details}}

    def courier_details(self, delivery, courier):
        with self._connection() as db, db:
            db.execute("BEGIN")
            row = self._assignment(db, delivery, courier)
            self._require(row, (*BEFORE_PICKUP, Status.IN_TRANSIT))
            return {**self._view(row), **json.loads(row["details"])}

    def business_status(self, delivery, business):
        with self._connection() as db:
            row = self._get(db, delivery, business=business)
            return self._view(row)

    def _advance(self, delivery, courier, revision, previous, target, action, **updates):
        with self._write() as (db, now):
            row = self._assignment(db, delivery, courier)
            self._require(row, (previous,), revision)
            return self._transition(db, row, now, target, action, "courier", courier, **updates)

    @staticmethod
    def _view(row):
        return {key: row[key] for key in ("id", "status", "revision", "updated_at", "proof_kind")}

    @staticmethod
    def _get(db, delivery, *, business=...):
        row = db.execute("SELECT * FROM deliveries WHERE id = ?", (delivery,)).fetchone()
        if row is None or (business is not ... and row["business_id"] != business):
            raise Rejected("not_found")
        return row

    @staticmethod
    def _active_courier(db, courier):
        row = db.execute("""SELECT * FROM couriers WHERE id = ? AND active = 1
            AND NOT EXISTS (SELECT 1 FROM courier_access WHERE courier_id = couriers.id AND state = 'revoked')""", (courier,)).fetchone()
        if row is None:
            raise Rejected("forbidden")
        return row

    def _assignment(self, db, delivery, courier):
        self._active_courier(db, courier)
        row = self._get(db, delivery)
        if row["courier_id"] != courier:
            raise Rejected("forbidden")
        return row

    @staticmethod
    def _require(row, statuses, revision=...):
        if row["status"] not in statuses:
            raise Rejected("invalid_status")
        if revision is not ... and (type(revision) is not int or row["revision"] != revision):
            raise Rejected("stale_revision")

    def _transition(self, db, row, now, target, action, role, actor, reason=None, **updates):
        revision = row["revision"] + 1
        db.execute(
            """UPDATE deliveries SET status = ?, revision = ?, updated_at = ?,
               courier_id = ?, details = ?, claim_deadline = ?, proof_kind = ?, proof_photo = ?
               WHERE id = ?""",
            (target, revision, now.isoformat(), updates.get("courier_id", row["courier_id"]),
             updates.get("details", row["details"]), updates.get("claim_deadline"),
             updates.get("proof_kind"), updates.get("proof_photo"), row["id"]),
        )
        self._event(db, row["id"], revision, action, target, role, actor, now, reason)
        return revision

    @staticmethod
    def _event(db, delivery, revision, action, status, role, actor, now, reason=None):
        db.execute(
            """INSERT INTO events (delivery_id, revision, action, status, actor_role,
               actor_id, occurred_at, reason) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (delivery, revision, action, status, role, actor, now.isoformat(), reason),
        )
