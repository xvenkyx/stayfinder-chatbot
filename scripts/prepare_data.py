"""Turn Inside Airbnb listing dumps into a small, clean hotel catalogue.

Source: Inside Airbnb (https://insideairbnb.com/get-the-data/), CC BY 4.0.
Reads data/raw/<city>.csv.gz and writes data/hotels.json.

Run with:  .venv/Scripts/python -I scripts/prepare_data.py
"""
import csv
import gzip
import html
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RAW = ROOT / "data" / "raw"
OUT = ROOT / "data" / "hotels.json"
PER_CITY = 150

CITIES = {
    "lisbon": {"city": "Lisbon", "country": "Portugal", "country_code": "PT", "currency": "EUR"},
    "barcelona": {"city": "Barcelona", "country": "Spain", "country_code": "ES", "currency": "EUR"},
    "amsterdam": {"city": "Amsterdam", "country": "Netherlands", "country_code": "NL", "currency": "EUR"},
    "bangkok": {"city": "Bangkok", "country": "Thailand", "country_code": "TH", "currency": "THB"},
}

csv.field_size_limit(10**8)


EMAIL_RE = re.compile(r"[\w.%+-]+@[\w-]+(\.[\w-]+)+")
PHONE_RE = re.compile(r"(?<!\w)\+?\d[\d\s().-]{7,}\d")
URL_RE = re.compile(r"(https?://|www\.)\S+", re.I)


def clean_text(s, limit):
    s = html.unescape(re.sub(r"<[^>]+>", " ", s or ""))
    # Hosts sometimes put their own contact details in free text; never keep them.
    s = EMAIL_RE.sub("[email removed]", s)
    s = PHONE_RE.sub("[phone removed]", s)
    s = URL_RE.sub("[link removed]", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:limit]


def to_float(s):
    try:
        return float(str(s).replace("$", "").replace(",", ""))
    except ValueError:
        return None


def to_int(s):
    f = to_float(s)
    return int(f) if f is not None else None


def main():
    hotels = []
    for key, meta in CITIES.items():
        rows = []
        with gzip.open(RAW / f"{key}.csv.gz", "rt", encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                price = to_float(r["price"])
                rating = to_float(r["review_scores_rating"])
                reviews = to_int(r["number_of_reviews"]) or 0
                if not price or not rating or reviews < 20 or not r["name"]:
                    continue
                try:
                    amenities = json.loads(r["amenities"])
                except json.JSONDecodeError:
                    amenities = []
                rows.append({
                    "hotel_id": f"{key[:3].upper()}-{r['id']}",
                    "name": clean_text(r["name"], 120),
                    "city": meta["city"],
                    "country": meta["country"],
                    "country_code": meta["country_code"],
                    "currency": meta["currency"],
                    "neighbourhood": clean_text(r["neighbourhood_cleansed"], 80),
                    "property_type": r["property_type"],
                    "room_type": r["room_type"],
                    "accommodates": to_int(r["accommodates"]) or 1,
                    "bedrooms": to_int(r["bedrooms"]) or 0,
                    "price_per_night": round(price, 2),
                    "rating": round(rating, 2),
                    "reviews": reviews,
                    "superhost": r["host_is_superhost"] == "t",
                    "min_nights": to_int(r["minimum_nights"]) or 1,
                    "latitude": to_float(r["latitude"]),
                    "longitude": to_float(r["longitude"]),
                    "amenities": [clean_text(a, 60) for a in amenities[:25]],
                    "description": clean_text(r["description"], 600),
                    "listing_url": r["listing_url"],
                })
        # The most-reviewed places make a realistic, well-known catalogue.
        rows.sort(key=lambda h: h["reviews"], reverse=True)
        hotels.extend(rows[:PER_CITY])
        print(f"{meta['city']}: {len(rows)} usable listings, kept {min(PER_CITY, len(rows))}")

    OUT.write_text(json.dumps(hotels, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"Wrote {len(hotels)} hotels to {OUT}")


if __name__ == "__main__":
    main()
