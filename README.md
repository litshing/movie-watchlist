# Shared Movie Watchlist

A private, two-person movie wishlist that lives on your own machine. One HTML
file, one small Flask server, no accounts, no cloud, no database — the whole
list is a single `movies.json` you can read, back up, or move.

![Screenshot of the watchlist](docs/screenshot.png?v=2)

![Demo: grid, film detail, deck view](docs/demo.gif?v=2)

## What it does

- **Two ways to browse** — a poster **grid**, or a **swipe deck** (flick right to
  mark watched, left to skip). Toggle with ▦ / 🂠.
- **Add from anywhere** — type a title: the poster, year and genres come from
  TMDB. Search results split into *your list* and *the online database*, so a
  film you don't own yet is one tap away.
- **Categories** — every film is auto-tagged (language + genre: Asian, English,
  Cartoon, Romance, Action, Comedy, Horror, Sci-Fi, Drama, Thriller, Family,
  Mystery, Fantasy, Adventure). Tap a tag to fix it, tap a chip to filter both lists.
- **Can't decide?** — 🎲 Random, 🎰 a full slot machine, or 🎯 Pick 3 and let the
  shortlist settle it.
- **After you watch** — ratings, a short review, rewatch flags, watch-provider
  links, runtime and trailer, plus a stats card (hours watched, average rating,
  busiest months, top genres).
- **Installable** — manifest + service worker, so *Add to Home Screen* opens it
  full-screen like an app.
- **Import your history** — CSV import, and a JSON export/import for backups.

## Quick start

```bash
python3 -m pip install flask flask-cors
export TMDB_API_KEY=your_key_here      # free: https://www.themoviedb.org/settings/api
python3 server.py                       # then open http://localhost:5050
```

Or double-click `START-Mac.command` / `START-Windows.bat` / `START-Linux.sh`.

**From your phone** — same Wi-Fi, then `http://<your-computer-ip>:5050`.
Over the internet, put both devices on [Tailscale](https://tailscale.com) and use
the `100.x.y.z` address instead.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `TMDB_API_KEY` / `TMDB_ACCESS_TOKEN` | *(empty)* | TMDB credentials. Without one the app still runs; posters/search/random stay empty. |
| `WATCHLIST_PORT` | `5050` | Port to listen on. |
| `WATCHLIST_HOST` | `0.0.0.0` | Set `127.0.0.1` to keep it to this machine only. |

## API

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/movies` | the whole list |
| `POST` | `/movies` | add (auto-fetches poster + categories) |
| `PUT` | `/movies/<id>` | edit, mark watched, retag |
| `DELETE` | `/movies/<id>` | remove |
| `GET` | `/api/tmdb-search?q=` | online search, flags films already on your list |
| `GET` | `/api/random-movie` | random pick from TMDB pools |
| `POST` | `/api/import-csv` | bulk import |
| `POST` | `/api/backfill-categories` | re-tag everything |
| `POST` | `/api/backfill-metadata` | fill runtime/trailer gaps |
| `GET` | `/api/watch-providers?tmdbId=` | where to stream |

## Data & safety

- Everything lives in `movies.json` next to `server.py`. Back it up by copying it.
- Writes are atomic (temp file + fsync + rename) and guarded by a lock, so two
  phones saving at once can't lose a change. A corrupt file is moved aside, never
  silently replaced.
- **No credentials are in this repo.** `TMDB_API_KEY` is read from the environment.
- The server has **no authentication** — it's built for a trusted LAN or tailnet.
  Do not expose port 5050 to the open internet.

## Licence

MIT — see [LICENSE](LICENSE).
