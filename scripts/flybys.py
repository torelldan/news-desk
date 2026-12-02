"""Aircraft near Thompson's Station, on the existing desk refresh.

The 43 nm sample is every aircraft. From 43 to 200 nm, only military aircraft
and emergency squawks are kept. adsb.lol is the source. adsb.fi is only the
live fallback for the close sample, never stored as history. Traces are not pulled.
"""
from __future__ import annotations

import json
import math
import urllib.request
from datetime import datetime, timedelta

import desklib as d

HOME_LAT = 35.802
HOME_LON = -86.907
RADIUS_NM = 43
CLOSE_NM = 22
FAR_NM = 200
LOW_FT = 3000
LOL = "https://api.adsb.lol/v2/point/35.802/-86.907/43"
FI = "https://opendata.adsb.fi/api/v3/lat/35.802/lon/-86.907/dist/43"
MIL = "https://api.adsb.lol/v2/mil"
SQK = "https://api.adsb.lol/v2/sqk/"
# Approach and pattern circles. Trainers and Nashville arrivals sit inside these.
ZONES = (
    ("BNA", 36.126, -86.678, 15),
    ("Smyrna", 36.009, -86.520, 8),
    ("Franklin", 35.925, -86.869, 6),
    ("Columbia", 35.554, -87.179, 8),
)
GOV_CALLS = ("PAT", "RCH", "SAM", "SPAR", "EVAC", "GOLD", "NOAA", "NASA", "CNV", "ASY")
EMERGENCY_SQUAWK = {"7500", "7600", "7700"}


def haversine_nm(lat1, lon1, lat2, lon2) -> float:
    radius = 3440.065
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlmb = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlmb / 2) ** 2
    return 2 * radius * math.asin(min(1, math.sqrt(a)))


def in_pattern(lat, lon) -> str:
    if lat is None or lon is None:
        return ""
    for name, zlat, zlon, radius in ZONES:
        if haversine_nm(lat, lon, zlat, zlon) <= radius:
            return name
    return ""


def _num(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def _flags(raw: dict, distance: float | None, pattern: str, loiter: bool) -> list[str]:
    flags = []
    bits = int(raw.get("dbFlags") or 0)
    if bits & 1:
        flags.append("military")
    squawk = str(raw.get("squawk") or "").strip()
    emergency = str(raw.get("emergency") or "").lower()
    if squawk in EMERGENCY_SQUAWK or emergency in {"general", "lifeguard", "minfuel", "nordo", "unlawful", "downed"}:
        if squawk in EMERGENCY_SQUAWK or emergency not in {"", "none"}:
            flags.append("emergency")
    flight = (raw.get("flight") or "").strip().upper()
    if any(flight.startswith(prefix) for prefix in GOV_CALLS):
        flags.append("government")
    if bits & 8:
        flags.append("withheld")
    alt = raw.get("alt_baro")
    low = alt == "ground" or (isinstance(alt, (int, float)) and not isinstance(alt, bool) and alt < LOW_FT)
    if low and not pattern:
        flags.append("low")
    if loiter:
        flags.append("loiter")
    return flags


def shape_aircraft(raw: dict, loiter: bool = False) -> dict | None:
    lat, lon = _num(raw.get("lat")), _num(raw.get("lon"))
    if lat is None or lon is None:
        return None
    distance = _num(raw.get("dst"))
    if distance is None:
        distance = haversine_nm(lat, lon, HOME_LAT, HOME_LON)
    if distance > RADIUS_NM + 0.5:
        return None
    pattern = in_pattern(lat, lon)
    flags = _flags(raw, distance, pattern, loiter)
    withheld = "withheld" in flags
    flight = (raw.get("flight") or "").strip()
    severity = severity_for(flags, pattern, raw.get("category") or "", raw.get("t") or "")
    return {
        "hex": str(raw.get("hex") or "").lower(),
        "flight": "" if withheld else flight,
        "r": "" if withheld else (raw.get("r") or ""),
        "t": raw.get("t") or "",
        "desc": raw.get("desc") or "",
        "alt": raw.get("alt_baro"),
        "gs": raw.get("gs"),
        "track": raw.get("track"),
        "lat": round(lat, 4),
        "lon": round(lon, 4),
        "squawk": "" if withheld else str(raw.get("squawk") or ""),
        "dbFlags": int(raw.get("dbFlags") or 0),
        "emergency": raw.get("emergency") or "",
        "category": raw.get("category") or "",
        "distanceNm": round(float(distance), 1),
        "close": float(distance) <= CLOSE_NM,
        "pattern": pattern,
        "flags": flags,
        "severity": severity,
        "withheld": withheld,
    }


def is_rotor(category: str = "", type_code: str = "") -> bool:
    if (category or "").upper() == "A7":
        return True
    code = (type_code or "").upper()
    return code.startswith(("B06", "B407", "B412", "B429", "B430", "B206", "B212", "R22", "R44", "R66", "EC1", "EC3", "H60", "S76", "A109", "AW1"))


def severity_for(flags: list[str], pattern: str = "", category: str = "", type_code: str = "") -> str:
    """ALERT only for an emergency squawk, or loiter that is not a pattern helicopter."""
    if "emergency" in flags:
        return "ALERT"
    if "loiter" in flags and not pattern and not is_rotor(category, type_code):
        return "ALERT"
    return "STANDBY"


def loiter_hexes(current: list[dict], previous: list[dict] | None) -> set[str]:
    """Same hex with little net progress. The caller must pass a sample at least 30 minutes older."""
    if not previous:
        return set()
    prior = {row.get("hex"): row for row in previous if row.get("hex")}
    found = set()
    for row in current:
        old = prior.get(row.get("hex"))
        if not old or old.get("lat") is None or row.get("lat") is None:
            continue
        moved = haversine_nm(old["lat"], old["lon"], row["lat"], row["lon"])
        if moved < 3:
            found.add(row["hex"])
    return found


def prior_snapshot(snapshots: list[dict] | None, now: datetime) -> dict | None:
    """Newest stored sample at least 30 minutes earlier, and not more than six hours earlier.

    A refresh a few minutes ago is ignored. One snapshot cannot show a circle.
    """
    now_local = now.astimezone(d.CT)
    ordered = sorted(snapshots or [], key=lambda snap: snap.get("at") or "", reverse=True)
    for snap in ordered:
        try:
            at = datetime.fromisoformat(snap.get("at") or "")
        except ValueError:
            continue
        minutes = (now_local - at.astimezone(d.CT)).total_seconds() / 60
        if minutes < 30:
            continue
        if minutes > 360:
            break
        return snap
    return None


def _get_json(url: str) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "news-desk/1.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=40) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def _is_emergency(raw: dict) -> bool:
    squawk = str(raw.get("squawk") or "").strip()
    emergency = str(raw.get("emergency") or "").lower()
    if squawk in EMERGENCY_SQUAWK:
        return True
    return emergency in {"general", "lifeguard", "minfuel", "nordo", "unlawful", "downed"}


def shape_far(raw: dict, close_hexes: set[str] | None = None, force_military: bool = False) -> dict | None:
    """Military or emergency aircraft outside the 43 nm sample and inside 200 nm.

    Low altitude is not flagged. Those aircraft are over other airports.
    """
    lat, lon = _num(raw.get("lat")), _num(raw.get("lon"))
    if lat is None or lon is None:
        return None
    distance = haversine_nm(lat, lon, HOME_LAT, HOME_LON)
    if distance <= RADIUS_NM + 0.5 or distance > FAR_NM:
        return None
    hexid = str(raw.get("hex") or "").lower()
    if not hexid or hexid in (close_hexes or set()):
        return None
    bits = int(raw.get("dbFlags") or 0)
    military = force_military or bool(bits & 1)
    emergency = _is_emergency(raw)
    if not military and not emergency:
        return None
    flags = []
    if military:
        flags.append("military")
    if emergency:
        flags.append("emergency")
    withheld = bool(bits & 8)
    return {
        "hex": hexid,
        "flight": "" if withheld else (raw.get("flight") or "").strip(),
        "r": "" if withheld else (raw.get("r") or ""),
        "t": raw.get("t") or "",
        "desc": (raw.get("desc") or "")[:80],
        "alt": raw.get("alt_baro"),
        "track": raw.get("track"),
        "lat": round(lat, 4),
        "lon": round(lon, 4),
        "squawk": "" if withheld else str(raw.get("squawk") or ""),
        "distanceNm": round(distance, 1),
        "close": False,
        "flags": flags,
        "severity": "ALERT" if emergency else "STANDBY",
        "withheld": withheld,
        "far": True,
    }


def collect_far(mil_rows: list[dict] | None, squawk_rows: list[dict] | None, close_hexes: set[str] | None = None) -> list[dict]:
    """One row per hex. A military aircraft that is also an emergency keeps both flags."""
    found: dict[str, dict] = {}
    for raw in mil_rows or []:
        shaped = shape_far(raw, close_hexes, force_military=True)
        if shaped:
            found[shaped["hex"]] = shaped
    for raw in squawk_rows or []:
        shaped = shape_far(raw, close_hexes, force_military=False)
        if not shaped:
            continue
        prior = found.get(shaped["hex"])
        if not prior:
            found[shaped["hex"]] = shaped
            continue
        for flag in shaped["flags"]:
            if flag not in prior["flags"]:
                prior["flags"].append(flag)
        if "emergency" in prior["flags"]:
            prior["severity"] = "ALERT"
    rows = list(found.values())
    rows.sort(key=lambda row: row["distanceNm"])
    return rows


def fetch_far(close_hexes: set[str] | None = None) -> tuple[list[dict], str]:
    """Military feed plus the three emergency squawks. Failure returns no far aircraft."""
    try:
        mil_rows = _get_json(MIL).get("ac") or []
    except Exception as err:
        return [], f"Flybys beyond 43 nmi: {str(err).splitlines()[0][:180]}"
    squawk_rows = []
    squawk_err = ""
    for code in ("7500", "7600", "7700"):
        try:
            squawk_rows.extend(_get_json(SQK + code).get("ac") or [])
        except Exception as err:
            squawk_err = str(err).splitlines()[0][:140]
    note = f"Flybys emergency squawk: {squawk_err}" if squawk_err else ""
    return collect_far(mil_rows, squawk_rows, close_hexes), note


def fetch_raw() -> tuple[list[dict], str, str]:
    """adsb.lol first. adsb.fi only if that request fails. One request either way."""
    try:
        payload = _get_json(LOL)
        return payload.get("ac") or [], "adsb.lol", ""
    except Exception as err:
        lol_err = str(err).splitlines()[0][:180]
    try:
        payload = _get_json(FI)
        return payload.get("ac") or [], "adsb.fi", lol_err
    except Exception as err:
        raise RuntimeError(f"adsb.lol failed ({lol_err}); adsb.fi failed ({str(err).splitlines()[0][:160]})")


def build_snapshot(raw_rows: list[dict], now: datetime, source: str, previous: list[dict] | None = None) -> dict:
    preliminary = []
    for raw in raw_rows or []:
        shaped = shape_aircraft(raw, loiter=False)
        if shaped and shaped["hex"]:
            preliminary.append(shaped)
    circling = loiter_hexes(preliminary, previous) if previous else set()
    aircraft = []
    for raw in raw_rows or []:
        shaped = shape_aircraft(raw, loiter=(str(raw.get("hex") or "").lower() in circling))
        if shaped and shaped["hex"]:
            aircraft.append(shaped)
    aircraft.sort(key=lambda row: (row["severity"] != "ALERT", not row["flags"], row["distanceNm"]))
    local = now.astimezone(d.CT)
    return {
        "at": local.isoformat(timespec="seconds"),
        "label": local.strftime("%-I:%M %p CT").replace("AM", "AM").replace(" 0", " "),
        "day": local.strftime("%Y-%m-%d"),
        "dayLabel": local.strftime("%a %b %-d"),
        "source": source,
        "radiusNm": RADIUS_NM,
        "home": [HOME_LAT, HOME_LON],
        "aircraft": aircraft,
        "count": len(aircraft),
        "flagged": sum(1 for row in aircraft if row["flags"]),
    }


def prune_history(snapshots: list[dict], now: datetime) -> list[dict]:
    week = (now.astimezone(d.CT) - timedelta(days=7)).isoformat(timespec="seconds")
    quarter = (now.astimezone(d.CT) - timedelta(days=90)).isoformat(timespec="seconds")
    kept = []
    for snap in snapshots or []:
        at = snap.get("at") or ""
        if not at or at < quarter:
            continue
        if at < week:
            flagged = [row for row in snap.get("aircraft") or [] if row.get("flags")]
            if not flagged:
                continue
            snap = dict(snap)
            snap["aircraft"] = flagged
            snap["count"] = len(flagged)
        kept.append(snap)
    kept.sort(key=lambda snap: snap.get("at") or "", reverse=True)
    return kept[:600]


def window_fields(now: datetime, snapshots: list[dict], current_hexes: set[str]) -> tuple[int, str]:
    """How many tails are in the recent samples, and an honest name for that window."""
    now_local = now.astimezone(d.CT)
    oldest = 0.0
    hexes = set(current_hexes)
    saw_older = False
    for snap in snapshots or []:
        try:
            at = datetime.fromisoformat(snap.get("at") or "").astimezone(d.CT)
        except ValueError:
            continue
        minutes = (now_local - at).total_seconds() / 60
        if minutes < 1 or minutes > 60:
            continue
        saw_older = True
        oldest = max(oldest, minutes)
        hexes.update(row.get("hex") for row in snap.get("aircraft") or [] if row.get("hex"))
    if not saw_older:
        return len(hexes), ""
    if oldest >= 50:
        return len(hexes), "last hour"
    return len(hexes), f"last {max(1, round(oldest))} min"


def history_note(snapshots: list[dict]) -> str:
    """Say when samples were actually stored, including an afternoon refresh."""
    if not snapshots:
        return "No samples stored yet. A sample is saved only when the desk refreshes."
    by_day = {}
    for snap in sorted(snapshots, key=lambda row: row.get("at") or "", reverse=True):
        by_day.setdefault(snap.get("dayLabel") or snap.get("day") or "Earlier", []).append(snap.get("label") or "")
    parts = []
    for day, labels in by_day.items():
        times = ", ".join(label.replace(" CT", "") for label in labels if label)
        parts.append(f"{day} at {times} CT" if times else day)
    return "Samples on file: " + "; ".join(parts) + ". A sample is saved only when the desk refreshes."


def restamp_stored(snapshots: list[dict]) -> list[dict]:
    """Re-apply loiter using each snapshot's own clock. A 5-minute pair is not loiter."""
    ordered = sorted(snapshots or [], key=lambda snap: snap.get("at") or "")
    out = []
    for snap in ordered:
        try:
            when = datetime.fromisoformat(snap.get("at") or "")
        except ValueError:
            out.append(snap)
            continue
        prior = prior_snapshot([row for row in out], when)
        circling = loiter_hexes(snap.get("aircraft") or [], (prior or {}).get("aircraft"))
        fresh = dict(snap)
        aircraft = []
        for row in snap.get("aircraft") or []:
            item = dict(row)
            flags = [flag for flag in item.get("flags") or [] if flag != "loiter"]
            if item.get("hex") in circling:
                flags.append("loiter")
            item["flags"] = flags
            item["severity"] = severity_for(flags, item.get("pattern") or "", item.get("category") or "", item.get("t") or "")
            aircraft.append(item)
        fresh["aircraft"] = aircraft
        fresh["flagged"] = sum(1 for row in aircraft if row.get("flags"))
        out.append(fresh)
    out.sort(key=lambda snap: snap.get("at") or "", reverse=True)
    return out


def refresh(now: datetime, history: dict | None) -> tuple[dict, dict]:
    snapshots = list((history or {}).get("snapshots") or [])
    prior = prior_snapshot(snapshots, now)
    previous = (prior or {}).get("aircraft") or []
    try:
        raw_rows, source, fallback_note = fetch_raw()
        current = build_snapshot(raw_rows, now, source, previous)
        if fallback_note:
            current["fallbackNote"] = f"adsb.lol did not answer ({fallback_note}). This snapshot is from adsb.fi."
        gap = ""
    except Exception as err:
        current = build_snapshot([], now, "")
        current["gap"] = str(err).splitlines()[0][:220]
        gap = current["gap"]
        source = ""
    # adsb.fi is a live fallback only. Do not keep it in the history file.
    close_rows = list(current.get("aircraft") or [])
    close_hexes = {row.get("hex") for row in close_rows if row.get("hex")}
    far_rows, far_error = fetch_far(close_hexes)
    if far_error:
        current["farError"] = far_error
    current["nearCount"] = len(close_rows)
    current["farCount"] = len(far_rows)
    combined = close_rows + far_rows
    combined.sort(key=lambda row: (row["severity"] != "ALERT", not row["flags"], row.get("distanceNm") or 0))
    current["aircraft"] = combined
    current["count"] = len(combined)
    current["flagged"] = sum(1 for row in combined if row.get("flags"))
    if source == "adsb.lol" and (close_rows or not gap):
        snapshots.insert(0, {
            "at": current["at"],
            "label": current["label"],
            "day": current["day"],
            "dayLabel": current["dayLabel"],
            "source": current.get("source") or "",
            "radiusNm": RADIUS_NM,
            "aircraft": combined,
        })
    snapshots = prune_history(snapshots, now)
    count, label = window_fields(now, snapshots, {row.get("hex") for row in current.get("aircraft") or [] if row.get("hex")})
    current["lastHour"] = count
    current["windowLabel"] = label
    current["attribution"] = "Data © adsb.lol contributors"
    slim = dict(current)
    return slim, {"snapshots": snapshots, "note": history_note(snapshots)}
