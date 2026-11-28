# Shared Movie Watchlist

**The Screening Room** — a two-person movie list that runs on one small web app. Two
decks: what you still have to watch, and what you already finished. Categories, a
random picker, and a slot machine for when nobody can decide.

![The interface in motion: filtering by category, a film moving to Watched, the random picker, and the slot machine paying out](docs/demo.gif)

Everything is one HTML file and one Python file. There is no build step, no
framework, no npm install, and no account.

---

## How it works

```
 ┌──────────────┐        HTTP (JSON)        ┌──────────────┐
 │  browser     │  ───────────────────────▶ │  server.py   │
 │  (any phone  │  GET/POST/PUT/DELETE      │  Flask       │
 │   or laptop) │  ◀─────────────────────── │              │
 └──────────────┘                           └──────┬───────┘
        │                                          │
        │ localStorage                             │ reads/writes
        ▼                                          ▼
  theme + sound on/off                    movies.json (the list)
```

The server holds the list. The browser holds only two preferences. That is the whole
architecture, and it is deliberate: any device that can reach the server sees the same
list, and nothing is lost when a browser is cleared.

### The interface (one file)

`movie-watchlist.html` is a single self-contained page — its CSS, JS and SVG are
inline. It renders:

- **Two decks**: *To Watch* and *Watched*, each counted live (`31 to watch`, `21 watched`).
- **Category chips** with counts (`All 52`, `Asian 7`, `English 42`, `Drama 27`, …).
  Chips filter both decks; the counts come from the data, not from a hardcoded list.
- **Cards** that toggle a film between the decks with one tap.
- **A floating action cluster** with four buttons under a gooey main button:
  random pick, slot machine, import, export.
- **The slot machine**: pull the lever, three reels spin with sound, and it lands on one
  film from the current deck. It is the reason the app exists — choosing takes longer
  than watching.
- **Sound effects** (`sounds/*.mp3`) for the reels, the shuffle and the win, with a
  mute toggle.
- **Theme toggle**, remembered across visits.

State that belongs to the browser, not the list, lives in `localStorage`:

| Key | Purpose |
|---|---|
| `watchlist-theme` | light / dark |
| `sfxMuted` | sound effects on or off |

### The data

`movies.json` is a plain JSON array — no database, no schema migration, readable and
editable by hand:

```json
[
  {
    "id": 1,
    "name": "Spirited Away",
    "note": "",
    "posterUrl": "",
    "watched": false,
    "categories": ["Asian", "Fantasy", "Family"]
  }
]
```

- `posterUrl` is just an image URL. Leave it empty and the card renders without a
  poster; nothing breaks.
- `categories` is a free list of strings. The chips and their counts are derived from
  whatever appears in the data.
- `note` is a free-form line you can put under a title.

## HTTP API

| Method | Path | What it does |
|---|---|---|
| `GET` | `/movies` | the whole list |
| `POST` | `/movies` | add one (`name` required; `note`, `posterUrl`, `categories`, `watched` optional) |
| `PUT` | `/movies/<id>` | update fields, including `watched` |
| `DELETE` | `/movies/<id>` | remove one |
| `GET` | `/api/random-movie` | one random film, `?exclude=<id>` to avoid repeating |
| `POST` | `/api/backfill-categories` | fills in missing categories across the list |
| `GET` | `/douban?q=<title>` | resolves a title to a Douban subject page |
| `GET` | `/sounds/<file>` | serves the mp3 effects |
| `GET` | `/watchlist` | the interface |
| `GET` | `/` | the launcher if you have one (`dashboard.html`), otherwise the interface |

## Run it

```bash
git clone https://github.com/litshing/movie-watchlist.git
cd movie-watchlist
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp movies.example.json movies.json      # start from the sample list
python3 server.py
```

Open **http://127.0.0.1:5050/watchlist**.

The port is a constant in both files — `PORT` in `server.py`, and `API_BASE` in
`movie-watchlist.html` (`… + ':5050'`). Change both if you want a different port.

## Two people, two phones, one list

Nothing here authenticates anyone, so it belongs on a network you already trust: run
it on your own machine and reach it over your LAN, or over a private overlay such as
Tailscale. The first client to add a film wins; the second sees it on next load.

Because the server is the source of truth, exporting is a real backup: the export
button hands you the same JSON that lives in `movies.json`.

## Design notes

- **No build step** is a feature: the page is opened and edited in place. There is no
  bundler, no framework and no `node_modules` in this repository.
- **The gooey button** (`.goo`, `#goo-soft`) is a blurred SVG filter on the main action
  button; the satellite buttons merge into it as they open.
- **Motion is skippable** — the page honours `prefers-reduced-motion` and drops the
  wobble and the reel animation for anyone who has asked for less movement.
- **Sound is opt-out**, persisted in `localStorage`, never autoplaying before a tap.
- Cards are labelled for screen readers (each card carries an `aria-label` with its
  title and state), and the decks are exposed as lists.

## Files

```
movie-watchlist.html      the whole interface — HTML, CSS, JS, SVG inline
server.py                 Flask: serves the page, the REST API, the sounds
movies.example.json       sample data (8 films) to start from
requirements.txt          flask, flask-cors
sounds/                   slot machine and shuffle effects (mp3)
docs/demo.gif             the walkthrough above, as an animated GIF
                          (recorded against the 8-film sample list)
```

## License

MIT — see [LICENSE](LICENSE).
