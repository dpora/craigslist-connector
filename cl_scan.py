"""Craigslist search scanner.

Runs one or more Craigslist searches and writes the matching postings to a JSON file.
Uses the same JSON search API the craigslist.org website calls (sapi.craigslist.org),
so results match what you would see in a browser. Standard library only.

Usage:
    python cl_scan.py                                  # runs searches.json -> results.json
    python cl_scan.py --config my.json --out out.json
    python cl_scan.py --site seattle --category bia --query "road bike" --max-price 500
"""

from __future__ import annotations

import argparse
import datetime as dt
import difflib
import gzip
import json
import html
import math
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

SEARCH_API = "https://sapi.craigslist.org/web/v8/postings/search/full"
AREAS_API = "https://reference.craigslist.org/Areas"
POST_URL = "https://www.craigslist.org/view/d/{slug}/{key}"
IMAGE_URL = "https://images.craigslist.org/{id}_{size}.jpg"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
HERE = Path(__file__).resolve().parent
AREAS_CACHE = HERE / ".areas_cache.json"
AREAS_CACHE_MAX_AGE = 7 * 24 * 3600  # refresh the site list weekly

# Tagged fields inside each encoded result row: [tag, value, ...]
TAG_IMAGES = 4
TAG_SLUG = 6
TAG_PRICE_TEXT = 10
TAG_KEY = 13

# Search options a config entry may set, besides the ones handled explicitly.
# Anything here is passed straight through to Craigslist as a URL parameter.
PASSTHROUGH_HINT = (
    "e.g. postal, search_distance, purveyor (owner/dealer), hasPic, "
    "srchType (T = titles only), bundleDuplicates, condition, auto_make_model"
)


class ScanError(Exception):
    pass


def http_get_json(url: str, timeout: float = 30) -> dict | list:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
            if resp.headers.get("Content-Encoding") == "gzip":
                body = gzip.decompress(body)
    except urllib.error.HTTPError as e:
        raise ScanError(f"HTTP {e.code} from {url}") from e
    except urllib.error.URLError as e:
        raise ScanError(f"Could not reach {url}: {e.reason}") from e
    return json.loads(body.decode("utf-8"))


def http_get_text(url: str, timeout: float = 30) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "text/html",
                                               "Accept-Encoding": "gzip"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
            if resp.headers.get("Content-Encoding") == "gzip":
                body = gzip.decompress(body)
    except urllib.error.HTTPError as e:
        raise ScanError(f"HTTP {e.code} from {url}") from e
    except urllib.error.URLError as e:
        raise ScanError(f"Could not reach {url}: {e.reason}") from e
    return body.decode("utf-8", "replace")


# ---------------------------------------------------------------- spam checks
#
# Some advertisers paste hundreds of unrelated words into their descriptions so their
# post comes up in every search (Craigslist searches the whole post by default).
# With spam_check, a posting is marked when:
#   - it's a "wanted"/"we buy" ad with no price, or
#   - its title doesn't mention the search, and its description (fetched for these
#     posts only) turns out to be a keyword list.
# A post whose title doesn't mention the search but whose description reads normally
# is kept: the item may simply be described there.

WANTED_RE = re.compile(
    r"\b(wanted|want to buy|wtb|iso|in search of|looking for|buying|we buy|i buy|cash for|cash paid|"
    r"paying cash|top \$+|will pay)\b", re.I)
STOPWORDS = frozenset(
    "a an and are as at be but by can for from has have i if in is it its my of on or our so that the "
    "their there these this to was we were will with you your".split())
BODY_RE = re.compile(r'<section id="postingbody">(.*?)</section>', re.S)
MAX_BODY_CHECKS = 20       # descriptions fetched per search, at most
BODY_CHECK_THREADS = 3
KEYWORD_RUN = 25           # this many short comma-separated items in a row is a keyword list
_body_verdicts: dict[str, str | None] = {}  # post URL -> stuffing reason (None = reads normally)


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower())


def _stem(word: str) -> str:
    for suffix in ("es", "s"):
        if len(word) > 3 + len(suffix) and word.endswith(suffix):
            return word[: -len(suffix)]
    return word


def title_mentions(title: str | None, query: str | None) -> bool:
    """True if the title contains any search word (prefixes count: "cam" finds "camera")."""
    terms = {_stem(w) for w in _words(query or "") if len(w) >= 2 and w not in STOPWORDS}
    if not terms:
        return True
    title_words = [_stem(w) for w in _words(title or "")]
    return any(t == w or (len(t) >= 3 and w.startswith(t)) for t in terms for w in title_words)


def is_wanted_ad(post: dict) -> bool:
    return not post.get("price") and bool(WANTED_RE.search(post.get("title") or ""))


def stuffing_reason(text: str) -> str | None:
    """Why a description looks like a keyword list, or None if it reads normally."""
    words = _words(text)
    if len(words) < 60:
        return None
    run = best = 0
    for piece in re.split(r"[,;|\n•·/]+", text):
        n = len(piece.split())
        if n == 0:
            continue
        run = run + 1 if n <= 3 else 0
        best = max(best, run)
    if best >= KEYWORD_RUN:
        return f"description is a keyword list ({best} terms in a row)"
    stop_ratio = sum(w in STOPWORDS for w in words) / len(words)
    if len(words) >= 150 and stop_ratio < 0.08:
        return "description is mostly keywords"
    return None


def post_text(page: str) -> str:
    m = BODY_RE.search(page)
    if not m:
        return ""
    body = re.sub(r'<div class="print-information.*?</div>', " ", m.group(1), flags=re.S)
    body = re.sub(r"<br\s*/?>", "\n", body)
    return html.unescape(re.sub(r"<[^>]+>", " ", body)).strip()


def body_verdict(url: str) -> str | None:
    if url not in _body_verdicts:
        _body_verdicts[url] = stuffing_reason(post_text(http_get_text(url)))
        if len(_body_verdicts) > 2000:
            _body_verdicts.pop(next(iter(_body_verdicts)))
    return _body_verdicts[url]


def mark_spam(items: list[dict], query: str | None) -> None:
    """Set item["spam"] to a reason on postings that look like spam (see above)."""
    to_fetch = []
    for i in items:
        if is_wanted_ad(i):
            i["spam"] = "wanted ad with no price"
        elif not title_mentions(i.get("title"), query) and i.get("url"):
            to_fetch.append(i)
    to_fetch = to_fetch[:MAX_BODY_CHECKS]

    def check(item: dict) -> None:
        try:
            reason = body_verdict(item["url"])
        except ScanError:
            return  # couldn't read it: keep the post
        if reason:
            item["spam"] = reason

    with ThreadPoolExecutor(BODY_CHECK_THREADS) as pool:
        list(pool.map(check, to_fetch))


# ---------------------------------------------------------------- areas (sites)

def load_areas() -> list[dict]:
    if AREAS_CACHE.exists() and time.time() - AREAS_CACHE.stat().st_mtime < AREAS_CACHE_MAX_AGE:
        return json.loads(AREAS_CACHE.read_text(encoding="utf-8"))
    areas = http_get_json(AREAS_API)
    AREAS_CACHE.write_text(json.dumps(areas), encoding="utf-8")
    return areas


def resolve_area(site: str | int) -> dict:
    """Turn 'seattle' (the subdomain in seattle.craigslist.org) or an area id into an area record."""
    areas = load_areas()
    key = str(site).strip().lower()
    for a in areas:
        if key in (str(a["AreaID"]), a["Hostname"].lower(), a["Abbreviation"].lower()):
            return a
    names = [a["Hostname"] for a in areas]
    close = [n for n in names if key in n.lower()][:10] or difflib.get_close_matches(key, names, n=5)
    hint = f" Did you mean: {', '.join(close)}?" if close else ""
    raise ScanError(f"Unknown Craigslist site '{site}'.{hint}")


def nearest_area(latitude: float, longitude: float) -> dict:
    """The Craigslist area whose center is closest to a point."""
    def miles(a: dict) -> float:
        return distance_miles(latitude, longitude, a["Latitude"], a["Longitude"])

    areas = [a for a in load_areas() if isinstance(a.get("Latitude"), (int, float))
             and isinstance(a.get("Longitude"), (int, float))]
    if not areas:
        raise ScanError("Craigslist's area list has no coordinates")
    return min(areas, key=miles)


def distance_miles(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in miles."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 3958.8 * 2 * math.asin(min(1.0, math.sqrt(h)))


# ---------------------------------------------------------------- decoding

def _tagged(row: list) -> dict[int, list]:
    out = {}
    for field in row:
        if isinstance(field, list) and field and isinstance(field[0], int):
            out[field[0]] = field[1:]
    return out


def decode_item(row: list, decode: dict, area_hostname: str) -> dict:
    """Decode one compact result row from the search API into a readable dict."""
    tags = _tagged(row)
    min_id = decode.get("minPostingId", 0)
    min_date = decode.get("minPostedDate", 0)

    posting_id = min_id + row[0]
    posted_ts = min_date + row[1]
    price = row[3] if isinstance(row[3], (int, float)) and row[3] >= 0 else None

    # Location field looks like "1:2:2~47.61~-122.30": location index, [neighborhood], description, then lat/lon.
    subarea = neighborhood = None
    lat = lon = None
    loc_field = row[4] if len(row) > 4 and isinstance(row[4], str) else ""
    if loc_field:
        parts = loc_field.split("~")
        idx = parts[0].split(":")
        locations = decode.get("locations", [])
        descriptions = decode.get("locationDescriptions", [])
        try:
            loc = locations[int(idx[0])]
            if isinstance(loc, list) and len(loc) >= 3:
                subarea = loc[2]
        except (ValueError, IndexError):
            pass
        try:
            desc_idx = int(idx[-1]) if len(idx) > 1 else None
            if desc_idx:
                neighborhood = descriptions[desc_idx]
        except (ValueError, IndexError):
            pass
        if len(parts) >= 3:
            try:
                lat, lon = float(parts[1]), float(parts[2])
            except ValueError:
                pass

    slug = (tags.get(TAG_SLUG) or [None])[0]
    key = (tags.get(TAG_KEY) or [None])[0]
    url = POST_URL.format(slug=slug, key=key) if slug and key else None
    # Image entries look like "3:00L0L_1f0zkPGlPyG_0lM0CI"; the part after the colon is the image ID.
    images = [str(i).split(":", 1)[-1] for i in tags.get(TAG_IMAGES, []) if i]
    title = row[-1] if isinstance(row[-1], str) else None

    return {
        "id": posting_id,
        "title": title,
        "price": price,
        "price_text": (tags.get(TAG_PRICE_TEXT) or [None])[0],
        # Time the post was last posted or renewed (what "newest" sorts by), not its original post date.
        "updated": dt.datetime.fromtimestamp(posted_ts, dt.timezone.utc).isoformat(),
        "url": url,
        "site": area_hostname,
        "subarea": subarea,
        "neighborhood": neighborhood,
        "latitude": lat,
        "longitude": lon,
        "image_count": len(images),
        "image_url": IMAGE_URL.format(id=images[0], size="300x300") if images else None,
        "image_urls": [IMAGE_URL.format(id=i, size="600x450") for i in images],
        "category_id": row[2] if len(row) > 2 else None,
    }


# ---------------------------------------------------------------- searching

def build_params(search: dict) -> dict:
    params = {"query": search.get("query", "")}
    if search.get("min_price") is not None:
        params["min_price"] = search["min_price"]
    if search.get("max_price") is not None:
        params["max_price"] = search["max_price"]
    params["sort"] = search.get("sort", "date")  # newest first
    if _point(search):
        # Craigslist's own map search: postings within search_distance miles of lat/lon.
        params["lat"], params["lon"] = _point(search)
        if search.get("radius_miles") is not None:
            params["search_distance"] = search["radius_miles"]
    for k, v in (search.get("params") or {}).items():
        params[k] = v
    return {k: v for k, v in params.items() if v not in (None, "")}


def _point(search: dict) -> tuple[float, float] | None:
    lat, lon = search.get("latitude"), search.get("longitude")
    if lat is None or lon is None:
        return None
    lat, lon = float(lat), float(lon)
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ScanError("latitude or longitude out of range")
    return lat, lon


def run_search(search: dict) -> dict:
    """Run one search. Give `site`, or `latitude` and `longitude` (the nearest Craigslist
    area is used, and `radius_miles` limits the distance)."""
    if search.get("site"):
        area = resolve_area(search["site"])
    elif _point(search):
        area = nearest_area(*_point(search))
    else:
        raise ScanError("give a site, or latitude and longitude")
    category = search.get("category", "sss")  # sss = all "for sale"
    params = build_params(search)
    api_params = {
        "batch": f"{area['AreaID']}-0-360-0-0",
        "cc": area.get("Country", "US"),
        "lang": "en",
        "searchPath": category,
        **params,
    }
    api_url = f"{SEARCH_API}?{urllib.parse.urlencode(api_params)}"
    browser_url = (
        f"https://{area['Hostname']}.craigslist.org/search/{category}?"
        f"{urllib.parse.urlencode(params)}"
    )

    payload = http_get_json(api_url)
    data = payload.get("data") or {}
    if payload.get("errors"):
        raise ScanError(f"Craigslist returned errors: {payload['errors']}")

    decode = data.get("decode") or {}
    items = [decode_item(r, decode, area["Hostname"]) for r in data.get("items") or []]
    # When a search has few matches, Craigslist pads the list with "results from nearby
    # areas", outside the site or radius asked for. The first padded post is marked.
    nearby_from = data.get("firstNearbyResultId")
    if nearby_from and not search.get("include_nearby"):
        cut = next((n for n, i in enumerate(items) if i["id"] == nearby_from), None)
        if cut is not None:
            items = items[:cut]
    point = _point(search)
    if point:
        for i in items:
            if i["latitude"] is not None and i["longitude"] is not None:
                i["distance_miles"] = round(distance_miles(*point, i["latitude"], i["longitude"]), 1)
        radius = search.get("radius_miles")
        if radius is not None and not search.get("include_nearby"):
            # Postings without a location are kept: there's no telling how far they are.
            items = [i for i in items if i.get("distance_miles") is None or i["distance_miles"] <= float(radius)]

    # Optional client-side filters Craigslist's search doesn't offer directly.
    exclude = [w.lower() for w in search.get("exclude_words") or []]
    if exclude:
        items = [i for i in items if not any(w in (i["title"] or "").lower() for w in exclude)]
    if search.get("require_price"):
        items = [i for i in items if i["price"]]
    limit = search.get("max_results")
    if limit:
        items = items[: int(limit)]
    if search.get("spam_check"):
        mark_spam(items, search.get("query"))

    return {
        "name": search.get("name") or f"{area['Hostname']} {category} {params.get('query', '')}".strip(),
        "site": area["Hostname"],
        "category": category,
        "params": params,
        "browser_url": browser_url,
        "total_reported": data.get("totalResultCount"),
        "returned": len(items),
        "results": items,
    }


def scan(searches: list[dict], delay: float = 2.0) -> dict:
    out = {
        "scanned_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "searches": [],
    }
    for n, s in enumerate(searches):
        if n:
            time.sleep(delay)  # be polite between requests
        label = s.get("name") or s.get("query") or "search"
        try:
            result = run_search(s)
            print(f"  {label}: {result['returned']} postings", file=sys.stderr)
        except (ScanError, KeyError, ValueError) as e:
            print(f"  {label}: FAILED - {e}", file=sys.stderr)
            result = {"name": label, "error": str(e), "results": []}
        out["searches"].append(result)
    return out


# ---------------------------------------------------------------- CLI

def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Scan Craigslist searches and write results to JSON.")
    p.add_argument("--config", default=str(HERE / "searches.json"),
                   help="JSON file with a list of searches (default: searches.json)")
    p.add_argument("--out", default=str(HERE / "results.json"), help="output JSON file (default: results.json)")
    p.add_argument("--delay", type=float, default=2.0, help="seconds to wait between searches")
    adhoc = p.add_argument_group("one-off search (ignores --config)")
    adhoc.add_argument("--site", help="Craigslist site, e.g. seattle, sfbay, newyork")
    adhoc.add_argument("--lat", type=float, help="search around this latitude (instead of --site)")
    adhoc.add_argument("--lng", type=float, help="search around this longitude (instead of --site)")
    adhoc.add_argument("--radius-miles", type=float, help="with --lat/--lng: only postings this close")
    adhoc.add_argument("--category", default="sss", help="category code, e.g. sss (all for sale), bia (bikes), fua (furniture)")
    adhoc.add_argument("--query", default="", help="search text")
    adhoc.add_argument("--min-price", type=int)
    adhoc.add_argument("--max-price", type=int)
    adhoc.add_argument("--spam-check", action="store_true",
                       help="mark likely spam (wanted ads, keyword-stuffed descriptions) in a 'spam' field")
    adhoc.add_argument("--param", action="append", default=[], metavar="KEY=VALUE",
                       help=f"extra Craigslist search parameter, repeatable ({PASSTHROUGH_HINT})")
    args = p.parse_args(argv)

    if (args.lat is None) != (args.lng is None):
        p.error("give both --lat and --lng")
    if args.site or args.lat is not None:
        extra = dict(kv.split("=", 1) for kv in args.param)
        searches = [{
            "site": args.site, "category": args.category, "query": args.query,
            "latitude": args.lat, "longitude": args.lng, "radius_miles": args.radius_miles,
            "min_price": args.min_price, "max_price": args.max_price, "params": extra,
            "spam_check": args.spam_check,
        }]
    else:
        cfg_path = Path(args.config)
        if not cfg_path.exists():
            p.error(f"config file not found: {cfg_path} (or pass --site for a one-off search)")
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        searches = cfg["searches"] if isinstance(cfg, dict) else cfg

    print(f"Scanning {len(searches)} search(es)...", file=sys.stderr)
    result = scan(searches, delay=args.delay)
    Path(args.out).write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    total = sum(len(s["results"]) for s in result["searches"])
    print(f"Wrote {total} postings to {args.out}", file=sys.stderr)
    return 1 if any("error" in s for s in result["searches"]) else 0


if __name__ == "__main__":
    sys.exit(main())
