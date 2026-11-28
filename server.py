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
import time
import typing
import urllib.request
import urllib.error
import urllib.parse
from pathlib import Path
from flask import Flask, jsonify, request, send_file, send_from_directory
from flask_cors import CORS

app = Flask(__name__, static_folder=".")
CORS(app)

DATA_FILE = Path(__file__).parent / "movies.json"

# ── TMDB config ──────────────────────────────────────────────
TMDB_API_KEY = os.environ.get("TMDB_API_KEY", "")
TMDB_ACCESS_TOKEN = os.environ.get("TMDB_ACCESS_TOKEN", "")
TMDB_IMAGE_BASE = "https://image.tmdb.org/t/p/w500"


# ── Helpers ───────────────────────────────────────────────────
def load_movies():
    if not DATA_FILE.exists():
        return []
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, IOError):
        return []


def save_movies(movies):
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(movies, f, ensure_ascii=False, indent=2)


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
    for m in load_movies():
        k = _dedup_key(m.get("name") or "")
        if k:
            on_list[k] = m.get("id")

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
        results.append({
            "name": name,
            "title": title,
            "year": year,
            "posterUrl": ("https://image.tmdb.org/t/p/w200" + poster) if poster else "",
            "overview": (r.get("overview") or "").strip()[:180],
            "vote": round(float(r.get("vote_average") or 0), 1),
            "onListId": on_list.get(key) if key else None,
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
    return jsonify({
        "name": name,
        "posterUrl": TMDB_IMAGE_BASE + pick["poster_path"],
        "overview": (pick.get("overview") or "")[:200],
        "tmdbId": pick.get("id"),
    })


# ── Routes ────────────────────────────────────────────────────
@app.route("/")
def index():
    """Serve the launcher when one is present, otherwise the watchlist itself.

    dashboard.html is a personal launcher and is not part of this repository, so a
    fresh clone must fall back to the app rather than 500 on the front door.
    """
    launcher = Path(__file__).parent / "dashboard.html"
    return send_file(launcher if launcher.exists() else Path(__file__).parent / "movie-watchlist.html")


@app.route("/watchlist")
def watchlist():
    return send_file(Path(__file__).parent / "movie-watchlist.html")


@app.route("/sounds/<path:filename>")
def sounds(filename):
    """Slot machine sound effects (Mixkit free SFX)."""
    return send_from_directory(Path(__file__).parent / "sounds", filename)


@app.route("/movies", methods=["GET"])
def get_movies():
    return jsonify(load_movies())


@app.route("/movies", methods=["POST"])
def add_movie():
    movies = load_movies()
    body = request.get_json()

    name = (body.get("name") or "").strip()
    if not name:
        return jsonify({"error": "Movie name is required"}), 400

    poster_url = (body.get("posterUrl") or "").strip()

    # Auto-fetch poster + official title from TMDB if no poster provided
    info = None
    if not poster_url:
        info = fetch_tmdb_info(name)
        if info:
            poster_url = info["poster_url"]
            name = info["title"]
    else:
        # poster given: still try TMDB silently for category tags only
        info = fetch_tmdb_info(name)

    # Reject duplicates AFTER title correction — a localized alias like
    # "玩具总动员" gets corrected to the official "Toy Story", which may
    # already be on the list. Check must run against the FINAL name.
    dkey = _dedup_key(name)
    for m in movies:
        other = m.get("name") or ""
        if dkey:
            if _dedup_key(other) == dkey:
                return jsonify({"error": f"'{name}' is already on the list"}), 409
        elif other.strip().lower() == name.strip().lower():
            # non-Latin (empty key): exact case-insensitive match only,
            # so two different Chinese movies never collide
            return jsonify({"error": f"'{name}' is already on the list"}), 409

    max_id = max((m.get("id") or 0) for m in movies) if movies else 0
    new_id = max_id + 1

    # Categories: caller-provided tags win; otherwise auto-derive from TMDB
    body_cats = body.get("categories")
    categories = (
        [c for c in body_cats if str(c).strip()]
        if isinstance(body_cats, list)
        else categories_for_tmdb(info)
    )

    movie = {
        "id": new_id,
        "name": name,
        "note": (body.get("note") or "").strip(),
        "posterUrl": poster_url,
        "watched": bool(body.get("watched", False)),
        "categories": categories,
    }
    movies.append(movie)
    save_movies(movies)
    return jsonify(movie), 201


@app.route("/movies/<int:movie_id>", methods=["PUT"])
def update_movie(movie_id):
    movies = load_movies()
    body = request.get_json()

    for i, m in enumerate(movies):
        if m.get("id") == movie_id:
            old_cats = m.get("categories") or []
            body_cats = body.get("categories")
            categories = (
                [c for c in body_cats if str(c).strip()]
                if isinstance(body_cats, list)
                else old_cats
            )
            movies[i] = {
                "id": movie_id,
                "name": (body.get("name") or m.get("name") or "").strip(),
                "note": (body.get("note") or m.get("note") or "").strip(),
                "posterUrl": (body.get("posterUrl") or m.get("posterUrl") or "").strip(),
                "watched": bool(body.get("watched", m.get("watched", False))),
                "categories": categories,
            }
            save_movies(movies)
            return jsonify(movies[i])
    return jsonify({"error": "Movie not found"}), 404


@app.route("/movies/<int:movie_id>", methods=["DELETE"])
def delete_movie(movie_id):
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
@app.route("/api/backfill-categories", methods=["POST"])
def backfill_categories():
    """Re-tag movies from TMDB (language + genres). Re-running refreshes every
    movie, so taxonomy improvements propagate. One TMDB lookup per movie."""
    movies = load_movies()
    tagged = 0
    failed = 0
    for m in movies:
        info = fetch_tmdb_info(m.get("name") or "")
        cats = categories_for_tmdb(info)
        if cats:
            m["categories"] = cats
            tagged += 1
        else:
            failed += 1
    save_movies(movies)
    return jsonify({"tagged": tagged, "untagged": failed})


if __name__ == "__main__":
    if not TMDB_API_KEY and not TMDB_ACCESS_TOKEN:
        print("⚠️  TMDB credentials not set — posters won't auto-fetch.")
        print("   Get a free key at https://www.themoviedb.org/settings/api")
    else:
        print("✅ TMDB API key loaded")

    print("Starting server on http://0.0.0.0:5050")
    app.run(host="0.0.0.0", port=5050, debug=False)
