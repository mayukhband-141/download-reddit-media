# downred

**Like yt-dlp but for Reddit.** Mass download images, videos and galleries from Reddit — your saved posts, upvoted posts, any subreddit, or any user's profile. No API key needed, just your browser cookies.

---

## Features

- **No API key** — uses your Reddit session cookies
- **Multi-account** — save multiple named sessions, switch between them
- **All media types** — images, galleries, videos (via yt-dlp), GIFs, audio, PDFs
- **Gallery support** — multi-image posts saved into their own subfolder
- **Download history** — SQLite database prevents re-downloading anything
- **Filtering** — min upvotes, date range, keyword in title, flair
- **Watch mode** — poll subreddits on a schedule and auto-download new posts
- **Resume queue** — picks up interrupted downloads where they left off
- **Metadata sidecars** — saves a `.json` next to each file with post info
- **User downloader** — grab all media from any `u/username`
- **Smart auth** — public subreddits need zero credentials. Private subs and personal feeds ask only when needed
- **Nuke option** — one command wipes all stored credentials and history

---

## Install

```bash
pip install requests rich yt-dlp schedule
```

Then just download `downred.py` and run it:

```bash
python downred.py
```

---

## Getting your cookies

downred needs your Reddit session cookie to access private content (saved posts, upvoted posts, private subreddits). Public subreddit downloads need no login at all.

1. Open `reddit.com` in your browser and log in
2. Press `F12` → **Application** tab (Chrome/Edge) or **Storage** tab (Firefox)
3. Click **Cookies** → `https://www.reddit.com`
4. Find `token_v2` — it's a long string starting with `eyJ...`
5. Also copy `reddit_session` if you see it (optional but helps)

Paste these into downred when prompted. They're stored in `~/.downred/sessions.json` which is never committed to git.

---

## Usage

```
    ██████╗  ██████╗ ██╗    ██╗███╗   ██╗██████╗ ███████╗██████╗
    ██╔══██╗██╔═══██╗██║    ██║████╗  ██║██╔══██╗██╔════╝██╔══██╗
    ██║  ██║██║   ██║██║ █╗ ██║██╔██╗ ██║██████╔╝█████╗  ██║  ██║
    ██║  ██║██║   ██║██║███╗██║██║╚██╗██║██╔══██╗██╔══╝  ██║  ██║
    ██████╔╝╚██████╔╝╚███╔███╔╝██║ ╚████║██║  ██║███████╗██████╔╝
    ╚═════╝  ╚═════╝  ╚══╝╚══╝ ╚═╝  ╚═══╝╚═╝  ╚═╝╚══════╝╚═════╝

  1  Download my saved posts         (needs login)
  2  Download my upvoted posts       (needs login)
  3  Download from a subreddit       (public: no login)
  4  Download a user's posts         (u/username)
  5  Watch mode — scheduled sync
  6  Download history
  7  Config / filters / defaults
  8  Session manager
  9  Nuke all data
  0  Help
  q  Quit
```

### Option breakdown

| Option | What it does |
|--------|-------------|
| **1 — Saved posts** | Downloads everything in your Reddit saved list |
| **2 — Upvoted posts** | Downloads your upvoted posts (profile must be public) |
| **3 — Subreddit** | Hot / new / both feeds from any public subreddit. Private subs ask for cookies only if you're a member |
| **4 — User posts** | All media from any `u/username` |
| **5 — Watch mode** | Add subreddits to a watch list, polls every N hours, downloads new posts automatically |
| **6 — History** | View last 50 downloads with subreddit, author, date |
| **7 — Config** | Set defaults for all options (see below) |
| **8 — Sessions** | Add / switch / delete Reddit accounts |
| **9 — Nuke** | Wipe all credentials, history, config. Media files untouched |
| **0 — Help** | In-app help panel |

### Config options

Set in option **7**, saved persistently:

| Setting | Default | Description |
|---------|---------|-------------|
| `output_dir` | `./reddit_downloads` | Where files are saved |
| `default_limit` | `100` | Posts to fetch per run |
| `metadata_sidecar` | `true` | Save `.json` metadata next to each file |
| `min_upvotes` | `0` | Skip posts below this score |
| `date_from` | *(off)* | Only posts after this date (YYYY-MM-DD) |
| `date_to` | *(off)* | Only posts before this date |
| `keyword` | *(off)* | Only posts with this word in the title |
| `flair` | *(off)* | Only posts matching this flair |
| `dry_run` | `false` | Preview without downloading |
| `watch_interval_hours` | `6` | How often watch mode checks |

---

## Output structure

```
reddit_downloads/
├── saved/
│   ├── 20240315_cool_photo.jpg
│   ├── 20240315_cool_photo.json       ← metadata sidecar
│   ├── 20240310_funny_video.mp4
│   └── 20240301_gallery_post/         ← gallery subfolder
│       ├── 001.jpg
│       ├── 002.jpg
│       └── meta.json
├── r_wallpapers/
│   └── ...
└── u_someuser/
    └── ...
```

---

## App data

All credentials and app data live in `~/.downred/` — completely separate from the repo:

```
~/.downred/
├── sessions.json    ← your cookies (never commit this)
├── config.json      ← your preferences
├── history.db       ← sqlite download log
└── queue.json       ← resume queue for interrupted downloads
```

---

## Security

- **Never commit `~/.downred/`** — it contains your raw session cookies
- downred auto-generates a `.gitignore` on first run that covers this
- Use **option 9 (Nuke)** before sharing your machine or pushing to a public repo
- `token_v2` cookies expire naturally — update them via Session Manager when they do

---

## Requirements

- Python 3.10+
- `pip install requests rich yt-dlp schedule`
- yt-dlp handles Reddit videos, YouTube, Streamable, Redgifs, Gfycat etc.

---

## License

MIT
