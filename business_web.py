import base64
import hashlib
import time
import hmac
import json
import os
import re
import secrets
from decimal import Decimal, InvalidOperation
from html import escape
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from admin_web import admin_content
from business_routes import estimate
from web_accounts import Accounts, DATABASE

from business_audio import LIMIT, transcribe
from delivery.domain import Rejected, Status
from delivery.service import DeliveryService, confirmed_details
from telegram_delivery.__main__ import AREAS, SIZES
from telegram_delivery.bot import LABELS

ORIGIN = os.environ.get("DELIVERY_ORIGIN", "http://127.0.0.1:8080").rstrip("/")
HOST = urlsplit(ORIGIN).netloc
SERVICE = DeliveryService(DATABASE)
ACCOUNTS = Accounts(SERVICE)
NONCE_KEY = secrets.token_bytes(32)
TEXT = {
    Status.DRAFT: "טיוטה",
    Status.PUBLISHED: "ממתין לשליח",
    Status.CLAIMED: "נתפס, ממתין לאישור העסק",
    Status.EN_ROUTE: "בדרך לאיסוף",
    Status.ARRIVED: "הגיע לאיסוף",
    Status.IN_TRANSIT: "בדרך ליעד",
    Status.DELIVERED: "נמסר",
    Status.UNCLAIMED: "לא נתפס",
    Status.EXCEPTION: "חריגה",
}


def select(name, label, options):
    choices = "".join(
        f'<option value="{escape(key)}">{escape(value)}</option>'
        for key, value in options
    )
    return (
        f'<label>{label}<select name="{name}" required>'
        f'<option value="">בחר</option>{choices}</select></label>'
    )


def fields():
    rows = []
    for prefix, label in (("pickup", "איסוף"), ("drop", "יעד")):
        rows.append(select(f"{prefix}_area", f"אזור {label}",
                           [(area, area) for area in sorted(AREAS)]))
        rows.append(f'<label>שם ב{label}<input name="{prefix}_name" maxlength="300" required></label>')
        rows.append(f'<label>כתובת {label}<input name="{prefix}_address" maxlength="300" required></label>')
    rows.append(select("vehicle", "דרגת רכב", LABELS.items()))
    rows.append(select("size", "גודל", [(size, size) for size in sorted(SIZES)]))
    for name, label, minimum, step in (
        ("boxes", "ארגזים", 1, "1"),
        ("distance_m", "מרחק במטרים", 0, "1"),
        ("eta_minutes", "זמן בדקות", 0, "1"),
        ("price_ils", "מחיר בשקלים", 0, "0.01"),
    ):
        rows.append(f'<label>{label}<input type="number" name="{name}" min="{minimum}" step="{step}" required></label>')
    return "".join(rows)


def deliveries(business, nonce):
    with SERVICE._connection() as db:
        rows = db.execute(
            """SELECT id, status, revision, details, proof_kind
               FROM deliveries WHERE business_id = ?
               ORDER BY rowid DESC LIMIT 40""", (business,),
        ).fetchall()
    cards = []
    for row in rows:
        details = json.loads(row["details"])
        pickup = escape(details.get("pickup_area", ""))
        drop = escape(details.get("drop_area", ""))
        action = ""
        if row["status"] == Status.CLAIMED:
            action = f"""<form action="/ack" method="post">
              <input type="hidden" name="nonce" value="{nonce}">
              <input type="hidden" name="id" value="{row['id']}">
              <input type="hidden" name="revision" value="{row['revision']}">
              <button>אשר יציאה לאיסוף</button></form>"""
        proof = {"handed": " · נמסר ביד", "photo": " · צילום מסירה"}.get(row["proof_kind"], "")
        cards.append(f"<article><b>{pickup} ← {drop}</b><p>{TEXT.get(row['status'], '')}{proof}</p>{action}</article>")
    return "".join(cards) or "<p>אין עדיין משלוחים.</p>"


PAGE = """<!doctype html>
<html lang="he" dir="rtl"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>AI Delivery | מסך העסק</title>
<style>
body{margin:0;background:#f2f5f4;color:#172c27;font:16px system-ui,sans-serif}
main{max-width:950px;margin:auto;padding:24px} section,article{background:white;
border:1px solid #dce5e0;border-radius:14px;padding:16px;margin:12px 0}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:12px}
label{display:grid;gap:4px} input,select,textarea,button{font:inherit;padding:9px;
border-radius:8px;border:1px solid #b9cbc2} textarea{box-sizing:border-box;width:100%}
button{background:#125c48;color:white;cursor:pointer;margin:8px 0 0} h1,h2,p{margin:0 0 10px}
#notice{color:#9b2d17}
</style>
<main><h1>AI Delivery | מסך העסק</h1>
<section><h2>משלוח חדש</h2>
<label>תיאור משלוח
<textarea id="description" rows="3" placeholder="לדוגמה: מרמת גן לגבעתיים, ארגז אחד"></textarea>
</label>
<button type="button" id="mic">התחל הקלטה</button>
<button type="button" id="transcribe" disabled>שלח לתמלול</button>
<div><audio id="playback" controls hidden></audio></div>
<button type="button" id="fill">מלא מהתיאור</button>
<p id="notice" role="status"></p>
<form id="order" method="post" action="/publish">
<input type="hidden" name="nonce" value="__NONCE__">
<div class="grid">__FIELDS__</div>
<button type="button" id="route">חשב מרחק וזמן</button>
<button>אשר פרטים ופרסם לערוץ</button>
</form></section>
<section><h2>משלוחים אחרונים</h2><div id="deliveries">__DELIVERIES__</div></section>
</main>
<script>
const order = document.getElementById("order");
const description = document.getElementById("description");
const notice = document.getElementById("notice");
function fill() {
  const text = description.value.trim();
  for (const [key, prefix] of [["pickup_area", "מ"], ["drop_area", "ל"]]) {
    const field = order.elements[key];
    for (const option of field.options) {
      if (option.value && text.includes(prefix + option.value) && !field.value) {
        field.value = option.value;
        break;
      }
    }
  }
  const boxes = text.match(/([0-9]+)\\s*ארגז/);
  if (!order.elements.boxes.value && boxes) order.elements.boxes.value = boxes[1];
  if (!order.elements.boxes.value && /ארגז אחד|ארגז אחת/.test(text)) order.elements.boxes.value = 1;
  notice.textContent = "בדוק את השדות והשלם את הפרטים לפני הפרסום.";
}
document.getElementById("fill").onclick = fill;
document.getElementById("route").onclick = async (event) => {
  const button = event.currentTarget;
  button.disabled = true;
  notice.textContent = "מחשב מסלול…";
  try {
    const response = await fetch("/route", {
      method: "POST",
      body: new URLSearchParams(new FormData(order))
    });
    const result = await response.json();
    if (!response.ok) {
      notice.textContent = result.error;
      return;
    }
    order.elements.distance_m.value = result.distance_m;
    order.elements.eta_minutes.value = result.eta_minutes;
    notice.textContent = "נמצא מסלול משוער. בדוק את הפרטים לפני הפרסום.";
  } catch {
    notice.textContent = "חישוב המסלול לא הצליח. אפשר להשלים ידנית.";
  } finally {
    button.disabled = false;
  }
};
const mic = document.getElementById("mic");
const transcribeButton = document.getElementById("transcribe");
const playback = document.getElementById("playback");
let recorder, timer, clip, audioUrl;
mic.onclick = async () => {
  if (recorder?.state === "recording") {
    recorder.stop();
    return;
  }
  mic.disabled = transcribeButton.disabled = true;
  let stream;
  try {
    stream = await navigator.mediaDevices.getUserMedia({audio: true});
    const chunks = [];
    recorder = new MediaRecorder(stream);
    recorder.ondataavailable = event => {
      if (event.data.size) chunks.push(event.data);
    };
    recorder.onstop = () => {
      clearTimeout(timer);
      stream.getTracks().forEach(track => track.stop());
      clip = new Blob(chunks, {type: recorder.mimeType || chunks[0]?.type});
      if (audioUrl) URL.revokeObjectURL(audioUrl);
      playback.hidden = !clip.size;
      if (clip.size) {
        audioUrl = URL.createObjectURL(clip);
        playback.src = audioUrl;
      }
      mic.textContent = "הקלט שוב";
      transcribeButton.disabled = !clip.size;
      notice.textContent = clip.size ? "אפשר להאזין להקלטה או לשלוח אותה לתמלול." : "לא נקלט שמע.";
    };
    recorder.start();
    timer = setTimeout(() => {
      if (recorder.state === "recording") recorder.stop();
    }, 45000);
    mic.textContent = "עצור הקלטה";
    notice.textContent = "מקליט…";
  } catch (error) {
    stream?.getTracks().forEach(track => track.stop());
    notice.textContent = error.name === "NotAllowedError"
      ? "אפשר גישה למיקרופון דרך סמל האתר ליד שורת הכתובת."
      : "המיקרופון אינו זמין. אפשר להקליד את התיאור.";
    transcribeButton.disabled = !clip?.size;
  } finally {
    mic.disabled = false;
  }
};
transcribeButton.onclick = async () => {
  mic.disabled = transcribeButton.disabled = true;
  notice.textContent = "מתמלל…";
  try {
    const response = await fetch("/transcribe", {
      method: "POST",
      headers: {"Content-Type": clip.type, "X-Delivery-Nonce": order.elements.nonce.value},
      body: clip
    });
    const result = await response.json();
    if (!response.ok) {
      notice.textContent = result.error || "התמלול לא הצליח.";
      return;
    }
    description.value = result.text;
    fill();
  } catch {
    notice.textContent = "לא התקבלה תשובה. ההקלטה עדיין זמינה להאזנה.";
  } finally {
    mic.disabled = transcribeButton.disabled = false;
  }
};
let refreshing = false;
setInterval(async () => {
  if (refreshing || document.activeElement?.closest("#deliveries")) return;
  refreshing = true;
  try {
    const response = await fetch("/deliveries");
    if (response.ok) document.getElementById("deliveries").innerHTML = await response.text();
  } finally {
    refreshing = false;
  }
}, 3000);
</script></html>"""


def publish(form, business):
    details = {key: form[key] for key in (
        "pickup_area", "drop_area", "pickup_name", "pickup_address",
        "drop_name", "drop_address", "vehicle", "size",
    )}
    if details["pickup_area"] not in AREAS or details["drop_area"] not in AREAS or details["size"] not in SIZES:
        raise Rejected("invalid_details")
    for key in ("pickup_name", "pickup_address", "drop_name", "drop_address"):
        if len(details[key]) > 300:
            raise Rejected("invalid_details")
    for key in ("boxes", "distance_m"):
        details[key] = int(form[key])
    details["eta_seconds"] = int(form["eta_minutes"]) * 60
    price = Decimal(form["price_ils"]) * 100
    if not price.is_finite() or not 0 <= price <= 100_000_000 or price != price.to_integral_value():
        raise Rejected("invalid_price")
    details["price_agorot"] = int(price)
    details = confirmed_details(details)
    SERVICE.create_and_publish(business, details)


class Handler(BaseHTTPRequestHandler):
    timeout = 45

    def response(self, status, content, media="text/html; charset=utf-8"):
        body = content.encode("utf-8") if isinstance(content, str) else content
        self.send_response(status)
        self.send_header("Content-Type", media)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def json_response(self, status, payload):
        self.response(status, json.dumps(payload, ensure_ascii=False),
                      "application/json; charset=utf-8")

    def identity(self):
        if self.headers.get("Host") != HOST:
            self.send_error(400)
            return None
        authorization = self.headers.get("Authorization")
        identity = ACCOUNTS.authenticate(authorization) if authorization else self.browser_session()
        if identity is None and not authorization and self.path == "/":
            self.login_page()
            return None
        if identity is None:
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="AI Delivery", charset="UTF-8"')
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self.end_headers()
        return identity

    def browser_session(self):
        header = self.headers.get("Cookie", "")
        if len(header) > 4096:
            return None
        try:
            cookie = SimpleCookie(header).get("delivery_session")
            if cookie is None:
                return None
            login, role, expires, signature = cookie.value.split(":")
            value = f"{login}:{role}:{expires}"
            expected = hmac.new(NONCE_KEY, value.encode(), hashlib.sha256).hexdigest()
            if hmac.compare_digest(expected.encode(), signature.encode()) and int(expires) > time.time():
                return login, role
        except (CookieError, ValueError):
            pass
        return None

    def login_page(self, failed=False):
        message = '<p role="alert">שם המשתמש או הסיסמה שגויים.</p>' if failed else ""
        shell = PAGE.split("<main>", 1)[0]
        self.response(401, shell + f"""<main><section><h1>כניסה ל־AI Delivery</h1>
          {message}
          <form action="/login" method="post">
            <label>שם משתמש<input name="login" autocomplete="username" maxlength="40" required></label>
            <label>סיסמה<input name="password" type="password" autocomplete="current-password"
              maxlength="300" required></label>
            <button>כניסה</button>
          </form></section></main></html>""")

    def browser_login(self):
        if self.headers.get("Host") != HOST or self.headers.get("Origin") != ORIGIN:
            self.send_error(403)
            return
        try:
            form = parse_qs(self.read_body(4096).decode("utf-8"), max_num_fields=2)
            login, password = form["login"][0], form["password"][0]
            encoded = base64.b64encode(f"{login}:{password}".encode()).decode()
            identity = ACCOUNTS.authenticate("Basic " + encoded) if ":" not in login else None
        except (KeyError, ValueError):
            identity = None
        if not identity:
            self.login_page(failed=True)
            return
        login, role = identity
        value = f"{login}:{role}:{int(time.time()) + 28800}"
        signature = hmac.new(NONCE_KEY, value.encode(), hashlib.sha256).hexdigest()
        secure = "; Secure" if ORIGIN.startswith("https://") else ""
        self.send_response(303)
        self.send_header("Location", "/")
        self.send_header("Set-Cookie",
            f"delivery_session={value}:{signature}; Path=/; Max-Age=28800; HttpOnly; SameSite=Lax{secure}")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    @staticmethod
    def nonce(login):
        return hmac.new(NONCE_KEY, login.encode(), hashlib.sha256).hexdigest()

    def do_GET(self):
        if self.path == "/health":
            self.json_response(200, {"ok": True})
            return
        identity = self.identity()
        if identity is None:
            return
        login, role = identity
        nonce = self.nonce(login)
        url = urlsplit(self.path)
        if role == "admin":
            self.admin_get(url, nonce)
        elif url.path == "/":
            page = PAGE.replace("__NONCE__", nonce).replace("__FIELDS__", fields())
            self.response(200, page.replace("__DELIVERIES__", deliveries(login, nonce)))
        elif url.path == "/deliveries":
            self.response(200, deliveries(login, nonce))
        else:
            self.send_error(404)

    def admin_get(self, url, nonce):
        if url.path.startswith("/proof/"):
            delivery = url.path.removeprefix("/proof/")
            if not re.fullmatch("[a-f0-9]{32}", delivery):
                self.send_error(404)
                return
            with SERVICE._connection() as db:
                row = db.execute("SELECT proof_photo FROM deliveries WHERE id=? AND proof_kind='photo'",
                                 (delivery,)).fetchone()
            if row is None:
                self.send_error(404)
                return
            self.response(200, row["proof_photo"], "image/jpeg")
            return
        if url.path not in ("/", "/admin-data"):
            self.send_error(404)
            return
        try:
            day = parse_qs(url.query, max_num_fields=10).get("day", [None])[0]
            content = admin_content(SERVICE, TEXT, nonce, day)
        except (ValueError, OverflowError):
            self.send_error(400)
            return
        if url.path == "/admin-data":
            self.response(200, content)
            return
        shell = PAGE.split("<main>", 1)[0].replace("מסך העסק", "ניהול משלוחים")
        self.response(200, shell + """<main><h1>AI Delivery | ניהול משלוחים</h1>
          <div id="admin">""" + content + """</div></main>
          <script>
          setInterval(async () => {
            const panel = document.getElementById("admin");
            if (panel.contains(document.activeElement)) return;
            try {
              const result = await fetch("/admin-data" + location.search);
              if (result.ok && !panel.contains(document.activeElement)) panel.innerHTML = await result.text();
            } catch {}
          }, 5000);
          </script></html>""")

    def read_body(self, limit):
        size = int(self.headers.get("Content-Length", "0"))
        if not 0 < size <= limit or self.headers.get("Transfer-Encoding"):
            raise ValueError("invalid request body")
        content = self.rfile.read(size)
        if len(content) != size:
            raise ValueError("incomplete body")
        return content

    def do_POST(self):
        if self.path == "/login":
            self.browser_login()
            return
        identity = self.identity()
        if identity is None:
            return
        login, role = identity
        nonce = self.nonce(login).encode()
        if self.headers.get("Origin") != ORIGIN:
            self.send_error(403)
            return
        allowed = ("/exception",) if role == "admin" else ("/publish", "/ack", "/route", "/transcribe")
        if self.path not in allowed:
            self.send_error(403)
            return
        try:
            if self.path == "/transcribe":
                if not secrets.compare_digest(self.headers.get("X-Delivery-Nonce", "").encode(), nonce):
                    self.send_error(403)
                    return
                code, result = transcribe(self.read_body(LIMIT), self.headers.get("Content-Type", ""))
                self.json_response(code, result)
                return
            form = {key: values[0] for key, values in parse_qs(
                self.read_body(16000).decode("utf-8"), max_num_fields=20
            ).items()}
            if not secrets.compare_digest(form.get("nonce", "").encode(), nonce):
                self.send_error(403)
                return
            if self.path == "/route":
                self.json_response(200, estimate(form, AREAS))
                return
            if self.path == "/publish":
                publish(form, login)
            elif self.path == "/ack":
                SERVICE.acknowledge(form["id"], login, int(form["revision"]))
            else:
                SERVICE.flag_exception(form["id"], login, int(form["revision"]), form["reason"])
        except (Rejected, KeyError, ValueError, TypeError, OverflowError, InvalidOperation) as error:
            if self.path in ("/route", "/transcribe"):
                message = str(error) if isinstance(error, Rejected) else "הפרטים שנשלחו אינם תקינים."
                self.json_response(400, {"error": message})
            else:
                self.response(400, '<div dir="rtl">הפעולה לא נקלטה. בדוק את הפרטים או רענן את הסטטוס. <a href="/">חזרה</a></div>')
            return
        self.send_response(303)
        self.send_header("Location", "/")
        self.end_headers()


if __name__ == "__main__":
    bind = os.environ.get("DELIVERY_BIND", "127.0.0.1")
    print(f"Business web ready: {ORIGIN}", flush=True)
    ThreadingHTTPServer((bind, 8080), Handler).serve_forever()
