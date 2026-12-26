#!/usr/bin/env python3
"""Collect two public feeds for the static SVG flight page."""
import json
import math
import random
import sys
import tempfile
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.error import HTTPError

LAT, LON = 58.8767, 5.6378  # Stavanger lufthavn, Sola (SVG)
RADIUS_KM = 200
HEADERS = {"User-Agent": "algard-weather/1.0 (weather.didwell.no)"}
MAX_ATTEMPTS = 3
MAX_DELAY = 60
SOURCE_BUDGET = 70  # Two feeds plus checkout and publish must fit a 3-minute job.


def retry_after_seconds(value):
    """Return the minimum delay, or None for a missing or malformed header."""
    if not value:
        return None
    value = value.strip()
    if value.isascii() and value.isdigit():
        return float(value)  # Even very large values will exceed MAX_DELAY.
    try:
        when = parsedate_to_datetime(value)
        if when.tzinfo is None:  # HTTP's legacy asctime format is UTC.
            when = when.replace(tzinfo=timezone.utc)
        return max(0, math.ceil((when - datetime.now(timezone.utc)).total_seconds()))
    except (TypeError, ValueError, OverflowError):
        return None


def get(url, source):
    request = urllib.request.Request(url, headers=HEADERS)
    deadline = time.monotonic() + SOURCE_BUDGET
    for attempt in range(1, MAX_ATTEMPTS + 1):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("request budget exhausted")
        try:
            with urllib.request.urlopen(request, timeout=min(25, remaining)) as response:
                data = response.read()
        except HTTPError as exc:
            exc.close()
            status = f"HTTP {exc.code}, attempt {attempt}/{MAX_ATTEMPTS}"
            if exc.code != 429 or attempt == MAX_ATTEMPTS:
                raise RuntimeError(status) from exc
            delay = retry_after_seconds((exc.headers or {}).get("Retry-After"))
            if delay is None:
                delay = 2 ** attempt + random.random()
                reason = "backoff"
            else:
                delay = max(1, delay)
                reason = "Retry-After"
            # Never shorten the server's delay to fit our budget.
            if delay > MAX_DELAY or delay >= deadline - time.monotonic():
                raise RuntimeError(f"{status}, {reason} {delay:g}s exceeds budget") from exc
            print(f"{source}: {status}, retry in {delay:.2f}s ({reason})", file=sys.stderr)
            time.sleep(delay)
        else:
            if attempt > 1:
                print(f"{source}: recovered on attempt {attempt}/{MAX_ATTEMPTS}", file=sys.stderr)
            return data


def distance_km(lat, lon):
    a = math.sin(math.radians(lat - LAT) / 2) ** 2 + math.cos(math.radians(LAT)) * math.cos(math.radians(lat)) * math.sin(math.radians(lon - LON) / 2) ** 2
    return 12742 * math.asin(min(1, math.sqrt(a)))


def parse_aircraft(data):
    feed = json.loads(data)
    if not isinstance(feed, dict) or not isinstance(feed.get("ac"), list):
        raise ValueError("response has no aircraft list")
    aircraft = []
    for ac in feed["ac"]:
        lat, lon = ac.get("lat"), ac.get("lon")
        if not isinstance(lat, (float, int)) or not isinstance(lon, (float, int)):
            continue
        distance = distance_km(lat, lon)
        if distance > RADIUS_KM or ac.get("seen_pos", 999) > 60 or ac.get("alt_baro") == "ground":
            continue
        aircraft.append({k: v for k, v in {
            "hex": ac.get("hex"), "flight": (ac.get("flight") or "").strip(),
            "registration": ac.get("r"), "type": ac.get("t"),
            "description": ac.get("desc"), "altitude_ft": ac.get("alt_baro"),
            "lat": lat, "lon": lon, "distance_km": round(distance),
        }.items() if v is not None})
    aircraft.sort(key=lambda ac: ac["distance_km"])
    return aircraft


def parse_flights(data, now):
    xml = ET.fromstring(data)
    if xml.tag != "airport" or xml.attrib.get("name") != "SVG":
        raise ValueError("unexpected airport response")
    flights_node = xml.find("flights")
    if flights_node is None:
        raise ValueError("response has no flights node")
    flights = []
    for node in flights_node.findall("flight"):
        direction = node.findtext("arr_dep")
        scheduled = node.findtext("schedule_time")
        if direction not in ("A", "D") or not scheduled:
            continue
        time = datetime.fromisoformat(scheduled.replace("Z", "+00:00"))
        if not now - timedelta(hours=3) <= time < now + timedelta(hours=4):
            continue
        status = node.find("status")
        flights.append({
            "id": node.findtext("flight_id") or "—",
            "direction": direction,
            "airport": node.findtext("airport") or "—",
            "scheduled": scheduled,
            "status_code": status.attrib.get("code") if status is not None else None,
            "status_time": status.attrib.get("time") if status is not None else None,
        })
    flights.sort(key=lambda flight: flight["scheduled"])
    return flights, flights_node.attrib.get("lastUpdate")


def load_feed(source, url, parse, *args):
    try:
        return parse(get(url, source), *args)
    except Exception as exc:
        raise RuntimeError(f"{source}: {exc}") from exc


def collect():
    # API radius uses nautical miles; final distance is checked in kilometers.
    aircraft = load_feed("ADS-B", f"https://api.adsb.lol/v2/point/{LAT}/{LON}/109", parse_aircraft)
    # Waiting for Avinor must not make older aircraft positions look newer.
    now = datetime.now(timezone.utc)
    flights, last_update = load_feed(
        "Avinor", "https://asrv.avinor.no/XmlFeed/v1.0?airport=SVG&TimeFrom=3&TimeTo=4&serviceType=E",
        parse_flights, now,
    )
    return {"updated_at": now.isoformat().replace("+00:00", "Z"), "airport": "SVG",
            "radius_km": RADIUS_KM, "aircraft": aircraft, "flights": flights,
            "avinor_last_update": last_update}


def update(path):
    snapshot = collect()
    # Stage on the same filesystem. A failed fetch, write or close leaves path intact.
    with tempfile.TemporaryDirectory(dir=path.parent) as directory:
        staged = Path(directory) / "data.json"
        with staged.open("w", encoding="utf-8") as out:
            json.dump(snapshot, out, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        staged.replace(path)


if __name__ == "__main__":
    try:
        update(Path(sys.argv[1]))
    except Exception as exc:
        print(f"Flight data update failed: {exc}. No snapshot published.", file=sys.stderr)
        sys.exit(1)
