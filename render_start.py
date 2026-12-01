import os
import signal
import subprocess
import sys
import time

os.chown("/data", 10001, 10001)
os.environ["DELIVERY_DB"] = "postgres" if os.environ.get("DELIVERY_DATABASE_URL") else "/data/delivery.sqlite"
os.environ["DELIVERY_BIND"] = "0.0.0.0"
os.environ["DELIVERY_ORIGIN"] = os.environ["RENDER_EXTERNAL_URL"]

def web_command():
    return [
        sys.executable, "-c",
        "from render_accounts import provision; provision(); "
        "import runpy; runpy.run_module('business_web', run_name='__main__')",
    ]

commands = (
    web_command(),
    [sys.executable, "-m", "telegram_delivery", "--db", os.environ["DELIVERY_DB"], "run"],
)
children = []

def stop(*_):
    raise SystemExit(0)

signal.signal(signal.SIGTERM, stop)
signal.signal(signal.SIGINT, stop)

try:
    for command in commands:
        children.append(subprocess.Popen(command, user=10001, group=10001))
    web, bot = children
    retry_at = None
    while web.poll() is None:
        if bot.poll() is not None:
            if retry_at is None:
                print(f"Telegram bot exited ({bot.returncode}); retrying in 15s.", flush=True)
                retry_at = time.monotonic() + 15
            elif time.monotonic() >= retry_at:
                bot = subprocess.Popen(commands[1], user=10001, group=10001)
                children[1] = bot
                retry_at = None
        time.sleep(1)
    raise SystemExit(f"Business web exited ({web.returncode}); restarting the container.")
finally:
    for child in children:
        if child.poll() is None:
            child.terminate()
    for child in children:
        try:
            child.wait(timeout=8)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
