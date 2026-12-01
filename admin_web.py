import json
from collections import Counter
from datetime import UTC, date, datetime, time, timedelta
from html import escape
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from delivery.domain import OPEN, Status

ZONE = ZoneInfo("Asia/Jerusalem")


def admin_content(service, labels, nonce, day=None):
    day = date.fromisoformat(day) if day else datetime.now(ZONE).date()
    start = datetime.combine(day, time.min, ZONE).astimezone(UTC).isoformat()
    end = datetime.combine(day + timedelta(days=1), time.min, ZONE).astimezone(UTC).isoformat()
    with service._connection() as db:
        rows = db.execute("""
            SELECT d.id, d.business_id, d.courier_id, d.status, d.revision,
                   d.updated_at, d.details, d.proof_kind, EXISTS(
                SELECT 1 FROM events e WHERE e.delivery_id = d.id
                    AND e.action = 'publish' AND e.occurred_at >= ? AND e.occurred_at < ?
            ) AS ordered_today
            FROM deliveries d WHERE d.status <> ? ORDER BY d.updated_at DESC
        """, (start, end, Status.DRAFT)).fetchall()
    completed = [row for row in rows if row["status"] == Status.DELIVERED
                 and start <= row["updated_at"] < end]
    businesses = Counter(row["business_id"] for row in rows if row["ordered_today"])
    couriers = Counter(row["courier_id"] for row in completed)
    proofs = Counter(row["proof_kind"] for row in completed)
    total = sum(json.loads(row["details"])["price_agorot"] for row in completed)

    def counts(values):
        return ", ".join(f"{escape(str(key))} ({count})" for key, count in values.items()) or "אין"

    cards = []
    for row in rows:
        current = start <= row["updated_at"] < end
        show_live = row["status"] in (*OPEN, Status.EXCEPTION, Status.UNCLAIMED)
        if not current and not show_live:
            continue
        details = json.loads(row["details"])
        pickup = escape(details.get("pickup_area", ""))
        drop = escape(details.get("drop_area", ""))
        status = labels[row["status"]]
        delivery = row["id"]
        stamp = datetime.fromisoformat(row["updated_at"]).astimezone(ZONE)
        courier = escape(row["courier_id"] or "טרם שויך")
        proof = ""
        if row["proof_kind"] == "photo":
            proof = f'<a href="/proof/{delivery}">פתח צילום מסירה</a>'
        elif row["proof_kind"] == "handed":
            proof = "נמסר ביד"
        maps = " · ".join(
            f'<a rel="noreferrer" href="https://www.google.com/maps/search/?{escape(urlencode({"api": 1, "query": details[f"{prefix}_address"]}))}">{label}</a>'
            for prefix, label in (("pickup", "מפת איסוף"), ("drop", "מפת יעד"))
            if details.get(f"{prefix}_address")
        )
        action = ""
        if row["status"] in OPEN:
            action = f"""<form method="post" action="/exception">
            <input type="hidden" name="nonce" value="{nonce}">
            <input type="hidden" name="id" value="{delivery}">
            <input type="hidden" name="revision" value="{row['revision']}">
            <select name="reason"><option value="delay">עיכוב חריג</option>
            <option value="cancelled">ביטול</option></select><button>סמן חריגה</button></form>"""
        cards.append(f"""<article><b>{pickup} ← {drop}</b>
            <p>{status} · {stamp:%d/%m %H:%M}</p>
            <p>עסק: {escape(row['business_id'])} · שליח: {courier}</p>
            <p>{maps} {proof}</p>{action}</article>""")
    return f"""<section><form method="get"><label>תאריך סיכום
    <input type="date" name="day" value="{day.isoformat()}"></label><button>הצג</button></form>
    <p>הוזמנו: {sum(businesses.values())} · נמסרו: {len(completed)} · שווי מסירות: ₪{total / 100:,.2f}</p>
    <p>עסקים: {counts(businesses)}</p><p>שליחים: {counts(couriers)}</p>
    <p>מסירה ביד: {proofs['handed']} · צילום: {proofs['photo']}</p></section>
    <section><h2>פעילות וחריגות</h2>{''.join(cards) or '<p>אין משלוחים להצגה.</p>'}</section>"""


def courier_content(service, nonce):
    from delivery.couriers import applications

    titles = {"pending": "ממתין לאישור", "approved": "מורשה", "revoked": "גישה בוטלה"}
    rows = []
    for row in applications(service):
        courier = escape(row["courier_id"])
        state = row["state"]
        target = "revoked" if state == "approved" else "approved"
        action = "בטל גישה" if target == "revoked" else "אשר שליח"
        rows.append(f"""<article><b>{courier}</b> · {titles[state]}
            <form method="post" action="/courier-access">
              <input type="hidden" name="nonce" value="{nonce}">
              <input type="hidden" name="courier_id" value="{courier}">
              <input type="hidden" name="state" value="{target}">
              <button>{action}</button>
            </form></article>""")
    return "<section><h2>שליחים ואישורי הצטרפות</h2>" + ("".join(rows) or "<p>אין בקשות להצטרפות.</p>") + "</section>"
