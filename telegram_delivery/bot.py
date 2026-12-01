import re
from datetime import datetime
from zoneinfo import ZoneInfo

from delivery.couriers import access_allowed, request_access
from io import BytesIO
from urllib.parse import urlencode

from PIL import Image, UnidentifiedImageError

from delivery.domain import Rejected, Status, VEHICLES
from .api import TelegramError
from .store import BotStore

DECLARATION = (
    "אני מקבל אחריות על המשלוח ועל כלי הרכב ומצהיר שיש ברשותי תעודת זהות בתוקף "
    "וכן רישיון וביטוח בתוקף ככל שנדרשים כחוק לכלי הרכב שבחרתי."
)
LABELS = dict(zip(VEHICLES, ("אופניים / קורקינט", "קטנוע", "רכב פרטי / מסחרי"), strict=True))
ACTION = re.compile(r"(claim|release|arrive|pickup|handed|photo):([a-f0-9]{32}):([0-9]{1,18})")
PROOF = re.compile(r"שלח תמונה בתגובה להודעה זו\.\n([a-f0-9]{32}):([0-9]{1,18})")
PHOTO_LIMIT = 5 * 1024 * 1024
REASONS = {
    "already_claimed": "המשלוח כבר נתפס.",
    "stale_revision": "הכפתור כבר לא עדכני. פתח את ההודעה האחרונה או שלח /jobs.",
    "invalid_status": "הפעולה כבר אינה זמינה.",
    "claim_expired": "חלון התפיסה הסתיים.",
    "forbidden": "אין לך הרשאה לפעולה.",
    "vehicle_ineligible": "דרגת הרכב שלך אינה מתאימה למשלוח.",
    "invalid_proof": "התמונה לא התקבלה. שלח צילום תקין עד 5 MB בתגובה לבקשת הצילום.",
}


def button(text, data):
    return {"text": text, "callback_data": data}


def keyboard(*buttons):
    return {"inline_keyboard": [[item] for item in buttons]}


def sanitized_photo(raw):
    if len(raw) > PHOTO_LIMIT:
        raise Rejected("invalid_proof")
    try:
        with Image.open(BytesIO(raw), formats=("JPEG", "PNG", "WEBP")) as image:
            if image.width * image.height > 20_000_000 or getattr(image, "is_animated", False):
                raise Rejected("invalid_proof")
            image.load()
            clean = image.convert("RGB")
            clean.thumbnail((2048, 2048))
            output = BytesIO()
            clean.save(output, format="JPEG", quality=88)
            return output.getvalue()
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError):
        raise Rejected("invalid_proof") from None


class Bot:
    def __init__(self, api, service, group, bot_id, courier_ids, ttl=600):
        self.api = api
        self.service = service
        self.store = BotStore(service)
        self.group = group
        self.bot_id = bot_id
        self.ttl = ttl
        self.courier_ids = frozenset(courier_ids)

    def active(self, user):
        return access_allowed(self.service, user, self.courier_ids) and self.store.active(user)

    def verify_group(self):
        info = self.api.call("getChat", chat_id=self.group)
        permissions = info.get("permissions", {})
        member = self.api.call("getChatMember", chat_id=self.group, user_id=self.bot_id)
        # Support private dispatch channels.
        if info["type"] == "channel":
            if (info.get("username") or info.get("active_usernames")
                    or info.get("linked_chat_id")
                    or member.get("status") != "administrator"
                    or not member.get("can_post_messages")
                    or not member.get("can_invite_users")):
                raise ValueError(
                    "Channel must be private, without a linked discussion group, "
                    "with bot post and invite permissions"
                )
            return
        if (info["type"] != "supergroup" or info.get("username") or info.get("active_usernames")
                or info.get("linked_chat_id") or not info.get("has_hidden_members")
                or not permissions
                or any(value for key, value in permissions.items()
                       if key.startswith("can_send_") or key == "can_invite_users")
                or member.get("status") != "administrator" or not member.get("can_invite_users")):
            raise ValueError("Group must be private, read-only, hidden-members, with bot invite permission")

    def send(self, chat, text, markup=None):
        options = {"reply_markup": markup} if markup is not None else {}
        return self.api.call("sendMessage", chat_id=chat, text=text,
                             protect_content=True, link_preview_options={"is_disabled": True},
                             **options)

    def handle(self, update):
        if request := update.get("chat_join_request"):
            if request["chat"]["id"] == self.group:
                self.verify_group()
                user = request["from"]["id"]
                method = "approveChatJoinRequest" if self.active(user) else "declineChatJoinRequest"
                self.api.call(method, chat_id=self.group, user_id=user)
        elif callback := update.get("callback_query"):
            self.callback(callback)
        elif message := update.get("message"):
            self.message(message)

    def message(self, message):
        if message["chat"]["type"] != "private" or message["from"]["id"] != message["chat"]["id"]:
            return
        user = message["from"]["id"]
        if not access_allowed(self.service, user, self.courier_ids):
            if message.get("text") == "/start":
                request_access(self.service, user)
                self.send(user, f"מזהה ההצטרפות שלך: {user}. בקשת ההצטרפות ממתינה למנהל המערכת. לאחר האישור לחץ על הכפתור למטה.",
                          keyboard(button("המשך אחרי אישור", "onboard:continue")))
            return
        command = message.get("text", "").strip().split(maxsplit=1)
        if command and command[0] == "/start":
            if self.active(user):
                self.courier_menu(user)
            else:
                self.vehicle_menu(user, 0)
        elif command and command[0] == "/vehicles":
            self.vehicle_menu(user, 0)
        elif command and command[0] == "/group" and self.active(user):
            self.invite(user)
        elif command and command[0] == "/jobs" and self.active(user):
            self.send_jobs(user)
        elif message.get("photo"):
            self.accept_photo(message, user)

    def send_jobs(self, user):
        jobs = self.store.assigned(user)
        if not jobs:
            self.send(user, "אין לך משלוחים פתוחים.")
        for job in jobs:
            self.send_job(job["id"], user)

    def courier_menu(self, user):
        self.send(user, "מה תרצה לעשות?", keyboard(
            button("הצטרף לערוץ המשלוחים", "onboard:join"),
            button("המשלוחים שלי", "onboard:jobs"),
            button("עדכן כלי רכב", "vehicles:0"),
        ))

    def vehicle_menu(self, user, mask, message_id=None):
        options = keyboard(*(button(
            ("✓ " if mask & (1 << index) else "") + LABELS[vehicle],
            f"vehicles:{mask ^ (1 << index)}",
        ) for index, vehicle in enumerate(VEHICLES)))
        if mask:
            options["inline_keyboard"].append([button("המשך להצהרה", f"reviewv:{mask}")])
        text = "סמן את כל כלי הרכב שזמינים לך."
        if message_id is None:
            self.send(user, text, options)
        else:
            self.api.call("editMessageText", chat_id=user, message_id=message_id,
                          text=text, reply_markup=options)

    def invite(self, user):
        from time import time
        self.verify_group()
        invite = self.api.call("createChatInviteLink", chat_id=self.group,
                               creates_join_request=True, expire_date=int(time()) + 900)
        self.send(user, "שלח בקשת הצטרפות לקבוצה. הקישור תקף ל־15 דקות.",
                  keyboard({"text": "בקשת הצטרפות", "url": invite["invite_link"]}))

    def callback(self, callback):
        user = callback["from"]["id"]
        chat = callback.get("message", {}).get("chat", {})
        data = callback.get("data", "")
        error = None
        try:
            self.apply_action(chat, user, data, callback.get("message", {}).get("message_id"))
        except Rejected as rejected:
            error = REASONS.get(str(rejected), "הפעולה אינה זמינה.")
        try:
            self.api.call("answerCallbackQuery", callback_query_id=callback["id"],
                          text=error or "הפעולה נקלטה", show_alert=bool(error))
        except TelegramError as failure:
            if failure.code != 400:
                raise

    def apply_action(self, chat, user, data, message_id=None):
        private = chat.get("type") == "private" and chat.get("id") == user
        if not access_allowed(self.service, user, self.courier_ids):
            raise Rejected("forbidden")
        if private and data == "onboard:continue":
            if self.active(user):
                self.courier_menu(user)
            else:
                self.vehicle_menu(user, 0)
            return
        if private and data == "onboard:jobs" and self.active(user):
            self.send_jobs(user)
            return
        if private and data == "onboard:join":
            if not self.active(user):
                raise Rejected("forbidden")
            self.invite(user)
            return
        if private and (selection := re.fullmatch(r"(vehicles|reviewv|savev):([0-7])", data)):
            action, raw_mask = selection.groups()
            mask = int(raw_mask)
            if action == "vehicles":
                self.vehicle_menu(user, mask, message_id)
                return
            if not mask:
                raise Rejected("invalid_vehicle")
            vehicles = [vehicle for index, vehicle in enumerate(VEHICLES) if mask & (1 << index)]
            if action == "reviewv":
                labels = ", ".join(LABELS[vehicle] for vehicle in vehicles)
                self.send(user, f"{labels}\n\n{DECLARATION}",
                          keyboard(button("אני מאשר/ת", f"savev:{mask}")))
            else:
                self.store.register(user, vehicles, DECLARATION)
                self.send(user, "ההרשמה הושלמה.", keyboard(
                    button("הצטרף לערוץ המשלוחים", "onboard:join")))
            return
        if private and (data.startswith("vehicle:") or data.startswith("agree1:")):
            choice, vehicle = data.split(":", 1)
            if vehicle not in VEHICLES:
                raise Rejected("invalid_status")
            if choice == "vehicle":
                self.send(user, f"{LABELS[vehicle]}\n\n{DECLARATION}",
                          keyboard(button("אני מאשר/ת", f"agree1:{vehicle}")))
            else:
                self.store.register(user, vehicle, DECLARATION)
                if not self.active(user):
                    raise Rejected("forbidden")
                self.send(user, "ההרשמה הושלמה.", keyboard(
                    button("הצטרף לערוץ המשלוחים", "onboard:join")))
            return
        match = ACTION.fullmatch(data)
        if not match or not self.active(user):
            raise Rejected("forbidden")
        action, delivery, revision = match.groups()
        revision = int(revision)
        courier = str(user)
        if action == "claim":
            if chat.get("id") != self.group:
                raise Rejected("forbidden")
            membership = self.api.call("getChatMember", chat_id=self.group, user_id=user)
            if membership["status"] not in ("member", "administrator", "creator") and not (
                membership["status"] == "restricted" and membership.get("is_member")
            ):
                raise Rejected("forbidden")
            self.verify_group()
            self.service.claim(delivery, courier, revision)
            return
        if not private:
            raise Rejected("forbidden")
        if action == "release":
            self.service.release(delivery, courier, revision, self.ttl)
        elif action == "arrive":
            self.service.arrive(delivery, courier, revision)
        elif action == "pickup":
            self.service.pick_up(delivery, courier, revision)
        elif action == "handed":
            self.service.deliver(delivery, courier, revision, "handed")
        elif action == "photo":
            details = self.service.courier_details(delivery, courier)
            if details["status"] != Status.IN_TRANSIT or details["revision"] != revision:
                raise Rejected("stale_revision")
            self.send(user, f"שלח תמונה בתגובה להודעה זו.\n{delivery}:{revision}",
                      {"force_reply": True})

    def accept_photo(self, message, user):
        reply = message.get("reply_to_message", {})
        match = PROOF.fullmatch(reply.get("text", ""))
        if reply.get("from", {}).get("id") != self.bot_id or not match:
            self.send(user, "פתח /jobs, בחר צילום מסירה והשב לבקשת הצילום.")
            return
        delivery, revision = match.groups()
        try:
            details = self.service.courier_details(delivery, str(user))
            if details["status"] != Status.IN_TRANSIT or details["revision"] != int(revision):
                raise Rejected("stale_revision")
            photo = sanitized_photo(self.api.download(message["photo"][-1]["file_id"], PHOTO_LIMIT))
            self.service.deliver(delivery, str(user), int(revision), "photo", photo)
        except Rejected as rejected:
            self.send(user, REASONS.get(str(rejected), "הפעולה אינה זמינה."))

    def send_job(self, delivery, user):
        if not self.active(user):
            return
        try:
            details = self.service.courier_details(delivery, str(user))
        except Rejected:
            return
        status = details["status"]
        suffix = f":{delivery}:{details['revision']}"
        status_labels = {
            Status.CLAIMED: "תפסת את המשלוח. בעל העסק צריך ללחוץ באתר על ״אשר יציאת שליח לאיסוף״. אחרי האישור תקבל כאן את שלב האיסוף.",
            Status.EN_ROUTE: "בדרך לאיסוף", Status.ARRIVED: "הגעת לאיסוף",
            Status.IN_TRANSIT: "בדרך ליעד",
        }
        route = "drop" if status == Status.IN_TRANSIT else "pickup"
        query = urlencode({"api": 1, "query": details[f"{route}_address"]})
        buttons = [{"text": "פתח במפה", "url": f"https://www.google.com/maps/search/?{query}"}]
        if status == Status.EN_ROUTE:
            buttons.append(button("הגעתי לאיסוף", "arrive" + suffix))
        elif status == Status.ARRIVED:
            buttons.append(button("אספתי ויצאתי ליעד", "pickup" + suffix))
        elif status == Status.IN_TRANSIT:
            buttons.extend((button("צילום מסירה", "photo" + suffix),
                            button("סופק ביד ללקוח", "handed" + suffix)))
        if status != Status.IN_TRANSIT:
            buttons.append(button("שחרר משלוח", "release" + suffix))
        text = (
            f"{status_labels[status]}\n"
            f"איסוף: {details['pickup_name']} | {details['pickup_address']}\n"
            f"יעד: {details['drop_name']} | {details['drop_address']}"
        )
        self.send(user, text, keyboard(*buttons))

    def publish_card(self, delivery):
        card = self.service.public_card(delivery)
        self.verify_group()
        vehicles = " / ".join(LABELS[item] for item in card.get("vehicles", [card["vehicle"]]))
        route = "מרחק וזמן נסיעה לא זמינים"
        if card["distance_m"] is not None and card["eta_seconds"] is not None:
            route = f"{card['distance_m'] / 1000:.1f} ק״מ | נסיעה כ־{card['eta_seconds'] / 60:.0f} דקות"
        ready = ""
        if card.get("ready_at"):
            local = datetime.fromisoformat(card["ready_at"]).astimezone(ZoneInfo("Asia/Jerusalem"))
            ready = f"מוכן לאיסוף ב־{local:%d/%m %H:%M}\n"
        text = (
            f"משלוח זמין\nאיסוף: {card['pickup_area']}\nיעד: {card['drop_area']}\n"
            f"{card['boxes']} ארגזים | {card['size']} | {vehicles}\n"
            f"{ready}{route}\nמחיר: ₪{card['price_agorot'] / 100:.2f}"
        )
        data = f"claim:{delivery}:{card['revision']}"
        posted = self.send(self.group, text, keyboard(button("תפוס משלוח", data)))
        self.store.save_card(delivery, posted["message_id"])

    def close_card(self, delivery):
        if message_id := self.store.card_id(delivery):
            try:
                self.api.call("editMessageReplyMarkup", chat_id=self.group, message_id=message_id,
                              reply_markup={"inline_keyboard": []})
            except TelegramError as error:
                # Telegram returns 400 for a deleted card or an unchanged keyboard.
                # Either way, the revision guard still protects every group button.
                if error.code != 400:
                    raise

    def flush(self):
        for event in self.store.events(self.store.position("events")):
            if event["revision"] == event["current_revision"]:
                delivery = event["delivery_id"]
                if event["status"] == Status.PUBLISHED:
                    self.close_card(delivery)
                    self.publish_card(delivery)
                elif event["status"] != Status.DRAFT:
                    self.close_card(delivery)
                    if courier := event["courier_id"]:
                        try:
                            if event["status"] == Status.DELIVERED:
                                proof_kind = event["proof_kind"]
                                message = ("המסירה נסגרה. תמונת המסירה נשמרה במסך המנהל."
                                           if proof_kind == "photo" else "המסירה נסגרה בהצלחה.")
                                self.send(int(courier), message)
                            elif event["status"] != Status.EXCEPTION:
                                self.send_job(delivery, int(courier))
                        except TelegramError as error:
                            if error.code != 403:
                                raise
                            # The courier can reopen the private chat and recover via /jobs.
            self.store.advance("events", event["sequence"])
