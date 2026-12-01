import os
import secrets

from delivery.service import DeliveryService
from web_accounts import Accounts, digest


def provision():
    configured = [
        (login, role, table, os.environ.get(variable, ""))
        for login, role, table, variable in (
            ("pilot", "business", "businesses", "DELIVERY_PILOT_PASSWORD"),
            ("operator", "admin", "admins", "DELIVERY_OPERATOR_PASSWORD"),
        )
    ]
    if not any(password for _, _, _, password in configured):
        return
    if any(len(password) < 16 for _, _, _, password in configured):
        raise ValueError("Set both delivery account passwords to at least 16 characters.")
    if configured[0][3] == configured[1][3]:
        raise ValueError("Use different passwords for business and admin.")

    service = DeliveryService(os.environ["DELIVERY_DB"])
    Accounts(service)
    with service._write() as (db, _):
        for login, role, table, password in configured:
            salt = secrets.token_bytes(16)
            db.execute(f"INSERT INTO {table} VALUES (?) ON CONFLICT(id) DO NOTHING", (login,))
            db.execute(
                """INSERT INTO web_accounts(login, role, salt, digest)
                   VALUES (?, ?, ?, ?) ON CONFLICT(login) DO UPDATE
                   SET salt=excluded.salt, digest=excluded.digest""",
                (login, role, salt, digest(password, salt)),
            )
