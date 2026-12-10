#!/usr/bin/env python3
"""Fetch public podcast, Substack, site, and X sources into data/.

Read-only. Public posts only. This script never calls an X direct-message
endpoint and never reads private messages. If X_BEARER_TOKEN is missing, X is
skipped and the desk shows "X feed offline".
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import desklib as d

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
SOURCES_PATH = Path(__file__).resolve().parent / "sources.json"
UA = "news-desk/1.0 (+https://github.com/torelldan/news-desk)"
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
BROWSER_HEADERS = {
    "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
ITUNES = "{http://www.itunes.com/dtds/podcast-1.0.dtd}"
DC = "{http://purl.org/dc/elements/1.1/}"
CONTENT = "{http://purl.org/rss/1.0/modules/content/}encoded"
X_API = "https://api.x.com"
HUBERMAN_PAUSE = 0.3


def load_json(path: Path, default):
    if not path.exists():
        return default
    return json.loads(path.read_text())


def save_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text)
    tmp.replace(path)


def get_bytes(url: str, timeout: int = 45, headers: dict | None = None, user_agent: str | None = None) -> tuple[bytes, str, int]:
    last = None
    for attempt in range(2):
        base = {"User-Agent": user_agent or UA, "Accept": "*/*"}
        if headers:
            base.update(headers)
        req = urllib.request.Request(url, headers=base)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read(), resp.geturl(), getattr(resp, "status", 200)
        except urllib.error.HTTPError as err:
            if err.code < 500 and err.code != 429:
                raise
            last = err
        except (urllib.error.URLError, TimeoutError, ConnectionError) as err:
            last = err
        time.sleep(1.1 * (attempt + 1))
    raise last


def parse_xml(raw: bytes) -> ET.Element:
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    try:
        return ET.fromstring(raw)
    except ET.ParseError:
        text = raw.decode("utf-8", "replace")
        text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)
        return ET.fromstring(text)


def item_link(item: ET.Element) -> str:
    link = d.http_url(item.findtext("link") or "")
    if link:
        return link
    guid = item.find("guid")
    if guid is not None and (guid.attrib.get("isPermaLink", "true").lower() != "false"):
        link = d.http_url(guid.text or "")
        if link:
            return link
    enc = item.find("enclosure")
    if enc is not None:
        return d.http_url(enc.attrib.get("url") or "")
    return ""


def item_note(item: ET.Element) -> str:
    """Prefer the description. If that is only an ad-choice stub, use the encoded show notes."""
    description = item.findtext("description") or ""
    summary = item.findtext(f"{ITUNES}summary") or ""
    raw = description if len(d.strip_html(description)) >= len(d.strip_html(summary)) else summary
    if len(d.clean_note(raw)) >= 40:
        return raw
    encoded = item.findtext(CONTENT) or ""
    if encoded and len(d.clean_note(encoded)) >= 40:
        return encoded
    return raw or encoded


def stamp_item(source_id, source_name, lane, kind, title, guest, note, url, when, time_known, extra_tags=None) -> dict:
    when = d.to_ct(when)
    item = {
        "id": d.make_id(source_id, url),
        "kind": kind,
        "lane": lane,
        "sourceId": source_id,
        "source": source_name,
        "title": re.sub(r"\s+", " ", title or "").strip() or source_name,
        "guest": guest or "",
        "note": note or "",
        "url": url,
        "published": when.isoformat(timespec="seconds"),
        "date": when.strftime("%Y-%m-%d"),
        "label": d.ct_label(when, time_known),
        "weekday": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"][when.weekday()],
        "timeKnown": bool(time_known),
    }
    item["tags"] = d.tags_for(item, extra_tags)
    return item


def fetch_feed_items(spec: dict, lane: str, kind: str, now: datetime, user_agent: str | None = None, extra_headers: dict | None = None) -> tuple[list[dict], str, str]:
    raw, _final, _status = get_bytes(spec["feed"], timeout=60, headers=extra_headers, user_agent=user_agent)
    return fetch_feed_from_raw(spec, lane, kind, now, raw)


def fetch_feed_from_raw(spec: dict, lane: str, kind: str, now: datetime, raw: bytes) -> tuple[list[dict], str, str]:
    root = parse_xml(raw)
    channel = root.find("channel")
    if channel is None:
        raise RuntimeError("RSS channel missing")
    channel_title = re.sub(r"\s+", " ", (channel.findtext("title") or "")).strip()
    if d.channel_rejected(channel_title, spec.get("rejectChannel") or []):
        raise RuntimeError(f"refusing channel {channel_title!r}")
    home = d.http_url(channel.findtext("link") or "") or spec["feed"]
    retain_days = int(spec.get("_retain", 120))
    cutoff_date = (now.date() - timedelta(days=retain_days)).isoformat()
    skips = {"title": 0, "promo": 0, "trailer": 0, "nolink": 0, "nodate": 0, "old": 0}
    items: list[dict] = []
    for node in channel.findall("item"):
        title = re.sub(r"\s+", " ", (node.findtext("title") or "")).strip()
        episode_type = (node.findtext(f"{ITUNES}episodeType") or "").strip().lower()
        if episode_type == "trailer":
            skips["trailer"] += 1
            continue
        if d.title_skipped(title, spec.get("skipTitle") or []):
            skips["title"] += 1
            continue
        raw_note = item_note(node)
        plain = d.strip_html(raw_note)
        if d.is_cross_promo(title, plain):
            skips["promo"] += 1
            continue
        link = item_link(node)
        if not link:
            skips["nolink"] += 1
            continue
        published = d.parse_pubdate(node.findtext("pubDate") or node.findtext(f"{DC}date") or "")
        if published is None:
            skips["nodate"] += 1
            continue
        if published.strftime("%Y-%m-%d") < cutoff_date:
            skips["old"] += 1
            continue
        guest = d.guest_from_title(title)
        note = d.clean_note(plain)
        items.append(stamp_item(
            spec["id"], spec["name"], lane, kind, title, guest, note, link, published, True,
        ))
    print(f"  {spec['id']}: {len(items)} kept, skips {skips}, channel {channel_title!r}")
    return items, home, channel_title


def huberman_note_from_html(html: str) -> str:
    """First official episode-note paragraphs, else the page meta description. Never the transcript."""
    text = ""
    match = re.search(r'class="rich-text-episode-notes[^"]*"[^>]*>([\s\S]*?)</div>', html)
    if match:
        block = re.split(r"<h[1-6]\b", match.group(1), maxsplit=1, flags=re.I)[0]
        paragraphs = re.findall(r"<p[^>]*>([\s\S]*?)</p>", block, flags=re.I)
        text = " ".join(d.strip_html(part) for part in paragraphs if d.strip_html(part))
    if len(text) < 40:
        for tag in re.findall(r"<meta\b[^>]*>", html, re.I):
            if re.search(r'\bname="description"', tag, re.I):
                content = re.search(r'\bcontent="([^"]*)"', tag, re.I)
                if content:
                    text = d.strip_html(content.group(1))
                    break
    return d.clean_note(text)


def fetch_huberman(spec: dict, now: datetime, cache: dict) -> tuple[list[dict], dict]:
    raw, _final, _status = get_bytes(spec["list"], timeout=45)
    html = raw.decode("utf-8", "replace")
    pattern = re.compile(
        r'href="(/episode/[^"]+)"[\s\S]*?chip-category="([^"]*)"[\s\S]*?fs-list-field="date"[^>]*>([^<]+)</div>[\s\S]*?card-title[^>]*>(.*?)</h2>',
        re.I,
    )
    cards = pattern.findall(html)
    if not cards:
        raise RuntimeError("Huberman listing returned no episode cards")
    retain_days = int(spec.get("_retain", 120))
    cutoff_date = (now.date() - timedelta(days=retain_days)).isoformat()
    items = []
    seen_paths = set()
    fetched = 0
    for path, category, date_text, title_html in cards:
        if path in seen_paths:
            continue
        seen_paths.add(path)
        try:
            naive = datetime.strptime(re.sub(r"\s+", " ", date_text).strip(), "%B %d, %Y")
        except ValueError:
            continue
        when = datetime(naive.year, naive.month, naive.day, 12, 0, tzinfo=d.CT)
        if when.strftime("%Y-%m-%d") < cutoff_date:
            continue
        url = "https://www.hubermanlab.com" + path
        title = d.strip_html(title_html)
        note = cache.get(url) or ""
        if len(note) < 40:
            time.sleep(HUBERMAN_PAUSE)
            try:
                page, _u, _s = get_bytes(url, timeout=30)
                note = huberman_note_from_html(page.decode("utf-8", "replace"))
                fetched += 1
            except Exception as err:
                print(f"  huberman page failed {url}: {err}")
                note = ""
            if note:
                cache[url] = note
        extra = []
        cat = (category or "").lower()
        if "essential" in cat:
            extra.append("essentials")
        elif "solo" in cat:
            extra.append("solo")
        elif "guest" in cat:
            extra.append("guest")
        items.append(stamp_item(
            spec["id"], spec["name"], "podcast", "episode", title,
            d.guest_from_title(title), note, url, when, False, extra,
        ))
    print(f"  huberman: {len(items)} kept, {fetched} episode pages fetched")
    return items, cache


def http_error_body(err: urllib.error.HTTPError) -> str:
    try:
        raw = err.read()
    except Exception:
        return ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", "replace")
    return str(raw or "")


def x_offline(info: dict) -> dict:
    return {
        "online": False,
        "note": "X feed offline",
        "reason": info.get("reason") or "",
        "status": info.get("status"),
        "title": info.get("title") or "",
        "detail": info.get("detail") or "",
    }


def tweet_skip_reason(tweet: dict, cutoff_date: str) -> str | None:
    """Why a public post is left out. None means keep it. Retweets and replies are never kept."""
    refs = tweet.get("referenced_tweets") or []
    kinds = {str(ref.get("type") or "") for ref in refs if isinstance(ref, dict)}
    text = ((tweet.get("note_tweet") or {}).get("text")) or tweet.get("text") or ""
    if "retweeted" in kinds or "replied_to" in kinds or str(text).lower().startswith("rt @"):
        return "repost"
    created = d.parse_pubdate(tweet.get("created_at") or "")
    if created is None:
        return "nodate"
    if created.strftime("%Y-%m-%d") < cutoff_date:
        return "old"
    if not str(tweet.get("id") or "").isdigit():
        return "nolink"
    return None


def x_get(path: str, token: str, params: dict) -> dict:
    """Public X API call. Authorization is a Bearer header and is never logged."""
    safe = d.assert_public_x_path(path)
    query = urllib.parse.urlencode(params)
    url = X_API + safe + ("?" + query if query else "")
    raw, _final, _status = get_bytes(url, timeout=30, headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    })
    return json.loads(raw.decode("utf-8"))


def fetch_x(accounts: list[dict], token: str, now: datetime, retain_days: int) -> tuple[list[dict], dict]:
    token = d.normalize_bearer(token)
    if not token:
        print("  X_BEARER_TOKEN is not set. Skipping X.")
        return [], {"online": False, "note": "X feed offline", "reason": "missing X_BEARER_TOKEN"}
    cutoff_date = (now.date() - timedelta(days=retain_days)).isoformat()
    handles = [a["handle"] for a in accounts]
    by_handle = {a["handle"].lower(): a for a in accounts}
    found_users = []
    try:
        for batch in d.username_batches(handles):
            found = x_get("/2/users/by", token, {"usernames": ",".join(batch)})
            found_users.extend(found.get("data") or [])
            for item in found.get("errors") or []:
                if isinstance(item, dict):
                    print(f"  X user skip: {item.get('value') or ''} {item.get('title') or item.get('detail') or ''}".rstrip())
    except urllib.error.HTTPError as err:
        info = d.describe_x_error(err.code, http_error_body(err), token)
        print(f"  X lookup failed: {info['reason']}")
        return [], x_offline(info)
    except Exception as err:
        reason = d.scrub_secret(str(err), token)
        print(f"  X lookup failed: {reason}")
        return [], {"online": False, "note": "X feed offline", "reason": reason}
    posts: list[dict] = []
    errors = []
    tweet_failure = None
    for user in found_users:
        handle = user.get("username") or ""
        spec = by_handle.get(handle.lower())
        uid = str(user.get("id") or "")
        if not spec or not uid.isdigit():
            continue
        try:
            payload = x_get(
                f"/2/users/{uid}/tweets",
                token,
                {
                    "max_results": "10",
                    "exclude": "retweets,replies",
                    "tweet.fields": "created_at,referenced_tweets,note_tweet",
                },
            )
            if not payload.get("data"):
                print(f"  X @{handle}: timeline empty with exclude, retrying without it")
                payload = x_get(
                    f"/2/users/{uid}/tweets",
                    token,
                    {
                        "max_results": "10",
                        "tweet.fields": "created_at,referenced_tweets,note_tweet",
                    },
                )
        except urllib.error.HTTPError as err:
            info = d.describe_x_error(err.code, http_error_body(err), token)
            tweet_failure = info
            errors.append(f"@{handle}: {info['reason']}")
            print(f"  X @{handle} failed: {info['reason']}")
            continue
        except Exception as err:
            reason = d.scrub_secret(str(err), token)
            errors.append(f"@{handle}: {reason}")
            print(f"  X @{handle} failed: {reason}")
            continue
        rows = payload.get("data") or []
        dropped = {"repost": 0, "nodate": 0, "old": 0, "nolink": 0}
        kept_here = 0
        for tweet in rows:
            reason = tweet_skip_reason(tweet, cutoff_date)
            if reason:
                dropped[reason] = dropped.get(reason, 0) + 1
                continue
            text = ((tweet.get("note_tweet") or {}).get("text")) or tweet.get("text") or ""
            text = re.sub(r"\s+", " ", text).strip()
            created = d.parse_pubdate(tweet.get("created_at") or "")
            url = f"https://x.com/{handle}/status/{tweet.get('id')}"
            title = text[:90] + ("…" if len(text) > 90 else "")
            posts.append(stamp_item(
                spec["id"], spec["name"], "x", "x", title or f"@{handle}", "",
                d.clean_note(text, limit=2000), url, created, True, [f"@{handle}"],
            ))
            kept_here += 1
        meta = payload.get("meta") or {}
        print(
            f"  X @{handle}: api={meta.get('result_count', len(rows))} kept={kept_here} dropped={dropped}"
        )
        if rows and kept_here == 0:
            print(f"  X @{handle}: sample created_at={rows[0].get('created_at')!r}")
    status = {"online": True, "note": "", "reason": "", "errors": errors}
    if found_users and errors and not posts and len(errors) >= len(found_users):
        status = x_offline(tweet_failure or {"reason": errors[0]})
        status["reason"] = "; ".join(errors)
    print(f"  X: {len(posts)} public posts, accounts {len(found_users)}")
    return posts, status


def fetch_pages(spec: dict, now: datetime, previous: dict) -> tuple[dict, list[dict]]:
    label = d.ct_label(now, True)
    prev_rows = {row.get("id"): row for row in (previous.get("pages") or [])}
    rows = []
    changes = []
    for page in spec["pages"]:
        prior = prev_rows.get(page["id"]) or {}
        row = {
            "id": page["id"],
            "name": page["name"],
            "url": page["url"],
            "finalUrl": prior.get("finalUrl") or page["url"],
            "hash": prior.get("hash") or "",
            "status": "error",
            "changed": False,
            "checkedAt": now.isoformat(timespec="seconds"),
            "checkedLabel": label,
            "error": None,
        }
        try:
            raw, final, _status = get_bytes(page["url"], timeout=30)
            digest = d.page_hash(raw.decode("utf-8", "replace"))
            row["finalUrl"] = final or page["url"]
            row["hash"] = digest
            row["error"] = None
            old = prior.get("hash") or ""
            if not old:
                row["status"] = "baseline"
                row["changed"] = False
            elif old == digest:
                row["status"] = "unchanged"
                row["changed"] = False
            else:
                row["status"] = "changed"
                row["changed"] = True
                change = stamp_item(
                    "carota-site", "Carota Wealth", "site", "page",
                    f"{page['name']} page changed", "",
                    "Official page copy changed since the previous check.",
                    page["url"], now, True, ["page-change", page["id"]],
                )
                change["id"] = d.make_id("carota-site", page["url"] + "#" + digest[:12])
                changes.append(change)
        except Exception as err:
            row["error"] = str(err)
            row["status"] = "error"
            print(f"  page {page['id']} failed: {err}")
        rows.append(row)
    print("  pages: " + ", ".join(f"{r['id']}={r['status']}" for r in rows))
    return {"checkedAt": now.isoformat(timespec="seconds"), "pages": rows}, changes


def curl_bytes(url: str, timeout: int = 45, headers: dict | None = None, user_agent: str | None = None) -> tuple[bytes, str, int]:
    """Fetch through curl. GitHub Actions' Python TLS handshake is rejected by Substack's Cloudflare."""
    cmd = [
        "curl", "-sS", "--compressed", "--http1.1", "-L",
        "--max-time", str(int(timeout)),
        "-A", user_agent or BROWSER_UA,
        "-w", "\n%{http_code}",
    ]
    for key, value in (headers or {}).items():
        cmd.extend(["-H", f"{key}: {value}"])
    cmd.append(url)
    proc = subprocess.run(cmd, capture_output=True, timeout=timeout + 10)
    if proc.returncode != 0 and not proc.stdout:
        err = proc.stderr.decode("utf-8", "replace").strip()[:300]
        raise urllib.error.URLError(f"curl exit {proc.returncode}: {err}")
    raw = proc.stdout
    body, _, code_raw = raw.rpartition(b"\n")
    try:
        code = int(code_raw.strip() or "0")
    except ValueError:
        code = 0
    if code >= 400 or code == 0:
        raise urllib.error.HTTPError(url, code or 0, f"HTTP {code}", hdrs=None, fp=None)
    return body, url, code


def _carota_title_key(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).strip()


def _carry_carota_dates(items: list[dict], previous: list[dict]) -> list[dict]:
    """A section with no pubDate keeps the day we first saved that title."""
    known = {}
    for row in previous or []:
        key = _carota_title_key(row.get("title") or "")
        if key and key not in known:
            known[key] = row
    for item in items:
        prior = known.get(_carota_title_key(item.get("title") or ""))
        if not prior:
            continue
        for field in ("published", "date", "label", "weekday", "timeKnown"):
            if prior.get(field) not in (None, ""):
                item[field] = prior[field]
    return items


def _dedupe_carota(items: list[dict]) -> list[dict]:
    chosen = {}
    order = []
    for item in items:
        key = _carota_title_key(item.get("title") or "")
        if not key or not d.http_url(item.get("url") or ""):
            continue
        if key not in chosen:
            order.append(key)
            chosen[key] = item
            continue
        old = chosen[key]
        # Prefer a real essay URL (/p/ or a dated post) over a page fragment when titles match.
        old_essay = "/p/" in (old.get("url") or "")
        new_essay = "/p/" in (item.get("url") or "")
        if new_essay and not old_essay:
            chosen[key] = item
        elif old_essay == new_essay and len(item.get("note") or "") > len(old.get("note") or ""):
            chosen[key] = item
    return [chosen[key] for key in order]


def _sections_from_html(html: str, page_url: str, now: datetime, spec: dict) -> list[dict]:
    """Research-desk headings plus any article/JSON-LD posts on the page."""
    items = []
    seen = set()

    def add(title, summary, url, when):
        title = re.sub(r"\s+", " ", title or "").strip()
        summary = re.sub(r"\s+", " ", summary or "").strip()
        url = d.http_url(url or "")
        key = _carota_title_key(title)
        if not title or not url or not key or key in seen or len(summary) < 40:
            return
        seen.add(key)
        items.append(stamp_item(
            spec["id"], spec["name"], "substack", "substack", title, "", summary[:700], url, when, False,
        ))

    for block in re.findall(r'<script type="application/ld\+json">(.*?)</script>', html, re.S | re.I):
        try:
            payload = json.loads(block)
        except json.JSONDecodeError:
            continue
        nodes = payload if isinstance(payload, list) else [payload]
        for node in nodes:
            if not isinstance(node, dict):
                continue
            kind = str(node.get("@type") or "")
            if kind not in {"Article", "BlogPosting", "NewsArticle"}:
                continue
            when = d.parse_pubdate(str(node.get("datePublished") or "")) or now
            add(node.get("headline") or node.get("name"), node.get("description") or "", node.get("url") or page_url, when)

    cleaned = re.sub(r"<style[\s\S]*?</style>", " ", html, flags=re.I)
    for match in re.finditer(r'class="sec-title"[^>]*>(.*?)</h2>', cleaned, re.S | re.I):
        title = re.sub(r"<[^>]+>", " ", match.group(1))
        title = re.sub(r"\s+", " ", title).strip()
        chunk = cleaned[match.end():match.end() + 800]
        sub = re.search(r'class="sec-sub"[^>]*>(.*?)</p>', chunk, re.S | re.I)
        summary = re.sub(r"<[^>]+>", " ", sub.group(1)) if sub else ""
        slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
        base = page_url.split("#")[0].rstrip("/")
        add(title, summary, f"{base}#{slug}", now)
    return items


def _carota_page_urls() -> list[str]:
    urls = []
    try:
        raw, _final, _status = get_bytes("https://carotawealth.com/sitemap.xml", timeout=30)
        for loc in re.findall(r"<loc>\s*([^<]+)\s*</loc>", raw.decode("utf-8", "replace")):
            if loc not in urls:
                urls.append(loc.strip())
    except Exception as err:
        print(f"  carota sitemap: {err}")
    for extra in (
        "https://carotawealth.com/research",
        "https://carotawealth.com/insights",
        "https://carotawealth.com/blog",
        "https://carotawealth.com/news",
    ):
        if extra not in urls:
            urls.append(extra)
    return urls


def fetch_carota(spec: dict, now: datetime, previous: list | None = None) -> tuple[list[dict], str, str]:
    """Read carotawealth.com with urllib. Do not call the Substack host."""
    site_items = []
    seen_paths = set()
    for url in _carota_page_urls():
        if "substack.com" in url:
            continue
        path = urllib.parse.urlparse(url).path.rstrip("/") or "/"
        if path in seen_paths:
            continue
        seen_paths.add(path)
        try:
            raw, final, _status = get_bytes(url, timeout=30)
        except urllib.error.HTTPError as err:
            if err.code == 404:
                continue
            print(f"  carota page {url}: HTTP {err.code}")
            continue
        except Exception as err:
            print(f"  carota page {url}: {err}")
            continue
        html = raw.decode("utf-8", "replace")
        if "<html" not in html.lower() and "<urlset" in html.lower():
            continue
        found = _sections_from_html(html, final or url, now, spec)
        print(f"  carota page {final or url}: {len(found)} sections")
        site_items.extend(found)
    cached = [row for row in (previous or []) if row.get("sourceId") == spec["id"] or row.get("kind") == "substack"]
    site_items = _carry_carota_dates(site_items, cached)
    merged = _dedupe_carota(site_items + cached)
    cutoff = (now.date() - timedelta(days=int(spec.get("_retain") or 120))).isoformat()
    merged = [row for row in merged if (row.get("date") or "") >= cutoff]
    merged.sort(key=lambda row: row.get("published") or "", reverse=True)
    print(f"  carota site sections {len(site_items)}; with cached posts {len(merged)}; substack feed not requested")
    if not merged and not site_items:
        raise RuntimeError("carotawealth.com returned no articles and no cache was available")
    return merged, "https://carotawealth.com/research", "Carota Wealth"


def keep_source(previous: list[dict], source_id: str) -> list[dict]:
    return [row for row in previous if row.get("sourceId") == source_id]


def source_row(spec_id, name, short, lane, url, subtitle, items, offline=False) -> dict:
    latest = None
    for item in items:
        if latest is None or (item.get("published") or "") > (latest.get("published") or ""):
            latest = item
    return {
        "id": spec_id,
        "name": name,
        "short": short,
        "lane": lane,
        "url": url,
        "subtitle": subtitle or "",
        "lastLabel": (latest or {}).get("label") or "",
        "lastDate": (latest or {}).get("date") or "",
        "count": len(items),
        "offline": bool(offline),
    }


def _slim(item, note=None, section=""):
    return {
        "id": item.get("id") or "",
        "title": item.get("title") or item.get("name") or "",
        "url": item.get("url") or item.get("source") or "",
        "source": item.get("source") or "",
        "label": item.get("label") or "",
        "published": item.get("published") or "",
        "date": item.get("date") or "",
        "severity": item.get("severity") or "",
        "kind": item.get("kind") or "",
        "note": item.get("note") if note is None else note,
        "section": section or item.get("lane") or item.get("kind") or "",
    }


def _headlines_of(markets):
    rows = []
    for region in (markets or {}).get("regions") or []:
        for head in region.get("headlines") or []:
            row = dict(head)
            row["section"] = (region.get("name") or "Markets") + " headlines"
            rows.append(row)
    return rows


def desk_changes(now, prev_meta, prev_seen, change_items, page_changes, prev_markets, markets, prev_threats, threats, prev_science, science):
    """What is different since the previous saved desk, grouped for the page."""
    prev_ids = set(prev_seen or [])
    for bucket in (
        (prev_threats or {}).get("items") or [],
        (prev_science or {}).get("items") or [],
        _headlines_of(prev_markets),
    ):
        for item in bucket:
            if item.get("id"):
                prev_ids.add(item["id"])
    fresh = []
    for item in change_items:
        fresh.append(_slim(item, section=item.get("lane") or "Desk"))
    for item in (threats or {}).get("items") or []:
        if item.get("id") not in prev_ids:
            fresh.append(_slim(item, section="World threat board"))
    for item in (science or {}).get("items") or []:
        if item.get("id") not in prev_ids:
            fresh.append(_slim(item, section="Frontier lab"))
    for item in _headlines_of(markets):
        if item.get("id") not in prev_ids:
            fresh.append(_slim(item, section=item.get("section") or "Economic watch"))
    old_sev = {item.get("id"): item.get("severity") for item in (prev_threats or {}).get("items") or []}
    severity = []
    for item in (threats or {}).get("items") or []:
        before = old_sev.get(item.get("id"))
        after = item.get("severity")
        if before and after and before != after:
            severity.append(_slim(item, note=f"{before} → {after}", section="World threat board"))
    old_px = {}
    for region in (prev_markets or {}).get("regions") or []:
        for venue in region.get("venues") or []:
            old_px[venue.get("symbol")] = venue
    prices = []
    for region in (markets or {}).get("regions") or []:
        for venue in region.get("venues") or []:
            before = old_px.get(venue.get("symbol")) or {}
            if before.get("level") is None or venue.get("level") is None:
                continue
            if abs(float(before["level"]) - float(venue["level"])) < 0.009:
                continue
            prices.append(_slim({
                "id": "px-" + str(venue.get("symbol")),
                "title": f"{venue.get('indexName')} {before.get('level')} → {venue.get('level')}",
                "url": venue.get("source") or "",
                "source": region.get("name") or "",
                "kind": "price",
            }, note="Level moved since the last refresh.", section="Economic watch"))
    pages = [_slim(item, section="Carota pages") for item in page_changes or []]
    return {
        "baseline": False,
        "since": (prev_meta or {}).get("checkedAt") or "",
        "sinceLabel": (prev_meta or {}).get("checkedLabel") or "",
        "counts": {"new": len(fresh), "severity": len(severity), "pages": len(pages), "prices": len(prices)},
        "groups": {"new": fresh[:30], "severity": severity[:30], "pages": pages[:30], "prices": prices[:30]},
    }


def fetch_trends(token: str, now: datetime) -> dict:
    """Public WOEID trends, or recent-search counts if that endpoint is not on the plan.

    Never calls direct messages or personalized trends.
    """
    import citizen

    token = d.normalize_bearer(token)
    if not token:
        print("  X trends skipped: no bearer token")
        return {
            "mode": "offline",
            "status": "offline",
            "sources": {"x": "offline"},
            "note": "X trends skipped: missing X_BEARER_TOKEN. Direct messages are never requested.",
            "items": [],
            "raw": [],
        }
    raw_rows = []
    raw_kept = []
    errors = []
    endpoint_ok = False
    for place, woeid in (("US", "23424977"), ("worldwide", "1")):
        try:
            payload = x_get(
                f"/2/trends/by/woeid/{woeid}",
                token,
                {"max_trends": "50", "trend.fields": "trend_name,tweet_count"},
            )
            endpoint_ok = True
            for row in payload.get("data") or []:
                name = (row.get("trend_name") or row.get("name") or "").strip()
                if not name:
                    continue
                raw_rows.append({
                    "trend_name": name,
                    "tweet_count": row.get("tweet_count"),
                    "place": place,
                })
            raw_kept.extend(citizen.filter_trends(payload.get("data") or [], place))
        except urllib.error.HTTPError as err:
            info = d.describe_x_error(err.code, http_error_body(err), token)
            errors.append(f"{place} {info.get('reason') or err.code}")
            print(f"  X trends {place}: {info.get('reason')}")
        except Exception as err:
            errors.append(f"{place}: {d.scrub_secret(str(err), token)}")
            print(f"  X trends {place}: {err}")
    if endpoint_ok:
        x_status = "partial" if errors else "ok"
        note = "X trends by WOEID (US 23424977 and worldwide 1). Kept when the name matches a threat theme or a name on today's board."
        if errors:
            note += " Partial: " + "; ".join(errors)
        if not raw_kept:
            note += " The endpoint answered and none of the names matched."
        return {
            "mode": "trends",
            "status": x_status,
            "sources": {"x": x_status},
            "note": note,
            "items": raw_kept[:12],
            "raw": citizen.dedupe_raw(raw_rows),
        }

    buckets = []
    search_errors = []
    for category, query in citizen.SEARCH_QUERIES:
        try:
            payload = x_get(
                "/2/tweets/search/recent",
                token,
                {
                    "query": f"{query} lang:en -is:retweet -is:reply",
                    "max_results": "10",
                    "tweet.fields": "created_at,public_metrics",
                },
            )
            tweets = payload.get("data") or []
            count = (payload.get("meta") or {}).get("result_count", len(tweets))
            buckets.append({"category": category, "query": query, "tweets": tweets, "resultCount": count})
        except urllib.error.HTTPError as err:
            info = d.describe_x_error(err.code, http_error_body(err), token)
            search_errors.append(f"{category} {info.get('reason') or err.code}")
        except Exception as err:
            search_errors.append(f"{category}: {d.scrub_secret(str(err), token)}")
    doc = citizen.trends_from_search(buckets)
    if errors:
        doc["note"] = "The X trends endpoint was not available (" + "; ".join(errors) + "). " + doc["note"]
    if search_errors:
        doc["note"] += " Search gaps: " + "; ".join(search_errors)
    print(f"  X trends fallback recent-search: {len(doc.get('items') or [])} keyword buckets")
    return doc


def collect_infra(now):
    """Run the infrastructure fetch. The module is imported here, before any use.

    main() also imports boards later, inside a try. Using the name before that
    import makes Python treat it as an unbound local, and the refresh records
    'cannot access local variable boards'.
    """
    import boards
    try:
        return boards.fetch_infra(now)
    except Exception as err:
        return [], [f"Infrastructure: {err}"]


def main() -> int:
    now = datetime.now(d.CT)
    catalog = json.loads(SOURCES_PATH.read_text())
    retain = int(catalog.get("retainDays") or 120)
    prev_meta = load_json(DATA / "meta.json", {})
    prev_eps = load_json(DATA / "episodes.json", [])
    prev_sigs = load_json(DATA / "signals.json", [])
    prev_pages = load_json(DATA / "pages.json", {})
    prev_seen_doc = load_json(DATA / "seen.json", {})
    seen_existed = (DATA / "seen.json").exists()
    prev_seen = set(prev_seen_doc.get("ids") or [])
    notes = load_json(DATA / "huberman_notes.json", {})
    errors = []
    content_ok = 0
    episodes: list[dict] = []
    homes = {}

    for pod in catalog["podcasts"]:
        pod = dict(pod)
        pod["_retain"] = retain
        try:
            items, home, channel_title = fetch_feed_items(pod, "podcast", "episode", now)
            episodes.extend(items)
            homes[pod["id"]] = (home, channel_title)
            content_ok += 1
        except Exception as err:
            errors.append(f"{pod['name']}: {err}")
            print(f"  {pod['id']} FAILED: {err}")
            episodes.extend(keep_source(prev_eps, pod["id"]))
            homes[pod["id"]] = (pod["feed"], "")

    hub = dict(catalog["huberman"])
    hub["_retain"] = retain
    try:
        hub_items, notes = fetch_huberman(hub, now, notes)
        episodes.extend(hub_items)
        homes[hub["id"]] = (hub["home"], "Huberman Lab")
        content_ok += 1
    except Exception as err:
        errors.append(f"Huberman Lab: {err}")
        print(f"  huberman FAILED: {err}")
        episodes.extend(keep_source(prev_eps, hub["id"]))
        homes[hub["id"]] = (hub["home"], "")

    signals: list[dict] = []
    carota = dict(catalog["carota"])
    carota["_retain"] = retain
    carota["skipTitle"] = []
    carota["rejectChannel"] = []
    try:
        posts, home, channel_title = fetch_carota(carota, now, prev_sigs)
        signals.extend(posts)
        homes[carota["id"]] = (home or carota["home"], channel_title)
        content_ok += 1
    except Exception as err:
        errors.append(f"Carota Wealth: {err}")
        cached = [row for row in prev_sigs if row.get("kind") == "substack"]
        print(f"  carota FAILED: {err}; keeping {len(cached)} cached posts")
        signals.extend(cached)
        homes[carota["id"]] = (carota["home"], "")

    try:
        pages_doc, page_changes = fetch_pages(carota, now, prev_pages)
        content_ok += 1
    except Exception as err:
        errors.append(f"Carota pages: {err}")
        pages_doc, page_changes = prev_pages or {"pages": []}, []
        print(f"  pages FAILED: {err}")

    prior_page_signals = [row for row in prev_sigs if row.get("kind") == "page"]
    known_page = {row.get("id") for row in prior_page_signals}
    for change in page_changes:
        if change["id"] not in known_page:
            prior_page_signals.append(change)
    signals.extend(prior_page_signals)

    token = os.environ.get("X_BEARER_TOKEN", "").strip()
    x_posts, x_status = fetch_x(catalog["x"], token, now, retain)
    if x_status.get("online"):
        signals.extend(x_posts)
        for err in x_status.get("errors") or []:
            errors.append(f"X {err}")
    else:
        signals.extend([row for row in prev_sigs if row.get("kind") == "x"])
        # A laptop run without the secret should not mark a good cached capture offline.
        if x_status.get("reason") == "missing X_BEARER_TOKEN" and any(row.get("kind") == "x" for row in signals):
            prior = prev_meta.get("x") or {}
            if prior.get("online"):
                x_status = dict(prior)
        elif x_status.get("reason") and x_status.get("reason") != "missing X_BEARER_TOKEN":
            errors.append("X feed offline: " + x_status.get("reason"))

    import boards
    from boards import apply_storm_sources, extra_sources, fetch_assets, fetch_markets, fetch_science, fetch_storm_watch, fetch_threats, refresh_file
    prev_markets = load_json(DATA / "markets.json", {})
    prev_threats = load_json(DATA / "threats.json", {})
    prev_science = load_json(DATA / "science.json", {})
    board_ok = 0
    boards_out = {}
    for label, producer in (
        ("markets", lambda: fetch_markets(now, prev_markets, retain)),
        ("threats", lambda: fetch_threats(now)),
        ("assets", lambda: fetch_assets(now)),
        ("science", lambda: fetch_science(now)),
    ):
        before = len(errors)
        boards_out[label] = refresh_file(DATA / f"{label}.json", producer, errors, label) or {}
        if len(errors) == before:
            board_ok += 1
    content_ok += board_ok

    if content_ok == 0:
        print("All content fetches failed. Leaving data/ untouched.")
        return 1

    cutoff_date = (now.date() - timedelta(days=retain)).isoformat()
    episodes = [row for row in episodes if (row.get("date") or "") >= cutoff_date and d.http_url(row.get("url") or "")]
    signals = [row for row in signals if (row.get("date") or "") >= cutoff_date and d.http_url(row.get("url") or "")]
    episodes = d.dedupe_items(d.unique_by_id(episodes), prev_seen)
    signals = d.dedupe_items(d.unique_by_id(signals), prev_seen)
    episodes.sort(key=lambda row: row.get("published") or "", reverse=True)
    signals.sort(key=lambda row: row.get("published") or "", reverse=True)

    catalog_rows = []
    for pod in catalog["podcasts"]:
        home, subtitle = homes.get(pod["id"], (pod["feed"], ""))
        mine = [row for row in episodes if row.get("sourceId") == pod["id"]]
        catalog_rows.append(source_row(pod["id"], pod["name"], pod["short"], "podcast", home, subtitle, mine))
    home, subtitle = homes.get(hub["id"], (hub["home"], ""))
    catalog_rows.append(source_row(
        hub["id"], hub["name"], hub["short"], "podcast", home, subtitle,
        [row for row in episodes if row.get("sourceId") == hub["id"]],
    ))
    home, subtitle = homes.get(carota["id"], (carota["home"], ""))
    catalog_rows.append(source_row(
        carota["id"], carota["name"], carota["short"], "substack", home, subtitle,
        [row for row in signals if row.get("sourceId") == carota["id"]],
    ))
    site_row = source_row(
        "carota-site", "Carota Wealth site", "SITE", "site", "https://carotawealth.com/",
        "about, services, research, contact",
        [row for row in signals if row.get("sourceId") == "carota-site"],
    )
    # The pages are checked every run even when the copy has not changed.
    watched = (pages_doc or {}).get("pages") or []
    if watched:
        site_row["lastDate"] = now.strftime("%Y-%m-%d")
        site_row["lastLabel"] = d.ct_label(now, True)
        site_row["count"] = len(watched)
    catalog_rows.append(site_row)
    x_offline = not x_status.get("online")
    for account in catalog["x"]:
        mine = [row for row in signals if row.get("sourceId") == account["id"]]
        catalog_rows.append(source_row(
            account["id"], account["name"], account["short"], "x",
            f"https://x.com/{account['handle']}",
            "X feed offline" if x_offline else f"@{account['handle']}",
            mine, offline=x_offline,
        ))
    threat_gaps = (boards_out.get("threats") or {}).get("gaps") or []
    for gap in threat_gaps:
        if gap and gap not in errors:
            errors.append(gap)
    catalog_rows.extend(extra_sources(
        boards_out.get("markets") or {}, boards_out.get("threats") or {}, boards_out.get("science") or {}, threat_gaps,
    ))

    all_items = episodes + signals
    current_ids = [row["id"] for row in all_items]
    if not seen_existed:
        baseline = True
        change_items = []
    else:
        baseline = False
        change_items = [row for row in all_items if row["id"] not in prev_seen]
    change_items.sort(key=lambda row: row.get("published") or "", reverse=True)
    import citizen
    today = now.strftime("%Y-%m-%d")
    prev_history = load_json(DATA / "history.json", {"days": []})
    prev_trends = load_json(DATA / "trends.json", {"items": []})
    threat_items = (boards_out.get("threats") or {}).get("items") or []
    try:
        trends = fetch_trends(token, now)
    except Exception as err:
        errors.append(f"X trends: {err}")
        trends = {"mode": "offline", "status": "offline", "sources": {"x": "offline"}, "note": f"X trends failed: {err}", "items": []}
    triggers = citizen.evaluate_triggers(threat_items, boards_out.get("assets") or {}, trends)
    if boards_out.get("threats") is not None:
        boards_out["threats"]["items"] = threat_items
    change_groups = desk_changes(
        now, prev_meta, prev_seen, change_items, page_changes,
        prev_markets, boards_out.get("markets") or {},
        prev_threats, boards_out.get("threats") or {},
        prev_science, boards_out.get("science") or {},
    )
    citizen.apply_outlook(threat_items, prev_history, today)
    trends = citizen.annotate_trends(trends, threat_items)
    google_trends = citizen.fetch_google_trends(now)
    if not google_trends.get("ok"):
        errors.append("Google Trends: " + (google_trends.get("note") or "unavailable"))
    velocity = citizen.news_velocity(threat_items, now)
    trends = citizen.keep_rising(trends, prev_history, today, google_trends.get("items") or [], velocity, now)
    if google_trends.get("note"):
        trends["googleNote"] = google_trends.get("note")
    if google_trends.get("seen") is not None:
        trends["googleSeen"] = google_trends.get("seen")
    trends["google_all"] = google_trends.get("all") or []
    trends.setdefault("sources", {})
    trends["sources"]["google"] = "ok" if google_trends.get("ok") else "offline"
    if trends.get("status") == "ok" and trends["sources"]["google"] == "offline":
        trends["status"] = "partial"
    elif not trends.get("status"):
        trends["status"] = "offline" if trends.get("mode") == "offline" else "ok"
    try:
        local = citizen.fetch_local(now)
    except Exception as err:
        errors.append(f"Local layer: {err}")
        local = {"place": "37179", "items": [], "gaps": [str(err)]}
    try:
        storms = fetch_storm_watch(now)
    except Exception as err:
        errors.append(f"Storm watch: {err}")
        storms = {"place": "37179", "items": [], "gaps": [f"Storm watch: {err}"], "note": ""}
    apply_storm_sources(catalog_rows, storms)
    try:
        radar = citizen.fetch_radar(now)
    except Exception as err:
        errors.append(f"Narrative radar: {err}")
        radar = {"items": [], "note": f"n/a — {err}"}
    try:
        import flybys
        flybys_doc, flybys_history = flybys.refresh(now, load_json(DATA / "flybys-history.json", {"snapshots": []}))
        if flybys_doc.get("farError"):
            errors.append(flybys_doc["farError"])
    except Exception as err:
        errors.append(f"Flybys: {err}")
        flybys_doc, flybys_history = {"aircraft": [], "gap": str(err), "count": 0, "flagged": 0, "source": ""}, {"snapshots": [], "note": ""}
    try:
        import phenomena
        phenomena_doc = phenomena.fetch(now)
    except Exception as err:
        errors.append(f"Phenomena: {err}")
        phenomena_doc = {"items": [], "gaps": [str(err)], "links": [], "note": ""}
    impact = citizen.impact_report(threat_items, boards_out.get("assets") or {})
    infra_rows, infra_gaps = collect_infra(now)
    for gap in infra_gaps:
        if gap and gap not in errors:
            errors.append(gap)
    impact["infra"] = infra_rows
    impact["infraGaps"] = infra_gaps
    boards.apply_infra_source(catalog_rows, infra_rows)
    seen_infra = {row.get("url") or "" for row in threat_items}
    for row in infra_rows:
        if row.get("url") and row["url"] in seen_infra:
            continue
        threat_items.append(row)
        seen_infra.add(row.get("url") or "")
    try:
        import boards
        import deskextra
        energy = 0
        drivers = deskextra.collect_drivers(
            boards._yahoo,
            lambda url: boards._get(url, timeout=40, headers={"User-Agent": boards.NWS_UA, "Accept": "text/csv"}).decode("utf-8", "replace"),
            energy,
        )
        deskextra.use_driver_snapshot(boards_out.get("assets") or {}, drivers)
        if boards_out.get("assets"):
            save_json(DATA / "assets.json", boards_out["assets"])
        impact["drivers"] = drivers
        impact["explainer"] = deskextra.gold_driver_lines(deskextra.driver_moves(drivers))
        impact["vixZone"] = deskextra.vix_zone((((drivers.get("rows") or []) and next((row.get("level") for row in drivers["rows"] if row.get("name") == "VIX"), None)) or None))
        brent_row = next((row for row in (drivers.get("rows") or []) if row.get("name") == "Brent"), None)
        brent_5d = ((brent_row or {}).get("changes") or {}).get("1W")
        ttf_5d = None
        ttf = boards._yahoo("TTF=F", "1mo", "Europe/Amsterdam")
        if ttf:
            ttf_5d = deskextra.window_change(ttf.get("points") or [], 5)
        if brent_5d is None:
            brent = boards._yahoo("BZ=F", "1mo", "America/New_York")
            if brent:
                brent_5d = deskextra.window_change(brent.get("points") or [], 5)
        note = deskextra.infra_market_note(brent_5d, ttf_5d)
        deskextra.stamp_infra_notes(impact.get("infra") or [], note)
        deskextra.stamp_infra_notes([row for row in threat_items if row.get("kind") == "infra"], note)
    except Exception as err:
        errors.append(f"Drivers: {err}")
    brief = citizen.morning_brief(threat_items, trends, triggers, boards_out.get("assets") or {}, local, boards_out.get("markets") or {}, today)
    history = citizen.record_history(prev_history, today, threat_items, trends, triggers, d.ct_label(now, True))
    lookback = citizen.weekly_lookback(history, today)
    if boards_out.get("threats"):
        boards_out["threats"]["items"] = threat_items
        save_json(DATA / "threats.json", boards_out["threats"])

    def _brief_row(item, section, note=""):
        return {
            "id": item.get("id") or "",
            "title": item.get("title") or item.get("name") or "",
            "url": item.get("url") or "",
            "source": section,
            "note": note or item.get("why") or item.get("note") or "",
            "section": section,
            "severity": item.get("severity") or "",
            "kind": item.get("kind") or "",
            "label": item.get("label") or "",
            "published": item.get("published") or "",
        }

    def _window(prev_map, items, section):
        import boards
        fresh, up, down, gone = [], [], [], []
        current = {}
        prev_items = [value for value in prev_map.values() if isinstance(value, dict)]
        matched_prev_ids = set()
        for item in items:
            current[item.get("id")] = item
            before = boards.prior_item(item, prev_items)
            if isinstance(before, dict) and before.get("id"):
                matched_prev_ids.add(before.get("id"))
            if before is None:
                earlier = boards.recent_story(item, prev_history.get("days") or [], now.date().isoformat())
                if earlier and not boards.story_update(item.get("title") or "", earlier.get("title") or "", item.get("severity") or "", earlier.get("severity") or ""):
                    matched_prev_ids.add(earlier.get("id"))
                elif earlier:
                    fresh.append(_brief_row(item, section, f"Update to that story. Was: {earlier.get('title') or ''}"))
                elif boards.old_standby_return(item, now.date().isoformat()):
                    pass
                elif not __import__("deskextra").published_within_hours(item, now, 36):
                    pass
                else:
                    fresh.append(_brief_row(item, section))
            elif boards.story_update(item.get("title") or "", before.get("title") or "", item.get("severity") or "", before.get("severity") or "") and citizen._rank(item.get("severity") or "") <= citizen._rank(before.get("severity") or ""):
                fresh.append(_brief_row(item, section, f"Update to that story. Was: {before.get('title') or ''}"))
            elif citizen._rank(item.get("severity") or "") > citizen._rank(before if isinstance(before, str) else (before.get("severity") or "")):
                fresh_before = before if isinstance(before, str) else (before.get("severity") or "")
                up.append(_brief_row(item, section, f"{fresh_before} → {item.get('severity')}"))
            elif citizen._rank(item.get("severity") or "") < citizen._rank(before if isinstance(before, str) else (before.get("severity") or "")):
                fresh_before = before if isinstance(before, str) else (before.get("severity") or "")
                down.append(_brief_row(item, section, f"{fresh_before} → {item.get('severity')}"))
        for item_id, before in prev_map.items():
            if item_id in current or item_id in matched_prev_ids:
                continue
            sev = before if isinstance(before, str) else (before.get("severity") or "")
            title = item_id if isinstance(before, str) else (before.get("title") or item_id)
            from deskextra import rows_same_cluster, topic_still_live
            if any(rows_same_cluster({"title": title}, cur, boards.same_story) or boards.same_story(title, cur.get("title") or "") for cur in current.values()):
                continue
            if topic_still_live(title, list(current.values())):
                continue
            if citizen._rank(sev) >= citizen._rank("ALERT"):
                gone.append(_brief_row({"id": item_id, "title": title, "severity": sev}, section, "No longer on the board."))
        return {"new": fresh[:20], "escalated": up[:20], "deescalated": down[:20], "resolved": gone[:20]}

    prev_threat_map = {item.get("id"): item for item in (prev_threats or {}).get("items") or []}
    prev_trend_map = {item.get("id"): item for item in (prev_trends or {}).get("items") or []}
    yday = (now.date() - timedelta(days=1)).isoformat()
    ysnap = None
    for snap in prev_history.get("days") or []:
        if (snap.get("date") or "") <= yday and (ysnap is None or snap.get("date") > ysnap.get("date", "")):
            ysnap = snap
    def _by_name(rows, name_key="name"):
        return {(row.get(name_key) or row.get("title") or "").lower(): row for row in rows if (row.get(name_key) or row.get("title"))}

    trend_refresh = _window(prev_trend_map, trends.get("items") or [], "Today")
    names_now = _by_name(trends.get("items") or [])
    empty_trends = {"new": [], "escalated": [], "deescalated": [], "resolved": []}
    change_groups["sinceRefresh"] = {
        "label": prev_meta.get("checkedLabel") or "the previous refresh",
        "threats": _window(prev_threat_map, threat_items, "World threat board"),
        "trends": trend_refresh,
    }
    if ysnap:
        y_threats = {row.get("id"): row for row in ysnap.get("threats") or []}
        names_yday = _by_name(ysnap.get("trends") or [])
        trend_yday_new = [_brief_row(item, "Today") for key, item in names_now.items() if key not in names_yday][:20]
        change_groups["sinceYesterday"] = {
            "label": ysnap.get("label") or ysnap.get("date") or yday,
            "threats": _window(y_threats, threat_items, "World threat board"),
            "trends": {"new": trend_yday_new, "escalated": [], "deescalated": [], "resolved": []},
        }
    else:
        change_groups["sinceYesterday"] = {
            "label": "no stored yesterday",
            "note": "Since yesterday starts once a prior day is in data/history.json.",
            "threats": {"new": [], "escalated": [], "deescalated": [], "resolved": []},
            "trends": empty_trends,
        }
    change_groups["trendsMode"] = trends.get("mode") or ""

    import deskextra
    meta = {
        "baseline": baseline,
        "checkedAt": now.isoformat(timespec="seconds"),
        "checkedLabel": d.ct_label(now, True),
        "errors": errors,
        "retainDays": retain,
        "today": now.strftime("%Y-%m-%d"),
        "brief": brief,
        "trends": {
            "mode": trends.get("mode") or "",
            "note": trends.get("note") or "",
            "google": trends.get("googleNote") or "",
        },
        "spikes": {
            "labs": list((boards_out.get("science") or {}).get("spikes") or []),
            "markets": [
                dict(spike, region=(region.get("name") or region.get("id") or ""))
                for region in (boards_out.get("markets") or {}).get("regions") or []
                for spike in (region.get("spikes") or [])
            ],
            "podcasts": deskextra.section_spikes(episodes, lexicon=(), min_outlets=2),
        },
        "x": {
            "online": bool(x_status.get("online")),
            "note": x_status.get("note") or "",
            "reason": x_status.get("reason") or "",
            "status": x_status.get("status"),
            "title": x_status.get("title") or "",
            "detail": x_status.get("detail") or "",
        },
    }
    save_json(DATA / "episodes.json", episodes)
    save_json(DATA / "signals.json", signals)
    save_json(DATA / "pages.json", pages_doc)
    save_json(DATA / "changes.json", change_groups)
    save_json(DATA / "meta.json", meta)
    save_json(DATA / "sources.json", catalog_rows)
    save_json(DATA / "seen.json", {"checkedAt": meta["checkedAt"], "ids": current_ids})
    save_json(DATA / "huberman_notes.json", notes)
    save_json(DATA / "trends.json", trends)
    save_json(DATA / "triggers.json", triggers)
    save_json(DATA / "local.json", local)
    save_json(DATA / "storms.json", storms)
    save_json(DATA / "radar.json", radar)
    save_json(DATA / "flybys.json", flybys_doc)
    save_json(DATA / "flybys-history.json", flybys_history)
    save_json(DATA / "phenomena.json", phenomena_doc)
    save_json(DATA / "impact.json", impact)
    save_json(DATA / "history.json", history)
    save_json(DATA / "lookback.json", lookback)
    try:
        import deskextra
        import boards as strike_boards
        strike_doc = strike_boards.fetch_strikes(now, load_json(DATA / "strikes.json", {"items": []}), threat_items)
        save_json(DATA / "strikes.json", strike_doc)
        threat_items = strike_boards.promote_alert_strikes(threat_items, strike_doc)
        if boards_out.get("threats"):
            boards_out["threats"]["items"] = threat_items
            save_json(DATA / "threats.json", boards_out["threats"])
        terms = citizen.board_terms(threat_items, strike_doc.get("items") or [], meta.get("spikes") or {})
        trends = citizen.reapply_x_trends(trends, terms)
        try:
            citizen.fill_trend_headlines([trends.get("x_us") or [], trends.get("x_world") or [], trends.get("google_all") or []])
        except Exception as err:
            print(f"  trend headlines: {err}")
        trends = citizen.assign_trend_sections(trends, citizen.catalog_from_desk({
            "orders": [row for row in threat_items if (row.get("severity") or "") in {"ALERT", "ACTION", "CRITICAL"}],
            "markets": boards_out.get("markets") or {},
            "triggers": (triggers or {}).get("items") or [],
            "local": (local or {}).get("items") or [],
            "sources": catalog_rows,
            "changes": change_groups,
            "threats": threat_items,
            "strikes": strike_doc.get("items") or [],
            "impact": impact if isinstance(impact, dict) else {},
            "science": (boards_out.get("science") or {}).get("items") or [],
            "radar": (radar or {}).get("items") or [],
            "lookback": lookback or {},
            "episodes": episodes,
            "signals": signals,
            "storms": (storms or {}).get("items") or [],
            "phenomena": (phenomena_doc or {}).get("items") or [],
        }))
        save_json(DATA / "trends.json", trends)
    except Exception as err:
        errors.append(f"Strikes: {err}")
        try:
            trends = citizen.shape_trend_panel(trends, [])
            save_json(DATA / "trends.json", trends)
        except Exception:
            pass
    try:
        import deskextra
        prev_macro = load_json(DATA / "macro.json", {})
        macro = deskextra.refresh_macro(prev_macro, now.date().isoformat(), lambda url: boards._get(url, timeout=30, headers={"User-Agent": boards.NWS_UA, "Accept": "text/csv"}).decode("utf-8", "replace"))
    except Exception as err:
        errors.append(f"Macro: {err}")
        macro = load_json(DATA / "macro.json", {"regions": {}, "gaps": [str(err)]})
    save_json(DATA / "macro.json", macro)
    try:
        import moneydesk
        prev_money = load_json(DATA / "money.json", {})
        calendar = load_json(DATA / "calendar.json", {})
        money, money_errors = moneydesk.refresh(prev_money, now, calendar)
        for err in money_errors:
            errors.append(err)
        macro = moneydesk.apply_usa_policy(macro, money.get("fed") or moneydesk.fed_fallback())
        save_json(DATA / "macro.json", macro)
        save_json(DATA / "money.json", money)
    except Exception as err:
        errors.append(f"Money desk: {err}")
        try:
            macro = moneydesk.apply_usa_policy(macro, moneydesk.fed_fallback())
            save_json(DATA / "macro.json", macro)
        except Exception:
            pass
    try:
        import deskextra
        prev_log = load_json(DATA / "trendlog.json", {})
        log, rising_items, rising_changes = deskextra.update_trendlog(prev_log, history, now.date().isoformat(), threat_items)
        save_json(DATA / "trendlog.json", {"topics": log["topics"], "clusters": log["clusters"], "states": log["states"], "checkedAt": log["checkedAt"]})
        rising_rows = deskextra.attach_rising_links(deskextra.rising_from_trends(trends, rising_items), threat_items, now.date().isoformat())
        infra_alerts = [row for row in threat_items if row.get("kind") == "infra" and row.get("severity") in {"ALERT", "ACTION", "CRITICAL"}]
        if infra_alerts and not any((item.get("topic") or "").lower() == "infra" for item in rising_rows):
            rising_rows.insert(0, {
                "topic": "infra",
                "state": "RISING",
                "score": len(infra_alerts),
                "reasons": f"{len(infra_alerts)} open infrastructure incident{'s' if len(infra_alerts) != 1 else ''}",
                "links": [{"title": row.get("title") or "", "url": row.get("url") or "", "source": row.get("source") or ""} for row in infra_alerts[:4]],
            })
        save_json(DATA / "rising.json", {"items": rising_rows, "changes": rising_changes, "gaps": []})
    except Exception as err:
        errors.append(f"Rising situations: {err}")
    print(
        f"saved {len(episodes)} episodes, {len(signals)} signals, "
        f"{len(change_items)} changes, baseline={baseline}, x={meta['x']['note'] or 'online'}, "
        f"{meta['checkedLabel']}"
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
