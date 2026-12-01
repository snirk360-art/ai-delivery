import json
import re
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class TelegramError(Exception):
    def __init__(self, method, code=None):
        self.method = method
        self.code = code
        super().__init__(f"Telegram {method} failed ({code or 'network'})")


class Telegram:
    def __init__(self, token):
        if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
            raise ValueError("Invalid bot token format")
        self.base = f"https://api.telegram.org/bot{token}/"
        self.files = f"https://api.telegram.org/file/bot{token}/"

    def call(self, method, **payload):
        request = Request(self.base + method, json.dumps(payload).encode(),
                          {"Content-Type": "application/json"})
        try:
            with urlopen(request, timeout=45) as response:
                result = json.load(response)
        except HTTPError as error:
            if method == "sendMessage" and error.code == 400:
                try:
                    description = json.load(error).get("description")
                except (ValueError, OSError):
                    description = None
                if description:
                    print(f"Telegram sendMessage detail: {description}", flush=True)
            raise TelegramError(method, error.code) from None
        except (URLError, TimeoutError, ValueError, OSError):
            raise TelegramError(method) from None
        if not result.get("ok"):
            raise TelegramError(method, result.get("error_code"))
        return result["result"]

    def download(self, file_id, limit):
        path = self.call("getFile", file_id=file_id)["file_path"]
        if not re.fullmatch(r"[A-Za-z0-9_/-]+\.[A-Za-z0-9]+", path):
            raise TelegramError("getFile")
        try:
            with urlopen(self.files + path, timeout=30) as response:
                return response.read(limit + 1)
        except (URLError, TimeoutError, OSError):
            raise TelegramError("download") from None
