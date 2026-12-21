#!/usr/bin/env python3
"""
Create Zola posts in content/strava/ for Strava activities that don't have one
yet, then rebuild static/strava/routes.geojson.

Strava's public API is not usable, so this talks to the same endpoints the
strava.com web app uses, authenticated with the browser's _strava4_session
cookie from the STRAVA_SESSION environment variable. Refresh that cookie with
scripts/set-strava-cookie.sh.

Usage:
  STRAVA_SESSION=... python scripts/strava_sync.py          # new activities only
  STRAVA_SESSION=... python scripts/strava_sync.py --all    # scan every activity
  python scripts/strava_sync.py --rebuild-only              # just routes.geojson
"""

import argparse
import json
import os
import re
import sys
import time
import tomllib
from datetime import datetime, timezone
from pathlib import Path

import requests
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parent.parent
CONTENT_DIR = REPO_ROOT / "content" / "strava"
ROUTES_FILE = REPO_ROOT / "static" / "strava" / "routes.geojson"

BASE_URL = "https://www.strava.com"
PER_PAGE = 20  # the endpoint ignores anything higher
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64; rv:149.0) Gecko/20100101 Firefox/149.0"
XHR_HEADERS = {"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"}

PACE_SPORT_TYPES = {
    "Run", "TrailRun", "VirtualRun", "Walk", "Hike",
    "BackcountrySkiing", "NordicSki",
}

THUMB_WIDTH = 480  # map hover panel renders at 240px, this covers 2x density
THUMB_QUALITY = 80
SIMPLIFY_TOLERANCE = 0.00003  # degrees, about 3m
COORD_PRECISION = 5


# ---------------------------------------------------------------------------
# Strava web endpoints
# ---------------------------------------------------------------------------

def make_session(cookie: str) -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": USER_AGENT, "Referer": f"{BASE_URL}/athlete/training"})
    s.cookies.set("_strava4_session", cookie, domain=".strava.com")
    return s


def fetch_activities_page(session: requests.Session, page: int) -> tuple[list, int]:
    resp = session.get(
        f"{BASE_URL}/athlete/training_activities",
        params={"page": page, "per_page": PER_PAGE},
        headers=XHR_HEADERS,
        timeout=30,
    )
    if resp.status_code == 401 or "json" not in resp.headers.get("Content-Type", ""):
        sys.exit("Strava rejected the session cookie. Refresh it with scripts/set-strava-cookie.sh.")
    resp.raise_for_status()
    data = resp.json()
    return data.get("models", []), data.get("total", 0)


def fetch_latlng(session: requests.Session, activity_id: int) -> list:
    resp = session.get(
        f"{BASE_URL}/activities/{activity_id}/streams",
        params={"stream_types[]": "latlng"},
        headers=XHR_HEADERS,
        timeout=60,
    )
    if resp.status_code != 200:
        return []
    return resp.json().get("latlng") or []


def extract_photos_json(html: str) -> list:
    """Pull the `photosJson = [...]` array out of an activity page. Brackets are
    walked by hand because captions can contain '];'."""
    key = html.find("photosJson")
    start = html.find("[", key) if key != -1 else -1
    if start == -1:
        return []
    depth, in_str, esc = 0, False, False
    for i in range(start, len(html)):
        c = html[i]
        if esc:
            esc = False
        elif c == "\\":
            esc = True
        elif c == '"':
            in_str = not in_str
        elif in_str:
            continue
        elif c == "[":
            depth += 1
        elif c == "]":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(html[start:i + 1])
                except json.JSONDecodeError:
                    return []
    return []


def fetch_photo_urls(session: requests.Session, activity_id: int) -> list[str]:
    """Photo URLs in Strava's display order, so the first is the highlight."""
    resp = session.get(f"{BASE_URL}/activities/{activity_id}", timeout=60)
    if resp.status_code != 200:
        return []
    urls = []
    for p in extract_photos_json(resp.text):
        url = p.get("large") or p.get("thumbnail")
        if url and not p.get("video"):
            urls.append(url)
    return urls


def normalize_model(model: dict) -> dict:
    moving = model.get("moving_time_raw") or 0
    distance = model.get("distance_raw") or 0
    raw_local = model.get("start_date_local_raw")
    if raw_local:
        # Strava shifts this epoch so that reading it as UTC gives local wall-clock time.
        start_local = datetime.fromtimestamp(raw_local, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    else:
        start_local = (model.get("start_time") or "")[:19]
    return {
        "id": int(model["id"]),
        "name": model.get("name") or "Untitled Activity",
        "description": model.get("description") or "",
        "sport_type": model.get("sport_type") or model.get("display_type") or "Activity",
        "date": start_local[:10] or datetime.now().strftime("%Y-%m-%d"),
        "distance": distance,
        "moving_time": moving,
        "elapsed_time": model.get("elapsed_time_raw"),
        "elevation_gain": model.get("elevation_gain_raw"),
        "average_speed": (distance / moving) if moving else None,
        "has_latlng": bool(model.get("has_latlng")),
        "use_miles": model.get("long_unit") == "miles",
    }


def list_missing_activities(session: requests.Session, known_ids: set[int], scan_all: bool) -> list[dict]:
    """Activities come newest first, so unless scan_all is set, paging stops at
    the first page where everything is already posted."""
    missing = []
    page, fetched = 1, 0
    while True:
        models, total = fetch_activities_page(session, page)
        if not models:
            break
        fetched += len(models)
        page_missing = [normalize_model(m) for m in models if int(m["id"]) not in known_ids]
        missing.extend(page_missing)
        print(f"Page {page}: {len(page_missing)} new")
        if fetched >= total or (not page_missing and not scan_all):
            break
        page += 1
        time.sleep(0.5)
    return missing


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------

def fmt_duration(seconds: int | None) -> str | None:
    if not seconds:
        return None
    h, rem = divmod(int(seconds), 3600)
    m, s = divmod(rem, 60)
    return f"{h}h {m:02d}m {s:02d}s" if h else f"{m}m {s:02d}s"


def fmt_pace(mps: float | None, use_miles: bool) -> str | None:
    if not mps or mps <= 0:
        return None
    secs = (1609.34 if use_miles else 1000.0) / mps
    return f"{int(secs // 60)}:{int(secs % 60):02d} /{'mi' if use_miles else 'km'}"


def fmt_speed(mps: float | None, use_miles: bool) -> str | None:
    if not mps:
        return None
    return f"{mps * 2.23694:.1f} mph" if use_miles else f"{mps * 3.6:.1f} km/h"


def fmt_distance(meters: float | None, use_miles: bool) -> str | None:
    if not meters:
        return None
    return f"{meters / 1609.34:.2f} mi" if use_miles else f"{meters / 1000:.2f} km"


def fmt_elevation(meters: float | None, use_miles: bool) -> str | None:
    if meters is None:
        return None
    return f"{meters * 3.28084:.0f} ft" if use_miles else f"{meters:.0f} m"


def toml_str(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def slugify(text: str) -> str:
    text = re.sub(r"[^\w\s-]", "", text.lower())
    return re.sub(r"[\s_-]+", "-", text).strip("-")


# ---------------------------------------------------------------------------
# Existing content
# ---------------------------------------------------------------------------

def parse_front_matter(index_md: Path) -> dict:
    match = re.match(r"^\+\+\+\n(.*?)\n\+\+\+", index_md.read_text(encoding="utf-8"), re.DOTALL)
    if not match:
        return {}
    try:
        return tomllib.loads(match.group(1))
    except tomllib.TOMLDecodeError:
        return {}


def post_dirs() -> list[Path]:
    if not CONTENT_DIR.exists():
        return []
    return sorted(d for d in CONTENT_DIR.iterdir() if (d / "index.md").exists())


def existing_strava_ids() -> set[int]:
    ids = set()
    for d in post_dirs():
        strava_id = (parse_front_matter(d / "index.md").get("extra") or {}).get("strava_id")
        if strava_id:
            ids.add(int(strava_id))
    return ids


def url_slug(post_dir: Path) -> str:
    """Zola uses the front matter slug if set, else the dir name minus its date prefix."""
    fm_slug = parse_front_matter(post_dir / "index.md").get("slug")
    return fm_slug or re.sub(r"^\d{4}-\d{2}-\d{2}-", "", post_dir.name)


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------

def make_thumb(banner_path: Path, thumb_path: Path) -> None:
    with Image.open(banner_path) as im:
        im = im.convert("RGB")
        if im.width > THUMB_WIDTH:
            im = im.resize((THUMB_WIDTH, max(1, im.height * THUMB_WIDTH // im.width)), Image.LANCZOS)
        im.save(thumb_path, "JPEG", quality=THUMB_QUALITY, optimize=True)


def write_route(latlng: list, post_dir: Path) -> None:
    geojson = {
        "type": "FeatureCollection",
        "features": [{
            "type": "Feature",
            "geometry": {"type": "LineString", "coordinates": [[lon, lat] for lat, lon in latlng]},
            "properties": {},
        }],
    }
    (post_dir / "route.geojson").write_text(json.dumps(geojson, separators=(",", ":")), encoding="utf-8")


def simplify_dp(coords: list, tolerance: float) -> list:
    """Iterative Douglas-Peucker, since long tracks overflow the recursion limit."""
    n = len(coords)
    if n < 3:
        return coords[:]

    def perp(pt, a, b):
        dx, dy = b[0] - a[0], b[1] - a[1]
        if dx == 0 and dy == 0:
            return ((pt[0] - a[0]) ** 2 + (pt[1] - a[1]) ** 2) ** 0.5
        return abs(dy * pt[0] - dx * pt[1] + b[0] * a[1] - b[1] * a[0]) / (dx * dx + dy * dy) ** 0.5

    keep = [False] * n
    keep[0] = keep[-1] = True
    stack = [(0, n - 1)]
    while stack:
        start, end = stack.pop()
        if end - start < 2:
            continue
        max_d, idx = 0.0, start
        for i in range(start + 1, end):
            d = perp(coords[i], coords[start], coords[end])
            if d > max_d:
                max_d, idx = d, i
        if max_d > tolerance:
            keep[idx] = True
            stack += [(start, idx), (idx, end)]
    return [c for c, k in zip(coords, keep) if k]


def rebuild_routes_geojson() -> None:
    features = []
    for d in post_dirs():
        route_file = d / "route.geojson"
        if not route_file.exists():
            continue
        fm = parse_front_matter(d / "index.md")
        if not fm:
            continue
        try:
            route = json.loads(route_file.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        coords = next((f["geometry"]["coordinates"] for f in route.get("features", [])
                       if f.get("geometry", {}).get("type") == "LineString"), None)
        if not coords:
            continue

        slug = url_slug(d)
        extra = fm.get("extra") or {}
        banner = extra.get("banner", "")
        banner_url = ""
        if banner:
            thumb = d / "banner_thumb.jpg"
            if (d / banner).exists() and not thumb.exists():
                make_thumb(d / banner, thumb)
            banner_url = f"/strava/{slug}/{thumb.name if thumb.exists() else banner}"

        coords = [[round(x, COORD_PRECISION), round(y, COORD_PRECISION)]
                  for x, y in simplify_dp(coords, SIMPLIFY_TOLERANCE)]
        features.append({
            "type": "Feature",
            "geometry": {"type": "LineString", "coordinates": coords},
            "properties": {
                "name": fm.get("title", d.name),
                "sport_type": ((fm.get("taxonomies") or {}).get("tags") or ["Activity"])[0],
                "date": str(fm.get("date", "")),
                "url": f"/strava/{slug}/",
                "banner_url": banner_url,
                "distance": extra.get("distance_fmt", ""),
                "moving_time": extra.get("moving_time_fmt", ""),
                "elevation": extra.get("elevation_gain_fmt", ""),
            },
        })

    ROUTES_FILE.parent.mkdir(parents=True, exist_ok=True)
    ROUTES_FILE.write_text(
        json.dumps({"type": "FeatureCollection", "features": features}, separators=(",", ":")),
        encoding="utf-8",
    )
    print(f"Rebuilt routes.geojson ({len(features)} routes)")


# ---------------------------------------------------------------------------
# Posts
# ---------------------------------------------------------------------------

def build_post(a: dict, photos: list[str], has_route: bool, banner: str, slug_override: str) -> str:
    miles = a["use_miles"]
    distance = fmt_distance(a["distance"], miles)
    moving = fmt_duration(a["moving_time"])
    elevation = fmt_elevation(a["elevation_gain"], miles)

    lines = [
        "+++",
        f"title = {toml_str(a['name'])}",
        f"description = {toml_str(a['sport_type'] + ' - ' + a['date'])}",
        f"date = {a['date']}",
    ]
    if slug_override:
        lines.append(f"slug = {toml_str(slug_override)}")
    lines += [
        'authors = ["Max Katz-Christy"]',
        "",
        "[taxonomies]",
        f"tags = [{toml_str(a['sport_type'])}]",
        "",
        "[extra]",
        f"banner = {toml_str(banner)}",
        f"strava_id = {a['id']}",
        f"distance_fmt = {toml_str(distance or '')}",
        f"moving_time_fmt = {toml_str(moving or '')}",
        f"elevation_gain_fmt = {toml_str(elevation or '')}",
        "+++",
        "",
    ]
    if a["description"].strip():
        lines += [a["description"].strip(), ""]

    stats = [("Distance", distance), ("Moving time", moving),
             ("Elapsed time", fmt_duration(a["elapsed_time"])), ("Elevation gain", elevation)]
    if a["sport_type"] in PACE_SPORT_TYPES:
        stats.append(("Average pace", fmt_pace(a["average_speed"], miles)))
    else:
        stats.append(("Average speed", fmt_speed(a["average_speed"], miles)))
    lines += ["## Stats", "", "| | |", "|---|---|"]
    lines += [f"| **{label}** | {value} |" for label, value in stats if value]
    lines += ["", "## Route", ""]
    if has_route:
        lines += ["{{ strava_map() }}", ""]
    lines += [f"[View on Strava](https://www.strava.com/activities/{a['id']})", ""]
    if photos:
        lines += ["## Photos", ""]
        for p in photos:
            lines += [f"![Activity photo]({p})", ""]
    return "\n".join(lines)


def create_post(session: requests.Session, a: dict) -> Path:
    base = slugify(a["name"]) or "activity"
    post_dir = CONTENT_DIR / f"{a['date']}-{base}"
    n = 2
    while (post_dir / "index.md").exists():
        post_dir = CONTENT_DIR / f"{a['date']}-{base}-{n}"
        n += 1
    post_dir.mkdir(parents=True, exist_ok=True)

    # Zola strips the date prefix, so same-named activities on different days collide.
    taken = {url_slug(d) for d in post_dirs()}
    wanted = re.sub(r"^\d{4}-\d{2}-\d{2}-", "", post_dir.name)
    final, n = wanted, 2
    while final in taken:
        final = f"{wanted}-{n}"
        n += 1

    has_route = False
    if a["has_latlng"]:
        latlng = fetch_latlng(session, a["id"])
        if latlng:
            write_route(latlng, post_dir)
            has_route = True

    photos = fetch_photo_urls(session, a["id"])
    banner = ""
    if photos:
        resp = requests.get(photos[0], timeout=60)
        resp.raise_for_status()
        (post_dir / "banner.jpg").write_bytes(resp.content)
        make_thumb(post_dir / "banner.jpg", post_dir / "banner_thumb.jpg")
        banner = "banner.jpg"
        photos = [banner] + photos[1:]

    content = build_post(a, photos, has_route, banner, final if final != wanted else "")
    (post_dir / "index.md").write_text(content, encoding="utf-8")
    return post_dir


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--all", action="store_true",
                        help="page through every activity instead of stopping at the first fully posted page")
    parser.add_argument("--rebuild-only", action="store_true",
                        help="only rebuild static/strava/routes.geojson")
    args = parser.parse_args()

    if not args.rebuild_only:
        cookie = os.environ.get("STRAVA_SESSION", "").strip()
        if not cookie:
            sys.exit("STRAVA_SESSION is not set.")
        session = make_session(cookie)
        missing = list_missing_activities(session, existing_strava_ids(), args.all)
        # Oldest first, so slug collisions give the -2 suffix to the later activity.
        for a in reversed(missing):
            post_dir = create_post(session, a)
            print(f"Created {post_dir.relative_to(REPO_ROOT)}")
            time.sleep(0.5)
        print(f"{len(missing)} new post(s)")

    rebuild_routes_geojson()


if __name__ == "__main__":
    main()
