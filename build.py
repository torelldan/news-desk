#!/usr/bin/env python3
"""Build index.html from template.html + data/*.json. Data is embedded; no fetch at view time."""
from __future__ import annotations

import json
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent
DATA = ROOT / "data"


def load(name, default):
    path = DATA / name
    if not path.exists():
        return default
    return json.loads(path.read_text())


def js(obj) -> str:
    text = json.dumps(obj, ensure_ascii=False)
    return text.replace("</", "<\\/").replace("<!--", "<\\!--")


def collect_spikes(meta, science, markets) -> dict:
    """The page reads one spikes object. Labs and markets live on their own files too."""
    saved = dict((meta or {}).get("spikes") or {})
    labs = (science or {}).get("spikes") or saved.get("labs") or []
    market_rows = []
    for region in (markets or {}).get("regions") or []:
        for spike in region.get("spikes") or []:
            row = dict(spike)
            row["region"] = region.get("name") or region.get("id") or ""
            market_rows.append(row)
    if not market_rows:
        market_rows = list(saved.get("markets") or [])
    import sys
    sys.path.insert(0, str(ROOT / "scripts"))
    from deskextra import dedupe_spikes
    return {"labs": dedupe_spikes(labs), "markets": dedupe_spikes(market_rows), "podcasts": dedupe_spikes(list(saved.get("podcasts") or []))}


def main() -> None:
    meta = load("meta.json", {})
    pages = load("pages.json", {})
    changes = load("changes.json", {})
    desk = {
        "updated": meta.get("checkedLabel") or "",
        "updatedIso": meta.get("checkedAt") or "",
        "today": meta.get("today") or "",
        "baseline": bool(meta.get("baseline", True)),
        "retainDays": meta.get("retainDays") or 120,
        "x": meta.get("x") or {"online": False, "note": "X feed offline", "reason": "missing X_BEARER_TOKEN"},
        "errors": meta.get("errors") or [],
        "episodes": load("episodes.json", []),
        "signals": load("signals.json", []),
        "pages": pages.get("pages") if isinstance(pages, dict) else [],
        "changes": changes if isinstance(changes, dict) else {"items": changes or []},
        "sources": load("sources.json", []),
        "markets": load("markets.json", {"regions": [], "holidayNote": ""}),
        "threats": load("threats.json", {"items": []}),
        "assets": load("assets.json", {"series": []}),
        "science": load("science.json", {"items": []}),
        "world": load("world.json", {"viewBox": "0 0 800 400", "path": ""}),
        "trends": load("trends.json", {"mode": "offline", "note": "X trends have not been fetched.", "items": []}),
        "triggers": load("triggers.json", {"items": [], "checklist": [], "note": ""}),
        "local": load("local.json", {"place": "Thompson's Station / Williamson County / 37179", "items": [], "gaps": []}),
        "storms": load("storms.json", {"place": "37179", "items": [], "gaps": [], "note": ""}),
        "radar": load("radar.json", {"items": [], "note": ""}),
        "flybys": load("flybys.json", {"aircraft": [], "count": 0, "flagged": 0, "gap": ""}),
        "phenomena": load("phenomena.json", {"items": [], "gaps": [], "links": [], "note": ""}),
        "impact": load("impact.json", {"events": [], "correlations": [], "note": ""}),
        "macro": load("macro.json", {"regions": {}, "gaps": []}),
        "money": load("money.json", {}),
        "calendar": load("calendar.json", {}),
        "strikes": load("strikes.json", {"items": [], "counts": {}, "gaps": []}),
        "rising": load("rising.json", {"items": [], "gaps": []}),
        "history": load("history.json", {"days": []}),
        "lookback": load("lookback.json", {"note": "No stored history yet.", "escalated": [], "fizzled": [], "calls": []}),
        "brief": meta.get("brief") or "",
        "spikes": collect_spikes(meta, load("science.json", {"items": []}), load("markets.json", {"regions": []})),
    }
    template = (ROOT / "template.html").read_text()
    if "/*__DATA__*/" not in template:
        raise SystemExit("template placeholder missing")
    blob = f"const DESK = {js(desk)};"
    html = template.replace("/*__DATA__*/", blob)
    (ROOT / "index.html").write_text(html)
    n_eps = len(desk["episodes"])
    n_sig = len(desk["signals"])
    n_m = len((desk["markets"] or {}).get("regions") or [])
    n_t = len((desk["threats"] or {}).get("items") or [])
    n_s = len((desk["science"] or {}).get("items") or [])
    print(f"wrote index.html: {n_eps} episodes, {n_sig} signals, {n_m} markets, {n_t} threats, {n_s} papers, updated {desk['updated'] or 'unfetched'}")


if __name__ == "__main__":
    main()
