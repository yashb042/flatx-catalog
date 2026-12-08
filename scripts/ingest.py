#!/usr/bin/env python3
"""Import a complete rental snapshot from a feed with display rights."""

import argparse
from datetime import date, datetime, timezone
import json
import math
from pathlib import Path
import os
import sys
import tempfile
import time
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


ROOT = Path(__file__).resolve().parent.parent
MAX_FEED_BYTES = 32 * 1024 * 1024
LISTING_TYPES = {"room", "flat", "flatmate"}
REQUIRED_TEXT = ("id", "title", "city", "locality")
OPTIONAL_TEXT = (
    "bhkLabel", "furnishing", "gender", "propertyType", "description",
    "occupancy", "bathroom", "parking", "postedBy", "sourceName",
)
PREFERENCE_FIELDS = ("food", "smoking", "drinking", "pets", "guests", "work", "party")


def https_url(value, label):
    if not isinstance(value, str) or any(char.isspace() for char in value):
        raise ValueError(f"{label} must be an HTTPS URL")
    parts = urlsplit(value)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        raise ValueError(f"{label} must be an HTTPS URL without embedded credentials")
    return value


class HttpsRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        https_url(newurl, "feed redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def read_feed_bytes(input_file, url):
    if input_file is not None:
        stream = input_file.open("rb")
    else:
        request = Request(
            https_url(url, "feed URL"),
            headers={"User-Agent": "Flats-FeedSync/1.0"},
        )
        stream = build_opener(HttpsRedirects).open(request, timeout=30)

    with stream:
        raw = stream.read(MAX_FEED_BYTES + 1)
    if len(raw) > MAX_FEED_BYTES:
        raise ValueError("feed is larger than 32 MiB")
    return raw


def clean_text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be nonempty text")
    return value.strip()


def clean_number(value, label, minimum=0, maximum=None, integer=False):
    if (
        type(value) not in (int, float)
        or (type(value) is float and not math.isfinite(value))
        or value < minimum
        or (maximum is not None and value > maximum)
        or (integer and int(value) != value)
    ):
        raise ValueError(f"{label} must be a valid {'integer' if integer else 'number'}")
    return int(value) if integer else value


def clean_date(value, label):
    value = clean_text(value, label)
    try:
        if len(value) == 10:
            return date.fromisoformat(value).isoformat()
        timestamp = datetime.fromisoformat(value)
        if timestamp.tzinfo is not None:
            return timestamp.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    except ValueError:
        pass
    raise ValueError(f"{label} must be an ISO date or an ISO timestamp with a timezone")


def clean_listing(row, index):
    prefix = f"listing {index}"
    if not isinstance(row, dict):
        raise ValueError(f"{prefix} must be an object")

    listing = {field: clean_text(row.get(field), f"{prefix}.{field}") for field in REQUIRED_TEXT}
    listing_type = clean_text(row.get("type"), f"{prefix}.type").lower()
    if listing_type not in LISTING_TYPES:
        raise ValueError(f"{prefix}.type must be room, flat or flatmate")
    listing["type"] = listing_type
    listing["rent"] = clean_number(row.get("rent"), f"{prefix}.rent")
    listing["amenities"] = []
    listing["preferences"] = {}

    for field in OPTIONAL_TEXT:
        if row.get(field) is not None:
            listing[field] = clean_text(row[field], f"{prefix}.{field}")
    for field in ("deposit", "brokerage"):
        if row.get(field) is not None:
            listing[field] = clean_number(row[field], f"{prefix}.{field}")
    for field in ("bhk", "roomsVacant"):
        if row.get(field) is not None:
            listing[field] = clean_number(row[field], f"{prefix}.{field}", integer=True)
    for field in ("gated", "verified"):
        if row.get(field) is not None:
            if not isinstance(row[field], bool):
                raise ValueError(f"{prefix}.{field} must be a boolean")
            listing[field] = row[field]
    for field in ("availableFrom", "postedAt"):
        if row.get(field) is not None:
            listing[field] = clean_date(row[field], f"{prefix}.{field}")
    for field in ("sourceUrl", "imageUrl"):
        if row.get(field) is not None:
            listing[field] = https_url(row[field], f"{prefix}.{field}")

    latitude = row.get("latitude")
    longitude = row.get("longitude")
    if latitude is not None or longitude is not None:
        listing["latitude"] = clean_number(latitude, f"{prefix}.latitude", -90, 90)
        listing["longitude"] = clean_number(longitude, f"{prefix}.longitude", -180, 180)

    if row.get("amenities") is not None:
        if not isinstance(row["amenities"], list):
            raise ValueError(f"{prefix}.amenities must be an array")
        listing["amenities"] = list(dict.fromkeys(
            clean_text(entry, f"{prefix}.amenities") for entry in row["amenities"]
        ))
    if row.get("preferences") is not None:
        if not isinstance(row["preferences"], dict):
            raise ValueError(f"{prefix}.preferences must be an object")
        listing["preferences"] = {
            field: clean_text(row["preferences"][field], f"{prefix}.preferences.{field}")
            for field in PREFERENCE_FIELDS
            if row["preferences"].get(field) is not None
        }
    return listing


def clean_snapshot(feed):
    if isinstance(feed, list):
        feed = {"listings": feed}
    if not isinstance(feed, dict) or not isinstance(feed.get("listings"), list):
        raise ValueError("feed must contain a listings array")
    if feed.get("complete") is False or feed.get("partial") or feed.get("hasMore") or feed.get("nextCursor"):
        raise ValueError("feed is a partial snapshot")
    if feed.get("mode") == "demo":
        raise ValueError("demo data cannot be published as a live feed")

    by_id = {}
    for index, row in enumerate(feed["listings"], start=1):
        listing = clean_listing(row, index)
        if listing["id"] in by_id:
            raise ValueError(f"listing {index} repeats a listing ID")
        by_id[listing["id"]] = listing

    snapshot = {"mode": "live", "listings": [by_id[listing_id] for listing_id in sorted(by_id)]}
    if feed.get("source") is not None:
        information = feed["source"]
        if not isinstance(information, dict):
            raise ValueError("source must be an object")
        snapshot["source"] = {
            field: clean_text(information[field], f"source.{field}")
            for field in ("name", "license")
            if information.get(field) is not None
        }
        if information.get("url") is not None:
            snapshot["source"]["url"] = https_url(information["url"], "source.url")
    return snapshot


def publish_snapshot(snapshot, output):
    try:
        previous = json.loads(output.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        previous = None
    if isinstance(previous, dict):
        previous.pop("updatedAt", None)
        if previous == snapshot:
            return False

    output.parent.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    document = {"updatedAt": timestamp, **snapshot}
    with tempfile.NamedTemporaryFile(
        dir=output.parent, prefix=f".{output.name}.", mode="w", encoding="utf-8", delete=False
    ) as stream:
        temporary_path = Path(stream.name)
        try:
            json.dump(document, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.close()
            temporary_path.chmod(0o644)
            temporary_path.replace(output)
        finally:
            temporary_path.unlink(missing_ok=True)
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--url", help="HTTPS URL of a licensed JSON feed (or set LISTINGS_FEED_URL)")
    source.add_argument("--input", type=Path, help="import a licensed JSON file")
    parser.add_argument("--output", type=Path, default=ROOT / "data" / "listings.json")
    parser.add_argument("--watch", type=int, metavar="SECONDS", help="repeat the import at this interval")
    args = parser.parse_args()

    if args.watch is not None and args.watch < 1:
        parser.error("--watch must be a positive interval")
    url = args.url or os.environ.get("LISTINGS_FEED_URL", "").strip()
    if args.input is None and not url:
        print("No listing feed configured. Kept the existing snapshot.")
        return 0

    while True:
        try:
            snapshot = clean_snapshot(json.loads(read_feed_bytes(args.input, url)))
            changed = publish_snapshot(snapshot, args.output)
            count = len(snapshot["listings"])
            print(f"{'Published' if changed else 'Unchanged'} snapshot with {count} listings.", flush=True)
        except (OSError, ValueError, OverflowError) as exc:
            print(f"Listing sync failed; kept the previous snapshot. {exc}", file=sys.stderr, flush=True)
            if args.watch is None:
                return 1
        if args.watch is None:
            return 0
        time.sleep(args.watch)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
