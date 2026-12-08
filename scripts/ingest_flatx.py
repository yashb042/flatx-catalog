#!/usr/bin/env python3
"""Import FlatX's owner-authorized guest listing inventory."""

import argparse
from datetime import date, datetime, timedelta, timezone
from html import unescape
import json
import logging
from pathlib import Path
import re
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, urlopen

from ingest import ROOT, clean_listing, publish_snapshot


ORIGIN = "https://www.flatx.co"
SEARCH = "https://5mi2pw8ebq.ap-south-1.awsapprunner.com/api/v1/listings/search"
PAGE_SIZE = 42
PAGE_DELAY = 0.5
IST = timezone(timedelta(hours=5, minutes=30))
SOURCE = {"name": "FlatX", "url": ORIGIN, "license": "Owner-authorized guest listing feed"}
PHONE = re.compile(r"(?<!\w)(?:\+91[ .-]*)?(?:[6-9]\d{4}[ .-]*\d{5}|[6-9](?:[ .-]*\d){9})(?!\w)")
EMAIL = re.compile(r"\b[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}\b")
LINK = re.compile(r"https?://[^\s<>]+", re.I)
HTML_TAG = re.compile(r"<[^>]+>")
DISPLAY_NAMES = {"ac": "AC", "wifi": "Wi-Fi", "tv": "TV", "ro": "RO"}
RULES = {
    "food": {
        "vegetarian only": "Veg Only", "veg only": "Veg Only", "vegetarian": "Veg Only",
        "veg": "Veg Only", "non vegetarian": "Non-Veg Allowed", "non vegetarian allowed": "Non-Veg Allowed",
        "non veg allowed": "Non-Veg Allowed", "no food restrictions": "No Restrictions",
    },
    "smoking": {
        "no smoking": "No Smoking", "non smoker": "No Smoking",
        "smoking not allowed": "No Smoking", "smoking allowed": "Smoking Allowed",
    },
    "drinking": {
        "no drinking": "No Alcohol", "no alcohol": "No Alcohol",
        "alcohol not allowed": "No Alcohol", "alcohol allowed": "Alcohol Allowed",
        "drinking allowed": "Alcohol Allowed",
    },
    "pets": {
        "no pets": "No Pets", "pets not allowed": "No Pets",
        "pet friendly": "Pet Friendly", "pets allowed": "Pet Friendly",
    },
    "guests": {"guests allowed": "Guests Allowed", "no guests": "No Guests"},
    "work": {"work from home friendly": "Work from Home"},
    "party": {"party allowed": "Parties Allowed", "no party": "No Parties", "no parties": "No Parties"},
}
logger = logging.getLogger(__name__)


def fetch_page(page, *, broker):
    filters = {
        "page": page, "limit": PAGE_SIZE, "_auth": "guest",
        "sortBy": "created_at", "sortOrder": "asc", "showWithoutImage": "true",
    }
    if broker:
        filters["showBrokerListings"] = "true"
    request = Request(f"{SEARCH}?{urlencode(filters)}", headers={
        "Accept": "application/json", "Origin": ORIGIN, "User-Agent": "FlatX-Listings-Sync/1.0",
    })
    for attempt in range(3):
        try:
            with urlopen(request, timeout=30) as source:
                payload = json.load(source)
            break
        except HTTPError as exc:
            if exc.code not in (500, 502, 503, 504) or attempt == 2:
                raise
        except (TimeoutError, URLError):
            if attempt == 2:
                raise
        time.sleep(2 ** (attempt + 1))

    metadata = payload.get("pagination", {})
    rows = payload.get("data", {}).get("listings")
    if (
        payload.get("status") != "success" or not isinstance(rows, list)
        or metadata.get("page") != page or type(metadata.get("pages")) is not int
        or type(metadata.get("total")) is not int or payload.get("results") != len(rows)
    ):
        raise ValueError(f"invalid FlatX page {page}")
    return rows, metadata


def collect_inventory(*, broker):
    page = 1
    rows = []
    while True:
        results, metadata = fetch_page(page, broker=broker)
        rows.extend(results)
        if not results and metadata["total"] > 0:
            raise ValueError(f"FlatX returned an empty page at {page} of {metadata['pages']}")
        if page >= metadata["pages"]:
            break
        page += 1
        time.sleep(PAGE_DELAY)
    if metadata["total"] - len({row.get("id") for row in rows}) >= PAGE_SIZE:
        raise ValueError("FlatX pagination missed at least a full page; will retry on the next sync")
    logger.info("Read %d %s listing records across %d guest pages", len(rows), "broker" if broker else "standard", page)
    return rows


def normalized_key(value):
    return re.sub(r"[^a-z0-9]+", " ", value.casefold()).strip()


def display_text(value):
    if not isinstance(value, str):
        return ""
    return unescape(value).strip()


def listing_copy(value):
    text = re.sub(r"<br\s*/?>", "\n", display_text(value), flags=re.I)
    text = HTML_TAG.sub("", text)
    return PHONE.sub("", EMAIL.sub("", LINK.sub("", text))).strip()


def normalize_places(value):
    value = display_text(value).replace("_", " ")
    if value.casefold() in {"bangalore", "bengaluru", "bangaluru"}:
        return "Bengaluru"
    return value.title() if value.islower() else value


def number(value):
    if isinstance(value, (int, float, str)) and not isinstance(value, bool):
        try:
            return float(value)
        except ValueError:
            pass
    return None


def listing_day(value):
    try:
        return date.fromisoformat(value[:10]).isoformat()
    except (ValueError, TypeError):
        return None


def listing_timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=IST)
    return stamp.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def enabled_attributes(value):
    if not isinstance(value, dict):
        return {}
    return {normalized_key(key): key for key, enabled in value.items() if enabled is True}


def images_for(row):
    images = row.get("images")
    values = [row.get("cover_image_url"), *(images if isinstance(images, list) else [])]
    urls = []
    for value in values:
        if not isinstance(value, str) or any(char.isspace() for char in value):
            continue
        parts = urlsplit(value)
        if parts.scheme == "https" and parts.hostname and not parts.username and not parts.password:
            urls.append(value)
    return list(dict.fromkeys(urls))


def nearby_areas(row):
    raw = row.get("nearby_localities")
    if not isinstance(raw, list):
        return []
    areas = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = listing_copy(item.get("name"))
        if name:
            areas.append({"name": name, "distance": listing_copy(item.get("distance"))})
    return areas


def clean_flatx_row(row, index, *, broker):
    slug_parts = [row.get(key) for key in ("city_slug", "locality_slug", "slug")]
    url = f"{ORIGIN}/rent/" + "/".join(quote(part, safe="") for part in slug_parts) if all(slug_parts) else None
    slug = str(row.get("slug") or "")
    bedrooms = number(row.get("bedroom_count"))
    current = number(row.get("current_flatmates"))
    maximum = number(row.get("max_flatmates")) or bedrooms
    entire_flat = (current == 0 and not slug.startswith("room-")) or "-flat-" in slug
    amenities = enabled_attributes(row.get("amenities"))
    furnishing_details = enabled_attributes(row.get("furnishing_details"))
    rules = enabled_attributes(row.get("house_rules"))
    flags = {**amenities, **rules}
    has_attached = bool(flags.keys() & {"attached washroom", "attached bathroom", "attached bath"})
    furnishing = None
    if row.get("is_furnished") is True:
        furnishing = "Furnished"
    elif "semi furnished" in flags:
        furnishing = "Semi-Furnished"
    elif row.get("is_furnished") is False:
        furnishing = "Unfurnished"
    preferences = {}
    for field, options in RULES.items():
        for name, label in options.items():
            if name in flags:
                preferences[field] = label
                break

    images = images_for(row)
    coordinate = row.get("precise_coordinates") or {}
    latitude, longitude = number(coordinate.get("y")), number(coordinate.get("x"))
    if latitude is None or longitude is None or (latitude == 0 and longitude == 0):
        latitude = longitude = None
    data = {
        "id": row.get("id"),
        "title": listing_copy(row.get("display_title")) or listing_copy(row.get("title")) or "Rental listing",
        "type": "flat" if entire_flat else "room",
        "city": normalize_places(row.get("city")) or normalize_places(row.get("city_slug")),
        "locality": normalize_places(row.get("area")) or normalize_places(str(row.get("locality_slug") or "").replace("-", " ")),
        "rent": number(row.get("monthly_rent")),
        "deposit": number(row.get("security_deposit")),
        "bhk": bedrooms,
        "bhkLabel": "Studio" if bedrooms == 0 else None,
        "furnishing": furnishing,
        "gender": display_text(row.get("gender_preference")).title() or None,
        "roomsVacant": max(0, maximum - current) if maximum is not None and current is not None else None,
        "availableFrom": listing_day(row.get("available_from")),
        "postedAt": listing_timestamp(row.get("created_at")),
        "sourceUrl": url,
        "sourceName": "FlatX",
        "description": listing_copy(row.get("description")) or None,
        "amenities": [
            DISPLAY_NAMES.get(key, value.replace("_", " ").title() if value.islower() else value)
            for key, value in {**furnishing_details, **amenities}.items()
        ],
        "preferences": preferences,
        "imageUrl": images[0] if images else None,
        "bathroom": "Attached" if has_attached else None,
        "parking": "Available" if "parking" in flags else None,
        "gated": True if "gated community" in flags else None,
        "verified": row.get("is_verified"),
        "postedBy": "Broker" if broker else None,
        "brokerage": 0 if "no brokerage" in flags and not broker else None,
        "latitude": round(latitude, 3) if latitude is not None else None,
        "longitude": round(longitude, 3) if longitude is not None else None,
    }
    listing = clean_listing(data, index)
    listing["imageUrls"] = images
    listing["totalImageCount"] = row.get("totalImageCount") or len(images)
    listing["hasPhoto"] = bool(listing["totalImageCount"])
    listing["brokerListing"] = broker
    listing["bumpedAt"] = listing_timestamp(row.get("bumped_at"))
    listing["expiresAt"] = listing_day(row.get("expires_at"))
    listing["nearbyLocalities"] = nearby_areas(row)
    return listing


def make_snapshot(source):
    rows = {}
    for kind in ("standard", "broker"):
        for row in source[kind]:
            rows.setdefault(row["id"], (row, kind == "broker"))
    listings = []
    for index, (row, broker) in enumerate(rows.values(), start=1):
        try:
            listings.append(clean_flatx_row(row, index, broker=broker))
        except (ValueError, TypeError) as exc:
            if row.get("status") == "active":
                logger.warning("Skipping active listing %d: %s", index, exc)
    if rows and len(rows) - len(listings) >= PAGE_SIZE:
        raise ValueError("too many FlatX listings failed to normalize; kept the previous snapshot")
    listings.sort(
        key=lambda record: (max(record.get("postedAt") or "", record["bumpedAt"] or ""), record["id"]),
        reverse=True,
    )
    return {"mode": "live", "source": SOURCE, "listings": listings}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, help="replay a previously saved guest response capture")
    parser.add_argument("--output", type=Path, default=ROOT / "data" / "listings.json")
    parser.add_argument("--watch", type=int, metavar="SECONDS", help="repeat successful imports at this interval")
    args = parser.parse_args()
    if args.watch is not None and args.watch < 1800:
        parser.error("FlatX inventory refreshes must be at least 1800 seconds apart")
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    while True:
        try:
            if args.input:
                source = json.loads(args.input.read_bytes())
                if "regular" in source:
                    source = {"standard": source["regular"], "broker": source["broker"]}
            else:
                source = {"standard": collect_inventory(broker=False), "broker": collect_inventory(broker=True)}
            snapshot = make_snapshot(source)
            changed = publish_snapshot(snapshot, args.output)
        except (AttributeError, KeyError, OSError, ValueError, TypeError) as exc:
            logger.error("FlatX sync failed; kept the previous snapshot. %s", exc)
            if args.watch is None:
                return 1
        else:
            logger.info("%s snapshot with %d FlatX listings.", "Published" if changed else "Unchanged", len(snapshot["listings"]))
        if args.watch is None:
            return 0
        time.sleep(args.watch)


if __name__ == "__main__":
    raise SystemExit(main())
