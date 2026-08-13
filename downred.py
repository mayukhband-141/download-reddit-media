#!/usr/bin/env python3
"""
downred.py — Reddit Mass Downloader
Like yt-dlp but for Reddit. Cookie-based, no API key needed.
"""

import sys
import re
import json
import time
import sqlite3
import subprocess
import mimetypes
import atexit
import hashlib
import threading
import argparse
from pathlib import Path
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import urlparse
from concurrent.futures import ThreadPoolExecutor, as_completed

try:
    import requests
    import schedule
    from rich.console import Console
    from rich.panel import Panel
    from rich.progress import Progress, SpinnerColumn, BarColumn, TextColumn, TimeElapsedColumn, DownloadColumn, TransferSpeedColumn
    from rich.prompt import Prompt, IntPrompt
    from rich.table import Table
    from rich.rule import Rule
except ImportError:
    print("Missing deps. Run: pip install requests rich yt-dlp schedule")
    sys.exit(1)

try:
    import keyring as _keyring
    _KEYRING = True
except ImportError:
    _KEYRING = False

console = Console()
db_lock = threading.Lock()
stats_lock = threading.Lock()

GITHUB_URL = "https://github.com/yourusername/downred"

BANNER = """
[bold red]    ██████╗  ██████╗ ██╗    ██╗███╗   ██╗██████╗ ███████╗██████╗ [/]
[bold red]    ██╔══██╗██╔═══██╗██║    ██║████╗  ██║██╔══██╗██╔════╝██╔══██╗[/]
[bold yellow]    ██║  ██║██║   ██║██║ █╗ ██║██╔██╗ ██║██████╔╝█████╗  ██║  ██║[/]
[bold yellow]    ██║  ██║██║   ██║██║███╗██║██║╚██╗██║██╔══██╗██╔══╝  ██║  ██║[/]
[bold green]    ██████╔╝╚██████╔╝╚███╔███╔╝██║ ╚████║██║  ██║███████╗██████╔╝[/]
[bold green]    ╚═════╝  ╚═════╝  ╚══╝╚══╝ ╚═╝  ╚═══╝╚═╝  ╚═╝╚══════╝╚═════╝ [/]
[dim]          like yt-dlp but for Reddit — no API key needed[/]
"""

# ─── PATHS ───────────────────────────────────────────────────────────────────

APP_DIR      = Path.home() / ".downred"
APP_DIR.mkdir(exist_ok=True)
CONFIG_FILE  = APP_DIR / "config.json"
SESSIONS_FILE= APP_DIR / "sessions.json"
DB_FILE      = APP_DIR / "history.db"
QUEUE_FILE   = APP_DIR / "queue.json"

def _cleanup_cookie_file():
    """Delete the yt-dlp cookie file on clean exit so the auth token doesn't linger on disk."""
    cf = APP_DIR / "_cookies.txt"
    try:
        if cf.exists():
            cf.unlink()
    except Exception:
        pass

atexit.register(_cleanup_cookie_file)

GITIGNORE_CONTENT = """\
# downred — never commit credentials or downloaded media
.downred/
reddit_downloads/
*/_cookies.txt
_cookies.txt
"""

def ensure_gitignore():
    """
    1. Write / patch .gitignore so sensitive paths are ignored.
    2. If we're inside a git repo, auto-untrack any of those paths
       that somehow got staged or committed before the ignore was in place.
    """
    script_dir = Path(__file__).parent
    gi = script_dir / ".gitignore"

    # ── write / patch .gitignore ──
    if gi.exists():
        existing = gi.read_text()
        if ".downred/" not in existing:
            with open(gi, "a") as f:
                f.write("\n# downred additions\n" + GITIGNORE_CONTENT)
    else:
        gi.write_text(GITIGNORE_CONTENT)

    # ── only proceed if this directory is a git repo ──
    git_dir = script_dir / ".git"
    if not git_dir.exists():
        return

    # paths that must never be tracked
    dangerous = [
        "reddit_downloads",
        "_cookies.txt",
    ]

    try:
        # check which of these are currently tracked by git
        # --cached lists tracked files without failing on paths that don't exist yet
        result = subprocess.run(
            ["git", "ls-files", "--cached"] + dangerous,
            cwd=script_dir,
            capture_output=True, text=True
        )
        tracked = [
            line for line in result.stdout.splitlines() if line.strip()
        ]
    except Exception:
        tracked = []

    if not tracked:
        return

    # untrack them (removes from git index, keeps files on disk)
    console.print(
        "\n[yellow]⚠  Found sensitive paths tracked by git.[/] "
        "Removing from index (your files stay on disk)..."
    )
    for path in dangerous:
        try:
            subprocess.run(
                ["git", "rm", "-r", "--cached", "--ignore-unmatch", path],
                cwd=script_dir,
                capture_output=True, text=True
            )
        except Exception:
            pass

    # Advise the user to commit the removal — never auto-commit on their behalf.
    try:
        diff = subprocess.run(
            ["git", "diff", "--cached", "--name-only"],
            cwd=script_dir, capture_output=True, text=True
        )
        if diff.stdout.strip():
            console.print(
                "[yellow]⚠  Sensitive files were removed from the git index.[/]\n"
                "[dim]Run the following to commit the removal:[/]\n"
                "  [cyan]git commit -m 'chore: untrack sensitive downred files'[/]\n"
                "  [cyan]git push[/]"
            )
    except Exception:
        pass


# ─── NUKE ────────────────────────────────────────────────────────────────────

def nuke_all_data(con: sqlite3.Connection):
    console.print(Panel(
        "[bold red]This will permanently delete:[/]\n\n"
        f"  • All saved sessions & cookies  ([cyan]{SESSIONS_FILE}[/])\n"
        f"  • Download history database     ([cyan]{DB_FILE}[/])\n"
        f"  • Config file                   ([cyan]{CONFIG_FILE}[/])\n"
        f"  • Resume queue                  ([cyan]{QUEUE_FILE}[/])\n\n"
        "[dim]Your downloaded media files will NOT be deleted.[/]\n"
        "[bold yellow]This cannot be undone.[/]",
        title="[bold red]⚠  Nuke All App Data[/]",
        border_style="red"
    ))

    confirm = Prompt.ask(
        'Type [bold red]DELETE[/] to confirm, anything else to cancel'
    ).strip()

    if confirm != "DELETE":
        console.print("[green]Cancelled — nothing deleted.[/]")
        return False

    try:
        con.close()
    except Exception:
        pass

    deleted = []
    for f in [SESSIONS_FILE, DB_FILE, CONFIG_FILE, QUEUE_FILE, APP_DIR / "_cookies.txt"]:
        if f.exists():
            f.unlink()
            deleted.append(f.name)

    console.print(f"[green]Deleted:[/] {', '.join(deleted) if deleted else 'nothing found'}")
    console.print("[bold green]All credential data wiped.[/] Restart the script to start fresh.")
    sys.exit(0)

# ─── FILE TYPE SETS ──────────────────────────────────────────────────────────

DIRECT_EXTENSIONS = {
    ".jpg",".jpeg",".png",".gif",".webp",".gifv",".bmp",".tiff",".tif",
    ".svg",".avif",".heic",".heif",".ico",
    ".mp4",".webm",".mov",".mkv",".avi",".flv",".m4v",".wmv",".ogv",
    ".mp3",".ogg",".wav",".flac",".aac",".m4a",
    ".pdf",".zip",".gz",".tar",
}
IMAGE_EXTS = {".jpg",".jpeg",".png",".gif",".webp",".gifv",".bmp",
              ".tiff",".svg",".avif",".heic",".ico"}
VIDEO_EXTS = {".mp4",".webm",".mov",".mkv",".avi",".flv",".m4v",".wmv",".ogv"}
YTDLP_DOMAINS = {
    "v.redd.it","youtube.com","youtu.be","streamable.com","gfycat.com",
    "redgifs.com","twitch.tv","clips.twitch.tv","vimeo.com","dailymotion.com",
    "imgur.com","i.imgur.com","giphy.com","tenor.com","medal.tv","catbox.moe",
}
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
}

_anon_session: Optional[requests.Session] = None

def get_anon_session() -> requests.Session:
    global _anon_session
    if _anon_session is None:
        _anon_session = requests.Session()
        _anon_session.headers.update(HEADERS)
    return _anon_session


# ─── CONFIG ──────────────────────────────────────────────────────────────────

DEFAULT_CONFIG = {
    "output_dir":            "./reddit_downloads",
    "default_limit":         100,
    "metadata_sidecar":      True,
    "min_upvotes":           0,
    "date_from":             "",   # YYYY-MM-DD or ""
    "date_to":               "",
    "keyword":               "",
    "flair":                 "",
    "nsfw":                  "include",  # include | exclude | only
    "dry_run":               False,
    "watch_interval_hours":  6,
    "concurrent_fragments":  4,    # yt-dlp parallel fragment downloads
    "max_workers":           4,    # Parallel post download threads
}

def load_config() -> dict:
    if CONFIG_FILE.exists():
        try:
            data   = json.loads(CONFIG_FILE.read_text())
            merged = {**DEFAULT_CONFIG, **data}
            # Coerce types — guards against manual edits that break IntPrompt defaults
            for key, default_val in DEFAULT_CONFIG.items():
                if key in merged and default_val is not None:
                    expected = type(default_val)
                    if not isinstance(merged[key], expected):
                        try:
                            merged[key] = expected(merged[key])
                        except (ValueError, TypeError):
                            merged[key] = default_val  # fall back to default on bad value
            return merged
        except Exception:
            pass
    return dict(DEFAULT_CONFIG)

def save_config(cfg: dict):
    CONFIG_FILE.write_text(json.dumps(cfg, indent=2))

def config_menu(cfg: dict):
    while True:
        console.print(Rule("[bold]Config / Defaults[/]"))
        t = Table(show_header=False, box=None, padding=(0,2))
        t.add_column(style="cyan"); t.add_column(style="bold")
        for k, v in cfg.items():
            t.add_row(k, str(v))
        console.print(t)
        console.print()
        console.print("  [cyan]1[/]  Output directory")
        console.print("  [cyan]2[/]  Default post limit")
        console.print("  [cyan]3[/]  Metadata sidecar (on/off)")
        console.print("  [cyan]4[/]  Min upvotes filter")
        console.print("  [cyan]5[/]  Date range filter  [dim](YYYY-MM-DD)[/]")
        console.print("  [cyan]6[/]  Keyword filter")
        console.print("  [cyan]7[/]  Flair filter")
        console.print("  [cyan]8[/]  NSFW filter  [dim](include / exclude / only)[/]")
        console.print("  [cyan]9[/]  Dry run mode (on/off)")
        console.print("  [cyan]a[/]  Watch interval (hours)")
        console.print("  [cyan]c[/]  Concurrent fragments  [dim](yt-dlp speed)[/]")
        console.print("  [cyan]w[/]  Max worker threads    [dim](Parallel downloads)[/]")
        console.print("  [cyan]b[/]  Back\n")
        ch = Prompt.ask("Choice", choices=["1","2","3","4","5","6","7","8","9","a","c","w","b"])
        if ch == "1":
            cfg["output_dir"] = Prompt.ask("Output dir", default=cfg["output_dir"]).strip()
        elif ch == "2":
            cfg["default_limit"] = IntPrompt.ask("Default limit", default=cfg["default_limit"])
        elif ch == "3":
            cfg["metadata_sidecar"] = not cfg["metadata_sidecar"]
            console.print(f"Metadata sidecar: [green]{cfg['metadata_sidecar']}[/]")
        elif ch == "4":
            cfg["min_upvotes"] = IntPrompt.ask("Min upvotes (0 = off)", default=cfg["min_upvotes"])
        elif ch == "5":
            cfg["date_from"] = Prompt.ask("Date from (YYYY-MM-DD, blank=off)", default=cfg["date_from"]).strip()
            cfg["date_to"]   = Prompt.ask("Date to   (YYYY-MM-DD, blank=off)", default=cfg["date_to"]).strip()
        elif ch == "6":
            cfg["keyword"] = Prompt.ask("Keyword in title (blank=off)", default=cfg["keyword"]).strip()
        elif ch == "7":
            cfg["flair"] = Prompt.ask("Flair contains (blank=off)", default=cfg["flair"]).strip()
        elif ch == "8":
            val = Prompt.ask("NSFW", choices=["include","exclude","only"], default=cfg.get("nsfw","include"))
            cfg["nsfw"] = val
            console.print(f"NSFW: [green]{val}[/]")
        elif ch == "9":
            cfg["dry_run"] = not cfg["dry_run"]
            console.print(f"Dry run: [green]{cfg['dry_run']}[/]")
        elif ch == "a":
            cfg["watch_interval_hours"] = IntPrompt.ask("Watch interval hours", default=cfg["watch_interval_hours"])
        elif ch == "c":
            cfg["concurrent_fragments"] = IntPrompt.ask(
                "Concurrent fragments (1-16, higher=faster on good connections)",
                default=cfg.get("concurrent_fragments", 4)
            )
            cfg["concurrent_fragments"] = max(1, min(16, cfg["concurrent_fragments"]))
        elif ch == "w":
            cfg["max_workers"] = IntPrompt.ask(
                "Max worker threads (1-16, higher=more parallel post downloads)",
                default=cfg.get("max_workers", 4)
            )
            cfg["max_workers"] = max(1, min(16, cfg["max_workers"]))
        elif ch == "b":
            save_config(cfg)
            break


# ─── DOWNLOAD HISTORY (sqlite) ────────────────────────────────────────────────

def hash_file(filepath: Path) -> str:
    """Compute SHA-256 hash of a file in 64KB chunks."""
    try:
        if not filepath.exists() or filepath.is_dir():
            return ""
        hasher = hashlib.sha256()
        with open(filepath, "rb") as f:
            while chunk := f.read(65536):
                hasher.update(chunk)
        return hasher.hexdigest()
    except Exception:
        return ""

def db_connect() -> sqlite3.Connection:
    con = sqlite3.connect(DB_FILE, check_same_thread=False)
    with db_lock:
        con.execute("""
            CREATE TABLE IF NOT EXISTS history (
                post_id     TEXT PRIMARY KEY,
                title       TEXT,
                subreddit   TEXT,
                author      TEXT,
                url         TEXT,
                dest_path   TEXT,
                downloaded_at TEXT
            )
        """)
        # Auto-migrate: add hash column if it doesn't exist
        cols = [info[1] for info in con.execute("PRAGMA table_info(history)").fetchall()]
        if "hash" not in cols:
            try:
                con.execute("ALTER TABLE history ADD COLUMN hash TEXT;")
            except Exception:
                pass
        con.execute("CREATE INDEX IF NOT EXISTS idx_history_hash ON history(hash);")
        con.commit()
    return con

def db_seen(con: sqlite3.Connection, post_id: str) -> bool:
    with db_lock:
        return con.execute("SELECT 1 FROM history WHERE post_id=?", (post_id,)).fetchone() is not None

def db_hash_seen(con: sqlite3.Connection, file_hash: str) -> Optional[str]:
    """Check if identical content hash exists in history database."""
    if not file_hash:
        return None
    with db_lock:
        res = con.execute("SELECT dest_path FROM history WHERE hash=? AND hash != '' LIMIT 1", (file_hash,)).fetchone()
        return res[0] if res else None

def db_record(con: sqlite3.Connection, post: dict, dest_path: str, file_hash: str = ""):
    now = datetime.now(tz=timezone.utc).isoformat()
    with db_lock:
        try:
            con.execute(
                "INSERT OR IGNORE INTO history (post_id, title, subreddit, author, url, dest_path, downloaded_at, hash) VALUES (?,?,?,?,?,?,?,?)",
                (post.get("id",""), post.get("title",""), post.get("subreddit",""),
                 post.get("author",""), post.get("url",""), dest_path, now, file_hash)
            )
            con.commit()
        except Exception:
            pass

def show_history(con: sqlite3.Connection):
    rows = con.execute(
        "SELECT post_id, subreddit, author, downloaded_at, title "
        "FROM history ORDER BY downloaded_at DESC LIMIT 50"
    ).fetchall()
    if not rows:
        console.print("[dim]No download history yet.[/]")
        return
    t = Table(title="Recent Downloads (last 50)", border_style="dim")
    t.add_column("ID",        style="dim",  no_wrap=True)
    t.add_column("Sub",       style="cyan", no_wrap=True)
    t.add_column("Author",    style="bold", no_wrap=True)
    t.add_column("Date",      style="dim",  no_wrap=True)
    t.add_column("Title")
    for row in rows:
        t.add_row(row[0], row[1], row[2], row[3][:10], row[4][:60])
    console.print(t)


# ─── RESUME QUEUE ────────────────────────────────────────────────────────────

# In-memory queue — eliminates O(n) disk read+write after every single post.
# The full post list is held in RAM; disk is written only on interrupt or at run-start.
_queue_job: str = ""
_queue_posts: list = []

def _flush_queue_to_disk():
    """Persist the current in-memory queue snapshot (called on Ctrl+C)."""
    if _queue_posts:
        QUEUE_FILE.write_text(
            json.dumps({"job": _queue_job, "posts": _queue_posts}, indent=2)
        )
    else:
        queue_clear()

def queue_save(posts: list, job_name: str):
    global _queue_job, _queue_posts
    _queue_job   = job_name
    _queue_posts = list(posts)
    _flush_queue_to_disk()  # initial snapshot so crash recovery works from the start

def queue_load() -> tuple[str, list]:
    if not QUEUE_FILE.exists():
        return "", []
    try:
        data = json.loads(QUEUE_FILE.read_text())
        return data.get("job",""), data.get("posts",[])
    except Exception:
        return "", []

def queue_clear():
    global _queue_job, _queue_posts
    _queue_job, _queue_posts = "", []
    if QUEUE_FILE.exists():
        QUEUE_FILE.unlink()

def queue_remove_post(post_id: str):
    """Remove a post from the in-memory queue. Zero disk I/O — O(n) in RAM only."""
    global _queue_posts
    _queue_posts = [p for p in _queue_posts if p.get("id") != post_id]


# ─── FILTERING ───────────────────────────────────────────────────────────────

def passes_filter(post: dict, cfg: dict) -> bool:
    # nsfw
    is_nsfw = post.get("over_18", False)
    nsfw_cfg = cfg.get("nsfw", "include")
    if nsfw_cfg == "exclude" and is_nsfw:
        return False
    if nsfw_cfg == "only" and not is_nsfw:
        return False
    # upvotes
    if cfg["min_upvotes"] and post.get("score", 0) < cfg["min_upvotes"]:
        return False
    # date range
    created = post.get("created_utc", 0)
    if cfg["date_from"]:
        try:
            df = datetime.strptime(cfg["date_from"], "%Y-%m-%d").replace(tzinfo=timezone.utc)
            if datetime.fromtimestamp(created, tz=timezone.utc) < df:
                return False
        except ValueError:
            pass
    if cfg["date_to"]:
        try:
            dt = datetime.strptime(cfg["date_to"], "%Y-%m-%d").replace(tzinfo=timezone.utc)
            # Use end-of-day so posts on date_to itself are included
            dt_end = dt.replace(hour=23, minute=59, second=59)
            if datetime.fromtimestamp(created, tz=timezone.utc) > dt_end:
                return False
        except ValueError:
            pass
    # keyword in title
    if cfg["keyword"] and cfg["keyword"].lower() not in post.get("title","").lower():
        return False
    # flair
    if cfg["flair"]:
        flair = (post.get("link_flair_text") or "").lower()
        if cfg["flair"].lower() not in flair:
            return False
    return True


# ─── SESSIONS ────────────────────────────────────────────────────────────────

def load_sessions() -> dict:
    if SESSIONS_FILE.exists():
        try:
            raw = json.loads(SESSIONS_FILE.read_text())
            if raw.get("_keyring") and _KEYRING:
                # Credentials stored in the OS keychain; file is just a sentinel
                blob = _keyring.get_password("downred", "sessions")
                if blob:
                    return json.loads(blob)
            elif not raw.get("_keyring"):
                return {**{"sessions": {}, "active": None}, **raw}
        except Exception:
            pass
    return {"sessions": {}, "active": None}

def save_sessions(store: dict):
    blob = json.dumps(store, indent=2)
    if _KEYRING:
        try:
            _keyring.set_password("downred", "sessions", blob)
            # Write a sentinel so load_sessions knows to look in the keychain
            SESSIONS_FILE.write_text(json.dumps({"_keyring": True}))
            try:
                SESSIONS_FILE.chmod(0o600)
            except Exception:
                pass
            return
        except Exception:
            pass  # keyring unavailable or locked — fall through to plain file
    SESSIONS_FILE.write_text(blob)
    try:
        SESSIONS_FILE.chmod(0o600)  # restrict read access (no-op on most Windows setups)
    except Exception:
        pass

def _validate_cookies(token_v2: str, reddit_session: str = "") -> Optional[str]:
    try:
        jar = {"token_v2": token_v2}
        if reddit_session:
            jar["reddit_session"] = reddit_session
        r = requests.get("https://www.reddit.com/api/me.json",
                         headers=HEADERS, cookies=jar, timeout=10)
        r.raise_for_status()  # raise on 4xx/5xx so transient errors don't discard valid cookies
        return r.json().get("data", {}).get("name")
    except requests.HTTPError as e:
        console.print(f"[dim yellow]Cookie validation HTTP error: {e}[/]")
        return None
    except Exception:
        return None

def make_authed_session(data: dict) -> requests.Session:
    s = requests.Session()
    s.headers.update(HEADERS)
    s.cookies.set("token_v2", data["token_v2"])
    if data.get("reddit_session"):
        s.cookies.set("reddit_session", data["reddit_session"])
    return s

def get_active_session(store: dict) -> tuple:
    name = store.get("active")
    if not name or name not in store.get("sessions", {}):
        return None, None
    data = store["sessions"][name]
    return make_authed_session(data), data.get("username","?")

def prompt_add_session(store: dict, reason: str = "") -> bool:
    if reason:
        console.print(f"\n[yellow]{reason}[/]")
    console.print(Panel(
        "[bold]Get your Reddit cookies:[/]\n\n"
        "1. Open [cyan]reddit.com[/] (logged in)\n"
        "2. F12 → Application (Chrome) or Storage (Firefox)\n"
        "3. Cookies → [cyan]https://www.reddit.com[/]\n"
        "4. Copy [bold]token_v2[/] (starts with [cyan]eyJ...[/])\n"
        "   Optionally also [bold]reddit_session[/]\n\n"
        "[dim]Stored in ~/.downred/sessions.json[/]",
        title="[yellow]Add Session[/]", border_style="yellow"
    ))
    name = Prompt.ask("[cyan]Session name[/] [dim](e.g. 'main')[/]").strip()
    if not name:
        return False
    token_v2 = Prompt.ask("[cyan]token_v2[/]").strip()
    if not token_v2:
        return False
    reddit_session = Prompt.ask("[cyan]reddit_session[/] [dim](Enter to skip)[/]", default="").strip()
    console.print("[dim]Validating...[/]")
    username = _validate_cookies(token_v2, reddit_session)
    if not username:
        console.print("[red]Validation failed.[/] Cookies may be wrong or expired.")
        if Prompt.ask("Save anyway?", choices=["y","n"], default="n") != "y":
            return False
        username = "unknown"
    store.setdefault("sessions",{})[name] = {
        "token_v2": token_v2,
        "reddit_session": reddit_session,
        "username": username,
    }
    store["active"] = name
    save_sessions(store)
    console.print(f"[green]Session '{name}' saved (u/{username}).[/]")
    return True

def list_sessions(store: dict):
    sessions = store.get("sessions",{})
    active   = store.get("active")
    if not sessions:
        console.print("[dim]No saved sessions.[/]")
        return
    t = Table(title="Sessions", border_style="dim")
    t.add_column("Name", style="cyan"); t.add_column("User", style="bold")
    t.add_column("Active", justify="center")
    for name, data in sessions.items():
        t.add_row(name, data.get("username","?"),
                  "[green]●[/]" if name == active else "[dim]○[/]")
    console.print(t)

def session_menu(store: dict):
    while True:
        console.print(Rule("[bold]Session Manager[/]"))
        list_sessions(store)
        console.print()
        console.print("  [cyan]1[/]  Add / update session")
        console.print("  [cyan]2[/]  Switch active session")
        console.print("  [cyan]3[/]  Delete session")
        console.print("  [cyan]b[/]  Back\n")
        ch = Prompt.ask("Choice", choices=["1","2","3","b"])
        if ch == "1":
            prompt_add_session(store)
        elif ch == "2":
            if not store.get("sessions"):
                console.print("[yellow]No sessions.[/]")
            else:
                list_sessions(store)
                name = Prompt.ask("[cyan]Switch to[/]").strip()
                if name in store["sessions"]:
                    store["active"] = name
                    save_sessions(store)
                    console.print(f"[green]Switched to '{name}'.[/]")
                else:
                    console.print("[red]Not found.[/]")
        elif ch == "3":
            if not store.get("sessions"):
                console.print("[yellow]No sessions.[/]")
            else:
                list_sessions(store)
                name = Prompt.ask("[cyan]Delete[/]").strip()
                if name in store["sessions"]:
                    del store["sessions"][name]
                    if store.get("active") == name:
                        store["active"] = next(iter(store["sessions"]), None)
                    save_sessions(store)
                    console.print(f"[green]Deleted '{name}'.[/]")
                else:
                    console.print("[red]Not found.[/]")
        elif ch == "b":
            break


# ─── UTILITIES ───────────────────────────────────────────────────────────────

def sanitize(name: str, max_len: int = 72) -> str:
    name = re.sub(r'[\\/*?:"<>|]', "_", name)
    name = re.sub(r'\s+', "_", name.strip()).strip("._")
    return name[:max_len] or "untitled"

def utc_date(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y%m%d")

def ext_from_url(url: str) -> str:
    path = url.split("?")[0].rsplit(".", 1)
    if len(path) == 2:
        e = "." + path[1].lower()
        if e in DIRECT_EXTENSIONS:
            return e
    return ""

def ext_from_ct(ct: str) -> str:
    return mimetypes.guess_extension(ct.split(";")[0].strip()) or ""

def is_ytdlp_domain(url: str) -> bool:
    domain = urlparse(url).netloc.lstrip("www.")
    return any(domain == d or domain.endswith("."+d) for d in YTDLP_DOMAINS)

def write_cookie_file(token_v2: str) -> Path:
    """
    Write cookie file once to APP_DIR (not the download folder).
    APP_DIR is always writable and outside any download path,
    so Windows file locking never causes permission errors.
    """
    p = APP_DIR / "_cookies.txt"
    p.write_text(
        "# Netscape HTTP Cookie File\n"
        f".reddit.com\tTRUE\t/\tTRUE\t0\ttoken_v2\t{token_v2}\n"
    )
    try:
        p.chmod(0o600)  # restrict to owner-only; no-op on most Windows setups
    except Exception:
        pass
    return p

def write_sidecar(dest: Path, post: dict):
    meta = {
        "id":         post.get("id"),
        "title":      post.get("title"),
        "author":     post.get("author"),
        "subreddit":  post.get("subreddit"),
        "score":      post.get("score"),
        "url":        post.get("url"),
        "permalink":  "https://reddit.com" + post.get("permalink",""),
        "created_utc":post.get("created_utc"),
        "flair":      post.get("link_flair_text"),
        "nsfw":       post.get("over_18"),
    }
    dest.with_suffix(".json").write_text(json.dumps(meta, indent=2))


# ─── CORE DOWNLOADERS ────────────────────────────────────────────────────────

def download_direct(http: requests.Session, url: str, dest: Path,
                    max_retries: int = 5) -> Path:
    if url.endswith(".gifv"):
        url = url.replace(".gifv", ".gif")

    # first request — just headers to get content type + size
    # Some servers (e.g. S3 pre-signed URLs) return 405 for HEAD; fall through gracefully.
    ct, supports_range, total_size = "", False, 0
    try:
        head = http.head(url, timeout=10, allow_redirects=True)
        if head.status_code < 400:
            ct             = head.headers.get("Content-Type", "")
            supports_range = head.headers.get("Accept-Ranges", "") == "bytes"
            total_size     = int(head.headers.get("Content-Length", 0) or 0)
    except Exception:
        pass  # proceed without range support; GET will reveal content-type
    if not dest.suffix:
        ext  = ext_from_ct(ct)
        dest = dest.with_suffix(ext or ".bin")

    # partial file from a previous interrupted attempt
    partial = dest.with_suffix(dest.suffix + ".part")
    downloaded = partial.stat().st_size if partial.exists() else 0

    for attempt in range(max_retries):
        try:
            headers = {}
            if supports_range and downloaded > 0:
                headers["Range"] = f"bytes={downloaded}-"

            r = http.get(url, headers=headers, timeout=30, stream=True)

            # 416 = range not satisfiable = file already complete
            if r.status_code == 416:
                partial.rename(dest)
                return dest

            r.raise_for_status()

            mode = "ab" if supports_range and downloaded > 0 else "wb"
            if mode == "wb":
                downloaded = 0   # server ignored range, start fresh

            with open(partial, mode) as f:
                for chunk in r.iter_content(65536):
                    if chunk:
                        f.write(chunk)
                        downloaded += len(chunk)

            # success — rename .part → final
            if partial.exists():
                partial.rename(dest)
            return dest

        except (requests.exceptions.ChunkedEncodingError,
                requests.exceptions.ConnectionError,
                requests.exceptions.ReadTimeout) as e:
            wait = 3 * (2 ** attempt)   # 3s, 6s, 12s, 24s, 48s
            if attempt < max_retries - 1:
                console.print(
                    f"[yellow]Connection dropped ({type(e).__name__}) — "
                    f"resuming in {wait}s (attempt {attempt+1}/{max_retries})...[/]"
                )
                time.sleep(wait)
                # update downloaded count from partial file for next attempt
                downloaded = partial.stat().st_size if partial.exists() else 0
            else:
                # clean up incomplete partial file before giving up
                if partial.exists():
                    partial.unlink()
                raise


def check_ffmpeg() -> bool:
    """Returns True if ffmpeg is available on PATH."""
    try:
        subprocess.run(
            ["ffmpeg", "-version"],
            capture_output=True, timeout=5
        )
        return True
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False

# cached at startup so we don't shell out on every post
_FFMPEG_AVAILABLE: Optional[bool] = None

def ffmpeg_available() -> bool:
    global _FFMPEG_AVAILABLE
    if _FFMPEG_AVAILABLE is None:
        _FFMPEG_AVAILABLE = check_ffmpeg()
    return _FFMPEG_AVAILABLE


# ─── FALLBACK HELPERS ────────────────────────────────────────────────────────

def fetch_wayback_url(url: str, http: requests.Session) -> Optional[str]:
    """Query Wayback Machine API for an archived snapshot of a 404/deleted URL."""
    try:
        api_url = f"http://archive.org/wayback/available?url={url}"
        r = http.get(api_url, timeout=10)
        if r.status_code == 200:
            data = r.json()
            snapshot = data.get("archived_snapshots", {}).get("closest", {})
            if snapshot.get("available") and snapshot.get("url"):
                archived_url = snapshot.get("url")
                # Format to get raw original content from wayback (id_)
                if "/web/" in archived_url:
                    parts = archived_url.split("/web/", 1)
                    if len(parts) == 2 and "id_/" not in parts[1]:
                        ts_url = parts[1].split("/", 1)
                        if len(ts_url) == 2:
                            archived_url = f"https://web.archive.org/web/{ts_url[0]}id_/{ts_url[1]}"
                return archived_url
    except Exception:
        pass
    return None

def extract_reddit_preview_url(post: dict) -> Optional[str]:
    """Extract cached high-res preview image URL from Reddit post structure."""
    try:
        preview = post.get("preview", {})
        images = preview.get("images", [])
        if images:
            src = images[0].get("source", {})
            u = src.get("url", "")
            if u:
                return u.replace("&amp;", "&")
        # Video preview fallback
        vid_prev = preview.get("reddit_video_preview", {})
        if vid_prev.get("fallback_url"):
            return vid_prev.get("fallback_url")
    except Exception:
        pass
    return None

def extract_selftext_urls(post: dict) -> list[str]:
    """Extract embedded media URLs from selftext/body markdown."""
    selftext = post.get("selftext", "")
    if not selftext:
        return []
    # Match links inside markdown [text](url) or raw URLs
    urls = re.findall(r'https?://[^\s\)\]"]+', selftext)
    media_urls = []
    for u in urls:
        clean_u = u.replace("&amp;", "&")
        if ext_from_url(clean_u) or is_ytdlp_domain(clean_u) or "i.redd.it" in clean_u or "i.imgur.com" in clean_u:
            media_urls.append(clean_u)
    return media_urls

def download_vreddit_fallback(http: requests.Session, post: dict, dest_dir: Path, base_name: str) -> Optional[Path]:
    """Pure-Python fallback to download v.redd.it video stream directly when yt-dlp fails."""
    try:
        media = post.get("media") or {}
        reddit_video = media.get("reddit_video") or {}
        fallback_url = reddit_video.get("fallback_url") or post.get("url", "")
        if not fallback_url or "v.redd.it" not in fallback_url:
            return None
        dest_video = dest_dir / f"{base_name}.mp4"
        actual = download_direct(http, fallback_url, dest_video)
        return actual
    except Exception:
        return None

def download_via_ytdlp(url: str, dest_dir: Path, fname_base: str,
                        token_v2: str = "", cfg: dict = None) -> bool:
    try:
        out_tpl = str(dest_dir / f"{fname_base}.%(ext)s")

        fragments = cfg.get("concurrent_fragments", 4) if cfg else 4
        cmd = [
            "yt-dlp", "-q", "--no-warnings", "--retries", "3",
            "--no-playlist", "--concurrent-fragments", str(fragments)
        ]

        if ffmpeg_available():
            # best video + best audio merged into a single mp4
            # this is what fixes the silent video problem on v.redd.it
            cmd += [
                "-f", "bestvideo+bestaudio/best",
                "--merge-output-format", "mp4",
                "--postprocessor-args", "ffmpeg:-c:v copy -c:a aac",
            ]
        else:
            # ffmpeg not found — warn once and fall back to best single stream
            # (video will have no audio for Reddit-hosted posts)
            console.print(
                "[yellow]⚠  ffmpeg not found — videos may have no audio.[/]\n"
                "[dim]   Install ffmpeg: winget install ffmpeg  "
                "(or https://ffmpeg.org)[/]"
            )
            cmd += ["-f", "best"]

        cmd += ["-o", out_tpl]

        if token_v2:
            cf = write_cookie_file(token_v2)
            cmd += ["--cookies", str(cf)]

        cmd.append(url)
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=300)

        # do NOT delete the cookie file here — on Windows, deleting
        # immediately after subprocess causes permission errors on next call.
        # The file lives in APP_DIR and gets wiped only on nuke.

        return res.returncode == 0

    except FileNotFoundError:
        console.print("[yellow]yt-dlp not found — pip install yt-dlp[/]")
        return False
    except subprocess.TimeoutExpired:
        console.print("[yellow]yt-dlp timed out.[/]")
        return False
    except Exception as e:
        console.print(f"[yellow]yt-dlp: {e}[/]")
        return False


# ─── POST PROCESSOR ──────────────────────────────────────────────────────────

def process_post(post: dict, dest_dir: Path, stats: dict,
                 http: requests.Session, token_v2: str,
                 cfg: dict, con: sqlite3.Connection) -> bool:

    post_id   = post.get("id","")
    url       = post.get("url","")
    title     = sanitize(post.get("title","untitled"))
    date      = utc_date(post.get("created_utc", 0))
    base_name = f"{date}_{title}"

    # history check
    if db_seen(con, post_id):
        stats["skipped"] += 1
        queue_remove_post(post_id)
        return True   # not a failure, already done

    # filter check
    if not passes_filter(post, cfg):
        stats["filtered"] += 1
        queue_remove_post(post_id)
        return True

    if cfg.get("dry_run"):
        console.print(f"[dim][DRY RUN] would download:[/] {title[:60]}")
        stats["dry_run"] += 1
        queue_remove_post(post_id)
        return True

    saved_path = ""

    try:
        # ── Tier 1: Reddit gallery → subfolder ──
        if post.get("is_gallery") and post.get("media_metadata"):
            gallery_dir = dest_dir / base_name
            gallery_dir.mkdir(parents=True, exist_ok=True)
            saved = 0
            # use gallery_data to get correct ordering, fall back to dict order
            gallery_items = post.get("gallery_data", {}).get("items", [])
            if gallery_items:
                ordered_ids = [item["media_id"] for item in gallery_items]
            else:
                ordered_ids = list(post["media_metadata"].keys())
            for i, media_id in enumerate(ordered_ids, 1):
                item = post["media_metadata"].get(media_id, {})
                if item.get("status") != "valid":
                    continue
                mime    = item.get("m","image/jpeg")
                ext     = "." + mime.split("/")[-1]
                src     = item.get("s",{})
                img_url = src.get("u", src.get("gif","")).replace("&amp;","&")
                if not img_url:
                    continue
                fname = gallery_dir / f"{i:03d}{ext}"
                if fname.exists():
                    continue
                try:
                    download_direct(http, img_url, fname)
                    saved += 1
                    stats["images"] += 1
                except Exception as e:
                    console.print(f"[dim red]Gallery item {i}: {e}[/]")
            if saved > 0 or list(gallery_dir.glob("*")):
                saved_path = str(gallery_dir)
                if cfg.get("metadata_sidecar"):
                    write_sidecar(gallery_dir / "meta", post)

        # ── Tier 1: Reddit video ──
        elif post.get("is_video") or "v.redd.it" in url:
            if list(dest_dir.glob(f"{base_name}.*")):
                stats["skipped"] += 1
                queue_remove_post(post_id)
                return True  # already downloaded — not a failure
            permalink = "https://www.reddit.com" + post.get("permalink","")
            ok = download_via_ytdlp(permalink, dest_dir, base_name, token_v2, cfg=cfg)
            if not ok:
                ok = download_via_ytdlp(url, dest_dir, base_name, token_v2, cfg=cfg)
            if ok:
                stats["videos"] += 1
                saved_files = list(dest_dir.glob(f"{base_name}.*"))
                saved_path  = str(saved_files[0]) if saved_files else ""
                if cfg.get("metadata_sidecar") and saved_path:
                    write_sidecar(Path(saved_path), post)
            else:
                # Direct v.redd.it fallback stream download
                v_res = download_vreddit_fallback(http, post, dest_dir, base_name)
                if v_res:
                    saved_path = str(v_res)
                    stats["videos"] += 1

        # ── Tier 1: Known yt-dlp domain ──
        elif is_ytdlp_domain(url):
            if list(dest_dir.glob(f"{base_name}.*")):
                stats["skipped"] += 1
                queue_remove_post(post_id)
                return True  # already downloaded — not a failure
            ok = download_via_ytdlp(url, dest_dir, base_name, token_v2, cfg=cfg)
            if ok:
                saved_files = list(dest_dir.glob(f"{base_name}.*"))
                saved_path  = str(saved_files[0]) if saved_files else ""
                ext = Path(saved_path).suffix if saved_path else ""
                if ext in IMAGE_EXTS:
                    stats["images"] += 1
                else:
                    stats["videos"] += 1
                if cfg.get("metadata_sidecar") and saved_path:
                    write_sidecar(Path(saved_path), post)

        # ── Tier 1: Direct extension ──
        elif ext := ext_from_url(url):  # walrus avoids double call
            fname = dest_dir / f"{base_name}{ext}"
            if fname.exists():
                stats["skipped"] += 1
                queue_remove_post(post_id)
                return True  # already downloaded — not a failure
            try:
                actual = download_direct(http, url, fname)
                saved_path = str(actual)
                if ext in IMAGE_EXTS:
                    stats["images"] += 1
                elif ext in VIDEO_EXTS:
                    stats["videos"] += 1
                else:
                    stats["images"] += 1
                if cfg.get("metadata_sidecar"):
                    write_sidecar(actual, post)
            except requests.HTTPError as e:
                if e.response.status_code in (404, 410):
                    console.print(f"[dim yellow]HTTP {e.response.status_code} for {url[:55]} — trying Wayback Machine...[/]")
                    wb_url = fetch_wayback_url(url, http)
                    if wb_url:
                        try:
                            actual = download_direct(http, wb_url, fname)
                            saved_path = str(actual)
                            stats["images"] += 1
                            console.print(f"[green]Recovered from Wayback Machine:[/] {title[:50]}")
                        except Exception as wbe:
                            console.print(f"[dim red]Wayback download failed: {wbe}[/]")
            except Exception as e:
                console.print(f"[dim red]Download failed: {e}[/]")

        # ── Tier 1: HEAD sniff ──
        else:
            try:
                head = http.head(url, timeout=8, allow_redirects=True)
                ct   = head.headers.get("Content-Type","")
                if any(t in ct for t in ("image/","video/","audio/","application/pdf")):
                    ext   = ext_from_ct(ct) or ".bin"
                    fname = dest_dir / f"{base_name}{ext}"
                    if not fname.exists():
                        actual = download_direct(http, url, fname)
                        saved_path = str(actual)
                        stats["images"] += 1
                        if cfg.get("metadata_sidecar"):
                            write_sidecar(actual, post)
                    else:
                        stats["skipped"] += 1
                        queue_remove_post(post_id)
                        return True  # already downloaded — not a failure
                else:
                    raise ValueError("not media")
            except Exception:
                # yt-dlp fallback attempt
                if not list(dest_dir.glob(f"{base_name}.*")):
                    ok = download_via_ytdlp(url, dest_dir, base_name, token_v2, cfg=cfg)
                    if ok:
                        saved_files = list(dest_dir.glob(f"{base_name}.*"))
                        saved_path  = str(saved_files[0]) if saved_files else ""
                        stats["videos"] += 1
                        if cfg.get("metadata_sidecar") and saved_path:
                            write_sidecar(Path(saved_path), post)
                    else:
                        stats["skipped"] += 1
                        queue_remove_post(post_id)
                        return True  # already downloaded — not a failure
                else:
                    stats["skipped"] += 1
                    queue_remove_post(post_id)
                    return True  # already downloaded — not a failure

        # record in history if something was saved
        # record in history if something was saved
        if saved_path:
            f_path = Path(saved_path)
            f_hash = hash_file(f_path) if f_path.is_file() else ""
            dup_path = db_hash_seen(con, f_hash) if f_hash else None
            if dup_path and dup_path != saved_path and Path(dup_path).exists():
                console.print(f"[dim yellow]Content duplicate (SHA-256: {f_hash[:8]}...) already exists at {Path(dup_path).name}. Skipping.[/]")
                try:
                    if f_path.exists():
                        f_path.unlink()
                    sidecar = f_path.with_suffix(".json")
                    if sidecar.exists():
                        sidecar.unlink()
                except Exception:
                    pass
                with stats_lock:
                    stats["skipped"] += 1
                queue_remove_post(post_id)
                return True
            db_record(con, post, saved_path, file_hash=f_hash)
            queue_remove_post(post_id)
            return True
        else:
            # something went wrong — not recorded in history so retry is safe
            return False

    except KeyboardInterrupt:
        raise
    except Exception as e:
        console.print(f"[dim red]Unexpected error '{title[:40]}': {e}[/]")
        stats["failed"] += 1
        return False


# ─── REDDIT FETCHERS ─────────────────────────────────────────────────────────

def reddit_get(http: requests.Session, url: str, params: dict):
    for attempt in range(5):
        try:
            r = http.get(url, params=params, timeout=15)
            if r.status_code == 429:
                # exponential backoff: 15s, 30s, 60s, 120s
                wait = int(r.headers.get("Retry-After", 0)) or (15 * (2 ** attempt))
                wait = min(wait, 120)
                console.print(f"[yellow]Rate limited — waiting {wait}s (attempt {attempt+1}/5)...[/]")
                time.sleep(wait)
                continue
            return r
        except requests.ConnectionError:
            wait = 5 * (2 ** attempt)
            console.print(f"[yellow]Connection error — retrying in {wait}s...[/]")
            time.sleep(wait)
        except requests.Timeout:
            console.print(f"[yellow]Timeout — retrying ({attempt+1}/5)...[/]")
            time.sleep(3)
        except requests.RequestException as e:
            if attempt == 4:
                console.print(f"[red]Network error:[/] {e}")
            time.sleep(2 * (2 ** attempt))
    return None

def fetch_listing(http: requests.Session, url: str, limit: int) -> tuple:
    posts, after = [], None
    while len(posts) < limit:
        params = {"limit": min(limit - len(posts), 100), "raw_json": 1}
        if after:
            params["after"] = after
        r = reddit_get(http, url, params)
        if r is None:
            break
        if r.status_code in (403, 404):
            return r.status_code, []
        try:
            data = r.json()
        except Exception:
            break
        children = data.get("data",{}).get("children",[])
        if not children:
            break
        for child in children:
            if child.get("kind") == "t3":
                posts.append(child["data"])
                if len(posts) >= limit:
                    break
        after = data.get("data",{}).get("after")
        if not after:
            break
        time.sleep(0.5)
    return 200, posts


# ─── DOWNLOAD RUNNER ─────────────────────────────────────────────────────────

def run_download(posts: list, dest_dir: Path, stats: dict,
                 http: requests.Session, token_v2: str,
                 cfg: dict, con: sqlite3.Connection,
                 job_name: str = ""):
    dest_dir.mkdir(parents=True, exist_ok=True)
    if job_name:
        queue_save(posts, job_name)

    failed_posts = []
    workers = max(1, min(16, cfg.get("max_workers", 4)))

    with Progress(
        SpinnerColumn(),
        TextColumn("[bold]{task.description}"),
        BarColumn(),
        TextColumn("{task.completed}/{task.total}"),
        TimeElapsedColumn(),
        console=console,
    ) as prog:
        task = prog.add_task(f"Downloading ({workers} threads)...", total=len(posts))
        
        with ThreadPoolExecutor(max_workers=workers) as executor:
            future_to_post = {
                executor.submit(process_post, post, dest_dir, stats, http, token_v2, cfg, con): post
                for post in posts
            }
            try:
                for future in as_completed(future_to_post):
                    post = future_to_post[future]
                    try:
                        ok = future.result()
                        if ok is False:
                            failed_posts.append(post)
                    except Exception as e:
                        console.print(f"[dim red]Error processing '{post.get('title','')[:30]}': {e}[/]")
                        failed_posts.append(post)
                    prog.update(task, description=f"[cyan]{sanitize(post.get('title',''), 36)}[/]")
                    prog.advance(task)
            except KeyboardInterrupt:
                console.print("\n[yellow]Interrupted — cancelling remaining tasks & saving queue...[/]")
                executor.shutdown(wait=False, cancel_futures=True)
                _flush_queue_to_disk()

    if job_name:
        queue_clear()

    # ── Retry pass ────────────────────────────────────────────────────────────
    if failed_posts:
        console.print(
            f"\n[yellow]Retrying {len(failed_posts)} failed post(s)...[/]"
        )
        time.sleep(1)   # brief pause before retry

        retry_stats = blank_stats()
        still_failed = []

        with Progress(
            SpinnerColumn(),
            TextColumn("[bold]{task.description}"),
            BarColumn(),
            TextColumn("{task.completed}/{task.total}"),
            TimeElapsedColumn(),
            console=console,
        ) as prog2:
            task2 = prog2.add_task("Retrying...", total=len(failed_posts))
            for post in failed_posts:
                prog2.update(task2, description=f"[yellow]{sanitize(post.get('title',''), 36)}[/]")
                try:
                    ok = process_post(post, dest_dir, retry_stats, http, token_v2, cfg, con)
                    if ok is False:
                        still_failed.append(post)
                except KeyboardInterrupt:
                    console.print("\n[yellow]Retry interrupted.[/]")
                    _flush_queue_to_disk()
                    break
                prog2.advance(task2)
                time.sleep(0.2)   # slightly slower on retry to ease any rate issues

        # merge retry stats back into main stats
        stats["images"]  += retry_stats["images"]
        stats["videos"]  += retry_stats["videos"]
        stats["skipped"] += retry_stats["skipped"]
        stats["failed"]   = len(still_failed)   # only count truly unrecoverable

        if still_failed:
            console.print(
                f"[red]{len(still_failed)} post(s) still failed after retry.[/] "
                "[dim]These may be deleted, private, or unsupported media.[/]"
            )
            # save titles of permanent failures so user can see what was missed
            fail_log = dest_dir / "_failed.txt"
            with open(fail_log, "w", encoding="utf-8") as f:
                f.write("Posts that could not be downloaded after retry:\n\n")
                for p in still_failed:
                    f.write(
                        f"- {p.get('title','?')[:80]}\n"
                        f"  https://reddit.com{p.get('permalink','')}\n\n"
                    )
            console.print(f"[dim]Failure log saved to {fail_log}[/]")
        else:
            console.print("[green]All retries succeeded![/]")

def print_summary(stats: dict, dest: Path):
    console.print()
    console.print(Rule("[bold]Done[/]"))
    t = Table(show_header=False, box=None, padding=(0,2))
    t.add_column(style="dim"); t.add_column(style="bold")
    t.add_row("Images / files", f"[green]{stats['images']}[/]")
    t.add_row("Videos",         f"[green]{stats['videos']}[/]")
    t.add_row("Skipped",        f"[yellow]{stats['skipped']}[/]")
    t.add_row("Filtered out",   f"[yellow]{stats.get('filtered',0)}[/]")
    t.add_row("Dry run",        f"[cyan]{stats.get('dry_run',0)}[/]")
    t.add_row("Failed",         f"[red]{stats['failed']}[/]")
    t.add_row("Saved to",       f"[cyan]{dest.resolve()}[/]")
    console.print(t)
    console.print()

def blank_stats() -> dict:
    return {"images": 0, "videos": 0, "skipped": 0, "failed": 0, "filtered": 0, "dry_run": 0}


# ─── MODES ───────────────────────────────────────────────────────────────────

def mode_private_feed(store: dict, cfg: dict, con: sqlite3.Connection,
                      feed: str = "saved"):
    """saved / upvoted — always needs auth"""
    http, username = get_active_session(store)
    if not http:
        ok = prompt_add_session(store, reason=f"'{feed}' posts require Reddit credentials.")
        if not ok:
            return
        http, username = get_active_session(store)
        if not http:
            return

    limit = IntPrompt.ask(
        f"[cyan]How many {feed} posts?[/] [dim](0=all)[/]",
        default=cfg["default_limit"]
    )
    limit = 9999 if limit == 0 else limit

    console.print(f"\n[dim]Fetching {feed} posts for u/{username}...[/]")
    status, posts = fetch_listing(
        http, f"https://www.reddit.com/user/{username}/{feed}.json", limit
    )
    if status == 403:
        console.print("[red]403 — cookies expired or invalid.[/]")
        return
    if not posts:
        if feed == "upvoted":
            console.print(
                "[yellow]No upvoted posts returned.[/]\n"
                "[dim]Reddit only exposes upvotes if your profile has "
                "'make my votes public' enabled.\n"
                "Check: reddit.com → Settings → Privacy & Safety → Content visibility[/]"
            )
        else:
            console.print("[yellow]No posts fetched.[/]")
        return

    console.print(f"[green]Got {len(posts)} posts.[/]\n")
    dest   = Path(cfg["output_dir"]) / feed
    stats  = blank_stats()
    token  = store["sessions"][store["active"]]["token_v2"]
    run_download(posts, dest, stats, http, token, cfg, con, job_name=feed)
    print_summary(stats, dest)


def _do_subreddit_download(http: requests.Session, subreddit: str,
                            feed: str, limit: int, dest: Path,
                            token_v2: str, cfg: dict, con: sqlite3.Connection,
                            silent: bool = False) -> dict:
    """Core subreddit fetch+download used by both interactive and watch modes."""
    all_posts = []
    for f in (["hot"] if feed=="hot" else ["new"] if feed=="new" else ["hot","new"]):
        if not silent:
            console.print(f"[dim]Fetching {limit} {f} posts from r/{subreddit}...[/]")
        status, posts = fetch_listing(
            http, f"https://www.reddit.com/r/{subreddit}/{f}.json", limit
        )
        if status == 404:
            console.print(f"[red]r/{subreddit} not found.[/]")
            return blank_stats()
        if status == 403:
            return {"_private": True}
        all_posts += posts

    seen, deduped = set(), []
    for p in all_posts:
        if p["id"] not in seen:
            seen.add(p["id"])
            deduped.append(p)

    if not deduped:
        if not silent:
            console.print("[yellow]No posts.[/]")
        return blank_stats()

    if not silent:
        console.print(f"[green]Got {len(deduped)} unique posts.[/]\n")

    stats = blank_stats()
    run_download(deduped, dest, stats, http, token_v2, cfg, con,
                 job_name=f"r/{subreddit}/{feed}")
    return stats


def mode_subreddit(store: dict, cfg: dict, con: sqlite3.Connection):
    subreddit = Prompt.ask("[bold]r/[/]").strip().lstrip("r/").strip()
    if not subreddit:
        console.print("[red]Name can't be empty.[/]")
        return

    feed  = Prompt.ask("Feed", choices=["hot","new","both"], default="hot")
    limit = IntPrompt.ask("[cyan]Posts per feed[/]", default=cfg["default_limit"])
    dest  = Path(cfg["output_dir"]) / f"r_{subreddit}"

    anon   = get_anon_session()
    stats  = _do_subreddit_download(anon, subreddit, feed, limit, dest, "", cfg, con)

    if stats.get("_private"):
        console.print(f"\n[yellow]r/{subreddit} is private/restricted.[/]")
        if Prompt.ask("Are you a member?", choices=["y","n"], default="n") != "y":
            console.print("[dim]Aborting — can't access without membership.[/]")
            return
        http, _ = get_active_session(store)
        if not http:
            ok = prompt_add_session(store, reason="Need cookies to access private sub.")
            if not ok:
                return
            http, _ = get_active_session(store)
            if not http:
                return
        token = store["sessions"][store["active"]]["token_v2"]
        stats = _do_subreddit_download(http, subreddit, feed, limit, dest, token, cfg, con)
        if stats.get("_private"):
            console.print("[red]Still 403 — you may not actually be a member.[/]")
            return

    print_summary(stats, dest)


def mode_user(store: dict, cfg: dict, con: sqlite3.Connection):
    """Download all media posts from any u/username"""
    username = Prompt.ask("[bold]u/[/]").strip().lstrip("u/").strip()
    if not username:
        console.print("[red]Username can't be empty.[/]")
        return

    feed  = Prompt.ask("Feed", choices=["submitted","hot","new"], default="submitted")
    limit = IntPrompt.ask("[cyan]How many posts?[/]", default=cfg["default_limit"])

    anon    = get_anon_session()
    dest    = Path(cfg["output_dir"]) / f"u_{username}"

    console.print(f"[dim]Fetching posts from u/{username}...[/]")
    status, posts = fetch_listing(
        anon,
        f"https://www.reddit.com/user/{username}/{feed}.json",
        limit
    )

    if status == 404:
        console.print(f"[red]u/{username} not found or suspended.[/]")
        return
    if status == 403:
        console.print(f"[yellow]u/{username} profile is private.[/]")
        http, _ = get_active_session(store)
        if not http:
            ok = prompt_add_session(store, reason="Private profile — need cookies.")
            if not ok:
                return
            http, _ = get_active_session(store)
        token  = store["sessions"][store["active"]]["token_v2"]
        status, posts = fetch_listing(
            http,
            f"https://www.reddit.com/user/{username}/submitted.json",
            limit
        )
        if status == 403:
            console.print("[red]Still blocked. User may have blocked logged-out viewing.[/]")
            return
    else:
        http   = anon
        token  = ""

    if not posts:
        console.print("[yellow]No posts found.[/]")
        return

    console.print(f"[green]Got {len(posts)} posts.[/]\n")
    stats = blank_stats()
    run_download(posts, dest, stats, http, token, cfg, con, job_name=f"u/{username}")
    print_summary(stats, dest)


# ─── WATCH MODE ──────────────────────────────────────────────────────────────

_watch_running = False
_watch_jobs: list[dict] = []   # [{subreddit, feed, limit, dest, token_v2}]

def watch_menu(store: dict, cfg: dict, con: sqlite3.Connection):
    global _watch_running, _watch_jobs

    watch_file = APP_DIR / "watch_jobs.json"

    def load_jobs():
        if watch_file.exists():
            try:
                return json.loads(watch_file.read_text())
            except Exception:
                pass
        return []

    def save_jobs(jobs):
        watch_file.write_text(json.dumps(jobs, indent=2))

    jobs = load_jobs()

    while True:
        console.print(Rule("[bold]Watch Mode[/]"))
        if jobs:
            t = Table(border_style="dim")
            t.add_column("#"); t.add_column("Target", style="cyan")
            t.add_column("Feed"); t.add_column("Limit")
            for i, j in enumerate(jobs, 1):
                t.add_row(str(i), j["target"], j["feed"], str(j["limit"]))
            console.print(t)
        else:
            console.print("[dim]No watch jobs.[/]")
        console.print()
        console.print("  [cyan]1[/]  Add subreddit to watch")
        console.print("  [cyan]2[/]  Remove watch job")
        console.print(f"  [cyan]3[/]  Start watching [dim](every {cfg['watch_interval_hours']}h)[/]")
        console.print("  [cyan]b[/]  Back\n")

        ch = Prompt.ask("Choice", choices=["1","2","3","b"], default="b")

        if ch == "1":
            sub   = Prompt.ask("[bold]r/[/]").strip().lstrip("r/").strip()
            feed  = Prompt.ask("Feed", choices=["hot","new","both"], default="hot")
            limit = IntPrompt.ask("Posts per check", default=25)
            jobs.append({"target": f"r/{sub}", "feed": feed, "limit": limit})
            save_jobs(jobs)
            console.print(f"[green]Added r/{sub} to watch list.[/]")

        elif ch == "2":
            if not jobs:
                console.print("[yellow]No jobs.[/]")
            else:
                idx = IntPrompt.ask("Remove job #") - 1
                if 0 <= idx < len(jobs):
                    removed = jobs.pop(idx)
                    save_jobs(jobs)
                    console.print(f"[green]Removed {removed['target']}.[/]")

        elif ch == "3":
            if not jobs:
                console.print("[yellow]Add jobs first.[/]")
                continue

            interval = cfg["watch_interval_hours"]
            console.print(
                f"\n[green]Watch mode started — checking every {interval}h.[/]\n"
                "[dim]Press Ctrl+C to stop.[/]\n"
            )

            _, username = get_active_session(store)
            token = ""
            http  = get_anon_session()
            if store.get("active") and store["active"] in store.get("sessions",{}):
                token = store["sessions"][store["active"]]["token_v2"]
                http  = make_authed_session(store["sessions"][store["active"]])

            def run_watch_cycle():
                now = datetime.now(tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
                console.print(f"\n[dim]Watch cycle @ {now}[/]")
                for job in list(jobs):  # snapshot to avoid mid-cycle mutation
                    sub  = job["target"].lstrip("r/")
                    dest = Path(cfg["output_dir"]) / f"r_{sub}"
                    stats = _do_subreddit_download(
                        http, sub, job["feed"], job["limit"],
                        dest, token, cfg, con, silent=True
                    )
                    new = stats.get("images",0) + stats.get("videos",0)
                    console.print(
                        f"  [cyan]r/{sub}[/] — "
                        f"[green]{new} new[/], "
                        f"[yellow]{stats.get('skipped',0)} skipped[/]"
                    )

            schedule.every(interval).hours.do(run_watch_cycle)
            run_watch_cycle()  # run immediately on start

            try:
                while True:
                    schedule.run_pending()
                    time.sleep(60)
            except KeyboardInterrupt:
                schedule.clear()
                console.print("\n[yellow]Watch mode stopped.[/]")

        elif ch == "b":
            break


# ─── RESUME INTERRUPTED QUEUE ────────────────────────────────────────────────

def maybe_resume(store: dict, cfg: dict, con: sqlite3.Connection):
    job, posts = queue_load()
    if not posts:
        return
    console.print(
        f"\n[yellow]Found interrupted download queue:[/] '{job}' "
        f"with [bold]{len(posts)}[/] posts remaining."
    )
    if Prompt.ask("Resume?", choices=["y","n"], default="y") != "y":
        queue_clear()
        return

    dest  = Path(cfg["output_dir"]) / sanitize(job.replace("/","_"))
    stats = blank_stats()
    http, _ = get_active_session(store)
    token   = ""
    if not http:
        http = get_anon_session()
    else:
        if store.get("active") and store["active"] in store.get("sessions",{}):
            token = store["sessions"][store["active"]]["token_v2"]

    run_download(posts, dest, stats, http, token, cfg, con, job_name=job)
    print_summary(stats, dest)


# ─── HELP ────────────────────────────────────────────────────────────────────

def show_help():
    console.print(Panel(
        f"[bold cyan]downred[/] — like yt-dlp but for Reddit\n"
        f"[dim]Source: {GITHUB_URL}[/]\n\n"

        "[bold]1 — Download saved posts[/]\n"
        "   Downloads all images/videos you've saved on Reddit.\n"
        "   Requires your cookies (token_v2). Goes through your full saved list.\n\n"

        "[bold]2 — Download upvoted posts[/]\n"
        "   Same as saved but pulls your upvoted posts instead.\n"
        "   Also requires login. Note: Reddit only exposes upvotes if your\n"
        "   profile has upvotes set to public.\n\n"

        "[bold]3 — Download from a subreddit[/]\n"
        "   Downloads media from hot/new/both feeds of any public subreddit.\n"
        "   No login needed. If the sub is private, it'll ask for your cookies.\n\n"

        "[bold]4 — Download a user's posts[/]\n"
        "   Downloads all media posts from any u/username.\n"
        "   Works on public profiles anonymously. Private profiles need cookies.\n\n"

        "[bold]5 — Watch mode[/]\n"
        "   Add subreddits to a watch list. downred polls them every N hours\n"
        "   (default 6h, change in Config) and auto-downloads anything new.\n"
        "   Uses download history so it never re-downloads.\n\n"

        "[bold]6 — Download history[/]\n"
        "   Shows the last 50 things you downloaded — post ID, subreddit,\n"
        "   author, date, title. Stored in ~/.downred/history.db (SQLite).\n\n"

        "[bold]7 — Config / filters / defaults[/]\n"
        "   Set persistent defaults: output folder, post limit, min upvotes,\n"
        "   date range, keyword filter, flair filter, dry run mode, watch\n"
        "   interval, metadata sidecar toggle.\n\n"

        "[bold]8 — Session manager[/]\n"
        "   Add multiple Reddit accounts (named sessions). Switch between them.\n"
        "   Cookies stored in ~/.downred/sessions.json — never committed to git.\n\n"

        "[bold]9 — Nuke all data[/]\n"
        "   Wipes all cookies, history, config and queue from ~/.downred/.\n"
        "   Your downloaded media files are NOT deleted. Type DELETE to confirm.\n\n"

        "[bold]Filters (set in Config):[/]\n"
        "   min_upvotes — skip posts below this score\n"
        "   date_from / date_to — only posts in this date range (YYYY-MM-DD)\n"
        "   keyword — only posts with this word in the title\n"
        "   flair — only posts matching this flair text\n"
        "   nsfw — include / exclude / only (default: include)\n"
        "   dry_run — preview what would download without actually downloading\n"
        "   concurrent_fragments — parallel yt-dlp download fragments (default 4)\n\n"

        "[bold]Files saved to:[/]\n"
        "   reddit_downloads/saved/         ← saved posts\n"
        "   reddit_downloads/r_subreddit/   ← subreddit downloads\n"
        "   reddit_downloads/u_username/    ← user post downloads\n"
        "   Galleries go into a subfolder named after the post title.\n"
        "   Each file gets a .json sidecar with metadata (toggleable).\n\n"

        f"[dim]GitHub: {GITHUB_URL}[/]",
        title="[bold]downred — help[/]",
        border_style="cyan",
        padding=(1, 3)
    ))
    console.print()


# ─── RECOVER MISSED POSTS ────────────────────────────────────────────────────

def mode_recover(store: dict, cfg: dict, con: sqlite3.Connection):
    """
    Re-fetch saved/upvoted/subreddit posts, find anything NOT in history DB,
    and download those. This catches everything that failed before the retry
    system existed.
    """
    console.print(Panel(
        "[bold]Recover missed posts[/]\n\n"
        "This re-fetches a post list, compares it against your download history,\n"
        "and re-attempts anything that was never successfully downloaded.\n\n"
        "[dim]Posts already in history are skipped — only missed ones are retried.[/]",
        title="[cyan]Recover[/]", border_style="cyan"
    ))

    source = Prompt.ask(
        "Recover from",
        choices=["saved", "upvoted", "subreddit", "user"],
        default="saved"
    )

    # ── get http session ──────────────────────────────────────────────────────
    if source in ("saved", "upvoted"):
        http, username = get_active_session(store)
        if not http:
            ok = prompt_add_session(store, reason="Need login to fetch your posts.")
            if not ok:
                return
            http, username = get_active_session(store)
            if not http:
                return
        token = store["sessions"][store["active"]]["token_v2"]
        url   = f"https://www.reddit.com/user/{username}/{source}.json"
        dest  = Path(cfg["output_dir"]) / source

    elif source == "subreddit":
        subreddit = Prompt.ask("[bold]r/[/]").strip().lstrip("r/").strip()
        feed      = Prompt.ask("Feed", choices=["hot","new","both"], default="hot")
        http      = get_anon_session()
        token     = ""
        dest      = Path(cfg["output_dir"]) / f"r_{subreddit}"

    elif source == "user":
        uname = Prompt.ask("[bold]u/[/]").strip().lstrip("u/").strip()
        http  = get_anon_session()
        token = ""
        url   = f"https://www.reddit.com/user/{uname}/submitted.json"
        dest  = Path(cfg["output_dir"]) / f"u_{uname}"

    limit = IntPrompt.ask(
        "[cyan]How many posts to scan?[/] [dim](0 = all, use same number as your original download)[/]",
        default=cfg["default_limit"]
    )
    limit = 9999 if limit == 0 else limit

    # ── fetch ─────────────────────────────────────────────────────────────────
    console.print(f"[dim]Fetching posts to scan...[/]")

    if source == "subreddit":
        all_posts = []
        for f in (["hot"] if feed=="hot" else ["new"] if feed=="new" else ["hot","new"]):
            status, posts = fetch_listing(
                http, f"https://www.reddit.com/r/{subreddit}/{f}.json", limit
            )
            if status in (403, 404):
                console.print(f"[red]Could not fetch r/{subreddit} ({status}).[/]")
                return
            all_posts += posts
        seen, all_posts_deduped = set(), []
        for p in all_posts:
            if p["id"] not in seen:
                seen.add(p["id"])
                all_posts_deduped.append(p)
        all_posts = all_posts_deduped
    else:
        status, all_posts = fetch_listing(http, url, limit)
        if status in (403, 404):
            console.print(f"[red]Could not fetch posts ({status}).[/]")
            return

    if not all_posts:
        console.print("[yellow]No posts fetched.[/]")
        return

    # ── find missed ones ──────────────────────────────────────────────────────
    missed = [p for p in all_posts if not db_seen(con, p.get("id",""))]

    console.print(
        f"\n[dim]Scanned {len(all_posts)} posts.[/] "
        f"[green]{len(all_posts) - len(missed)} already in history.[/] "
        f"[yellow]{len(missed)} missed.[/]\n"
    )

    if not missed:
        console.print("[green]Nothing missed — you're all caught up![/]")
        return

    # show a preview
    console.print("[dim]Missed posts:[/]")
    for p in missed[:10]:
        console.print(f"  [dim]•[/] {p.get('title','?')[:70]}")
    if len(missed) > 10:
        console.print(f"  [dim]... and {len(missed)-10} more[/]")
    console.print()

    if Prompt.ask(f"Download all {len(missed)} missed posts?",
                  choices=["y","n"], default="y") != "y":
        return

    dest.mkdir(parents=True, exist_ok=True)
    stats = blank_stats()
    run_download(missed, dest, stats, http, token, cfg, con, job_name="recover")
    print_summary(stats, dest)


# ─── MAIN ────────────────────────────────────────────────────────────────────

def main():
    console.print(BANNER)

    ensure_gitignore()

    cfg   = load_config()
    store = load_sessions()
    con   = db_connect()

    # warn if ffmpeg missing — videos will be silent without it
    if not ffmpeg_available():
        console.print(Panel(
            "[bold yellow]ffmpeg not found.[/]\n\n"
            "Reddit videos (v.redd.it) have audio and video as separate streams.\n"
            "Without ffmpeg, yt-dlp can't merge them — you'll get silent videos.\n\n"
            "[bold]Fix:[/]\n"
            "  Windows:  [cyan]winget install ffmpeg[/]\n"
            "  Mac:      [cyan]brew install ffmpeg[/]\n"
            "  Linux:    [cyan]sudo apt install ffmpeg[/]\n\n"
            "[dim]After installing, restart downred.[/]",
            title="[yellow]⚠  Warning[/]",
            border_style="yellow"
        ))

    # show active session
    _, username = get_active_session(store)
    if username:
        console.print(f"[dim]Session:[/] [bold]{store['active']}[/] → u/{username}\n")
    else:
        console.print("[dim]No active session — public downloads work without one.[/]\n")

    # check for interrupted queue
    maybe_resume(store, cfg, con)

    while True:
        console.print(Rule())
        console.print("  [cyan]1[/]  Download my [bold]saved[/] posts         [dim](needs login)[/]")
        console.print("  [cyan]2[/]  Download my [bold]upvoted[/] posts        [dim](needs login)[/]")
        console.print("  [cyan]3[/]  Download from a [bold]subreddit[/]        [dim](public: no login)[/]")
        console.print("  [cyan]4[/]  Download a [bold]user's[/] posts          [dim](u/username)[/]")
        console.print("  [cyan]5[/]  [bold]Watch mode[/] — scheduled sync")
        console.print("  [cyan]6[/]  Download [bold]history[/]")
        console.print("  [cyan]7[/]  [bold]Config[/] / filters / defaults")
        console.print("  [cyan]8[/]  [bold]Session[/] manager")
        console.print("  [cyan]9[/]  [bold red]Nuke all data[/]             [dim](wipe cookies + history)[/]")
        console.print("  [cyan]r[/]  [bold yellow]Recover missed posts[/]      [dim](retry anything that failed before)[/]")
        console.print("  [cyan]0[/]  [bold]Help[/] — what each option does")
        console.print("  [cyan]q[/]  Quit\n")

        ch = Prompt.ask("Choice", choices=["1","2","3","4","5","6","7","8","9","r","0","q"])

        if ch == "1":
            mode_private_feed(store, cfg, con, "saved")
        elif ch == "2":
            mode_private_feed(store, cfg, con, "upvoted")
        elif ch == "3":
            mode_subreddit(store, cfg, con)
        elif ch == "4":
            mode_user(store, cfg, con)
        elif ch == "5":
            watch_menu(store, cfg, con)
        elif ch == "6":
            show_history(con)
        elif ch == "7":
            config_menu(cfg)
        elif ch == "8":
            session_menu(store)
            _, username = get_active_session(store)
        elif ch == "9":
            nuke_all_data(con)
        elif ch == "r":
            mode_recover(store, cfg, con)
        elif ch == "0":
            show_help()
        elif ch == "q":
            con.close()
            console.print("[dim]Bye![/]")
            sys.exit(0)


def self_update():
    """Pull latest downred.py from GitHub and replace this file."""
    import urllib.request
    if "yourusername" in GITHUB_URL:
        console.print(
            "[red]Self-update disabled:[/] GITHUB_URL is still a placeholder.\n"
            "[dim]Set the real repository URL in the GITHUB_URL constant at the top of the file.[/]"
        )
        return
    raw_url = (
        GITHUB_URL.rstrip("/")
        .replace("github.com", "raw.githubusercontent.com")
        + "/refs/heads/main/downred.py"
    )
    script  = Path(__file__).resolve()
    console.print(f"[dim]Fetching latest from {raw_url}...[/]")
    try:
        with urllib.request.urlopen(raw_url, timeout=15) as resp:
            new_src = resp.read().decode("utf-8")
        if len(new_src) < 10_000:
            console.print("[red]Downloaded file looks too small — aborting update.[/]")
            return
        digest = hashlib.sha256(new_src.encode()).hexdigest()
        console.print(f"[bold]SHA-256:[/] [cyan]{digest}[/]")
        console.print(
            "[yellow]Verify the hash above matches the release hash at:[/]\n"
            f"  [cyan]{GITHUB_URL}/releases[/]\n"
            "[dim]Never apply an update whose hash you haven't verified.[/]"
        )
        if Prompt.ask("Apply update?", choices=["y", "n"], default="n") != "y":
            console.print("[dim]Update cancelled.[/]")
            return
        backup = script.with_suffix(".py.bak")
        script.rename(backup)
        script.write_text(new_src)
        console.print(f"[green]Updated! Backup saved to {backup.name}[/]")
        console.print("[dim]Restart downred to use the new version.[/]")
        sys.exit(0)
    except Exception as e:
        console.print(f"[red]Update failed:[/] {e}")


def parse_cli_args():
    parser = argparse.ArgumentParser(description="downred — Reddit Mass Downloader")
    parser.add_argument("--saved", action="store_true", help="Download saved posts")
    parser.add_argument("--upvoted", action="store_true", help="Download upvoted posts")
    parser.add_argument("-s", "--subreddit", type=str, help="Subreddit name to download from")
    parser.add_argument("-u", "--user", type=str, help="Reddit username to download from")
    parser.add_argument("--feed", type=str, default="hot", choices=["hot", "new", "both", "submitted"], help="Feed type (default: hot)")
    parser.add_argument("-n", "--limit", type=int, help="Post limit per run")
    parser.add_argument("-o", "--output", type=str, help="Output directory")
    parser.add_argument("-w", "--workers", type=int, help="Number of parallel worker threads (1-16)")
    parser.add_argument("--dry-run", action="store_true", help="Run without downloading media")
    parser.add_argument("--update", action="store_true", help="Check and apply self update")
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_cli_args()
    if args.update:
        self_update()
        sys.exit(0)

    cfg   = load_config()
    store = load_sessions()
    con   = db_connect()

    # Apply CLI Overrides
    if args.output:
        cfg["output_dir"] = args.output
    if args.limit:
        cfg["default_limit"] = args.limit
    if args.workers:
        cfg["max_workers"] = max(1, min(16, args.workers))
    if args.dry_run:
        cfg["dry_run"] = True

    # Non-interactive CLI Execution Mode
    is_cli_run = args.saved or args.upvoted or args.subreddit or args.user
    if is_cli_run:
        console.print(BANNER)
        ensure_gitignore()
        if args.saved:
            mode_private_feed(store, cfg, con, "saved")
        elif args.upvoted:
            mode_private_feed(store, cfg, con, "upvoted")
        elif args.subreddit:
            sub = args.subreddit.strip().lstrip("r/").strip()
            limit = args.limit or cfg["default_limit"]
            dest = Path(cfg["output_dir"]) / f"r_{sub}"
            anon = get_anon_session()
            stats = _do_subreddit_download(anon, sub, args.feed, limit, dest, "", cfg, con)
            print_summary(stats, dest)
        elif args.user:
            uname = args.user.strip().lstrip("u/").strip()
            limit = args.limit or cfg["default_limit"]
            dest = Path(cfg["output_dir"]) / f"u_{uname}"
            anon = get_anon_session()
            status, posts = fetch_listing(anon, f"https://www.reddit.com/user/{uname}/{args.feed}.json", limit)
            if posts:
                stats = blank_stats()
                run_download(posts, dest, stats, anon, "", cfg, con, job_name=f"u/{uname}")
                print_summary(stats, dest)
        con.close()
        sys.exit(0)

    # Interactive TUI Mode
    main()
