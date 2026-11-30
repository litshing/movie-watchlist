"""
Flask backend for Shared Movie Watchlist
Serves the HTML + REST API for cross-device sync.
Data persists to movies.json in the same directory (permanent home).
Auto-fetches movie posters via TMDB API if none provided.
Resolves Douban subject pages from movie names.
"""

import json
import os
import re
import shutil
import tempfile
import threading
import time
import typing
import urllib.request
import urllib.error
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from flask import Flask, Response, jsonify, request, send_file, send_from_directory
from flask_cors import CORS

app = Flask(__name__, static_folder=".")
CORS(app)

DATA_FILE = Path(__file__).parent / "movies.json"

# One lock guards every read-modify-write of movies.json, so two phones
# saving at the same moment can never interleave and lose a change.
_lock = threading.RLock()

# ── TMDB config ──────────────────────────────────────────────
# Credentials come from ENVIRONMENT VARIABLES ONLY — never hardcode a key in
# this file. Get a free key at https://www.themoviedb.org/settings/api, then:
#   macOS/Linux:  export TMDB_API_KEY="..."        (or TMDB_ACCESS_TOKEN)
#   Windows:      setx TMDB_API_KEY "..."          (then reopen the terminal)
# Credentials come from the environment — never commit a key.
# Get a free one at https://www.themoviedb.org/settings/api, then:
#   macOS/Linux:  export TMDB_API_KEY="..."   (or TMDB_ACCESS_TOKEN)
#   Windows:      setx TMDB_API_KEY "..."     (then reopen the terminal)
TMDB_API_KEY = os.environ.get("TMDB_API_KEY", "")
TMDB_ACCESS_TOKEN = os.environ.get("TMDB_ACCESS_TOKEN", "")
TMDB_IMAGE_BASE = "https://image.tmdb.org/t/p/w500"


# ── Helpers ───────────────────────────────────────────────────
def now_iso() -> str:
    """UTC timestamp, second precision, e.g. 2026-11-28T21:05:09Z."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_movies():
    """Read movies.json (a flat JSON array). Never raises.
    A corrupt file is moved aside (not silently replaced by an empty list that
    the next save would then overwrite)."""
    if not DATA_FILE.exists():
        return []
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return [m for m in data if isinstance(m, dict)]
        raise ValueError("movies.json is not a JSON array")
    except (json.JSONDecodeError, ValueError, UnicodeDecodeError):
        try:
            aside = DATA_FILE.with_name(f"movies.json.corrupt-{int(time.time())}")
            shutil.move(str(DATA_FILE), str(aside))
            print(f"⚠️  movies.json was unreadable — moved to {aside.name}")
        except OSError:
            pass
        return []
    except OSError:
        return []


def save_movies(movies):
    """Atomic write: temp file in the same folder, fsync, then rename over the
    real file. A crash mid-write leaves the old file intact. Callers hold _lock."""
    fd, tmp_path = tempfile.mkstemp(prefix=".movies-", suffix=".tmp", dir=str(DATA_FILE.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(movies, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, DATA_FILE)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def backup_once():
    """First start on this version: keep a copy of the existing list."""
    bak = DATA_FILE.with_name("movies.json.bak-pre-phase1")
    if DATA_FILE.exists() and not bak.exists():
        try:
            shutil.copy2(DATA_FILE, bak)
        except OSError:
            pass


def clean_categories(raw) -> list:
    out = []
    for c in raw or []:
        s = str(c).strip()[:40]
        if s and s not in out:
            out.append(s)
    return out


def clean_extras(body: dict) -> dict:
    """Optional TMDB metadata accepted on add. Invalid values are dropped."""
    extras = {}
    try:
        tid = int(body.get("tmdbId"))
        if tid > 0:
            extras["tmdbId"] = tid
    except (TypeError, ValueError):
        pass
    try:
        year = int(str(body.get("year") or "")[:4])
        if 1800 <= year <= 2200:
            extras["year"] = year
    except (TypeError, ValueError):
        pass
    try:
        rating = round(float(body.get("rating")), 1)
        if 0 < rating <= 10:
            extras["rating"] = rating
    except (TypeError, ValueError):
        pass
    overview = body.get("overview")
    if isinstance(overview, str) and overview.strip():
        extras["overview"] = overview.strip()[:600]
    try:
        runtime = int(body.get("runtime"))
        if 0 < runtime <= 1000:
            extras["runtime"] = runtime
    except (TypeError, ValueError):
        pass
    trailer = body.get("trailerKey")
    if isinstance(trailer, str) and re.fullmatch(r"[\w-]{5,20}", trailer.strip()):
        extras["trailerKey"] = trailer.strip()
    added_by = body.get("addedBy")
    if isinstance(added_by, str) and added_by.strip():
        extras["addedBy"] = added_by.strip()[:40]
    return extras


def clean_names(raw) -> list:
    """Nicknames for the wants list: trimmed, case-insensitively unique."""
    if isinstance(raw, str):
        raw = [raw]
    out, seen = [], set()
    for n in raw or []:
        s = str(n).strip()[:40]
        if s and s.lower() not in seen:
            seen.add(s.lower())
            out.append(s)
    return out[:30]


def clean_ratings(raw, existing=None) -> dict:
    """Merge per-name star ratings (1..5) into `existing`. A value of 0/null/""
    removes that person's rating. Names match case-insensitively."""
    out = dict(existing) if isinstance(existing, dict) else {}
    if not isinstance(raw, dict):
        return out
    for name, val in raw.items():
        n = str(name).strip()[:40]
        if not n:
            continue
        key = next((k for k in out if k.lower() == n.lower()), n)
        try:
            v = int(val)
        except (TypeError, ValueError):
            v = 0
        if 1 <= v <= 5:
            out[key] = v
        else:
            out.pop(key, None)
    return dict(list(out.items())[:30])


def clean_iso(value) -> str:
    """Accept an ISO-8601 date/time string, return it normalized (or "")."""
    if not isinstance(value, str) or not value.strip():
        return ""
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def clean_social(body: dict) -> dict:
    """Ratings / review / rewatch / watchedAt accepted on ADD (import round-trips)."""
    out = {}
    ratings = clean_ratings(body.get("ratings"))
    if ratings:
        out["ratings"] = ratings
    review = body.get("review")
    if isinstance(review, str) and review.strip():
        out["review"] = review.strip()[:200]
    if body.get("rewatch") is True:
        out["rewatch"] = True
    watched_at = clean_iso(body.get("watchedAt"))
    if watched_at:
        out["watchedAt"] = watched_at
    return out


def json_body() -> dict:
    body = request.get_json(silent=True)
    return body if isinstance(body, dict) else {}


def is_duplicate(movies, name: str, exclude_id=None, tmdb_id=None):
    """Return the clashing movie (or None). Same rules as before: normalized
    Latin titles ignore year/punctuation; non-Latin titles need an exact match."""
    dkey = _dedup_key(name)
    for m in movies:
        if exclude_id is not None and m.get("id") == exclude_id:
            continue
        if tmdb_id and m.get("tmdbId") == tmdb_id:
            return m
        other = m.get("name") or ""
        if dkey:
            if _dedup_key(other) == dkey:
                return m
        elif other.strip().lower() == name.strip().lower():
            return m
    return None


_ROMAN = {"i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6, "vii": 7, "viii": 8, "ix": 9, "x": 10}


def _norm_key(s: str) -> str:
    """Normalize a title for fuzzy matching: lowercase, strip punctuation,
    convert roman numerals to digits, join tokens."""
    tokens = re.findall(r"[a-z0-9]+", (s or "").lower())
    out = []
    for t in tokens:
        if t in _ROMAN:
            out.append(str(_ROMAN[t]))
        else:
            out.append(t)
    return "".join(out)


def _dedup_key(s: str) -> str:
    """Duplicate-detection key: normalized, with trailing years stripped
    (parenthesized OR bare), so 'Toy Story (1995)', 'Toy Story 1995' and
    'Toy Story' all collide. Returns '' for non-Latin titles (Chinese etc.)
    → dedup is skipped for those (can't reliably compare them)."""
    s = re.sub(r"(?:\(\d{4}\)|\s+\d{4})$", "", s or "").strip()
    return _norm_key(s)


# ── π randomness (same algorithm as the slot machine's lever) ────────────
PI_DIGITS = (
    "14159265358979323846264338327950288419716939937510582097494459230781640628620899862803482534211706798214808651328230664709384460955058223172535940812848111745028410270193852110555964462294895493038196442881097566593344612847564823378678316527120190914564856692346034861045432664821339360726024914127372458700660631558817488152092096282925409171536436789259036001133053054882046652138414695194151160943305727036575959195309218611738193261179310511854807446237996274956735188575272489122793818301194912"
)
_pi_index = 0


def _pi_random(max_n: int) -> int:
    """Pick a random int in [0, max_n) from the π-digit stream.
    Minute-seeded start, advances 3 digits per call — mirrors the JS slot machine."""
    global _pi_index
    if _pi_index == 0:
        _pi_index = ((int(time.time()) // 60 * 8) % (len(PI_DIGITS) - 3))
    if _pi_index + 3 > len(PI_DIGITS):
        _pi_index = 0
    n = int(PI_DIGITS[_pi_index:_pi_index + 3])
    _pi_index += 3
    return n % max_n


# ── Categories (auto-tagged from TMDB) ─────────────────────
# Language-based buckets first; genre-based buckets add on top,
# so a movie can be BOTH "Asian" and "Cartoon" (e.g. anime).
ASIAN_LANGS = {
    "zh", "ja", "ko", "hi", "th", "vi", "ta", "te", "ml", "bn",
    "ur", "id", "ms", "fil", "tl", "si", "my", "km", "lo", "ne",
}
# TMDB genre id → user-facing category tag (kept to a date-night-friendly set)
CATEGORY_GENRES = {
    16: "Cartoon",    # Animation
    10749: "Romance",
    28: "Action",
    35: "Comedy",
    27: "Horror",
    878: "Sci-Fi",
    18: "Drama",
    53: "Thriller",
    10751: "Family",
    9648: "Mystery",
    14: "Fantasy",
    12: "Adventure",
}
GENRE_ORDER = [10749, 16, 28, 35, 27, 878, 18, 53, 10751, 9648, 14, 12]  # display order


def categories_for_tmdb(info: typing.Optional[dict]) -> list:
    """Derive category tags from a TMDB result dict.
    Returns a list like ["English", "Romance", "Cartoon"] (deduped, stable order)."""
    if not info:
        return []
    cats = []
    lang = (info.get("original_language") or "").lower()
    if lang == "en":
        cats.append("English")
    elif lang in ASIAN_LANGS:
        cats.append("Asian")
    present = {gid for gid in (info.get("genre_ids") or []) if gid in CATEGORY_GENRES}
    for gid in GENRE_ORDER:
        if gid in present:
            cats.append(CATEGORY_GENRES[gid])
    return cats


def _tmdb_search_query(movie_name: str) -> str:
    """Strip a trailing year — TMDB returns ZERO results for queries like
    'Pulp Fiction (1994)', while 'Pulp Fiction' finds it instantly."""
    cleaned = re.sub(r"(?:\(\d{4}\)|\s+\d{4})$", "", movie_name or "").strip()
    return cleaned or movie_name


def fetch_tmdb_info(movie_name: str) -> typing.Optional[dict]:
    """Query TMDB for the official title + poster URL.
    Only uses an EXACT normalized-key match (safe against wrong top results
    like 'Lion' → 'The Lion King'). Falls back to a loose containment match
    for poster-only when the key differs but is clearly related."""
    if not (TMDB_API_KEY or TMDB_ACCESS_TOKEN):
        return None

    search_url = (
        f"https://api.themoviedb.org/3/search/movie"
        f"?query={urllib.parse.quote(_tmdb_search_query(movie_name))}&include_adult=false"
    )

    headers = {}
    if TMDB_ACCESS_TOKEN:
        headers["Authorization"] = f"Bearer {TMDB_ACCESS_TOKEN}"
    else:
        search_url += f"&api_key={TMDB_API_KEY}"

    try:
        req = urllib.request.Request(search_url, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode())
        results = data.get("results", [])
    except Exception:
        return None

    qkey = _norm_key(movie_name)

    # 1) Exact normalized-key match → safe to take official title + poster
    for r in results:
        rkey = _norm_key(r.get("title") or "")
        if r.get("poster_path") and rkey == qkey:
            return {
                "title": r.get("title") or movie_name,
                "poster_url": TMDB_IMAGE_BASE + r["poster_path"],
                "match": "exact",
                "original_language": r.get("original_language"),
                "genre_ids": r.get("genre_ids") or [],
            }

    # 2) Loose containment match → poster only, keep user's title
    for r in results:
        rkey = _norm_key(r.get("title") or "")
        if r.get("poster_path") and len(rkey) >= 4 and (rkey in qkey or qkey in rkey):
            return {
                "title": movie_name,
                "poster_url": TMDB_IMAGE_BASE + r["poster_path"],
                "match": "fuzzy",
                "original_language": r.get("original_language"),
                "genre_ids": r.get("genre_ids") or [],
            }

    return None


def _tmdb_get(path: str, params: dict) -> dict:
    """GET a TMDB endpoint with the configured auth (access token preferred)."""
    url = "https://api.themoviedb.org/3" + path + "?" + urllib.parse.urlencode(params)
    headers = {}
    if TMDB_ACCESS_TOKEN:
        headers["Authorization"] = "Bearer " + TMDB_ACCESS_TOKEN
    else:
        url += "&api_key=" + urllib.parse.quote(TMDB_API_KEY)
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=12) as resp:
        return json.loads(resp.read().decode())


# ── TMDB metadata (Phase 2) ───────────────────────────────────
_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")
_meta_lock = threading.Lock()  # one metadata refresh at a time
IMPORT_MAX_ROWS = 500


def _ukey(s: str) -> str:
    """Unicode-friendly title key (keeps Chinese/Japanese/Korean characters)."""
    return re.sub(r"[\W_]+", "", (s or "").lower())


def _year_of(name: str):
    m = re.search(r"(?:\((\d{4})\)|\s(\d{4}))\s*$", name or "")
    return int(m.group(1) or m.group(2)) if m else None


def _pick_trailer(videos: list) -> str:
    """YouTube key of the best trailer: official Trailer > Trailer > official Teaser > Teaser."""
    best, best_rank = "", None
    for v in videos or []:
        if v.get("site") != "YouTube" or not v.get("key"):
            continue
        kind = v.get("type")
        if kind not in ("Trailer", "Teaser"):
            continue
        rank = (kind != "Trailer", not v.get("official"), str(v.get("published_at") or ""))
        # lower tuple wins on the first two parts; newest wins on the date
        if best_rank is None or rank[:2] < best_rank[:2] or (rank[:2] == best_rank[:2] and rank[2] > best_rank[2]):
            best, best_rank = v["key"], rank
    return best


def tmdb_details(tmdb_id: int) -> dict:
    """Fetch one film's metadata. Raises on network/API errors."""
    data = _tmdb_get(f"/movie/{int(tmdb_id)}", {
        "language": "en-US",
        "append_to_response": "videos",
        "include_video_language": "en,zh,ja,ko,null",
    })
    out = {"tmdbId": int(data.get("id") or tmdb_id)}
    year = (data.get("release_date") or "")[:4]
    if year.isdigit():
        out["year"] = int(year)
    out["runtime"] = int(data.get("runtime") or 0)  # key always present → not retried forever
    rating = round(float(data.get("vote_average") or 0), 1)
    if rating > 0:
        out["rating"] = rating
    overview = (data.get("overview") or "").strip()
    if overview:
        out["overview"] = overview[:600]
    out["trailerKey"] = _pick_trailer((data.get("videos") or {}).get("results"))  # "" = none found
    # Used only to FILL an empty poster / empty tag list — never to overwrite (see backfill_metadata)
    if data.get("poster_path"):
        out["_poster"] = TMDB_IMAGE_BASE + data["poster_path"]
    out["_categories"] = categories_for_tmdb({
        "original_language": data.get("original_language"),
        "genre_ids": [g.get("id") for g in (data.get("genres") or [])],
    })
    return out


def tmdb_match(name: str, year_hint=None):
    """Return a TMDB id ONLY for an unambiguous exact normalized-title match
    (year-aware). Anything else → None (caller flags needsConfirmation).
    Raises on network errors."""
    year = _year_of(name) or year_hint
    title = _tmdb_search_query(name)
    data = _tmdb_get("/search/movie", {
        "query": title,
        "include_adult": "false",
        "language": "zh-CN" if _CJK.search(title) else "en-US",
    })
    qk, qu = _norm_key(title), _ukey(title)

    def same(r):
        for t in (r.get("title"), r.get("original_title")):
            if not t:
                continue
            if qk and _norm_key(t) == qk:
                return True
            if qu and _ukey(t) == qu:
                return True
        return False

    exact = [r for r in (data.get("results") or []) if same(r)]
    if year:
        exact = [r for r in exact if (r.get("release_date") or "")[:4] == str(year)]
    return exact[0]["id"] if len(exact) == 1 else None


def _needs_meta(m: dict) -> bool:
    return not m.get("tmdbId") or "runtime" not in m or "trailerKey" not in m


# ── Online search (TMDB) ──────────────────────────────────────
@app.route("/api/tmdb-search")
def tmdb_search():
    """Search the ONLINE movie database (TMDB). Powers the search box's second
    half: movies you don't own yet can be added to the watchlist straight from
    the results. Each hit is flagged when it's already on the list."""
    q = (request.args.get("q") or "").strip()
    if len(q) < 2:
        return jsonify({"query": q, "results": []})
    if not (TMDB_API_KEY or TMDB_ACCESS_TOKEN):
        return jsonify({"query": q, "results": [], "error": "no TMDB credentials"}), 200

    try:
        data = _tmdb_get("/search/movie", {
            "query": _tmdb_search_query(q),
            "include_adult": "false",
            "language": "en-US",
        })
    except Exception as exc:
        return jsonify({"query": q, "results": [], "error": str(exc)}), 200

    # dedup key → existing movie id, so the UI can show ✓ instead of ＋
    on_list = {}
    on_list_tmdb = {}
    for m in load_movies():
        k = _dedup_key(m.get("name") or "")
        if k:
            on_list[k] = m.get("id")
        if m.get("tmdbId"):
            on_list_tmdb[m["tmdbId"]] = m.get("id")

    results = []
    seen = set()
    for r in (data.get("results") or []):
        title = (r.get("title") or r.get("original_title") or "").strip()
        if not title:
            continue
        year = (r.get("release_date") or "")[:4]
        name = f"{title} ({year})" if year else title
        key = _dedup_key(name)
        if key:
            if key in seen:
                continue
            seen.add(key)
        poster = r.get("poster_path")
        vote = round(float(r.get("vote_average") or 0), 1)
        results.append({
            "tmdbId": r.get("id"),
            "name": name,
            "title": title,
            "year": year,
            "posterUrl": ("https://image.tmdb.org/t/p/w200" + poster) if poster else "",
            "posterFull": (TMDB_IMAGE_BASE + poster) if poster else "",
            "overview": (r.get("overview") or "").strip()[:600],
            "vote": vote,
            "rating": vote,
            "onListId": on_list_tmdb.get(r.get("id")) or (on_list.get(key) if key else None),
        })
        if len(results) >= 10:
            break

    return jsonify({"query": q, "results": results})


@app.route("/api/random-movie")
def random_movie():
    """Pick a random movie from TMDB pools: trending this week, most discussed
    (most-voted), and the all-time top-rated. Never returns one already in the list."""
    if not (TMDB_API_KEY or TMDB_ACCESS_TOKEN):
        return jsonify({"error": "TMDB not configured"}), 503

    pool = []
    try:
        # 1) Recently trendy — trending this week
        data = _tmdb_get("/trending/movie/week", {"language": "en-US"})
        pool.extend(data.get("results", []))
        # 2) Most discussed / reviewed — sorted by vote count
        data = _tmdb_get("/discover/movie", {
            "sort_by": "vote_count.desc",
            "vote_count.gte": 500,
            "language": "en-US",
        })
        pool.extend(data.get("results", []))
        # 3) All-time best — top-rated pages (each page ≈ 20 titles)
        for page in (1, 2, 3):
            data = _tmdb_get("/movie/top_rated", {"page": page, "language": "en-US"})
            pool.extend(data.get("results", []))
    except Exception:
        return jsonify({"error": "Could not reach TMDB"}), 502

    # Dedupe by tmdb id, keep only entries with posters
    seen = {}
    for r in pool:
        if r.get("poster_path") and r.get("id") not in seen:
            seen[r["id"]] = r
    candidates = list(seen.values())
    if not candidates:
        return jsonify({"error": "No movies found"}), 404

    # Exclude titles already on the watchlist (year-agnostic normalized match)
    excluded = set()
    for name in (request.args.get("exclude") or "").split(","):
        key = _dedup_key(name)
        if key:
            excluded.add(key)
    eligible = [
        r for r in candidates
        if _dedup_key(r.get("title") or r.get("original_title") or "") not in excluded
    ]
    if not eligible:
        return jsonify({"error": "No new movies left in the pool — everything is already on the list"}), 404

    pick = eligible[_pi_random(len(eligible))]
    title = pick.get("title") or pick.get("original_title") or "Untitled"
    year = (pick.get("release_date") or "")[:4]
    name = title + ((" (" + year + ")") if year else "")
    vote = round(float(pick.get("vote_average") or 0), 1)
    return jsonify({
        "name": name,
        "posterUrl": TMDB_IMAGE_BASE + pick["poster_path"],
        "overview": (pick.get("overview") or "")[:600],
        "tmdbId": pick.get("id"),
        "year": year,
        "rating": vote,
    })


# ── Routes ────────────────────────────────────────────────────
@app.route("/")
def index():
    return send_file(Path(__file__).parent / "movie-watchlist.html")


@app.route("/index.html")
def index_html():
    """Alias for old bookmarks and home-screen shortcuts that point at
    /index.html — without it those land on Flask's 404 page."""
    return send_file(Path(__file__).parent / "movie-watchlist.html")


@app.route("/favicon.ico")
@app.route("/apple-touch-icon.png")
@app.route("/apple-touch-icon-precomposed.png")
def favicon():
    """Browsers and iOS ask for these by fixed names; serve the app icon."""
    return send_file(Path(__file__).parent / "icon-180.png", mimetype="image/png")


@app.route("/sw.js")
def service_worker():
    """Minimal service worker — makes the app installable (a registered worker
    is an install requirement) while caching nothing, so a relaunch always gets
    the current build from the server."""
    js = (
        "self.addEventListener('install', e => self.skipWaiting());\n"
        "self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));\n"
        "self.addEventListener('fetch', () => {});\n"
    )
    resp = Response(js, mimetype="application/javascript")
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers["Service-Worker-Allowed"] = "/"
    return resp


@app.route("/sounds/<path:filename>")
def sounds(filename):
    """Slot machine sound effects (Mixkit free SFX)."""
    return send_from_directory(Path(__file__).parent / "sounds", filename)


@app.route("/movies", methods=["GET"])
def get_movies():
    with _lock:
        movies = load_movies()
    resp = jsonify(movies)
    resp.headers["Cache-Control"] = "no-store"  # the page polls this; never serve a cached copy
    return resp


@app.route("/movies", methods=["POST"])
def add_movie():
    body = json_body()

    name = (body.get("name") or "").strip()
    if not name:
        return jsonify({"error": "Movie name is required"}), 400

    poster_url = (body.get("posterUrl") or "").strip()
    extras = clean_extras(body)

    # TMDB lookups can take seconds — do them BEFORE taking the file lock.
    info = None
    if not poster_url:
        info = fetch_tmdb_info(name)
        if info:
            poster_url = info["poster_url"]
            name = info["title"]
    else:
        # poster given: still try TMDB silently for category tags only
        info = fetch_tmdb_info(name)

    body_cats = body.get("categories")
    categories = (
        clean_categories(body_cats)
        if isinstance(body_cats, list)
        else categories_for_tmdb(info)
    )

    with _lock:
        movies = load_movies()
        # Reject duplicates AFTER title correction — a localized alias like
        # "玩具总动员" gets corrected to the official "Toy Story", which may
        # already be on the list. Check runs against the FINAL name.
        if is_duplicate(movies, name, tmdb_id=extras.get("tmdbId")):
            return jsonify({"error": f"'{name}' is already on the list"}), 409

        max_id = max((m.get("id") or 0) for m in movies) if movies else 0
        stamp = now_iso()
        movie = {
            "id": max_id + 1,
            "name": name,
            "note": (body.get("note") or "").strip(),
            "posterUrl": poster_url,
            "watched": bool(body.get("watched", False)),
            "categories": categories,
            "addedAt": stamp,
            "updatedAt": stamp,
        }
        movie.update(extras)
        movie.update(clean_social(body))
        movies.append(movie)
        save_movies(movies)
    return jsonify(movie), 201


@app.route("/movies/<int:movie_id>", methods=["PUT"])
def update_movie(movie_id):
    """Merge the given fields into the stored movie. Any field the client does
    not send — and any field this server does not know about (tmdbId, year,
    runtime, rating, overview, ...) — is preserved untouched."""
    body = json_body()

    # Metadata a client may set (e.g. "Wrong film?" picks a TMDB match). Never name/poster/categories.
    meta_in = clean_extras(body)
    meta_in.pop("addedBy", None)
    if body.get("enrich") and meta_in.get("tmdbId"):
        try:  # fill runtime + trailer for the chosen film (network: before the lock)
            details = tmdb_details(meta_in["tmdbId"])
            details.pop("_poster", None)       # a manual match never touches poster/tags
            details.pop("_categories", None)
            meta_in.update(details)
        except Exception:
            pass

    # Blank poster on edit = auto-fetch, like adding. Network call happens
    # before the lock is taken.
    auto_poster = None
    if "posterUrl" in body and not str(body.get("posterUrl") or "").strip():
        lookup_name = str(body.get("name") or "").strip()
        if not lookup_name:
            with _lock:
                cur = next((m for m in load_movies() if m.get("id") == movie_id), None)
            lookup_name = (cur or {}).get("name") or ""
        found = fetch_tmdb_info(lookup_name) if lookup_name else None
        auto_poster = found["poster_url"] if found else ""

    with _lock:
        movies = load_movies()
        for i, m in enumerate(movies):
            if m.get("id") != movie_id:
                continue
            merged = dict(m)  # keeps every unknown field

            if "name" in body:
                new_name = str(body.get("name") or "").strip()
                if not new_name:
                    return jsonify({"error": "Movie name can't be empty"}), 400
                if new_name != (m.get("name") or "") and is_duplicate(movies, new_name, exclude_id=movie_id):
                    return jsonify({"error": f"'{new_name}' is already on the list"}), 409
                merged["name"] = new_name
            if "note" in body:
                merged["note"] = str(body.get("note") or "").strip()
            if "posterUrl" in body:
                given = str(body.get("posterUrl") or "").strip()
                merged["posterUrl"] = given if given else (auto_poster or "")
            if "watched" in body:
                merged["watched"] = bool(body.get("watched"))
                # first time it flips to watched: stamp the date (never cleared on unmark)
                if merged["watched"] and not m.get("watched") and not merged.get("watchedAt"):
                    merged["watchedAt"] = now_iso()
            if isinstance(body.get("ratings"), dict):
                ratings = clean_ratings(body["ratings"], m.get("ratings"))
                if ratings:
                    merged["ratings"] = ratings
                else:
                    merged.pop("ratings", None)
            if "review" in body:
                review = str(body.get("review") or "").strip()[:200]
                if review:
                    merged["review"] = review
                else:
                    merged.pop("review", None)
            if "rewatch" in body:
                merged["rewatch"] = bool(body.get("rewatch"))
            if isinstance(body.get("categories"), list):
                merged["categories"] = clean_categories(body.get("categories"))
            if meta_in:
                new_tid = meta_in.get("tmdbId")
                if new_tid and new_tid != m.get("tmdbId") and any(
                        x.get("tmdbId") == new_tid for x in movies if x.get("id") != movie_id):
                    return jsonify({"error": "Another entry on the list already uses that TMDB film"}), 409
                merged.update(meta_in)
            if "needsConfirmation" in body:
                if body.get("needsConfirmation"):
                    merged["needsConfirmation"] = True
                else:
                    merged.pop("needsConfirmation", None)
            if isinstance(body.get("wants"), list) or body.get("wantsAdd") or body.get("wantsRemove"):
                wants = clean_names(body["wants"]) if isinstance(body.get("wants"), list) else clean_names(m.get("wants"))
                for n in clean_names(body.get("wantsAdd")):
                    if n.lower() not in {w.lower() for w in wants}:
                        wants.append(n)
                drop = {n.lower() for n in clean_names(body.get("wantsRemove"))}
                wants = [w for w in wants if w.lower() not in drop]
                if wants:
                    merged["wants"] = wants
                else:
                    merged.pop("wants", None)

            merged.setdefault("note", "")
            merged.setdefault("posterUrl", "")
            merged.setdefault("watched", False)
            merged.setdefault("categories", [])
            if merged != m:
                merged["updatedAt"] = now_iso()
            movies[i] = merged
            if merged != m:
                save_movies(movies)
            return jsonify(merged)
    return jsonify({"error": "Movie not found"}), 404


@app.route("/movies/<int:movie_id>", methods=["DELETE"])
def delete_movie(movie_id):
    with _lock:
        movies = load_movies()
        new_movies = [m for m in movies if m.get("id") != movie_id]
        if len(new_movies) == len(movies):
            return jsonify({"error": "Movie not found"}), 404
        save_movies(new_movies)
    return jsonify({"ok": True})


DOUBAN_UA = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15"


@app.route("/douban")
def douban_search():
    """Resolve a movie name to its Douban subject page via m.douban.com search."""
    q = request.args.get("q", "").strip()
    if not q:
        return jsonify({"error": "q required"}), 400

    url = f"https://m.douban.com/search/?query={urllib.parse.quote(q)}&type=movie"
    req = urllib.request.Request(url, headers={"User-Agent": DOUBAN_UA})
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            html = resp.read().decode("utf-8", errors="ignore")
    except Exception as e:
        return jsonify({"error": str(e)}), 502

    ids = re.findall(r"movie/subject/(\d+)", html)
    seen = []
    for i in ids:
        if i not in seen:
            seen.append(i)

    if seen:
        return jsonify({
            "id": seen[0],
            "url": f"https://m.douban.com/movie/subject/{seen[0]}/",
        })
    return jsonify({"id": None, "url": None}), 404


# ── Startup ───────────────────────────────────────────────────
@app.route("/api/backfill-metadata", methods=["POST"])
def backfill_metadata():
    """Fill tmdbId / year / runtime / rating / overview / trailerKey from TMDB.
    Auto-accepts only an unambiguous exact title match (year-aware); anything
    else gets needsConfirmation=true and is otherwise left untouched. Never
    changes name, note, posterUrl or categories."""
    if not (TMDB_API_KEY or TMDB_ACCESS_TOKEN):
        return jsonify({"error": "TMDB not configured — set TMDB_API_KEY on the server"}), 503
    if not _meta_lock.acquire(blocking=False):
        return jsonify({"error": "A metadata refresh is already running"}), 409
    try:
        with _lock:
            snapshot = [dict(m) for m in load_movies()]
        taken = {m["tmdbId"] for m in snapshot if m.get("tmdbId")}
        results = {}  # id → (status, fields, tmdbId-at-start)
        for m in snapshot:
            if not _needs_meta(m):
                continue
            mid, start_tid = m.get("id"), m.get("tmdbId")
            try:
                tid = start_tid
                if not tid:
                    tid = tmdb_match(m.get("name") or "", m.get("year"))
                    if not tid or tid in taken:  # none / ambiguous / duplicate of another entry
                        results[mid] = ("confirm", None, start_tid)
                        continue
                results[mid] = ("ok", tmdb_details(tid), start_tid)
                taken.add(tid)
            except Exception:
                results[mid] = ("fail", None, start_tid)

        enriched = confirm = failed = 0
        with _lock:
            movies = load_movies()  # re-read: the list may have changed meanwhile
            changed = False
            for m in movies:
                res = results.get(m.get("id"))
                if not res:
                    continue
                status, fields, start_tid = res
                if status == "fail":
                    failed += 1
                elif m.get("tmdbId") != start_tid:
                    continue  # someone fixed the match while we were working
                elif status == "ok":
                    fields = dict(fields)
                    poster = fields.pop("_poster", "")
                    cats = fields.pop("_categories", [])
                    m.update(fields)
                    if poster and not (m.get("posterUrl") or "").strip():
                        m["posterUrl"] = poster        # fill only when empty (e.g. CSV imports)
                    if cats and not m.get("categories"):
                        m["categories"] = cats         # fill only when empty
                    m.pop("needsConfirmation", None)
                    m["updatedAt"] = now_iso()
                    enriched += 1
                    changed = True
                else:
                    confirm += 1
                    if not m.get("needsConfirmation"):
                        m["needsConfirmation"] = True
                        m["updatedAt"] = now_iso()
                        changed = True
            if changed:
                save_movies(movies)
        return jsonify({"enriched": enriched, "needsConfirmation": confirm, "failed": failed,
                        "checked": len(results), "total": len(movies)})
    finally:
        _meta_lock.release()


@app.route("/api/import-csv", methods=["POST"])
def import_csv():
    """Bulk add from a parsed Letterboxd / IMDb CSV: {"rows": [{"name", "year"}]}.
    Max 500 rows, same duplicate rules as adding one movie, no TMDB calls
    (run "Refresh metadata" afterwards for posters, runtime and trailers)."""
    body = json_body()
    rows = body.get("rows")
    if not isinstance(rows, list):
        return jsonify({"error": "Expected {\"rows\": [...]}"}), 400
    capped = len(rows) > IMPORT_MAX_ROWS
    rows = rows[:IMPORT_MAX_ROWS]
    added_by = str(body.get("addedBy") or "").strip()[:40]
    added = skipped = 0
    with _lock:
        movies = load_movies()
        max_id = max((m.get("id") or 0) for m in movies) if movies else 0
        stamp = now_iso()
        for row in rows:
            if not isinstance(row, dict):
                skipped += 1
                continue
            name = re.sub(r"\s+", " ", str(row.get("name") or "")).strip()[:200]
            if not name:
                skipped += 1
                continue
            try:
                year = int(str(row.get("year") or "").strip()[:4])
            except ValueError:
                year = 0
            full = f"{name} ({year})" if 1870 <= year <= 2200 and not re.search(r"\(\d{4}\)\s*$", name) else name
            if is_duplicate(movies, full):
                skipped += 1
                continue
            max_id += 1
            movie = {
                "id": max_id, "name": full, "note": "", "posterUrl": "",
                "watched": False, "categories": [],
                "addedAt": stamp, "updatedAt": stamp,
            }
            if added_by:
                movie["addedBy"] = added_by
            movies.append(movie)
            added += 1
        if added:
            save_movies(movies)
    return jsonify({"added": added, "skipped": skipped, "total": len(rows), "capped": capped})


_prov_cache = {}  # (tmdbId, region) → (timestamp, payload)
_prov_lock = threading.Lock()
PROV_TTL = 3600


@app.route("/api/watch-providers")
def watch_providers():
    """Where to stream/rent/buy a film in one region (TMDB watch/providers,
    data supplied by JustWatch). Cached in memory for an hour."""
    if not (TMDB_API_KEY or TMDB_ACCESS_TOKEN):
        return jsonify({"error": "TMDB not configured"}), 503
    try:
        tmdb_id = int(request.args.get("tmdbId") or 0)
    except ValueError:
        tmdb_id = 0
    if tmdb_id <= 0:
        return jsonify({"error": "tmdbId required"}), 400
    region = re.sub(r"[^A-Za-z]", "", request.args.get("region") or "CA").upper()[:2] or "CA"
    key = (tmdb_id, region)
    now = time.time()
    with _prov_lock:
        hit = _prov_cache.get(key)
        if hit and now - hit[0] < PROV_TTL:
            return jsonify(hit[1])
    try:
        data = _tmdb_get(f"/movie/{tmdb_id}/watch/providers", {})
    except Exception as exc:
        return jsonify({"error": f"Could not reach TMDB: {exc}"}), 502
    res = (data.get("results") or {}).get(region) or {}

    def names(kind):
        out = []
        for p in res.get(kind) or []:
            n = p.get("provider_name")
            if n and n not in out:
                out.append(n)
        return out

    payload = {"link": res.get("link") or "", "flatrate": names("flatrate"),
               "rent": names("rent"), "buy": names("buy"), "region": region}
    with _prov_lock:
        if len(_prov_cache) > 500:
            for k, _ in sorted(_prov_cache.items(), key=lambda kv: kv[1][0])[:100]:
                _prov_cache.pop(k, None)
        _prov_cache[key] = (now, payload)
    return jsonify(payload)


ICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">'
    '<rect width="512" height="512" rx="112" fill="#0d0f15"/>'
    '<rect x="96" y="226" width="320" height="196" rx="22" fill="#e3b463"/>'
    '<path d="M214 276v96l86-48z" fill="#0d0f15"/>'
    '<rect x="96" y="150" width="320" height="62" rx="14" fill="#f2efe6"/>'
    '<path d="M138 150h44l-36 62h-44zM226 150h44l-36 62h-44zM314 150h44l-36 62h-44zM402 150h14v10l-26 52h-30z" fill="#0d0f15"/>'
    '<circle cx="396" cy="108" r="14" fill="#7c88ff"/>'
    '</svg>'
)


@app.route("/icon.svg")
def icon_svg():
    resp = Response(ICON_SVG, mimetype="image/svg+xml")
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


@app.route("/icon-180.png")
def icon_180():
    return send_file(Path(__file__).parent / "icon-180.png", mimetype="image/png")


@app.route("/icon-512.png")
def icon_512():
    return send_file(Path(__file__).parent / "icon-512.png", mimetype="image/png")


@app.route("/manifest.webmanifest")
def manifest():
    data = {
        "name": "Shared Movie Watchlist",
        "short_name": "Watchlist",
        "description": "A private movie wishlist shared on your network.",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "background_color": "#0d0f15",
        "theme_color": "#0d0f15",
        "icons": [
            {"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any"},
            {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {"src": "/icon-180.png", "sizes": "180x180", "type": "image/png", "purpose": "any"},
        ],
    }
    resp = Response(json.dumps(data), mimetype="application/manifest+json")
    resp.headers["Cache-Control"] = "public, max-age=3600"
    return resp


@app.route("/api/backfill-categories", methods=["POST"])
def backfill_categories():
    """Re-tag movies from TMDB (language + genres). Re-running refreshes every
    movie, so taxonomy improvements propagate. One TMDB lookup per movie."""
    with _lock:
        snapshot = [(m.get("id"), m.get("name") or "") for m in load_movies()]

    # network work happens outside the lock
    new_cats = {}
    for mid, name in snapshot:
        cats = categories_for_tmdb(fetch_tmdb_info(name))
        if cats:
            new_cats[mid] = cats

    with _lock:
        movies = load_movies()  # re-read: the list may have changed meanwhile
        tagged = 0
        for m in movies:
            cats = new_cats.get(m.get("id"))
            if cats and cats != m.get("categories"):
                m["categories"] = cats
                m["updatedAt"] = now_iso()
            if cats:
                tagged += 1
        save_movies(movies)
    return jsonify({"tagged": tagged, "untagged": len(movies) - tagged})


if __name__ == "__main__":
    if not TMDB_API_KEY and not TMDB_ACCESS_TOKEN:
        print("⚠️  TMDB credentials not set — posters, search and random won't work.")
        print("   Set TMDB_API_KEY (or TMDB_ACCESS_TOKEN) as an environment variable.")
        print("   Get a free key at https://www.themoviedb.org/settings/api")
    else:
        _src = "environment" if (os.environ.get("TMDB_API_KEY") or os.environ.get("TMDB_ACCESS_TOKEN")) else "built-in defaults"
        print(f"✅ TMDB credentials loaded from {_src}")

    backup_once()
    # Default keeps today's behaviour (reachable on LAN / Tailscale). Set
    # WATCHLIST_HOST=127.0.0.1 to restrict to this machine only.
    host = os.environ.get("WATCHLIST_HOST", "0.0.0.0")
    port = int(os.environ.get("WATCHLIST_PORT", "5050"))
    print(f"Starting server on http://{host}:{port}")
    app.run(host=host, port=port, debug=False, threaded=True)
