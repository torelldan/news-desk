#!/usr/bin/env python3
"""Inflation, energy, a markets digest, and the kids' accounts. Missing keys do not fail the desk."""
from __future__ import annotations

import csv
import io
import json
import os
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime
from zoneinfo import ZoneInfo

import desklib as d

ET_ZONE = ZoneInfo("America/New_York")
FED_FALLBACK = {
    "low": 4.0,
    "high": 4.25,
    "asOf": "2026-12-09",
    "source": "FOMC statement, Dec 9, 2026",
    "label": "4.00–4.25%",
}
FRED_SERIES = {
    "cpi": "CPIAUCSL",
    "coreCpi": "CPILFESL",
    "corePce": "PCEPILFE",
    "unrate": "UNRATE",
    "mortgage": "MORTGAGE30US",
    "breakeven": "T5YIE",
}
ENERGY = (
    ("WTI", "CL=F"),
    ("Brent", "BZ=F"),
    ("Henry Hub", "NG=F"),
    ("RBOB gasoline", "RB=F"),
)
INDEXES = (("Nasdaq", "^IXIC"), ("Dow", "^DJI"), ("S&P 500", "^GSPC"), ("VTI", "VTI"))
KIDS_NOTES = (
    "$5,000 a year is the per-child contribution limit. Review it each January.",
    "Donated SpaceX shares cannot be sold for 5 years, or until the end of the year the child turns 17, whichever comes first.",
)
TAPE_CAP = 30


def api_key(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def pct_change(new, old) -> float | None:
    try:
        new_n, old_n = float(new), float(old)
    except (TypeError, ValueError):
        return None
    if old_n == 0:
        return None
    return round(100.0 * (new_n - old_n) / old_n, 2)


def points_change(points: list[dict], sessions: int) -> float | None:
    usable = [row for row in points or [] if row.get("price") not in (None, "")]
    if len(usable) <= sessions:
        return None
    return pct_change(usable[-1]["price"], usable[-1 - sessions]["price"])


def ytd_change(points: list[dict], year: int) -> float | None:
    usable = [row for row in points or [] if row.get("price") not in (None, "") and row.get("date")]
    if not usable:
        return None
    cutoff = f"{year}-01-01"
    base = None
    for row in usable:
        if row["date"] < cutoff:
            base = row
    if base is None:
        for row in usable:
            if str(row["date"]).startswith(str(year)):
                base = row
                break
    if base is None:
        return None
    return pct_change(usable[-1]["price"], base["price"])


def yield_change_bp(points: list[dict], sessions: int) -> float | None:
    usable = [row for row in points or [] if row.get("price") not in (None, "")]
    if len(usable) <= sessions:
        return None
    return round((float(usable[-1]["price"]) - float(usable[-1 - sessions]["price"])) * 100, 1)


def yoy_percent(rows: list[tuple[str, float]]) -> tuple[float, str] | None:
    """Year-over-year from monthly observations dated YYYY-MM-DD."""
    usable = []
    for day, value in rows or []:
        try:
            usable.append((str(day)[:10], float(value)))
        except (TypeError, ValueError):
            continue
    usable.sort()
    if len(usable) < 2:
        return None
    last_day, last_value = usable[-1]
    target = f"{int(last_day[:4]) - 1}-{last_day[5:7]}"
    prior = next((value for day, value in usable if day.startswith(target)), None)
    if not prior:
        return None
    return round(100.0 * (last_value / prior - 1), 2), last_day


def next_event(events: list[dict], now: datetime) -> dict | None:
    ct = now.astimezone(d.CT)
    coming = []
    for event in events or []:
        when = _event_time(event)
        if when and when >= ct:
            coming.append((when, event))
    if not coming:
        return None
    when, event = min(coming, key=lambda pair: pair[0])
    row = dict(event)
    row["at"] = when.isoformat(timespec="minutes")
    row["labelTime"] = when.astimezone(ET_ZONE).strftime("%a %b %-d, %-I:%M %p ET")
    return row


def _event_time(event: dict) -> datetime | None:
    day = str(event.get("date") or "")[:10]
    clock = str(event.get("time") or "00:00")
    zone = ZoneInfo(event.get("tz") or "America/New_York")
    try:
        hour, minute = [int(part) for part in clock.split(":", 1)]
        year, month, dom = [int(part) for part in day.split("-")]
        return datetime(year, month, dom, hour, minute, tzinfo=zone)
    except (TypeError, ValueError):
        return None


def fed_fallback() -> dict:
    row = dict(FED_FALLBACK)
    row["via"] = "fallback"
    return row


def apply_usa_policy(macro: dict, fed: dict) -> dict:
    """Replace the stale USA policy line. Other regions stay as they were."""
    doc = dict(macro or {})
    regions = dict(doc.get("regions") or {})
    usa = dict(regions.get("usa") or {})
    usa["policy"] = f"{fed.get('label') or 'n/a'} as of {fed.get('asOf') or 'n/a'}"
    regions["usa"] = usa
    doc["regions"] = regions
    return doc


def quote_card(name: str, symbol: str, quote: dict | None, year: int) -> dict:
    points = list((quote or {}).get("points") or [])
    return {
        "name": name,
        "symbol": symbol,
        "level": (quote or {}).get("level"),
        "asOf": (quote or {}).get("asOf") or "",
        "source": (quote or {}).get("source") or "",
        "day": (quote or {}).get("changePct") if (quote or {}).get("changePct") is not None else points_change(points, 1),
        "week": points_change(points, 5),
        "month": points_change(points, 21),
        "year": points_change(points, 252),
        "ytd": ytd_change(points, year),
    }


def _yield_ytd_bp(points: list[dict], year: int) -> float | None:
    usable = [row for row in points or [] if row.get("price") not in (None, "") and row.get("date")]
    if not usable:
        return None
    cutoff = f"{year}-01-01"
    base = None
    for row in usable:
        if row["date"] < cutoff:
            base = row
    if base is None:
        return None
    return round((float(usable[-1]["price"]) - float(base["price"])) * 100, 1)


def inflation_read(core, oil_week) -> str:
    if core is None and oil_week is None:
        return "Not enough fresh numbers for an inflation read."
    parts = []
    if oil_week is not None:
        if oil_week <= -3:
            parts.append(f"Oil is down {abs(oil_week):.1f}% this week")
        elif oil_week >= 3:
            parts.append(f"Oil is up {oil_week:.1f}% this week")
        else:
            parts.append(f"Oil is little changed this week ({oil_week:+.1f}%)")
    if core is not None:
        if core >= 2.5:
            tail = "core inflation stays near {:.1f}%: energy is easing the headline, and core is not there yet".format(core) if (oil_week or 0) < 0 else "core inflation stays near {:.1f}%".format(core)
            parts.append(tail)
        else:
            parts.append(f"core inflation is {core:.1f}%, near the Fed's 2% area")
    return _sentence(parts)


def rates_read(curve) -> str:
    if curve is None:
        return "Not enough fresh numbers for a rates read."
    if curve < 0:
        return f"The 10-year yield is {abs(curve):.2f} points below the 2-year: the curve is inverted."
    if curve < 0.25:
        return f"The 10-year yield is only {curve:.2f} points above the 2-year."
    return f"The 10-year yield sits {curve:.2f} points above the 2-year."


def stocks_read(nasdaq_week, dow_week) -> str:
    if nasdaq_week is None and dow_week is None:
        return "Not enough fresh numbers for a stocks read."
    if nasdaq_week is not None and dow_week is not None:
        if nasdaq_week < -1 and dow_week < -1:
            return f"Stocks are down this week: Nasdaq {nasdaq_week:.1f}%, Dow {dow_week:.1f}%."
        if nasdaq_week > 1 and dow_week > 1:
            return f"Stocks are up this week: Nasdaq {nasdaq_week:+.1f}%, Dow {dow_week:+.1f}%."
    lead = nasdaq_week if nasdaq_week is not None else dow_week
    name = "Nasdaq" if nasdaq_week is not None else "Dow"
    return f"{name} is {lead:+.1f}% this week."


def oil_read(week) -> str:
    if week is None:
        return "Not enough fresh numbers for an oil and gas read."
    if week <= -3:
        return f"Oil is down {abs(week):.1f}% this week."
    if week >= 3:
        return f"Oil is up {week:.1f}% this week."
    return f"Oil is little changed this week ({week:+.1f}%)."


def _sentence(parts: list[str]) -> str:
    if not parts:
        return "Not enough fresh numbers for a read."
    text = parts[0]
    if len(parts) > 1:
        text = text[0].upper() + text[1:] if text else text
        text = text.rstrip(".") + ", " + parts[1]
    if not text.endswith("."):
        text += "."
    return text[0].upper() + text[1:]


def weekly_recap(tape: list[dict], current: dict) -> str:
    dated = [row for row in tape or [] if row.get("date") and row.get("date") != current.get("date")]
    if not dated:
        return "A weekly recap appears after another saved check."
    old = dated[0]
    bits = []
    for key, label in (("wti", "WTI"), ("nasdaq", "Nasdaq")):
        change = pct_change(current.get(key), old.get(key))
        if change is None:
            continue
        bits.append(f"{label} {change:+.1f}%")
    if not bits:
        return "A weekly recap appears after another saved check."
    return f"Since {old['date']}: " + ", ".join(bits) + "."


def _get(url: str, timeout: int = 25) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "news-desk/1.0", "Accept": "application/json, text/csv, application/xml, */*"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _fred_observations(series_id: str, key: str, limit: int = 24) -> list[tuple[str, float]]:
    query = urllib.parse.urlencode({
        "series_id": series_id,
        "api_key": key,
        "file_type": "json",
        "sort_order": "desc",
        "limit": str(limit),
    })
    payload = json.loads(_get("https://api.stlouisfed.org/fred/series/observations?" + query).decode("utf-8", "replace"))
    rows = []
    for obs in payload.get("observations") or []:
        if obs.get("value") in (None, "."):
            continue
        rows.append((obs.get("date") or "", float(obs["value"])))
    rows.sort()
    return rows


def _fred_latest(series_id: str, key: str) -> dict | None:
    rows = _fred_observations(series_id, key, 4)
    if not rows:
        return None
    day, value = rows[-1]
    return {"value": value, "asOf": day}


def load_fed(key: str, previous: dict | None) -> tuple[dict, str]:
    fallback = fed_fallback()
    if not key:
        kept = dict((previous or {}).get("fed") or {})
        if kept.get("via") == "fred" and kept.get("label"):
            kept["kept"] = True
            return kept, ""
        return fallback, ""
    try:
        upper = _fred_latest("DFEDTARU", key)
        lower = _fred_latest("DFEDTARL", key)
    except Exception as err:
        kept = dict((previous or {}).get("fed") or fallback)
        kept["kept"] = True
        return kept, f"FRED fed funds: {str(err).splitlines()[0][:160]}"
    if not upper or not lower:
        return fallback, ""
    row = {
        "low": lower["value"],
        "high": upper["value"],
        "asOf": max(upper["asOf"], lower["asOf"]),
        "source": "FRED DFEDTARL / DFEDTARU",
        "label": f"{lower['value']:.2f}–{upper['value']:.2f}%",
        "via": "fred",
    }
    return row, ""


def load_inflation(key: str, previous: dict | None) -> tuple[dict, list[str]]:
    prior = dict((previous or {}).get("inflation") or {})
    if not key:
        if prior.get("cpi") or prior.get("coreCpi"):
            prior["note"] = ""
            prior["kept"] = True
            return prior, []
        return {"note": "Add FRED key to enable"}, []
    errors = []
    doc = {"note": ""}
    yoy_ids = {"cpi": "CPIAUCSL", "coreCpi": "CPILFESL", "corePce": "PCEPILFE"}
    for field, series in yoy_ids.items():
        try:
            measure = yoy_percent(_fred_observations(series, key, 18))
        except Exception as err:
            errors.append(f"FRED {series}: {str(err).splitlines()[0][:140]}")
            if prior.get(field):
                doc[field] = prior[field]
            continue
        if measure:
            value, day = measure
            doc[field] = {"value": value, "asOf": day}
        elif prior.get(field):
            doc[field] = prior[field]
    for field, series in (("unrate", "UNRATE"), ("mortgage", "MORTGAGE30US"), ("breakeven", "T5YIE")):
        try:
            latest = _fred_latest(series, key)
        except Exception as err:
            errors.append(f"FRED {series}: {str(err).splitlines()[0][:140]}")
            if prior.get(field):
                doc[field] = prior[field]
            continue
        if latest:
            doc[field] = latest
        elif prior.get(field):
            doc[field] = prior[field]
    return doc, errors


def load_curve(year: int, previous: dict | None) -> tuple[dict, str]:
    prior = dict((previous or {}).get("curve") or {})
    try:
        text = _get(
            "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
            f"daily-treasury-rates.csv/{year}/all?type=daily_treasury_yield_curve&field_tdr_date_value={year}&page&_format=csv"
        ).decode("utf-8", "replace")
        rows = list(csv.DictReader(io.StringIO(text)))
    except Exception as err:
        if prior:
            prior["kept"] = True
            return prior, f"Treasury curve: {str(err).splitlines()[0][:160]}"
        return {}, f"Treasury curve: {str(err).splitlines()[0][:160]}"
    usable = []
    for row in rows:
        try:
            month, day, y = [int(part) for part in (row.get("Date") or "").split("/")]
            stamp = f"{y:04d}-{month:02d}-{day:02d}"
            y2 = float(row["2 Yr"])
            y10 = float(row["10 Yr"])
        except (KeyError, TypeError, ValueError):
            continue
        usable.append({"date": stamp, "y2": y2, "y10": y10})
    usable.sort(key=lambda row: row["date"])
    if not usable:
        return prior, ""
    last = usable[-1]
    base = next((row for row in reversed(usable) if row["date"] < f"{year}-01-01"), usable[0])
    return {
        "asOf": last["date"],
        "y2": last["y2"],
        "y10": last["y10"],
        "curve": round(last["y10"] - last["y2"], 2),
        "y2YtdBp": round((last["y2"] - base["y2"]) * 100, 1),
        "y10YtdBp": round((last["y10"] - base["y10"]) * 100, 1),
        "source": "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/",
    }, ""


def load_yahoo_cards(names, year: int, previous: list[dict] | None) -> tuple[list[dict], list[str]]:
    import boards
    prior = {row.get("symbol"): row for row in previous or [] if row.get("symbol")}
    cards = []
    errors = []
    for name, symbol in names:
        quote = boards._yahoo(symbol, "2y")
        if not quote:
            if prior.get(symbol):
                kept = dict(prior[symbol])
                kept["kept"] = True
                cards.append(kept)
            errors.append(f"{name}: no quote")
            continue
        cards.append(quote_card(name, symbol, quote, year))
    return cards, errors


def google_news(query: str, limit: int = 4) -> list[dict]:
    url = "https://news.google.com/rss/search?q=" + urllib.parse.quote(query) + "&hl=en-US&gl=US&ceid=US:en"
    root = ET.fromstring(_get(url, timeout=25))
    rows = []
    for item in root.findall(".//item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        if not title:
            continue
        rows.append({"title": title, "url": link})
        if len(rows) >= limit:
            break
    return rows


def _eia(path: str, key: str, params: dict) -> dict | None:
    query = urllib.parse.urlencode({"api_key": key, "frequency": "weekly", "data[0]": "value", "length": "1", "sort[0][column]": "period", "sort[0][direction]": "desc", **params})
    payload = json.loads(_get(f"https://api.eia.gov/v2/{path}?{query}").decode("utf-8", "replace"))
    data = ((payload.get("response") or {}).get("data") or [None])[0]
    if not isinstance(data, dict) or data.get("value") in (None, ""):
        return None
    return {"value": data.get("value"), "asOf": data.get("period") or "", "unit": data.get("units") or ""}


def refresh(previous: dict | None, now: datetime, calendar: dict | None = None) -> tuple[dict, list[str]]:
    """Build the money desk. Returns the document and real failures only."""
    prev = previous or {}
    errors: list[str] = []
    year = now.astimezone(d.CT).year
    fred = api_key("FRED_API_KEY")
    eia = api_key("EIA_API_KEY")
    fed, fed_err = load_fed(fred, prev)
    if fed_err:
        errors.append(fed_err)
    inflation, inflation_errors = load_inflation(fred, prev)
    errors.extend(inflation_errors)
    energy, energy_errors = load_yahoo_cards(ENERGY, year, prev.get("energy"))
    for err in energy_errors:
        errors.append(f"Energy {err}")
    indexes, index_errors = load_yahoo_cards(INDEXES, year, prev.get("indexes"))
    for err in index_errors:
        errors.append(f"Markets {err}")
    curve, curve_err = load_curve(year, prev)
    if curve_err:
        errors.append(curve_err)
    eia_doc = dict(prev.get("eia") or {})
    if not eia:
        eia_doc = {"note": "Add EIA key for weekly gasoline and crude stocks."} if not eia_doc.get("gasoline") else {**eia_doc, "note": ""}
    else:
        try:
            gas = _eia("petroleum/pri/gnd/data/", eia, {"facets[duoarea][]": "NUS", "facets[product][]": "EPMR"})
            crude = _eia("petroleum/stoc/wstk/data/", eia, {"facets[duoarea][]": "NUS", "facets[product][]": "EPC0"})
            if gas:
                eia_doc["gasoline"] = gas
            if crude:
                eia_doc["crude"] = crude
            eia_doc["note"] = ""
        except Exception as err:
            errors.append(f"EIA: {str(err).splitlines()[0][:160]}")
            eia_doc["kept"] = True
    headlines = list(prev.get("kidsHeadlines") or [])
    try:
        found = google_news("Trump accounts") + google_news("SpaceX Trump account shares")
        if found:
            seen = set()
            headlines = []
            for row in found:
                if row["title"] in seen:
                    continue
                seen.add(row["title"])
                headlines.append(row)
            headlines = headlines[:6]
    except Exception as err:
        errors.append(f"Kids headlines: {str(err).splitlines()[0][:160]}")
    by_name = {row["name"]: row for row in energy + indexes}
    wti = by_name.get("WTI") or {}
    core = ((inflation.get("coreCpi") or {}).get("value"))
    curve_gap = curve.get("curve")
    nasdaq = by_name.get("Nasdaq") or {}
    dow = by_name.get("Dow") or {}
    tape = [row for row in (prev.get("tape") or []) if row.get("date") != now.astimezone(d.CT).date().isoformat()]
    today = now.astimezone(d.CT).date().isoformat()
    current_tape = {
        "date": today,
        "wti": wti.get("level"),
        "nasdaq": nasdaq.get("level"),
    }
    tape.append(current_tape)
    tape = tape[-TAPE_CAP:]
    cal = calendar or {}
    doc = {
        "checkedAt": now.astimezone(d.CT).isoformat(timespec="seconds"),
        "fed": fed,
        "inflation": inflation,
        "nextCpi": next_event(cal.get("cpi") or [], now),
        "nextFomc": next_event(cal.get("fomc") or [], now),
        "calendarNote": cal.get("note") or "",
        "energy": energy,
        "eia": eia_doc,
        "indexes": indexes,
        "curve": curve,
        "reads": {
            "inflation": inflation_read(core, wti.get("week")),
            "rates": rates_read(curve_gap),
            "oil": oil_read(wti.get("week")),
            "stocks": stocks_read(nasdaq.get("week"), dow.get("week")),
        },
        "recap": weekly_recap(tape[:-1], current_tape),
        "tape": tape,
        "kids": {
            "names": "Clara and Giovanna",
            "notes": list(KIDS_NOTES),
            "markets": [row for row in indexes if row.get("name") in {"S&P 500", "VTI"}],
            "headlines": headlines,
        },
    }
    return doc, errors[:8]
