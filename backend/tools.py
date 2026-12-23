"""Tools the chatbot can call: reads and writes against DynamoDB, plus two free public APIs."""
import json
import os
import random
import string
import urllib.parse
import urllib.request
from datetime import date, datetime, timezone
from decimal import Decimal

import boto3
from boto3.dynamodb.conditions import Attr

ddb = boto3.resource("dynamodb")
HOTELS = ddb.Table(os.environ.get("HOTELS_TABLE", "stayfinder-hotels"))
BOOKINGS = ddb.Table(os.environ.get("BOOKINGS_TABLE", "stayfinder-bookings"))

_hotel_cache = None


def _plain(obj):
    """DynamoDB returns Decimals; turn them back into ints/floats."""
    if isinstance(obj, list):
        return [_plain(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _plain(v) for k, v in obj.items()}
    if isinstance(obj, Decimal):
        return int(obj) if obj == obj.to_integral_value() else float(obj)
    return obj


def _all_hotels():
    global _hotel_cache
    if _hotel_cache is None:
        items, kwargs = [], {}
        while True:
            page = HOTELS.scan(**kwargs)
            items.extend(page["Items"])
            if "LastEvaluatedKey" not in page:
                break
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
        _hotel_cache = {h["hotel_id"]: _plain(h) for h in items}
    return _hotel_cache


def _summary(h):
    return {k: h[k] for k in ("hotel_id", "name", "city", "neighbourhood", "room_type", "accommodates",
                              "bedrooms", "price_per_night", "currency", "rating", "reviews", "superhost")}


def _parse_date(s):
    return datetime.strptime(s, "%Y-%m-%d").date()


def _bookings_for_hotel(hotel_id):
    resp = BOOKINGS.scan(FilterExpression=Attr("hotel_id").eq(hotel_id) & Attr("status").eq("confirmed"))
    return [_plain(b) for b in resp["Items"]]


def _overlaps(a_in, a_out, b_in, b_out):
    return a_in < b_out and b_in < a_out


def _get_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "stayfinder-demo/1.0"})
    with urllib.request.urlopen(req, timeout=8) as r:
        raw = r.read().decode()
        return json.loads(raw) if raw.strip() else None


# ---------------------------------------------------------------- tool implementations

def list_cities():
    cities = {}
    for h in _all_hotels().values():
        c = cities.setdefault(h["city"], {"city": h["city"], "country": h["country"], "currency": h["currency"],
                                          "stays": 0, "neighbourhoods": set()})
        c["stays"] += 1
        c["neighbourhoods"].add(h["neighbourhood"])
    return [{**c, "neighbourhoods": sorted(c["neighbourhoods"])[:30]} for c in cities.values()]


def search_hotels(city, max_price=None, min_rating=None, guests=None, room_type=None, neighbourhood=None,
                  amenity=None, sort_by="rating", limit=5):
    results = []
    for h in _all_hotels().values():
        if h["city"].lower() != city.lower():
            continue
        if max_price is not None and h["price_per_night"] > max_price:
            continue
        if min_rating is not None and h["rating"] < min_rating:
            continue
        if guests is not None and h["accommodates"] < guests:
            continue
        if room_type and room_type.lower() not in h["room_type"].lower():
            continue
        if neighbourhood and neighbourhood.lower() not in h["neighbourhood"].lower():
            continue
        if amenity and not any(amenity.lower() in a.lower() for a in h["amenities"]):
            continue
        results.append(h)
    key = {"rating": lambda h: (-h["rating"], -h["reviews"]),
           "price": lambda h: h["price_per_night"],
           "reviews": lambda h: -h["reviews"]}.get(sort_by, lambda h: -h["rating"])
    results.sort(key=key)
    limit = max(1, min(int(limit or 5), 10))
    return {"total_matches": len(results), "hotels": [_summary(h) for h in results[:limit]]}


def get_hotel_details(hotel_id):
    h = _all_hotels().get(hotel_id)
    if not h:
        return {"error": f"No hotel with id {hotel_id}"}
    return h


def check_availability(hotel_id, check_in, check_out):
    h = _all_hotels().get(hotel_id)
    if not h:
        return {"error": f"No hotel with id {hotel_id}"}
    ci, co = _parse_date(check_in), _parse_date(check_out)
    if co <= ci:
        return {"error": "check_out must be after check_in"}
    nights = (co - ci).days
    clashes = [b for b in _bookings_for_hotel(hotel_id)
               if _overlaps(ci, co, _parse_date(b["check_in"]), _parse_date(b["check_out"]))]
    available = not clashes and nights >= h["min_nights"]
    return {
        "hotel_id": hotel_id, "name": h["name"], "check_in": check_in, "check_out": check_out,
        "nights": nights, "available": available,
        "reason": None if available else ("already booked for those dates" if clashes
                                          else f"minimum stay is {h['min_nights']} nights"),
        "price_per_night": h["price_per_night"], "currency": h["currency"],
        "estimated_total": round(h["price_per_night"] * nights, 2),
    }


def create_booking(hotel_id, guest_name, guest_email, check_in, check_out, guests):
    avail = check_availability(hotel_id, check_in, check_out)
    if "error" in avail:
        return avail
    if not avail["available"]:
        return {"error": f"Not available: {avail['reason']}"}
    h = _all_hotels()[hotel_id]
    if guests > h["accommodates"]:
        return {"error": f"{h['name']} sleeps at most {h['accommodates']} guests"}
    booking = {
        "booking_id": "BK-" + "".join(random.choices(string.ascii_uppercase + string.digits, k=6)),
        "hotel_id": hotel_id, "hotel_name": h["name"], "city": h["city"],
        "guest_name": guest_name, "guest_email": guest_email.lower(),
        "check_in": check_in, "check_out": check_out, "guests": guests, "nights": avail["nights"],
        "total_price": Decimal(str(avail["estimated_total"])), "currency": h["currency"],
        "status": "confirmed", "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    BOOKINGS.put_item(Item=booking)
    return {"booked": True, **_plain(booking)}


def list_bookings(guest_email):
    resp = BOOKINGS.scan(FilterExpression=Attr("guest_email").eq(guest_email.lower()))
    items = sorted((_plain(b) for b in resp["Items"]), key=lambda b: b["check_in"])
    return {"bookings": items}


def cancel_booking(booking_id, guest_email):
    b = BOOKINGS.get_item(Key={"booking_id": booking_id}).get("Item")
    if not b or b["guest_email"] != guest_email.lower():
        return {"error": "No booking found with that id for that email"}
    if b["status"] == "cancelled":
        return {"error": "Booking is already cancelled"}
    BOOKINGS.update_item(Key={"booking_id": booking_id}, UpdateExpression="SET #s = :c",
                         ExpressionAttributeNames={"#s": "status"}, ExpressionAttributeValues={":c": "cancelled"})
    return {"cancelled": True, "booking_id": booking_id}


def change_booking_dates(booking_id, guest_email, new_check_in, new_check_out):
    b = BOOKINGS.get_item(Key={"booking_id": booking_id}).get("Item")
    if not b or b["guest_email"] != guest_email.lower() or b["status"] != "confirmed":
        return {"error": "No confirmed booking found with that id for that email"}
    ci, co = _parse_date(new_check_in), _parse_date(new_check_out)
    if co <= ci:
        return {"error": "check_out must be after check_in"}
    others = [x for x in _bookings_for_hotel(b["hotel_id"]) if x["booking_id"] != booking_id]
    if any(_overlaps(ci, co, _parse_date(x["check_in"]), _parse_date(x["check_out"])) for x in others):
        return {"error": "The hotel is already booked for the new dates"}
    h = _all_hotels()[b["hotel_id"]]
    nights = (co - ci).days
    total = Decimal(str(round(h["price_per_night"] * nights, 2)))
    BOOKINGS.update_item(
        Key={"booking_id": booking_id},
        UpdateExpression="SET check_in = :i, check_out = :o, nights = :n, total_price = :t",
        ExpressionAttributeValues={":i": new_check_in, ":o": new_check_out, ":n": nights, ":t": total})
    return {"updated": True, "booking_id": booking_id, "check_in": new_check_in, "check_out": new_check_out,
            "nights": nights, "total_price": float(total), "currency": h["currency"]}


def get_weather_forecast(city):
    geo = _get_json("https://geocoding-api.open-meteo.com/v1/search?count=1&name=" + urllib.parse.quote(city))
    if not geo.get("results"):
        return {"error": f"Could not find {city}"}
    g = geo["results"][0]
    q = urllib.parse.urlencode({
        "latitude": g["latitude"], "longitude": g["longitude"], "forecast_days": 7, "timezone": "auto",
        "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max"})
    w = _get_json("https://api.open-meteo.com/v1/forecast?" + q)["daily"]
    return {"city": g["name"], "country": g.get("country"), "unit": "celsius",
            "days": [{"date": d, "max": hi, "min": lo, "rain_chance_pct": p}
                     for d, hi, lo, p in zip(w["time"], w["temperature_2m_max"], w["temperature_2m_min"],
                                             w["precipitation_probability_max"])]}


def get_public_holidays(country_code, year=None):
    year = year or date.today().year
    data = _get_json(f"https://date.nager.at/api/v3/PublicHolidays/{int(year)}/{country_code.upper()}")
    if not data:
        return {"error": f"The holiday service has no data for country {country_code.upper()}. "
                         "Tell the user and, if you know them, mention well-known holidays as general knowledge."}
    return {"country_code": country_code.upper(), "year": year,
            "holidays": [{"date": d["date"], "name": d["name"]} for d in data]}


# ---------------------------------------------------------------- schemas for Claude

TOOLS = [
    {"name": "list_cities",
     "description": "List the cities StayFinder has stays in, with currency and neighbourhood names. Call this when "
                    "the user asks where they can go, or before searching if you are unsure a city is covered.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "search_hotels",
     "description": "Search stays in one city with optional filters. Returns short summaries; use get_hotel_details "
                    "for amenities and description. Prices are per night in the city's local currency.",
     "input_schema": {"type": "object", "properties": {
         "city": {"type": "string"},
         "max_price": {"type": "number", "description": "Max price per night, local currency"},
         "min_rating": {"type": "number", "description": "0-5 guest rating"},
         "guests": {"type": "integer"},
         "room_type": {"type": "string", "description": "e.g. 'Entire home', 'Private room', 'Hotel room'"},
         "neighbourhood": {"type": "string"},
         "amenity": {"type": "string", "description": "e.g. 'pool', 'wifi', 'air conditioning', 'kitchen'"},
         "sort_by": {"type": "string", "enum": ["rating", "price", "reviews"]},
         "limit": {"type": "integer", "description": "1-10, default 5"}},
         "required": ["city"]}},
    {"name": "get_hotel_details",
     "description": "Full details of one stay: description, amenities, minimum nights, location, listing URL.",
     "input_schema": {"type": "object", "properties": {"hotel_id": {"type": "string"}}, "required": ["hotel_id"]}},
    {"name": "check_availability",
     "description": "Check whether a stay is free for given dates and what it would cost. Dates are YYYY-MM-DD.",
     "input_schema": {"type": "object", "properties": {
         "hotel_id": {"type": "string"}, "check_in": {"type": "string"}, "check_out": {"type": "string"}},
         "required": ["hotel_id", "check_in", "check_out"]}},
    {"name": "create_booking",
     "description": "Book a stay. Only call after the user has clearly confirmed the hotel, dates, number of guests, "
                    "their name and email.",
     "input_schema": {"type": "object", "properties": {
         "hotel_id": {"type": "string"}, "guest_name": {"type": "string"}, "guest_email": {"type": "string"},
         "check_in": {"type": "string"}, "check_out": {"type": "string"}, "guests": {"type": "integer"}},
         "required": ["hotel_id", "guest_name", "guest_email", "check_in", "check_out", "guests"]}},
    {"name": "list_bookings",
     "description": "List all bookings (confirmed and cancelled) made with an email address.",
     "input_schema": {"type": "object", "properties": {"guest_email": {"type": "string"}},
                      "required": ["guest_email"]}},
    {"name": "cancel_booking",
     "description": "Cancel a booking. Needs the booking id and the email it was made with. Confirm with the user "
                    "before calling.",
     "input_schema": {"type": "object", "properties": {
         "booking_id": {"type": "string"}, "guest_email": {"type": "string"}},
         "required": ["booking_id", "guest_email"]}},
    {"name": "change_booking_dates",
     "description": "Move a confirmed booking to new dates (same stay). Confirm the new dates and price with the "
                    "user before calling.",
     "input_schema": {"type": "object", "properties": {
         "booking_id": {"type": "string"}, "guest_email": {"type": "string"},
         "new_check_in": {"type": "string"}, "new_check_out": {"type": "string"}},
         "required": ["booking_id", "guest_email", "new_check_in", "new_check_out"]}},
    {"name": "get_weather_forecast",
     "description": "7-day weather forecast for any city (live, from Open-Meteo).",
     "input_schema": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}},
    {"name": "get_public_holidays",
     "description": "Public holidays for a country and year (live, from Nager.Date). Useful for suggesting when to "
                    "travel or warning about busy dates.",
     "input_schema": {"type": "object", "properties": {
         "country_code": {"type": "string", "description": "ISO 3166-1 alpha-2, e.g. PT, ES, NL, TH"},
         "year": {"type": "integer"}},
         "required": ["country_code"]}},
]

HANDLERS = {
    "list_cities": list_cities, "search_hotels": search_hotels, "get_hotel_details": get_hotel_details,
    "check_availability": check_availability, "create_booking": create_booking, "list_bookings": list_bookings,
    "cancel_booking": cancel_booking, "change_booking_dates": change_booking_dates,
    "get_weather_forecast": get_weather_forecast, "get_public_holidays": get_public_holidays,
}


def run_tool(name, args):
    """Run a tool and return (json_text, is_error)."""
    try:
        result = HANDLERS[name](**args)
        return json.dumps(result, default=str), isinstance(result, dict) and "error" in result
    except Exception as e:  # report failures back to Claude instead of crashing the chat
        return json.dumps({"error": f"{type(e).__name__}: {e}"}), True
