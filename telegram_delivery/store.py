class BotStore:
    def __init__(self, service):
        self.service = service
        with service._connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS telegram_consents (
                    user_id INTEGER PRIMARY KEY, vehicle TEXT NOT NULL,
                    declaration TEXT NOT NULL, signed_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS telegram_cards (
                    delivery_id TEXT PRIMARY KEY, message_id INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS telegram_cursor (
                    name TEXT PRIMARY KEY, position INTEGER NOT NULL
                );
            """)

    def register(self, user, vehicle, declaration):
        with self.service._write() as (db, now):
            db.execute("""
                INSERT OR IGNORE INTO telegram_consents VALUES (?, ?, ?, ?)
            """, (user, vehicle, declaration, now.isoformat()))
            db.execute("""
                INSERT OR IGNORE INTO couriers VALUES (?, ?, 1)
            """, (str(user), vehicle))

    def active(self, user):
        with self.service._connection() as db:
            return db.execute("""
                SELECT 1 FROM telegram_consents JOIN couriers
                ON couriers.id = CAST(telegram_consents.user_id AS TEXT)
                WHERE user_id = ? AND active = 1
            """, (user,)).fetchone() is not None

    def assigned(self, user):
        with self.service._connection() as db:
            return db.execute("""
                SELECT id FROM deliveries WHERE courier_id = ?
                AND status IN ('CLAIMED_PENDING_BUSINESS_ACK', 'EN_ROUTE_PICKUP',
                               'ARRIVED_PICKUP', 'IN_TRANSIT_TO_DROP')
            """, (str(user),)).fetchall()

    def position(self, name):
        with self.service._connection() as db:
            row = db.execute("SELECT position FROM telegram_cursor WHERE name = ?", (name,)).fetchone()
            return row[0] if row else 0

    def advance(self, name, position):
        with self.service._write() as (db, _):
            db.execute("""
                INSERT INTO telegram_cursor VALUES (?, ?)
                ON CONFLICT(name) DO UPDATE SET position = max(position, excluded.position)
            """, (name, position))

    def events(self, after):
        with self.service._connection() as db:
            return db.execute("""
                SELECT e.*, d.courier_id, d.revision AS current_revision
                FROM events e JOIN deliveries d ON d.id = e.delivery_id
                WHERE e.sequence > ? ORDER BY e.sequence LIMIT 50
            """, (after,)).fetchall()

    def card_id(self, delivery):
        with self.service._connection() as db:
            row = db.execute("SELECT message_id FROM telegram_cards WHERE delivery_id = ?",
                             (delivery,)).fetchone()
            return row[0] if row else None

    def save_card(self, delivery, message_id):
        with self.service._write() as (db, _):
            db.execute("INSERT OR REPLACE INTO telegram_cards VALUES (?, ?)", (delivery, message_id))
