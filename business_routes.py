import json
import math
import os
from urllib.error import URLError
from urllib.request import Request, urlopen

from delivery.domain import Rejected

MODES = {"car": "DRIVE", "scooter": "TWO_WHEELER", "bike": "BICYCLE"}


def estimate(form, areas):
    key = os.environ.get("GOOGLE_ROUTES_API_KEY")
    if not key:
        raise Rejected("מפתח שירות המפות טרם הוגדר. אפשר להזין מרחק וזמן ידנית.")
    addresses = []
    for prefix in ("pickup", "drop"):
        area = form[f"{prefix}_area"]
        address = form[f"{prefix}_address"].strip()
        if area not in areas or not 0 < len(address) <= 300:
            raise Rejected("יש להזין כתובות ואזורי איסוף ויעד תקינים.")
        addresses.append({"address": f"{address}, {area}, Israel"})
    mode = MODES.get(form["vehicle"])
    if not mode:
        raise Rejected("יש לבחור דרגת רכב.")
    payload = {"origin": addresses[0], "destination": addresses[1],
               "travelMode": mode, "languageCode": "he"}
    request = Request("https://routes.googleapis.com/directions/v2:computeRoutes",
                      json.dumps(payload).encode(), {
                          "Content-Type": "application/json",
                          "X-Goog-Api-Key": key,
                          "X-Goog-FieldMask": "routes.distanceMeters,routes.duration",
                      })
    try:
        with urlopen(request, timeout=12) as response:
            route = json.load(response)["routes"][0]
        return {"distance_m": int(route["distanceMeters"]),
                "eta_minutes": math.ceil(float(route["duration"].removesuffix("s")) / 60)}
    except (OSError, URLError, KeyError, IndexError, ValueError, TypeError):
        raise Rejected("לא התקבל מסלול לסוג הרכב והכתובות. בדוק פרטים או הזן הערכה ידנית.") from None
