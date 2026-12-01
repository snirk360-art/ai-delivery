from .domain import Rejected


def access_allowed(service, user, configured):
    with service._connection() as db:
        row = db.execute("SELECT state FROM courier_access WHERE courier_id = ?", (str(user),)).fetchone()
    return row["state"] == "approved" if row else user in configured


def request_access(service, user):
    with service._write() as (db, now):
        db.execute("""INSERT INTO courier_access VALUES (?, 'pending', ?)
                   ON CONFLICT(courier_id) DO NOTHING""", (str(user), now.isoformat()))


def update_access(service, user, state):
    if not user.isascii() or not user.isdecimal() or len(user) > 19 or state not in ("approved", "revoked"):
        raise Rejected("invalid_courier")
    with service._write() as (db, now):
        existing = db.execute("SELECT state FROM courier_access WHERE courier_id = ?", (user,)).fetchone()
        registered = db.execute("SELECT id FROM couriers WHERE id = ?", (user,)).fetchone()
        if not existing and not registered:
            raise Rejected("invalid_courier")
        db.execute("""INSERT INTO courier_access VALUES (?, ?, ?)
                   ON CONFLICT(courier_id) DO UPDATE SET state=excluded.state, updated_at=excluded.updated_at""",
                   (user, state, now.isoformat()))


def applications(service):
    with service._connection() as db:
        return db.execute("""
            SELECT a.courier_id, a.state FROM courier_access a
            UNION ALL
            SELECT id, 'approved' FROM couriers WHERE active=1
              AND NOT EXISTS (SELECT 1 FROM courier_access WHERE courier_id=couriers.id)
            ORDER BY state DESC, courier_id LIMIT 200
        """).fetchall()
