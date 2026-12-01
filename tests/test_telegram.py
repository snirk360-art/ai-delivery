import tempfile
import unittest
from io import BytesIO
from pathlib import Path

from PIL import Image

from delivery.domain import Rejected, Status
from delivery.service import DeliveryService
from telegram_delivery.api import TelegramError
from telegram_delivery.bot import Bot
from tests.test_delivery import DETAILS

GROUP = -100123
BOT = 999
PRIVATE = {"id": 123, "type": "private"}
GROUP_CHAT = {"id": GROUP, "type": "supergroup"}


class FakeTelegram:
    def __init__(self):
        self.calls = []
        self.hidden = True
        self.photo = b"invalid"
        self.fail_send_once = False

    def call(self, method, **payload):
        self.calls.append((method, payload))
        if method == "getChat":
            return {"type": "supergroup", "has_hidden_members": self.hidden,
                    "permissions": {"can_send_messages": False}}
        if method == "getChatMember":
            if payload["user_id"] == BOT:
                return {"status": "administrator", "can_invite_users": True}
            return {"status": "member"}
        if method == "sendMessage":
            if self.fail_send_once:
                self.fail_send_once = False
                raise TelegramError(method)
            return {"message_id": len(self.calls)}
        return True

    def download(self, file_id, limit):
        return self.photo

    def messages(self, target):
        return [payload for method, payload in self.calls
                if method == "sendMessage" and payload["chat_id"] == target]


class BotTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.service = DeliveryService(Path(directory.name) / "delivery.sqlite")
        self.service.add_business("shop")
        self.api = FakeTelegram()
        self.bot = Bot(self.api, self.service, GROUP, BOT, {123, 456})
        self.bot.apply_action(PRIVATE, 123, "agree1:car")
        self.bot.apply_action({"id": 456, "type": "private"}, 456, "agree1:scooter")
        self.delivery = self.service.create_draft("shop")
        self.revision = self.service.publish(self.delivery, "shop", DETAILS, 600)

    def action(self, action, revision, chat=PRIVATE, user=123):
        self.bot.apply_action(chat, user, f"{action}:{self.delivery}:{revision}")

    def test_blind_card_and_private_claim(self):
        self.bot.flush()
        card, = self.api.messages(GROUP)
        for key in ("pickup_address", "drop_address", "pickup_name", "drop_name"):
            self.assertNotIn(DETAILS[key], card["text"])
        self.action("claim", self.revision, GROUP_CHAT)
        self.bot.flush()
        self.assertIn(DETAILS["drop_address"], self.api.messages(123)[-1]["text"])
        self.assertNotIn(DETAILS["drop_address"], self.api.messages(456)[-1]["text"])
        with self.assertRaisesRegex(Rejected, "already_claimed"):
            self.action("claim", self.revision, GROUP_CHAT, user=456)

    def test_privacy_guard_blocks_group_publication(self):
        self.api.hidden = False
        with self.assertRaises(ValueError):
            self.bot.flush()
        self.assertEqual(self.api.messages(GROUP), [])

    def test_invite_requests_require_active_approved_courier(self):
        for user in (123, 789):
            self.bot.handle({"chat_join_request": {"chat": GROUP_CHAT, "from": {"id": user}}})
        methods = [method for method, _ in self.api.calls]
        self.assertIn("approveChatJoinRequest", methods)
        self.assertIn("declineChatJoinRequest", methods)
        with self.assertRaisesRegex(Rejected, "forbidden"):
            self.bot.apply_action({"id": 789, "type": "private"}, 789, "agree1:car")

    def test_release_republishes_and_invalidates_old_button(self):
        self.bot.flush()
        self.action("claim", self.revision, GROUP_CHAT)
        self.bot.flush()
        self.action("release", 2)
        self.bot.flush()
        self.assertEqual(len(self.api.messages(GROUP)), 2)
        with self.assertRaisesRegex(Rejected, "stale_revision"):
            self.action("claim", self.revision, GROUP_CHAT, user=456)

    def test_failed_send_is_retried_from_database(self):
        self.api.fail_send_once = True
        with self.assertRaises(TelegramError):
            self.bot.flush()
        self.assertEqual(self.bot.store.position("events"), 1)
        restored = Bot(self.api, self.service, GROUP, BOT, {123, 456})
        restored.flush()
        self.assertEqual(restored.store.position("events"), 2)

    def test_photo_must_reply_to_bot_and_be_valid(self):
        self.action("claim", self.revision, GROUP_CHAT)
        en_route = self.service.acknowledge(self.delivery, "shop", self.revision + 1)
        self.action("arrive", en_route)
        self.action("pickup", en_route + 1)
        self.action("photo", en_route + 2)
        prompt = self.api.messages(123)[-1]["text"]
        message = {"chat": PRIVATE, "from": {"id": 123}, "photo": [{"file_id": "test"}],
                   "reply_to_message": {"from": {"id": BOT}, "text": prompt}}
        self.bot.handle({"message": message})
        self.assertEqual(self.service.business_status(self.delivery, "shop")["status"],
                         Status.IN_TRANSIT)
        data = BytesIO()
        Image.new("RGB", (8, 8)).save(data, "JPEG")
        self.api.photo = data.getvalue()
        self.bot.handle({"message": message})
        self.assertEqual(self.service.business_status(self.delivery, "shop")["proof_kind"], "photo")

    def test_onboarding_without_retyping_commands(self):
        from delivery.couriers import update_access

        user = 789
        chat = {"id": user, "type": "private"}
        self.bot.message({"chat": chat, "from": {"id": user}, "text": "/start"})
        buttons = self.api.messages(user)[-1]["reply_markup"]["inline_keyboard"]
        self.assertEqual(buttons[0][0]["callback_data"], "onboard:continue")
        with self.assertRaisesRegex(Rejected, "forbidden"):
            self.bot.apply_action(chat, user, "onboard:continue")
        update_access(self.service, str(user), "approved")
        self.bot.apply_action(chat, user, "onboard:continue")
        self.bot.apply_action(chat, user, "reviewv:5")
        self.bot.apply_action(chat, user, "savev:5")
        buttons = self.api.messages(user)[-1]["reply_markup"]["inline_keyboard"]
        self.assertEqual(buttons[0][0]["callback_data"], "onboard:join")
        self.assertTrue(self.bot.active(user))
        response = self.api.call
        from unittest.mock import patch
        with patch.object(self.api, "call", side_effect=lambda method, **params:
                          {"invite_link": "https://t.me/example"} if method == "createChatInviteLink"
                          else response(method, **params)):
            self.bot.apply_action(chat, user, "onboard:join")
        self.assertEqual(self.api.messages(user)[-1]["reply_markup"]["inline_keyboard"][0][0]["url"],
                         "https://t.me/example")
