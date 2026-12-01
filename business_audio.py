"""Transcribe a recording only after the business explicitly submits it."""
import json
import os
import secrets
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

LIMIT = 5 * 1024 * 1024
EXTENSIONS = {"audio/webm": "webm", "audio/mp4": "mp4",
              "audio/ogg": "ogg", "video/mp4": "mp4"}


def transcribe(audio, content_type):
    extension = EXTENSIONS.get(content_type.split(";", 1)[0].lower())
    if not extension or not audio or len(audio) > LIMIT:
        return 400, {"error": "פורמט או גודל הקלטה לא נתמך."}
    key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not key:
        return 503, {"error": "מפתח תמלול עדיין לא הוגדר. אפשר להאזין ולהקליד את התיאור."}
    boundary = secrets.token_hex(24)
    fields = []
    for name, value in (("model", "gpt-4o-mini-transcribe"), ("language", "he")):
        fields.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
        )
    fields.append(
        (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
         f'filename="recording.{extension}"\r\n\r\n').encode()
        + audio + f"\r\n--{boundary}--\r\n".encode()
    )
    request = Request("https://api.openai.com/v1/audio/transcriptions", b"".join(fields), {
        "Authorization": f"Bearer {key}",
        "Content-Type": f"multipart/form-data; boundary={boundary}",
    })
    try:
        with urlopen(request, timeout=35) as response:
            result = json.load(response)
    except HTTPError as error:
        if error.code in (401, 403):
            return 502, {"error": "מפתח התמלול או הרשאת המודל נדחו."}
        if error.code == 429:
            return 502, {"error": "שירות התמלול הגיע למכסה או למגבלת קצב."}
        return 502, {"error": f"שירות התמלול דחה את הבקשה ({error.code})."}
    except (URLError, OSError, ValueError):
        return 502, {"error": "לא התקבלה תשובה משירות התמלול."}
    text = result.get("text") if isinstance(result, dict) else None
    if not isinstance(text, str) or not text.strip():
        return 422, {"error": "לא זוהה דיבור. נסה להקליט שוב."}
    return 200, {"text": text.strip()}
