import json
import math
import os
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from delivery.domain import Rejected

MODES = {"car": "DRIVE", "scooter": "TWO_WHEELER", "bike": "BICYCLE"}


def estimate(form, areas):
    key = os.environ.get("GOOGLE_ROUTES_API_KEY")
    ors_key = os.environ.get("OPENROUTESERVICE_API_KEY")
    if not key and not ors_key:
        raise Rejected("מרחק וזמן נסיעה לא זמינים: שירות המפות טרם הוגדר.")
    addresses = []
    for prefix in ("pickup", "drop"):
        area = form[f"{prefix}_area"]
        address = form[f"{prefix}_address"].strip()
        if area not in areas or not 0 < len(address) <= 300:
            raise Rejected("יש להזין כתובות ואזורי איסוף ויעד תקינים.")
        addresses.append({"address": f"{address}, {area}, Israel"})
    vehicles = form.get("vehicles") or [form.get("vehicle")]
    mode = next((route_mode for vehicle, route_mode in MODES.items() if vehicle in vehicles), None)
    if not mode:
        raise Rejected("יש לבחור דרגת רכב.")
    if ors_key:
        return ors_route(addresses, mode, ors_key)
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
        distance = int(route["distanceMeters"])
        duration = math.ceil(float(route["duration"].removesuffix("s")) / 60)
        if distance <= 0 or duration <= 0:
            raise ValueError("no route distance")
        return {"distance_m": distance, "eta_minutes": duration, "mode": mode}
    except (OSError, URLError, KeyError, IndexError, ValueError, TypeError):
        raise Rejected("לא התקבל מסלול לסוג הרכב והכתובות. בדוק את הכתובות ואת כלי הרכב.") from None


def ors_route(addresses, mode, key):
    base = "https://api.openrouteservice.org"
    headers = {"Authorization": key, "Content-Type": "application/json"}
    coordinates = []
    try:
        for address in addresses:
            query = urlencode({"text": address["address"], "boundary.country": "ISR",
                               "layers": "address,venue", "size": 1})
            with urlopen(Request(f"{base}/geocode/search?{query}", headers=headers), timeout=8) as response:
                feature = json.load(response)["features"][0]
            if feature["properties"].get("layer") not in ("address", "venue"):
                raise ValueError("address not resolved")
            coordinates.append(feature["geometry"]["coordinates"])
        profile = "cycling-regular" if mode == "BICYCLE" else "driving-car"
        body = json.dumps({"coordinates": coordinates}).encode()
        with urlopen(Request(f"{base}/v2/directions/{profile}", body, headers), timeout=8) as response:
            result = json.load(response)["routes"][0]["summary"]
        distance = round(float(result["distance"]))
        minutes = math.ceil(float(result["duration"]) / 60)
        if distance <= 0 or minutes <= 0:
            raise ValueError("no valid route")
        return {"distance_m": distance, "eta_minutes": minutes,
                "mode": "BICYCLE" if mode == "BICYCLE" else "DRIVE"}
    except (OSError, URLError, KeyError, IndexError, ValueError, TypeError, OverflowError):
        raise Rejected("מרחק וזמן נסיעה לא זמינים. בדוק את כתובות האיסוף והיעד.") from None
