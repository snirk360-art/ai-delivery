PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS businesses (
    id TEXT PRIMARY KEY NOT NULL CHECK (length(trim(id)) > 0)
);

CREATE TABLE IF NOT EXISTS admins (
    id TEXT PRIMARY KEY NOT NULL CHECK (length(trim(id)) > 0)
);

CREATE TABLE IF NOT EXISTS couriers (
    id TEXT PRIMARY KEY NOT NULL CHECK (length(trim(id)) > 0),
    vehicle TEXT NOT NULL CHECK (vehicle IN ('bike', 'scooter', 'car')),
    active INTEGER NOT NULL CHECK (active IN (0, 1))
);

CREATE TABLE IF NOT EXISTS deliveries (
    id TEXT PRIMARY KEY NOT NULL,
    business_id TEXT NOT NULL REFERENCES businesses,
    courier_id TEXT REFERENCES couriers,
    status TEXT NOT NULL CHECK (status IN (
        'DRAFT_PENDING_CONFIRM', 'PUBLISHED_TO_GROUP', 'CLAIMED_PENDING_BUSINESS_ACK',
        'EN_ROUTE_PICKUP', 'ARRIVED_PICKUP', 'IN_TRANSIT_TO_DROP', 'DELIVERED',
        'EXCEPTION', 'UNCLAIMED'
    )),
    revision INTEGER NOT NULL DEFAULT 0 CHECK (revision >= 0),
    updated_at TEXT NOT NULL,
    claim_deadline TEXT,
    details TEXT NOT NULL CHECK (json_valid(details)),
    proof_kind TEXT CHECK (proof_kind IN ('photo', 'handed')),
    proof_photo BLOB,
    CHECK (
        status NOT IN ('CLAIMED_PENDING_BUSINESS_ACK', 'EN_ROUTE_PICKUP',
            'ARRIVED_PICKUP', 'IN_TRANSIT_TO_DROP', 'DELIVERED')
        OR courier_id IS NOT NULL
    ),
    CHECK (
        status NOT IN ('DRAFT_PENDING_CONFIRM', 'PUBLISHED_TO_GROUP', 'UNCLAIMED')
        OR courier_id IS NULL
    ),
    CHECK ((status = 'PUBLISHED_TO_GROUP') = (claim_deadline IS NOT NULL)),
    CHECK (
        (status <> 'DELIVERED' AND proof_kind IS NULL AND proof_photo IS NULL)
        OR (status = 'DELIVERED' AND proof_kind IS NOT NULL AND (
            (proof_kind = 'handed' AND proof_photo IS NULL)
            OR (proof_kind = 'photo' AND proof_photo IS NOT NULL
                AND length(proof_photo) BETWEEN 1 AND 5242880)
        ))
    )
);

CREATE TABLE IF NOT EXISTS events (
    sequence INTEGER PRIMARY KEY,
    delivery_id TEXT NOT NULL REFERENCES deliveries,
    revision INTEGER NOT NULL,
    action TEXT NOT NULL,
    status TEXT NOT NULL,
    actor_role TEXT NOT NULL,
    actor_id TEXT,
    occurred_at TEXT NOT NULL,
    reason TEXT,
    UNIQUE (delivery_id, revision)
);

CREATE INDEX IF NOT EXISTS claim_deadlines ON deliveries (claim_deadline)
WHERE status = 'PUBLISHED_TO_GROUP';

CREATE TABLE IF NOT EXISTS courier_access (
    courier_id TEXT PRIMARY KEY,
    state TEXT NOT NULL CHECK (state IN ('pending', 'approved', 'revoked')),
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS courier_vehicles (
    courier_id TEXT NOT NULL REFERENCES couriers(id),
    vehicle TEXT NOT NULL CHECK (vehicle IN ('bike', 'scooter', 'car')),
    PRIMARY KEY (courier_id, vehicle)
);
