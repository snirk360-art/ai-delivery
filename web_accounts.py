"""Provision and authenticate web accounts against the shared delivery database."""
import argparse
import base64
import binascii
import hashlib
import hmac
import os
import re
import secrets

from delivery.service import DeliveryService

DATABASE = os.environ.get("DELIVERY_DB", "delivery-channel.sqlite")
ITERATIONS = 600_000
SCHEMA = """
CREATE TABLE IF NOT EXISTS web_accounts (
    login TEXT PRIMARY KEY,
    role TEXT NOT NULL CHECK (role IN ('business', 'admin')),
    salt BLOB NOT NULL,
    digest BLOB NOT NULL
);
"""


def digest(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, ITERATIONS)


class Accounts:
    def __init__(self, service):
        self.service = service
        with service._connection() as db:
            db.executescript(SCHEMA)

    def create(self, login, role):
        if not re.fullmatch(r"[a-zA-Z0-9_.-]{2,40}", login) or role not in ("admin", "business"):
            raise ValueError("Use a 2–40 character ASCII login and a valid role.")
        password = secrets.token_urlsafe(24)
        salt = secrets.token_bytes(16)
        table = "businesses" if role == "business" else "admins"
        with self.service._write() as (db, _):
            db.execute(f"INSERT INTO {table} VALUES (?) ON CONFLICT(id) DO NOTHING", (login,))
            db.execute("INSERT INTO web_accounts VALUES (?, ?, ?, ?)",
                       (login, role, salt, digest(password, salt)))
        return password

    def authenticate(self, header):
        if not header.startswith("Basic ") or len(header) > 512:
            return None
        try:
            login, password = base64.b64decode(header[6:], validate=True).decode().split(":", 1)
        except (binascii.Error, UnicodeError, ValueError):
            return None
        with self.service._connection() as db:
            row = db.execute("SELECT * FROM web_accounts WHERE login = ?", (login,)).fetchone()
        salt = row["salt"] if row else bytes(16)
        expected = row["digest"] if row else bytes(32)
        if hmac.compare_digest(digest(password, salt), expected) and row:
            return row["login"], row["role"]
        return None


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Create a protected delivery web account")
    parser.add_argument("role", choices=["admin", "business"])
    parser.add_argument("login")
    args = parser.parse_args()
    print(Accounts(DeliveryService(DATABASE)).create(args.login, args.role))
