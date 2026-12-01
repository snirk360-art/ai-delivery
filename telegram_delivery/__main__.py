import argparse
import json
import os
import sys
import time
from pathlib import Path

from delivery.domain import Rejected
from delivery.service import DeliveryService, confirmed_details
from .api import Telegram, TelegramError
from .bot import Bot

AREAS = {"רמת גן", "גבעתיים", "תל אביב", "קריית אונו", "אור יהודה",
         "גבעת שמואל", "פתח תקווה", "ראש העין"}
SIZES = {"קטן", "בינוני", "גדול"}


def run(service):
    api = Telegram(os.environ.get("TELEGRAM_BOT_TOKEN", ""))
    group = int(os.environ["TELEGRAM_GROUP_ID"])
    couriers = {int(item.strip()) for item in os.environ.get("TELEGRAM_COURIER_IDS", "").split(",")
                if item.strip()}
    info = api.call("getMe")
    bot = Bot(api, service, group, info["id"], couriers)
    bot.verify_group()
    print("Bot ready. Keep this terminal open.", flush=True)
    while True:
        try:
            service.expire_unclaimed()
            try:
                bot.flush()
            except TelegramError as error:
                print(error, file=sys.stderr, flush=True)
            updates = api.call("getUpdates", offset=bot.store.position("updates"), timeout=5,
                               allowed_updates=["message", "callback_query", "chat_join_request"])
            for update in updates:
                try:
                    bot.handle(update)
                except TelegramError as error:
                    if error.code not in (400, 403):
                        raise
                    print(error, file=sys.stderr, flush=True)
                bot.store.advance("updates", update["update_id"] + 1)
        except TelegramError as error:
            if error.code in (401, 409):
                raise
            print(error, file=sys.stderr, flush=True)
            time.sleep(3)


def main():
    parser = argparse.ArgumentParser(description="Delivery Telegram pilot")
    parser.add_argument("--db", default="delivery.sqlite")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run")
    commands.add_parser("find-group")
    business = commands.add_parser("add-business")
    business.add_argument("business")
    publish = commands.add_parser("publish")
    publish.add_argument("business")
    publish.add_argument("details", type=Path)
    publish.add_argument("--ttl", type=int, default=600)
    for name in ("status", "ack"):
        command = commands.add_parser(name)
        command.add_argument("business")
        command.add_argument("delivery")
        if name == "ack":
            command.add_argument("revision", type=int)
    args = parser.parse_args()
    if args.command == "find-group":
        api = Telegram(os.environ.get("TELEGRAM_BOT_TOKEN", ""))
        updates = api.call("getUpdates", timeout=5, allowed_updates=["message", "my_chat_member", "channel_post"])
        groups = set()
        for update in updates:
            event = (update.get("channel_post") or update.get("message")
                     or update.get("my_chat_member") or {})
            chat = event.get("chat", {})
            if chat.get("type") in ("supergroup", "channel"):
                groups.add(chat["id"])
        for group in sorted(groups):
            print(group)
        if not groups:
            print("No group or channel received. Publish a new post in the channel and try again.")
        return
    service = DeliveryService(args.db)
    if args.command == "run":
        run(service)
    elif args.command == "add-business":
        service.add_business(args.business)
    elif args.command == "publish":
        data = json.loads(args.details.read_text(encoding="utf-8-sig"))
        if (data.get("pickup_area") not in AREAS or data.get("drop_area") not in AREAS
                or data.get("size") not in SIZES):
            raise Rejected("Choose approved public areas and a standard size")
        # Validate before creating the draft, so a typo cannot leave orphan drafts.
        data = confirmed_details(data)
        if any(len(data[key]) > 300 for key in (
            "pickup_name", "pickup_address", "drop_name", "drop_address"
        )):
            raise Rejected("Name or address is too long")
        if not 1 <= args.ttl <= 86400:
            raise Rejected("invalid_claim_window")
        delivery = service.create_draft(args.business)
        print(delivery, service.publish(delivery, args.business, data, args.ttl))
    elif args.command == "status":
        print(json.dumps(service.business_status(args.delivery, args.business)))
    else:
        print(service.acknowledge(args.delivery, args.business, args.revision))


if __name__ == "__main__":
    try:
        main()
    except (Rejected, TelegramError, ValueError, KeyError, OSError) as error:
        sys.exit(str(error))
    except KeyboardInterrupt:
        sys.exit(0)
