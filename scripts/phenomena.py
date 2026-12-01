"""UAP, UFO, and USO lines for the phenomena section.

Official pages, NASA fireballs, the UAP Ledger index, and Google News.
NUFORC, MUFON, Enigma, and Reddit are not fetched. Enigma is outbound links only.
"""
from __future__ import annotations

import json
import re
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import desklib as d
from flybys import haversine_nm, HOME_LAT, HOME_LON

DOW_NEWS = "https://www.war.gov/DesktopModules/ArticleCS/RSS.ashx?ContentType=9&Site=945&max=200"
DOW_REPORTS = "https://www.war.gov/DesktopModules/ArticleCS/RSS.ashx?ContentType=5&Site=945&max=200"
FIREBALL = "https://ssd-api.jpl.nasa.gov/fireball.api"
LEDGER = "https://uapledger.com/feed.xml"
UA = {"User-Agent": "Mozilla/5.0", "Accept": "application/rss+xml, application/xml, application/json, */*"}
MAJOR = (
    "reuters", "associated press", "ap news", "bbc", "new york times", "wall street journal",
    "washington post", "bloomberg", "the guardian", "al jazeera", "cnn", "npr", "axios", "politico",
    "abc news", "cbs", "nbc",
)
ENIGMA_LINKS = (
    {"title": "Enigma Labs · Tennessee", "url": "https://enigmalabs.io/explore/united-states/tennessee"},
    {"title": "Enigma Labs · USO collection", "url": "https://enigmalabs.io/collection/1ac6fede-9cbe-49aa-8b44-169fd90b9e33"},
    {"title": "Enigma Labs map", "url": "https://app.enigmalabs.io/map"},
)


def is_uso(title: str, note: str = "") -> bool:
    blob = f"{title or ''} {note or ''}"
    if re.search(r"united service organizations", blob, re.I):
        return False
    if re.search(r"unidentified submerged|underwater uap", blob, re.I):
        return True
    return bool(re.search(r"\bUSO\b", blob) and re.search(r"\b(UAP|UFO|unidentified)\b", blob, re.I))


def _resolved(title: str, note: str = "") -> str:
    blob = f"{title or ''} {note or ''}"
    found = re.search(r"\b(?:resolved|identified|explained) as ([^.]{3,80})", blob, re.I)
    return found.group(1).strip() if found else ""


def _row(title, url, source, when: datetime | None, tier, scope, note="", severity="STANDBY") -> dict:
    local = when.astimezone(d.CT) if when else None
    return {
        "title": (title or "")[:180],
        "url": url or "",
        "source": source,
        "tier": tier,
        "scope": scope,
        "uso": is_uso(title, note),
        "severity": severity,
        "note": (note or "")[:320],
        "resolved": _resolved(title, note),
        "date": local.strftime("%Y-%m-%d") if local else "",
        "published": local.isoformat(timespec="seconds") if local else "",
        "label": d.ct_label(local, True) if local else "date not in the feed",
    }


def _parse_rss_date(text: str):
    try:
        return parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None


def _rss_items(url: str) -> list[dict]:
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=30) as resp:
        raw = resp.read()
    root = ET.fromstring(raw)
    rows = []
    for node in root.findall(".//item"):
        title = re.sub(r"\s+", " ", (node.findtext("title") or "")).strip()
        link = (node.findtext("link") or "").strip()
        when = _parse_rss_date(node.findtext("pubDate") or "")
        note = re.sub(r"<[^>]+>", " ", node.findtext("description") or "")
        note = re.sub(r"\s+", " ", note).strip()
        rows.append({"title": title, "url": link, "published": when, "note": note[:400]})
    return rows


def _dow(now: datetime, days: int = 45) -> tuple[list[dict], list[str]]:
    cutoff = now.astimezone(d.CT) - timedelta(days=days)
    rows, gaps = [], []
    for url, kind in ((DOW_NEWS, "news"), (DOW_REPORTS, "report")):
        try:
            items = _rss_items(url)
        except Exception as err:
            code = getattr(getattr(err, "code", None), "real", None) or getattr(err, "code", "")
            if code == 403 or "403" in str(err):
                gaps.append("Department of War RSS returned HTTP 403.")
            else:
                gaps.append(f"Department of War RSS ({kind}): {str(err).splitlines()[0][:140]}")
            continue
        kept = 0
        for item in items:
            blob = f"{item['title']} {item['note']}"
            if not re.search(r"\b(UAP|UFO|AARO|anomalous)\b", blob, re.I):
                continue
            when = item["published"]
            if when is None or when < cutoff:
                continue
            rows.append(_row(item["title"], item["url"], "Department of War", when, "T1", "world", item["note"]))
            kept += 1
        if kept == 0:
            gaps.append(f"Department of War {kind} RSS answered with no UAP item in the last {days} days.")
    return rows, gaps


def _fireballs(now: datetime, days: int = 30) -> tuple[list[dict], list[str]]:
    start = (now.date() - timedelta(days=days)).isoformat()
    url = f"{FIREBALL}?date-min={start}&limit=20"
    try:
        req = urllib.request.Request(url, headers=UA)
        with urllib.request.urlopen(req, timeout=25) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception as err:
        return [], [f"NASA JPL fireballs: {str(err).splitlines()[0][:140]}"]
    fields = payload.get("fields") or []
    rows = []
    for values in payload.get("data") or []:
        rec = dict(zip(fields, values))
        try:
            lat = float(rec.get("lat") or 0)
            lon = float(rec.get("lon") or 0)
            if str(rec.get("lat-dir") or "").upper().startswith("S"):
                lat = -abs(lat)
            if str(rec.get("lon-dir") or "").upper().startswith("W"):
                lon = -abs(lon)
        except (TypeError, ValueError):
            lat = lon = None
        when = None
        try:
            when = datetime.fromisoformat(str(rec.get("date") or "").replace(" ", "T")).replace(tzinfo=timezone.utc)
        except ValueError:
            when = None
        away = ""
        if lat is not None and lon is not None:
            miles = haversine_nm(lat, lon, HOME_LAT, HOME_LON)
            away = f" About {miles:.0f} nm from 37179."
        title = f"NASA fireball {rec.get('date') or ''}".strip()
        note = f"Energy {rec.get('energy') or 'n/a'}.{away}"
        rows.append(_row(title, "https://ssd-api.jpl.nasa.gov/fireball.api", "NASA/JPL", when, "T1", "world", note))
    if not rows:
        return [], [f"NASA JPL lists no fireballs in the last {days} days."]
    return rows, []


def _ledger(now: datetime) -> tuple[list[dict], list[str]]:
    try:
        items = _rss_items(LEDGER)
    except Exception as err:
        return [], [f"UAP Ledger: {str(err).splitlines()[0][:140]}"]
    stamps = [item["published"].isoformat() for item in items if item.get("published")]
    clustered = len(set(stamp[:16] for stamp in stamps)) <= 2 and len(stamps) >= 4
    rows = []
    for item in items[:6]:
        note = item["note"]
        if clustered:
            note = (note + " " if note else "") + "UAP Ledger indexed this with a batch timestamp. That clock is not the hearing date, and this is not a new event today."
            when = None
        else:
            when = item["published"]
        rows.append(_row(item["title"], item["url"], "UAP Ledger", when, "T3", "world", note))
    return rows, []


def _press(now: datetime) -> tuple[list[dict], list[str]]:
    import boards
    rows, gaps = [], []
    queries = (
        ("world", '(UAP OR UFO OR AARO OR "unidentified anomalous") when:14d'),
        ("local", '(UFO OR UAP OR "unidentified flying" OR "unidentified anomalous" OR "unidentified aerial") (Nashville OR "Williamson" OR "Spring Hill" OR "Thompson\'s Station" OR "Columbia, Tennessee" OR "Middle Tennessee") when:21d'),
    )
    for scope, query in queries:
        try:
            found = boards._headlines(query, now, retain_days=21, limit=12)
        except Exception as err:
            gaps.append(f"Phenomena news ({scope}): {str(err).splitlines()[0][:140]}")
            continue
        kept = 0
        for item in found:
            title = item.get("title") or ""
            if boards.desk_filler(title) or re.search(r"\b(what is|explainer|top \d+|sightings ranked)\b", title, re.I):
                continue
            if not re.search(r"\b(UAP|UFO|AARO)\b|unidentified (flying|aerial|anomalous|submerged)", title, re.I):
                continue
            if re.search(r"space shuttle columbia|columbia county|unidentified (man|woman|person|suspect|victim)", title, re.I):
                continue
            source = item.get("source") or ""
            major = any(name in source.lower() for name in MAJOR)
            if scope == "world" and not major:
                continue
            when = d.parse_pubdate(item.get("published") or "") or now
            tier = "T2" if major else "T3"
            rows.append(_row(title, item.get("url") or "", source or "Google News", when, tier, scope, ""))
            kept += 1
            if kept >= 8:
                break
        if scope == "local" and kept == 0:
            gaps.append("No structured local UAP report. The local tab is news only, and this refresh found none.")
    return rows, gaps


def fetch(now: datetime) -> dict:
    items, gaps = [], []
    for grab in (_dow, _fireballs, _ledger, _press):
        try:
            rows, notes = grab(now)
        except Exception as err:
            gaps.append(str(err).splitlines()[0][:180])
            continue
        items.extend(rows)
        gaps.extend(notes)
    rank = {"T1": 0, "T2": 1, "T3": 2, "T4": 3}
    items.sort(key=lambda row: row.get("published") or "", reverse=True)
    items.sort(key=lambda row: rank.get(row.get("tier") or "T4", 9))
    return {
        "items": items,
        "gaps": [gap for gap in gaps if gap],
        "links": list(ENIGMA_LINKS),
        "note": "T1 is Department of War, AARO, or NASA. T2 is a major outlet. T3 is an index or a community map. Enigma is a link only; the page does not fetch it.",
    }
