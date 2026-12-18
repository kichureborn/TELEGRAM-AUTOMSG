import asyncio
import datetime
import html
import logging
import os
import random
import re
import shutil
import sqlite3
import time
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv
from telethon import Button, TelegramClient, events
from telethon.errors import (
    ChannelPrivateError,
    ChatAdminRequiredError,
    ChatWriteForbiddenError,
    FloodWaitError,
    SlowModeWaitError,
    UserBannedInChannelError,
)
from telethon.tl.functions.channels import GetFullChannelRequest
from telethon.tl.types import Channel, Chat, MessageMediaDocument, MessageMediaPhoto, User

# ============================================================
# SETUP & CONFIG
# ============================================================
BASE_DIR = Path(__file__).resolve().parent
MEDIA_DIR = BASE_DIR / "media"
MEDIA_DIR.mkdir(exist_ok=True)
DB_PATH = BASE_DIR / "bot_data.db"

load_dotenv(BASE_DIR / ".env")

API_ID_RAW = os.getenv("API_ID", "").strip()
API_HASH = os.getenv("API_HASH", "").strip()
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
OWNER_ID_RAW = os.getenv("OWNER_ID", "").strip()

if not all([API_ID_RAW, API_HASH, BOT_TOKEN, OWNER_ID_RAW]):
    raise SystemExit(
        "Missing credentials! Copy env_example.txt to .env and fill API_ID, API_HASH, BOT_TOKEN, and OWNER_ID."
    )

API_ID = int(API_ID_RAW)
OWNER_ID = int(OWNER_ID_RAW)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler()],
)
logger = logging.getLogger("AutoPosterPro")


# ============================================================
# DATABASE LAYER (SQLite - Persistent Storage)
# ============================================================
class Database:
    def __init__(self, path: Path):
        self.path = path
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._init_tables()

    def _init_tables(self):
        cur = self.conn.cursor()
        cur.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS campaigns (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE,
                created_at REAL
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS groups (
                chat_id INTEGER PRIMARY KEY,
                title TEXT,
                username TEXT,
                enabled INTEGER DEFAULT 0,
                can_send INTEGER DEFAULT 1,
                slowmode_seconds INTEGER DEFAULT 0,
                custom_interval_min INTEGER DEFAULT 0,
                last_sent_at REAL DEFAULT 0,
                last_msg_id INTEGER DEFAULT 0,
                sent_count INTEGER DEFAULT 0
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                campaign_id INTEGER DEFAULT 1,
                msg_type TEXT DEFAULT 'normal',
                text TEXT,
                media_path TEXT,
                fwd_chat_id INTEGER DEFAULT 0,
                fwd_msg_id INTEGER DEFAULT 0,
                enabled INTEGER DEFAULT 1,
                sent_count INTEGER DEFAULT 0,
                created_at REAL
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS keywords (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                word TEXT UNIQUE,
                auto_reply TEXT DEFAULT '',
                hits INTEGER DEFAULT 0
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                level TEXT,
                message TEXT,
                created_at REAL
            )
            """
        )
        cur.execute("CREATE TABLE IF NOT EXISTS ignored_dm (user_id INTEGER PRIMARY KEY, name TEXT)")
        cur.execute(
            "CREATE TABLE IF NOT EXISTS dm_reply_map (bot_msg_id INTEGER PRIMARY KEY, target_user_id INTEGER)"
        )
        cur.execute(
            "CREATE TABLE IF NOT EXISTS afk_cooldown (user_id INTEGER PRIMARY KEY, last_replied_at REAL)"
        )

        # Ensure Default campaign exists
        cur.execute(
            "INSERT OR IGNORE INTO campaigns (id, name, created_at) VALUES (1, 'Default', ?)",
            (time.time(),),
        )

        defaults = {
            "running": "0",
            "active_campaign_id": "1",
            "interval_mode": "fixed",           # fixed | random
            "fixed_minutes": "3",
            "rand_min_minutes": "5",
            "rand_max_minutes": "15",
            "send_order": "random",             # random | sequential
            "target_mode": "one",               # one | all
            "group_gap_seconds": "10",
            "fake_typing": "1",
            "fake_typing_seconds": "3",
            "auto_delete_old": "0",
            "daily_cap": "0",                   # 0 = unlimited
            "daily_report_enabled": "1",
            "daily_report_hour": "22",
            "daily_report_last_date": "",
            "dm_alerts": "1",
            "dm_mass_ping": "1",
            "afk_enabled": "0",
            "afk_message": "Hey! I'm currently away. I'll reply to your message soon.",
            "afk_cooldown_hours": "6",
            "kw_watcher_enabled": "1",
            "quiet_hours_enabled": "0",
            "quiet_start_hour": "23",
            "quiet_end_hour": "7",
            "total_sent": "0",
            "total_failed": "0",
            "today_date": datetime.date.today().isoformat(),
            "today_sent": "0",
            "today_failed": "0",
            "today_dms": "0",
            "today_kw_hits": "0",
            "seq_group_idx": "0",
            "seq_msg_idx": "0",
            "last_group_id": "0",
            "last_sent_time": "0",
            "cycle_start_time": "0",
            "next_send_time": "0",
            "auto_disable_on_error": "1",
        }
        for k, v in defaults.items():
            cur.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, v))
        self.conn.commit()

    def _roll_today_if_needed(self):
        today = datetime.date.today().isoformat()
        if self.get("today_date") != today:
            self.set("today_date", today)
            self.set("today_sent", "0")
            self.set("today_failed", "0")
            self.set("today_dms", "0")
            self.set("today_kw_hits", "0")

    def get(self, key: str, default: str = "") -> str:
        row = self.conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def get_int(self, key: str, default: int = 0) -> int:
        try:
            return int(float(self.get(key, str(default))))
        except ValueError:
            return default

    def get_float(self, key: str, default: float = 0.0) -> float:
        try:
            return float(self.get(key, str(default)))
        except ValueError:
            return default

    def get_bool(self, key: str) -> bool:
        return self.get(key, "0") == "1"

    def set(self, key: str, value):
        self.conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, str(value)))
        self.conn.commit()

    def log(self, level: str, message: str):
        self.conn.execute(
            "INSERT INTO logs (level, message, created_at) VALUES (?, ?, ?)",
            (level, message, time.time()),
        )
        self.conn.execute("DELETE FROM logs WHERE id NOT IN (SELECT id FROM logs ORDER BY id DESC LIMIT 150)")
        self.conn.commit()
        logger.info("[%s] %s", level, message)

    def get_logs(self, limit: int = 12):
        return self.conn.execute(
            "SELECT level, message, created_at FROM logs ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()

    def record_send_success(self, chat_id: int, msg_id: int, sent_tg_msg_id: int = 0):
        self._roll_today_if_needed()
        self.set("total_sent", self.get_int("total_sent") + 1)
        self.set("today_sent", self.get_int("today_sent") + 1)
        self.set("last_sent_time", time.time())
        self.set("last_group_id", chat_id)
        self.conn.execute(
            "UPDATE groups SET last_sent_at = ?, last_msg_id = ?, sent_count = sent_count + 1 WHERE chat_id = ?",
            (time.time(), sent_tg_msg_id, chat_id),
        )
        self.conn.execute("UPDATE messages SET sent_count = sent_count + 1 WHERE id = ?", (msg_id,))
        self.conn.commit()

    def record_send_fail(self):
        self._roll_today_if_needed()
        self.set("total_failed", self.get_int("total_failed") + 1)
        self.set("today_failed", self.get_int("today_failed") + 1)

    def record_dm(self):
        self._roll_today_if_needed()
        self.set("today_dms", self.get_int("today_dms") + 1)

    def record_kw_hit(self, kw_id: int):
        self._roll_today_if_needed()
        self.set("today_kw_hits", self.get_int("today_kw_hits") + 1)
        self.conn.execute("UPDATE keywords SET hits = hits + 1 WHERE id = ?", (kw_id,))
        self.conn.commit()

    # --- Campaigns ---
    def list_campaigns(self):
        return self.conn.execute("SELECT * FROM campaigns ORDER BY id ASC").fetchall()

    def get_campaign(self, cid: int):
        return self.conn.execute("SELECT * FROM campaigns WHERE id = ?", (cid,)).fetchone()

    def add_campaign(self, name: str) -> Optional[int]:
        try:
            cur = self.conn.execute(
                "INSERT INTO campaigns (name, created_at) VALUES (?, ?)", (name.strip(), time.time())
            )
            self.conn.commit()
            return cur.lastrowid
        except sqlite3.IntegrityError:
            return None

    def delete_campaign(self, cid: int) -> bool:
        if cid == 1:
            return False
        self.conn.execute("DELETE FROM messages WHERE campaign_id = ?", (cid,))
        self.conn.execute("DELETE FROM campaigns WHERE id = ?", (cid,))
        if self.get_int("active_campaign_id") == cid:
            self.set("active_campaign_id", "1")
        self.conn.commit()
        return True

    # --- Groups ---
    def upsert_group(self, chat_id: int, title: str, username: str, can_send: int, slowmode: int):
        existing = self.conn.execute("SELECT enabled FROM groups WHERE chat_id = ?", (chat_id,)).fetchone()
        enabled = existing["enabled"] if existing else 0
        if not can_send:
            enabled = 0
        self.conn.execute(
            """
            INSERT INTO groups (chat_id, title, username, enabled, can_send, slowmode_seconds)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                title = excluded.title,
                username = excluded.username,
                can_send = excluded.can_send,
                slowmode_seconds = excluded.slowmode_seconds,
                enabled = CASE WHEN excluded.can_send = 0 THEN 0 ELSE groups.enabled END
            """,
            (chat_id, title, username or "", enabled, can_send, slowmode),
        )
        self.conn.commit()

    def list_groups(self, only_enabled: bool = False):
        if only_enabled:
            return self.conn.execute(
                "SELECT * FROM groups WHERE enabled = 1 AND can_send = 1 ORDER BY title COLLATE NOCASE"
            ).fetchall()
        return self.conn.execute(
            "SELECT * FROM groups ORDER BY enabled DESC, can_send DESC, title COLLATE NOCASE"
        ).fetchall()

    def get_group(self, chat_id: int):
        return self.conn.execute("SELECT * FROM groups WHERE chat_id = ?", (chat_id,)).fetchone()

    def toggle_group(self, chat_id: int) -> Optional[int]:
        row = self.get_group(chat_id)
        if not row:
            return None
        if row["can_send"] == 0:
            return 0
        new_val = 0 if row["enabled"] == 1 else 1
        self.conn.execute("UPDATE groups SET enabled = ? WHERE chat_id = ?", (new_val, chat_id))
        self.conn.commit()
        return new_val

    def set_group_custom_interval(self, chat_id: int, minutes: int):
        self.conn.execute("UPDATE groups SET custom_interval_min = ? WHERE chat_id = ?", (minutes, chat_id))
        self.conn.commit()

    def set_all_groups(self, enabled: int):
        if enabled:
            self.conn.execute("UPDATE groups SET enabled = 1 WHERE can_send = 1")
        else:
            self.conn.execute("UPDATE groups SET enabled = 0")
        self.conn.commit()

    def disable_group(self, chat_id: int, can_send: int = 0):
        self.conn.execute("UPDATE groups SET enabled = 0, can_send = ? WHERE chat_id = ?", (can_send, chat_id))
        self.conn.commit()

    def top_group(self):
        return self.conn.execute(
            "SELECT title, sent_count FROM groups ORDER BY sent_count DESC LIMIT 1"
        ).fetchone()

    # --- Messages ---
    def add_message(
        self,
        text: str,
        media_path: str = "",
        campaign_id: int = 1,
        msg_type: str = "normal",
        fwd_chat_id: int = 0,
        fwd_msg_id: int = 0,
    ) -> int:
        cur = self.conn.execute(
            """
            INSERT INTO messages (campaign_id, msg_type, text, media_path, fwd_chat_id, fwd_msg_id, enabled, created_at)
            VALUES (?, ?, ?, ?, ?, ?, 1, ?)
            """,
            (campaign_id, msg_type, text or "", media_path or "", fwd_chat_id, fwd_msg_id, time.time()),
        )
        self.conn.commit()
        return cur.lastrowid

    def list_messages(self, campaign_id: Optional[int] = None, only_enabled: bool = False):
        clauses = []
        params = []
        if campaign_id is not None:
            clauses.append("campaign_id = ?")
            params.append(campaign_id)
        if only_enabled:
            clauses.append("enabled = 1")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        return self.conn.execute(f"SELECT * FROM messages {where} ORDER BY id ASC", params).fetchall()

    def get_message(self, msg_id: int):
        return self.conn.execute("SELECT * FROM messages WHERE id = ?", (msg_id,)).fetchone()

    def toggle_message(self, msg_id: int):
        row = self.get_message(msg_id)
        if not row:
            return
        new_val = 0 if row["enabled"] == 1 else 1
        self.conn.execute("UPDATE messages SET enabled = ? WHERE id = ?", (new_val, msg_id))
        self.conn.commit()

    def delete_message(self, msg_id: int):
        row = self.get_message(msg_id)
        if row and row["media_path"]:
            p = Path(row["media_path"])
            if p.exists():
                try:
                    p.unlink()
                except OSError:
                    pass
        self.conn.execute("DELETE FROM messages WHERE id = ?", (msg_id,))
        self.conn.commit()

    # --- Keywords ---
    def list_keywords(self):
        return self.conn.execute("SELECT * FROM keywords ORDER BY id ASC").fetchall()

    def add_keyword(self, word: str, auto_reply: str = "") -> Optional[int]:
        try:
            cur = self.conn.execute(
                "INSERT INTO keywords (word, auto_reply) VALUES (?, ?)", (word.lower().strip(), auto_reply.strip())
            )
            self.conn.commit()
            return cur.lastrowid
        except sqlite3.IntegrityError:
            return None

    def delete_keyword(self, kw_id: int):
        self.conn.execute("DELETE FROM keywords WHERE id = ?", (kw_id,))
        self.conn.commit()

    # --- DM Maps / Ignore / AFK ---
    def map_dm_reply(self, bot_msg_id: int, target_user_id: int):
        self.conn.execute(
            "INSERT OR REPLACE INTO dm_reply_map (bot_msg_id, target_user_id) VALUES (?, ?)",
            (bot_msg_id, target_user_id),
        )
        self.conn.execute(
            "DELETE FROM dm_reply_map WHERE bot_msg_id NOT IN (SELECT bot_msg_id FROM dm_reply_map ORDER BY bot_msg_id DESC LIMIT 300)"
        )
        self.conn.commit()

    def get_dm_target(self, bot_msg_id: int) -> Optional[int]:
        row = self.conn.execute("SELECT target_user_id FROM dm_reply_map WHERE bot_msg_id = ?", (bot_msg_id,)).fetchone()
        return row["target_user_id"] if row else None

    def is_ignored_dm(self, user_id: int) -> bool:
        return self.conn.execute("SELECT user_id FROM ignored_dm WHERE user_id = ?", (user_id,)).fetchone() is not None

    def add_ignored_dm(self, user_id: int, name: str):
        self.conn.execute("INSERT OR REPLACE INTO ignored_dm (user_id, name) VALUES (?, ?)", (user_id, name))
        self.conn.commit()

    def remove_ignored_dm(self, user_id: int):
        self.conn.execute("DELETE FROM ignored_dm WHERE user_id = ?", (user_id,))
        self.conn.commit()

    def list_ignored_dm(self):
        return self.conn.execute("SELECT user_id, name FROM ignored_dm").fetchall()

    def can_send_afk(self, user_id: int) -> bool:
        cooldown_sec = max(1, self.get_int("afk_cooldown_hours", 6)) * 3600
        row = self.conn.execute("SELECT last_replied_at FROM afk_cooldown WHERE user_id = ?", (user_id,)).fetchone()
        if not row:
            return True
        return (time.time() - row["last_replied_at"]) >= cooldown_sec

    def mark_afk_sent(self, user_id: int):
        self.conn.execute(
            "INSERT OR REPLACE INTO afk_cooldown (user_id, last_replied_at) VALUES (?, ?)",
            (user_id, time.time()),
        )
        self.conn.commit()


# ============================================================
# HELPERS & ANIMATION BUILDERS
# ============================================================
def parse_spintax(text: str) -> str:
    if not text:
        return ""
    pattern = re.compile(r"\{([^{}]+)\}")
    while pattern.search(text):
        text = pattern.sub(lambda m: random.choice(m.group(1).split("|")), text)
    return text


def format_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    mins, secs = divmod(seconds, 60)
    if mins < 60:
        return f"{mins}m {secs}s" if secs else f"{mins}m"
    hrs, mins = divmod(mins, 60)
    return f"{hrs}h {mins}m"


def make_progress_bar(progress: float, length: int = 10) -> str:
    progress = max(0.0, min(1.0, progress))
    filled = int(round(progress * length))
    return "▓" * filled + "░" * (length - filled) + f" {int(progress * 100)}%"


def is_quiet_hours(db_obj: Database) -> bool:
    if not db_obj.get_bool("quiet_hours_enabled"):
        return False
    now_hr = datetime.datetime.now().hour
    start = db_obj.get_int("quiet_start_hour", 23)
    end = db_obj.get_int("quiet_end_hour", 7)
    if start == end:
        return False
    if start < end:
        return start <= now_hr < end
    return now_hr >= start or now_hr < end


def compute_next_delay_seconds(db_obj: Database) -> int:
    if db_obj.get("interval_mode") == "random":
        lo = max(1, db_obj.get_int("rand_min_minutes", 5))
        hi = max(lo, db_obj.get_int("rand_max_minutes", 15))
        return random.randint(lo * 60, hi * 60)
    fixed_min = max(1, db_obj.get_int("fixed_minutes", 3))
    return fixed_min * 60


def check_can_send(entity) -> bool:
    if isinstance(entity, Channel):
        if not entity.megagroup or getattr(entity, "left", False):
            return False
        if getattr(entity, "creator", False):
            return True
        admin_rights = getattr(entity, "admin_rights", None)
        if admin_rights and getattr(admin_rights, "post_messages", False):
            return True
        banned = getattr(entity, "banned_rights", None)
        if banned and getattr(banned, "send_messages", False):
            return False
        default_banned = getattr(entity, "default_banned_rights", None)
        if default_banned and getattr(default_banned, "send_messages", False) and not admin_rights:
            return False
        return True
    if isinstance(entity, Chat):
        if getattr(entity, "deactivated", False) or getattr(entity, "left", False):
            return False
        default_banned = getattr(entity, "default_banned_rights", None)
        if default_banned and getattr(default_banned, "send_messages", False):
            return False
        return True
    return False


# ============================================================
# INITIALIZE CLIENTS & STATE
# ============================================================
db = Database(DB_PATH)
user_client = TelegramClient(str(BASE_DIR / "user_session"), API_ID, API_HASH)
bot_client = TelegramClient(str(BASE_DIR / "bot_session"), API_ID, API_HASH)

pending_state: Optional[str] = None
pending_target_id: int = 0
GROUP_PAGE_SIZE = 8
MSG_PAGE_SIZE = 6
wake_event = asyncio.Event()


# ============================================================
# CONTROL BOT UI (ENGLISH - ANIMATED & PRO)
# ============================================================
def main_menu_text() -> str:
    db._roll_today_if_needed()
    running = db.get_bool("running")
    status_icon = "🟢 RUNNING" if running else "⏸ PAUSED"

    camp_id = db.get_int("active_campaign_id", 1)
    camp = db.get_campaign(camp_id)
    camp_name = camp["name"] if camp else "Default"

    groups_on = len(db.list_groups(only_enabled=True))
    groups_all = len(db.list_groups())
    msgs_on = len(db.list_messages(campaign_id=camp_id, only_enabled=True))
    msgs_all = len(db.list_messages(campaign_id=camp_id))

    if db.get("interval_mode") == "random":
        timer_str = f"Random ({db.get_int('rand_min_minutes')}-{db.get_int('rand_max_minutes')}m)"
    else:
        timer_str = f"Fixed ({db.get_int('fixed_minutes')}m)"

    target_str = "One/Cycle" if db.get("target_mode") == "one" else "All/Cycle"
    cap = db.get_int("daily_cap", 0)
    today_sent = db.get_int("today_sent")
    cap_str = f"{today_sent}/{cap}" if cap > 0 else f"{today_sent}/Unlimited"

    # Progress bar for next send
    next_ts = db.get_float("next_send_time", 0)
    start_ts = db.get_float("cycle_start_time", 0)
    if running and next_ts > time.time() and next_ts > start_ts:
        total_span = next_ts - start_ts
        elapsed = time.time() - start_ts
        bar = make_progress_bar(elapsed / total_span)
        next_line = f"Next: <b>{format_duration(next_ts - time.time())}</b>\n<code>[{bar}]</code>"
    elif running:
        next_line = "Next: <b>Sending soon...</b>"
    else:
        next_line = "Next: <b>Paused</b>"

    return (
        "⚡ <b>Auto-Poster Pro Control Panel</b>\n"
        f"Status: <b>{status_icon}</b> | Campaign: <b>{html.escape(camp_name)}</b>\n"
        f"Groups: <b>{groups_on}</b>/{groups_all} | Messages: <b>{msgs_on}</b>/{msgs_all}\n"
        f"Timer: <b>{timer_str}</b> | {db.get('send_order').title()} | {target_str}\n"
        f"Typing: <b>{'ON' if db.get_bool('fake_typing') else 'OFF'}</b> | "
        f"Auto-Del: <b>{'ON' if db.get_bool('auto_delete_old') else 'OFF'}</b> | "
        f"DM: <b>{'ON' if db.get_bool('dm_alerts') else 'OFF'}</b> | "
        f"AFK: <b>{'ON' if db.get_bool('afk_enabled') else 'OFF'}</b>\n"
        f"Today: <b>{cap_str}</b> | DMs: <b>{db.get_int('today_dms')}</b> | KW Hits: <b>{db.get_int('today_kw_hits')}</b>\n"
        f"Total Sent: <b>{db.get_int('total_sent')}</b> | Failed: <b>{db.get_int('total_failed')}</b>\n"
        f"{next_line}"
    )


def main_menu_buttons():
    running = db.get_bool("running")
    toggle_btn = Button.inline("⏸ Pause", b"cmd:stop") if running else Button.inline("▶️ Start", b"cmd:start")
    return [
        [toggle_btn, Button.inline("🚀 Send Test Now", b"cmd:send_now")],
        [Button.inline("👥 Groups", b"grp:page:0"), Button.inline("✉️ Messages", b"msg:page:0")],
        [Button.inline("📂 Campaigns", b"camp:menu"), Button.inline("🎯 Keywords", b"kw:menu")],
        [Button.inline("⚙️ Timer & Pro", b"set:menu"), Button.inline("🔔 DM & AFK", b"dm:menu")],
        [Button.inline("💾 Backup", b"cmd:backup"), Button.inline("📜 Logs", b"cmd:logs")],
        [Button.inline("🔄 Live Refresh", b"cmd:home")],
    ]


def groups_menu(page: int = 0):
    groups = db.list_groups()
    total = len(groups)
    pages = max(1, (total + GROUP_PAGE_SIZE - 1) // GROUP_PAGE_SIZE)
    page = max(0, min(page, pages - 1))
    chunk = groups[page * GROUP_PAGE_SIZE : (page + 1) * GROUP_PAGE_SIZE]
    enabled_count = sum(1 for g in groups if g["enabled"] == 1)

    text = (
        f"👥 <b>Groups Manager</b> (Page {page + 1}/{pages})\n"
        f"Selected: <b>{enabled_count}</b> / {total} synced\n"
        "Tap a group to toggle ON/OFF, or tap [T] to set custom per-group timer."
    )
    buttons = []
    for g in chunk:
        if g["can_send"] == 0:
            icon = "🔒"
        elif g["enabled"] == 1:
            icon = "✅"
        else:
            icon = "⬜"
        tags = []
        if g["slowmode_seconds"]:
            tags.append(f"S:{g['slowmode_seconds']}s")
        if g["custom_interval_min"]:
            tags.append(f"T:{g['custom_interval_min']}m")
        suffix = f" ({' '.join(tags)})" if tags else ""
        buttons.append(
            [
                Button.inline(f"{icon} {g['title'][:22]}{suffix}", f"grp:toggle:{g['chat_id']}:{page}".encode()),
                Button.inline("⏱", f"grp:timer:{g['chat_id']}:{page}".encode()),
            ]
        )

    nav = []
    if page > 0:
        nav.append(Button.inline("◀ Prev", f"grp:page:{page - 1}".encode()))
    if page < pages - 1:
        nav.append(Button.inline("Next ▶", f"grp:page:{page + 1}".encode()))
    if nav:
        buttons.append(nav)

    buttons.append([Button.inline("🔄 Sync Groups", b"grp:sync"), Button.inline("➕ Add Username", b"grp:add")])
    buttons.append([Button.inline("✅ Select All", b"grp:all:1"), Button.inline("🧹 Clear All", b"grp:all:0")])
    buttons.append([Button.inline("⬅️ Back", b"cmd:home")])
    return text, buttons


def messages_menu(page: int = 0):
    camp_id = db.get_int("active_campaign_id", 1)
    camp = db.get_campaign(camp_id)
    camp_name = camp["name"] if camp else "Default"
    msgs = db.list_messages(campaign_id=camp_id)
    total = len(msgs)
    pages = max(1, (total + MSG_PAGE_SIZE - 1) // MSG_PAGE_SIZE)
    page = max(0, min(page, pages - 1))
    chunk = msgs[page * MSG_PAGE_SIZE : (page + 1) * MSG_PAGE_SIZE]
    enabled_count = sum(1 for m in msgs if m["enabled"] == 1)

    text = (
        f"✉️ <b>Messages Manager</b> — <i>{html.escape(camp_name)}</i> ({page + 1}/{pages})\n"
        f"Active: <b>{enabled_count}</b> / {total}\n"
        "Supports Spintax <code>{Hi|Hello|Hey}</code>, Media, and Channel Forward mode."
    )
    buttons = []
    for m in chunk:
        icon = "✅" if m["enabled"] == 1 else "⬜"
        tag = "[FWD] " if m["msg_type"] == "forward" else ("[MEDIA] " if m["media_path"] else "")
        preview = (m["text"] or ("Forwarded Post" if m["msg_type"] == "forward" else "Media")).replace("\n", " ")[:22]
        buttons.append([Button.inline(f"{icon} #{m['id']} {tag}{preview}", f"msg:view:{m['id']}".encode())])

    nav = []
    if page > 0:
        nav.append(Button.inline("◀ Prev", f"msg:page:{page - 1}".encode()))
    if page < pages - 1:
        nav.append(Button.inline("Next ▶", f"msg:page:{page + 1}".encode()))
    if nav:
        buttons.append(nav)

    buttons.append([Button.inline("➕ Text/Media", b"msg:add"), Button.inline("↪️ Forward Post", b"msg:addfwd")])
    buttons.append([Button.inline("⬅️ Back", b"cmd:home")])
    return text, buttons


def campaigns_menu():
    active = db.get_int("active_campaign_id", 1)
    camps = db.list_campaigns()
    text = (
        "📂 <b>Campaigns Manager</b>\n"
        "Create separate message sets for different promotions and switch with one tap."
    )
    buttons = []
    for c in camps:
        count = len(db.list_messages(campaign_id=c["id"]))
        icon = "🟢" if c["id"] == active else "⚪"
        row = [Button.inline(f"{icon} {c['name']} ({count} msgs)", f"camp:sel:{c['id']}".encode())]
        if c["id"] != 1:
            row.append(Button.inline("🗑", f"camp:del:{c['id']}".encode()))
        buttons.append(row)
    buttons.append([Button.inline("➕ New Campaign", b"camp:add")])
    buttons.append([Button.inline("⬅️ Back", b"cmd:home")])
    return text, buttons


def keywords_menu():
    enabled = db.get_bool("kw_watcher_enabled")
    kws = db.list_keywords()
    text = (
        "🎯 <b>Keyword Watcher (Group Radar)</b>\n"
        f"Status: <b>{'ON' if enabled else 'OFF'}</b> | Tracked: <b>{len(kws)}</b>\n"
        "Get instant alerts (with direct message link) when someone types a tracked keyword in your groups."
    )
    buttons = [[Button.inline(f"Radar: {'ON' if enabled else 'OFF'}", b"kw:toggle")]]
    for k in kws:
        ar = " +AR" if k["auto_reply"] else ""
        buttons.append(
            [Button.inline(f"🗑 {k['word']}{ar} (hits: {k['hits']})", f"kw:del:{k['id']}".encode())]
        )
    buttons.append([Button.inline("➕ Add Keyword", b"kw:add")])
    buttons.append([Button.inline("⬅️ Back", b"cmd:home")])
    return text, buttons


def settings_menu():
    mode = db.get("interval_mode")
    order = db.get("send_order")
    target = db.get("target_mode")
    quiet = db.get_bool("quiet_hours_enabled")
    typing = db.get_bool("fake_typing")
    autodel = db.get_bool("auto_delete_old")
    autodis = db.get_bool("auto_disable_on_error")
    rep = db.get_bool("daily_report_enabled")
    cap = db.get_int("daily_cap", 0)

    text = (
        "⚙️ <b>Timer & Pro Settings</b>\n"
        f"Interval: <b>{mode.upper()}</b> (Fixed: {db.get_int('fixed_minutes')}m | Rand: {db.get_int('rand_min_minutes')}-{db.get_int('rand_max_minutes')}m)\n"
        f"Order: <b>{order.upper()}</b> | Target: <b>{'ONE GROUP' if target == 'one' else 'ALL GROUPS'}</b> (Gap: {db.get_int('group_gap_seconds')}s)\n"
        f"Fake Typing: <b>{'ON' if typing else 'OFF'}</b> ({db.get_int('fake_typing_seconds')}s)\n"
        f"Auto-Delete Old Post: <b>{'ON' if autodel else 'OFF'}</b>\n"
        f"Daily Send Cap: <b>{cap if cap > 0 else 'Unlimited'}</b>\n"
        f"Daily Report: <b>{'ON' if rep else 'OFF'}</b> ({db.get_int('daily_report_hour')}:00)\n"
        f"Quiet Hours: <b>{'ON' if quiet else 'OFF'}</b> ({db.get_int('quiet_start_hour')}:00-{db.get_int('quiet_end_hour')}:00)\n"
        f"Auto-Disable Blocked: <b>{'ON' if autodis else 'OFF'}</b>"
    )
    buttons = [
        [Button.inline("Mode: Fixed", b"set:mode:fixed"), Button.inline("Mode: Random", b"set:mode:random")],
        [Button.inline("Set Fixed Min", b"set:ask:fixed"), Button.inline("Set Rand Range", b"set:ask:rand")],
        [Button.inline("Order: Random", b"set:order:random"), Button.inline("Order: Seq", b"set:order:sequential")],
        [Button.inline("Target: One", b"set:target:one"), Button.inline("Target: All", b"set:target:all")],
        [Button.inline("Set Gap (s)", b"set:ask:gap"), Button.inline("Set Daily Cap", b"set:ask:cap")],
        [
            Button.inline(f"Typing: {'ON' if typing else 'OFF'}", b"set:toggle:fake_typing"),
            Button.inline(f"Auto-Del: {'ON' if autodel else 'OFF'}", b"set:toggle:auto_delete_old"),
        ],
        [
            Button.inline(f"Quiet: {'ON' if quiet else 'OFF'}", b"set:toggle:quiet_hours_enabled"),
            Button.inline("Set Quiet Hrs", b"set:ask:quiet"),
        ],
        [
            Button.inline(f"Report: {'ON' if rep else 'OFF'}", b"set:toggle:daily_report_enabled"),
            Button.inline("Set Report Hr", b"set:ask:rephr"),
        ],
        [
            Button.inline(f"Auto-Dis: {'ON' if autodis else 'OFF'}", b"set:toggle:auto_disable_on_error"),
            Button.inline("Restore DB", b"cmd:restore"),
        ],
        [Button.inline("⬅️ Back", b"cmd:home")],
    ]
    return text, buttons


def dm_menu():
    dm_on = db.get_bool("dm_alerts")
    mass_on = db.get_bool("dm_mass_ping")
    afk_on = db.get_bool("afk_enabled")
    ignored = db.list_ignored_dm()

    text = (
        "🔔 <b>DM Alerts & AFK Auto-Reply</b>\n"
        f"DM Alerts: <b>{'ON' if dm_on else 'OFF'}</b> | Mass Alert: <b>{'ON' if mass_on else 'OFF'}</b>\n"
        f"AFK Mode: <b>{'ON' if afk_on else 'OFF'}</b> (Cooldown: {db.get_int('afk_cooldown_hours')}h)\n"
        f"AFK Msg: <i>{html.escape(db.get('afk_message'))}</i>\n"
        f"Ignored Users: <b>{len(ignored)}</b>\n\n"
        "Tip: Reply directly to any DM alert here to send a reply from your own account!"
    )
    buttons = [
        [
            Button.inline(f"Alerts: {'ON' if dm_on else 'OFF'}", b"dm:toggle:dm_alerts"),
            Button.inline(f"Mass Ping: {'ON' if mass_on else 'OFF'}", b"dm:toggle:dm_mass_ping"),
        ],
        [
            Button.inline(f"AFK: {'ON' if afk_on else 'OFF'}", b"dm:toggle:afk_enabled"),
            Button.inline("Set AFK Msg", b"dm:ask:afkmsg"),
        ],
        [Button.inline("Set AFK Cooldown", b"dm:ask:afkcd"), Button.inline("Ignored List", b"dm:ignored")],
        [Button.inline("⬅️ Back", b"cmd:home")],
    ]
    return text, buttons


# ============================================================
# SYNC, SEND ENGINE & ANIMATED ACTIONS
# ============================================================
async def sync_groups_animated(status_event) -> tuple[int, int]:
    frames = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]
    dialogs = []
    async for d in user_client.iter_dialogs():
        entity = d.entity
        if isinstance(entity, Chat) or (isinstance(entity, Channel) and entity.megagroup):
            dialogs.append(d)

    total = len(dialogs)
    if total == 0:
        return 0, 0

    allowed = 0
    for idx, dialog in enumerate(dialogs, start=1):
        entity = dialog.entity
        can_send = 1 if check_can_send(entity) else 0
        slowmode = 0
        if isinstance(entity, Channel):
            try:
                full = await user_client(GetFullChannelRequest(entity))
                slowmode = int(getattr(full.full_chat, "slowmode_seconds", 0) or 0)
            except Exception:
                slowmode = 0
        if can_send:
            allowed += 1
        db.upsert_group(dialog.id, dialog.name or str(dialog.id), getattr(entity, "username", "") or "", can_send, slowmode)

        if idx % 3 == 0 or idx == total:
            bar = make_progress_bar(idx / total)
            spin = frames[idx % len(frames)]
            try:
                await status_event.edit(
                    f"{spin} <b>Scanning Groups...</b>\n<code>[{bar}]</code>\nChecked: {idx}/{total} | Allowed: {allowed}",
                    parse_mode="html",
                )
            except Exception:
                pass
    db.log("SYNC", f"Synced {total} groups ({allowed} allowed).")
    return total, allowed


async def notify_owner(text: str, buttons=None):
    try:
        await bot_client.send_message(OWNER_ID, text, parse_mode="html", buttons=buttons)
    except Exception as e:
        logger.warning("Failed to notify owner: %s", e)


async def send_message_to_group(group_row, msg_row, progress_cb=None) -> tuple[bool, str]:
    chat_id = group_row["chat_id"]
    title = group_row["title"]

    # Check slowmode
    slowmode = group_row["slowmode_seconds"] or 0
    if slowmode > 0:
        elapsed = time.time() - (group_row["last_sent_at"] or 0)
        if elapsed < slowmode:
            return False, f"Slowmode active in {title} ({int(slowmode - elapsed)}s left)"

    # Check custom per-group timer
    custom_min = group_row["custom_interval_min"] or 0
    if custom_min > 0:
        elapsed = time.time() - (group_row["last_sent_at"] or 0)
        if elapsed < custom_min * 60:
            return False, f"Custom timer active in {title} ({int(custom_min * 60 - elapsed)}s left)"

    # Auto-delete previous message in this group if enabled
    if db.get_bool("auto_delete_old") and group_row["last_msg_id"]:
        try:
            await user_client.delete_messages(chat_id, [group_row["last_msg_id"]])
        except Exception:
            pass

    # Human-like fake typing/upload action
    if db.get_bool("fake_typing"):
        secs = max(1, min(10, db.get_int("fake_typing_seconds", 3)))
        action_name = "photo" if (msg_row["media_path"] and msg_row["media_path"].lower().endswith((".jpg", ".jpeg", ".png", ".webp"))) else "typing"
        if progress_cb:
            await progress_cb(f"⌨️ Simulating <b>{action_name}...</b> in <b>{html.escape(title)}</b>")
        try:
            async with user_client.action(chat_id, action_name):
                await asyncio.sleep(secs)
        except Exception:
            pass

    try:
        if msg_row["msg_type"] == "forward" and msg_row["fwd_chat_id"] and msg_row["fwd_msg_id"]:
            sent = await user_client.forward_messages(
                chat_id, msg_row["fwd_msg_id"], from_peer=msg_row["fwd_chat_id"]
            )
            sent_id = sent.id if hasattr(sent, "id") else (sent[0].id if isinstance(sent, list) and sent else 0)
        else:
            text_content = parse_spintax(msg_row["text"] or "")
            media_path = msg_row["media_path"] or ""
            if media_path and Path(media_path).exists():
                sent = await user_client.send_file(chat_id, file=media_path, caption=text_content or None)
            else:
                sent = await user_client.send_message(chat_id, text_content)
            sent_id = sent.id if hasattr(sent, "id") else 0

        db.record_send_success(chat_id, msg_row["id"], sent_id)
        db.log("SENT", f"Msg #{msg_row['id']} -> {title}")
        return True, f"Sent Msg #{msg_row['id']} to {title}"

    except SlowModeWaitError as e:
        db.log("SLOWMODE", f"{title}: wait {e.seconds}s")
        return False, f"SlowMode {e.seconds}s in {title}"

    except FloodWaitError as e:
        db.record_send_fail()
        db.log("FLOODWAIT", f"Sleeping {e.seconds}s ({title})")
        await notify_owner(f"⚠️ <b>FloodWait!</b> Waiting <b>{e.seconds}s</b> to stay safe.")
        await asyncio.sleep(e.seconds + 3)
        return False, f"FloodWait {e.seconds}s"

    except (ChatWriteForbiddenError, UserBannedInChannelError, ChannelPrivateError, ChatAdminRequiredError) as e:
        db.record_send_fail()
        err_name = type(e).__name__
        if db.get_bool("auto_disable_on_error"):
            db.disable_group(chat_id, can_send=0)
            db.log("BLOCKED", f"Auto-disabled {title} ({err_name})")
            await notify_owner(f"🔒 <b>Group Auto-Disabled</b>\n{html.escape(title)} (<code>{err_name}</code>)")
        else:
            db.log("ERROR", f"{title}: {err_name}")
        return False, f"{err_name} in {title}"

    except Exception as e:
        db.record_send_fail()
        db.log("ERROR", f"{title}: {e}")
        return False, f"Error in {title}: {e}"


def pick_next_message(msgs):
    if db.get("send_order") == "random":
        return random.choice(msgs)
    idx = db.get_int("seq_msg_idx", 0) % len(msgs)
    db.set("seq_msg_idx", idx + 1)
    return msgs[idx]


def pick_next_group(groups):
    if db.get("send_order") == "random":
        last_gid = db.get_int("last_group_id", 0)
        candidates = [g for g in groups if g["chat_id"] != last_gid] or groups
        return random.choice(candidates)
    idx = db.get_int("seq_group_idx", 0) % len(groups)
    db.set("seq_group_idx", idx + 1)
    return groups[idx]


async def run_one_cycle(manual: bool = False, progress_cb=None) -> str:
    db._roll_today_if_needed()
    cap = db.get_int("daily_cap", 0)
    if not manual and cap > 0 and db.get_int("today_sent") >= cap:
        db.log("CAP", f"Daily cap ({cap}) reached. Skipping.")
        return f"Daily cap ({cap}) reached."

    if not manual and is_quiet_hours(db):
        db.log("QUIET", "Skipped cycle (quiet hours).")
        return "Quiet hours active."

    camp_id = db.get_int("active_campaign_id", 1)
    groups = db.list_groups(only_enabled=True)
    msgs = db.list_messages(campaign_id=camp_id, only_enabled=True)
    if not groups:
        return "No active groups selected!"
    if not msgs:
        return "No active messages in current campaign!"

    if db.get("target_mode") == "all" and not manual:
        gap = max(2, db.get_int("group_gap_seconds", 10))
        ok_count = 0
        for g in groups:
            if not db.get_bool("running"):
                break
            m = pick_next_message(msgs)
            ok, _ = await send_message_to_group(g, m)
            if ok:
                ok_count += 1
            await asyncio.sleep(gap)
        return f"Cycle done: {ok_count}/{len(groups)} sent."

    g = pick_next_group(groups)
    m = pick_next_message(msgs)
    _, info = await send_message_to_group(g, m, progress_cb=progress_cb)
    return info


# ============================================================
# BACKGROUND LOOPS (SCHEDULER + DAILY REPORT)
# ============================================================
async def scheduler_loop():
    while True:
        if not db.get_bool("running"):
            db.set("next_send_time", "0")
            db.set("cycle_start_time", "0")
            wake_event.clear()
            await wake_event.wait()
            continue

        delay = compute_next_delay_seconds(db)
        now = time.time()
        db.set("cycle_start_time", now)
        db.set("next_send_time", now + delay)
        wake_event.clear()
        try:
            await asyncio.wait_for(wake_event.wait(), timeout=delay)
            continue
        except asyncio.TimeoutError:
            if db.get_bool("running"):
                await run_one_cycle(manual=False)


async def daily_report_loop():
    while True:
        await asyncio.sleep(60)
        if not db.get_bool("daily_report_enabled"):
            continue
        now = datetime.datetime.now()
        today = now.date().isoformat()
        target_hr = db.get_int("daily_report_hour", 22)
        if now.hour == target_hr and db.get("daily_report_last_date") != today:
            db._roll_today_if_needed()
            db.set("daily_report_last_date", today)
            top = db.top_group()
            top_str = f"{top['title']} ({top['sent_count']} total)" if top else "—"
            report = (
                f"📊 <b>Daily Summary Report ({today})</b>\n"
                f"✅ Sent Today: <b>{db.get_int('today_sent')}</b>\n"
                f"❌ Failed Today: <b>{db.get_int('today_failed')}</b>\n"
                f"📩 DMs Received: <b>{db.get_int('today_dms')}</b>\n"
                f"🎯 Keyword Hits: <b>{db.get_int('today_kw_hits')}</b>\n"
                f"🏆 Top Group: <b>{html.escape(top_str)}</b>"
            )
            await notify_owner(report)


# ============================================================
# INCOMING USER ACCOUNT LISTENERS (DM ALERTS, AFK, KEYWORDS)
# ============================================================
@user_client.on(events.NewMessage(incoming=True))
async def on_user_incoming(event):
    # 1. PRIVATE DM -> Alert + AFK Auto-Reply
    if event.is_private:
        sender = await event.get_sender()
        if not isinstance(sender, User) or sender.bot or sender.is_self or sender.id in (OWNER_ID, 777000):
            return

        db.record_dm()
        name_parts = [sender.first_name or "", sender.last_name or ""]
        full_name = " ".join(p for p in name_parts if p).strip() or "Unknown"
        username = f"@{sender.username}" if sender.username else "No username"
        msg_text = event.raw_text or ""
        if event.media and not msg_text:
            msg_text = f"[{type(event.media).__name__}]"
        elif event.media:
            msg_text = f"[{type(event.media).__name__}] {msg_text}"

        # AFK Auto-Reply
        if db.get_bool("afk_enabled") and db.can_send_afk(sender.id) and not db.is_ignored_dm(sender.id):
            afk_msg = parse_spintax(db.get("afk_message"))
            try:
                await event.reply(afk_msg)
                db.mark_afk_sent(sender.id)
                db.log("AFK", f"Auto-replied to {full_name}")
            except Exception as e:
                logger.warning("AFK reply failed: %s", e)

        # DM Mass Alert
        if db.get_bool("dm_alerts") and not db.is_ignored_dm(sender.id):
            now_str = datetime.datetime.now().strftime("%I:%M %p")
            header = "🚨🚨 <b>NEW DM ALERT!</b> 🚨🚨\n" if db.get_bool("dm_mass_ping") else "<b>New DM</b>\n"
            alert_text = (
                f"{header}"
                f"From: <a href='tg://user?id={sender.id}'>{html.escape(full_name)}</a> ({html.escape(username)})\n"
                f"ID: <code>{sender.id}</code> | Time: {now_str}\n\n"
                f"<b>Message:</b>\n{html.escape(msg_text[:1500])}\n\n"
                "<i>Reply to this alert to send a DM back from your account.</i>"
            )
            buttons = [[Button.inline("🔇 Ignore User", f"dm:ignore:{sender.id}:{full_name[:18]}".encode())]]
            try:
                sent_alert = await bot_client.send_message(OWNER_ID, alert_text, parse_mode="html", buttons=buttons)
                db.map_dm_reply(sent_alert.id, sender.id)
            except Exception as e:
                logger.warning("Failed to send DM alert: %s", e)
        return

    # 2. GROUP KEYWORD WATCHER
    if db.get_bool("kw_watcher_enabled") and event.raw_text:
        kws = db.list_keywords()
        if not kws:
            return
        lower_txt = event.raw_text.lower()
        for kw in kws:
            if kw["word"] in lower_txt:
                chat = await event.get_chat()
                chat_title = getattr(chat, "title", str(event.chat_id))
                sender = await event.get_sender()
                s_name = getattr(sender, "first_name", "Someone") if sender else "Someone"
                db.record_kw_hit(kw["id"])

                # Build direct link if possible
                link = ""
                if getattr(chat, "username", None):
                    link = f"https://t.me/{chat.username}/{event.id}"
                elif isinstance(chat, Channel):
                    link = f"https://t.me/c/{chat.id}/{event.id}"

                link_line = f"\n<a href='{link}'>Open Message</a>" if link else ""
                await notify_owner(
                    f"🎯 <b>Keyword Hit:</b> <code>{html.escape(kw['word'])}</code>\n"
                    f"Group: <b>{html.escape(chat_title)}</b> | By: {html.escape(s_name)}\n\n"
                    f"{html.escape(event.raw_text[:500])}{link_line}"
                )

                if kw["auto_reply"]:
                    try:
                        await event.reply(parse_spintax(kw["auto_reply"]))
                        db.log("KW_AR", f"Auto-replied for '{kw['word']}' in {chat_title}")
                    except Exception as e:
                        logger.warning("KW auto-reply failed: %s", e)
                break


# ============================================================
# CONTROL BOT HANDLERS (OWNER LOCKED)
# ============================================================
def is_owner(event) -> bool:
    return event.sender_id == OWNER_ID


@bot_client.on(events.NewMessage(pattern=r"^/(start|menu)$"))
async def handle_start(event):
    if not is_owner(event):
        return
    global pending_state
    pending_state = None
    await event.respond(main_menu_text(), parse_mode="html", buttons=main_menu_buttons())


@bot_client.on(events.NewMessage(pattern=r"^/cancel$"))
async def handle_cancel(event):
    if not is_owner(event):
        return
    global pending_state
    pending_state = None
    await event.respond("Action cancelled.", buttons=main_menu_buttons())


@bot_client.on(events.CallbackQuery)
async def handle_callback(event):
    if not is_owner(event):
        await event.answer("Unauthorized.", alert=True)
        return

    global pending_state, pending_target_id
    data = event.data.decode("utf-8")

    # HOME / CONTROL
    if data == "cmd:home":
        pending_state = None
        await event.edit(main_menu_text(), parse_mode="html", buttons=main_menu_buttons())
        return

    if data == "cmd:start":
        camp_id = db.get_int("active_campaign_id", 1)
        if not db.list_groups(only_enabled=True):
            await event.answer("Select at least 1 group first!", alert=True)
            return
        if not db.list_messages(campaign_id=camp_id, only_enabled=True):
            await event.answer("Add at least 1 active message in this campaign!", alert=True)
            return
        db.set("running", "1")
        db.log("STATE", "Auto-poster STARTED.")
        wake_event.set()
        await event.answer("Auto-poster started!")
        await event.edit(main_menu_text(), parse_mode="html", buttons=main_menu_buttons())
        return

    if data == "cmd:stop":
        db.set("running", "0")
        db.set("next_send_time", "0")
        db.set("cycle_start_time", "0")
        db.log("STATE", "Auto-poster PAUSED.")
        wake_event.set()
        await event.answer("Auto-poster paused.")
        await event.edit(main_menu_text(), parse_mode="html", buttons=main_menu_buttons())
        return

    if data == "cmd:send_now":
        await event.answer("Starting animated test send...")
        status_msg = await bot_client.send_message(OWNER_ID, "⠋ <b>Preparing test send...</b>", parse_mode="html")

        async def _cb(txt):
            try:
                await status_msg.edit(txt, parse_mode="html")
            except Exception:
                pass

        res = await run_one_cycle(manual=True, progress_cb=_cb)
        await status_msg.edit(f"✅ <b>Test Result:</b> {html.escape(res)}", parse_mode="html")
        await event.edit(main_menu_text(), parse_mode="html", buttons=main_menu_buttons())
        return

    if data == "cmd:logs":
        rows = db.get_logs(15)
        if not rows:
            txt = "📜 <b>Recent Logs</b>\nNo logs yet."
        else:
            lines = [
                f"<code>{datetime.datetime.fromtimestamp(r['created_at']).strftime('%H:%M:%S')}</code> [{r['level']}] {html.escape(r['message'])}"
                for r in rows
            ]
            txt = "📜 <b>Recent Logs</b>\n" + "\n".join(lines)
        await event.edit(txt, parse_mode="html", buttons=[[Button.inline("⬅️ Back", b"cmd:home")]])
        return

    if data == "cmd:backup":
        await event.answer("Sending database backup...")
        try:
            await bot_client.send_file(
                OWNER_ID,
                file=str(DB_PATH),
                caption=f"💾 Backup ({datetime.datetime.now().strftime('%Y-%m-%d %H:%M')})",
            )
        except Exception as e:
            await bot_client.send_message(OWNER_ID, f"Backup failed: {e}")
        return

    if data == "cmd:restore":
        pending_state = "restore_db"
        await event.respond("Send your backup <code>.db</code> file to restore.\nSend /cancel to cancel.", parse_mode="html")
        await event.answer()
        return

    # GROUPS
    if data.startswith("grp:page:"):
        txt, btns = groups_menu(int(data.split(":")[2]))
        await event.edit(txt, parse_mode="html", buttons=btns)
        return

    if data.startswith("grp:toggle:"):
        _, _, cid_s, page_s = data.split(":")
        cid, page = int(cid_s), int(page_s)
        res = db.toggle_group(cid)
        if res == 0:
            row = db.get_group(cid)
            if row and row["can_send"] == 0:
                await event.answer("Cannot send messages in this group (locked).", alert=True)
        txt, btns = groups_menu(page)
        await event.edit(txt, parse_mode="html", buttons=btns)
        return

    if data.startswith("grp:timer:"):
        _, _, cid_s, page_s = data.split(":")
        pending_state = "grp_custom_timer"
        pending_target_id = int(cid_s)
        g = db.get_group(pending_target_id)
        await event.respond(
            f"Send custom minimum interval in <b>minutes</b> for <b>{html.escape(g['title'])}</b>.\n"
            "Send <code>0</code> to use the global timer.\nSend /cancel to cancel.",
            parse_mode="html",
        )
        await event.answer()
        return

    if data == "grp:sync":
        await event.answer("Syncing groups...")
        status_msg = await bot_client.send_message(OWNER_ID, "⠋ <b>Starting group scan...</b>", parse_mode="html")
        total, allowed = await sync_groups_animated(status_msg)
        await status_msg.edit(f"✅ Synced <b>{total}</b> groups (<b>{allowed}</b> allowed)!", parse_mode="html")
        txt, btns = groups_menu(0)
        await event.edit(txt, parse_mode="html", buttons=btns)
        return

    if data.startswith("grp:all:"):
        db.set_all_groups(int(data.split(":")[2]))
        txt, btns = groups_menu(0)
        await event.edit(txt, parse_mode="html", buttons=btns)
        return

    if data == "grp:add":
        pending_state = "add_group"
        await event.respond("Send group <b>@username</b> or numeric <b>chat ID</b>.\nSend /cancel to cancel.", parse_mode="html")
        await event.answer()
        return

    # MESSAGES
    if data.startswith("msg:page:"):
        txt, btns = messages_menu(int(data.split(":")[2]))
        await event.edit(txt, parse_mode="html", buttons=btns)
        return

    if data == "msg:add":
        pending_state = "add_msg"
        await event.respond(
            "Send your message (text, OR photo/video with caption).\n"
            "Spintax supported: <code>{Hi|Hello|Hey}</code>\nSend /cancel to cancel.",
            parse_mode="html",
        )
        await event.answer()
        return

    if data == "msg:addfwd":
        pending_state = "add_fwd"
        await event.respond(
            "Send the post link (<code>https://t.me/channel/123</code>) OR forward a message from your channel/Saved Messages here.\n"
            "This preserves custom animated emojis & formatting!\nSend /cancel to cancel.",
            parse_mode="html",
        )
        await event.answer()
        return

    if data.startswith("msg:view:"):
        mid = int(data.split(":")[2])
        row = db.get_message(mid)
        if not row:
            await event.answer("Message not found.", alert=True)
            return
        status = "ACTIVE" if row["enabled"] else "DISABLED"
        extra = f"FWD ({row['fwd_chat_id']}/{row['fwd_msg_id']})" if row["msg_type"] == "forward" else (Path(row["media_path"]).name if row["media_path"] else "None")
        txt = (
            f"<b>Message #{row['id']}</b> ({status})\n"
            f"Type: <b>{row['msg_type'].upper()}</b> | Sent: <b>{row['sent_count']}</b> | Extra: <code>{extra}</code>\n\n"
            f"{html.escape(row['text'] or '[Media / Forward]')}"
        )
        btns = [
            [
                Button.inline("Disable" if row["enabled"] else "Enable", f"msg:toggle:{mid}".encode()),
                Button.inline("🗑 Delete", f"msg:del:{mid}".encode()),
            ],
            [Button.inline("⬅️ Back", b"msg:page:0")],
        ]
        await event.edit(txt, parse_mode="html", buttons=btns)
        return

    if data.startswith("msg:toggle:"):
        mid = int(data.split(":")[2])
        db.toggle_message(mid)
        row = db.get_message(mid)
        if not row:
            return
        status = "ACTIVE" if row["enabled"] else "DISABLED"
        extra = f"FWD ({row['fwd_chat_id']}/{row['fwd_msg_id']})" if row["msg_type"] == "forward" else (Path(row["media_path"]).name if row["media_path"] else "None")
        txt = (
            f"<b>Message #{row['id']}</b> ({status})\n"
            f"Type: <b>{row['msg_type'].upper()}</b> | Sent: <b>{row['sent_count']}</b> | Extra: <code>{extra}</code>\n\n"
            f"{html.escape(row['text'] or '[Media / Forward]')}"
        )
        btns = [
            [
                Button.inline("Disable" if row["enabled"] else "Enable", f"msg:toggle:{mid}".encode()),
                Button.inline("🗑 Delete", f"msg:del:{mid}".encode()),
            ],
            [Button.inline("⬅️ Back", b"msg:page:0")],
        ]
        await event.edit(txt, parse_mode="html", buttons=btns)
        return

    if data.startswith("msg:del:"):
        mid = int(data.split(":")[2])
        db.delete_message(mid)
        await event.answer(f"Deleted #{mid}")
        txt, btns = messages_menu(0)
        await event.edit(txt, parse_mode="html", buttons=btns)
        return

    # CAMPAIGNS
    if data == "camp:menu":
        txt, btns = campaigns_menu()
        await event.edit(txt, parse_mode="html", buttons=btns)
        return

    if data.startswith("camp:sel:"):
        cid = int(data.split(":")[2])
        db.set("active_campaign_id", cid)
        db.set("seq_msg_idx", "0")
        txt, btns = campaigns_menu()
        await event.edit(txt, parse_mode="html", buttons=btns)
        return

    if data.startswith("camp:del:"):
        cid = int(data.split(":")[2])
        db.delete_campaign(cid)
        txt, btns = campaigns_menu()
        await event.edit(txt, parse_mode="html", buttons=btns)
        return

    if data == "camp:add":
        pending_state = "add_campaign"
        await event.respond("Send a name for the new campaign (example: <code>Promo B</code>).\nSend /cancel to cancel.", parse_mode="html")
        await event.answer()
        return

    # KEYWORDS
    if data == "kw:menu":
        txt, btns = keywords_menu()
        await event.edit(txt, parse_mode="html", buttons=btns)
        return

    if data == "kw:toggle":
        db.set("kw_watcher_enabled", "0" if db.get_bool("kw_watcher_enabled") else "1")
        txt, btns = keywords_menu()
        await event.edit(txt, parse_mode="html", buttons=btns)
        return

    if data == "kw:add":
        pending_state = "add_kw"
        await event.respond(
            "Send keyword to watch.\n"
            "Format: <code>keyword</code> (alert only)\n"
            "OR <code>keyword | auto reply text</code> (alert + auto-reply).\nSend /cancel to cancel.",
            parse_mode="html",
        )
        await event.answer()
        return

    if data.startswith("kw:del:"):
        db.delete_keyword(int(data.split(":")[2]))
        txt, btns = keywords_menu()
        await event.edit(txt, parse_mode="html", buttons=btns)
        return

    # SETTINGS
    if data == "set:menu":
        pending_state = None
        txt, btns = settings_menu()
        await event.edit(txt, parse_mode="html", buttons=btns)
        return

    if data.startswith("set:mode:"):
        db.set("interval_mode", data.split(":")[2])
        wake_event.set()
        txt, btns = settings_menu()
        await event.edit(txt, parse_mode="html", buttons=btns)
        return

    if data.startswith("set:order:"):
        db.set("send_order", data.split(":")[2])
        txt, btns = settings_menu()
        await event.edit(txt, parse_mode="html", buttons=btns)
        return

    if data.startswith("set:target:"):
        db.set("target_mode", data.split(":")[2])
        txt, btns = settings_menu()
        await event.edit(txt, parse_mode="html", buttons=btns)
        return

    if data.startswith("set:toggle:"):
        key = data.split(":")[2]
        db.set(key, "0" if db.get_bool(key) else "1")
        txt, btns = settings_menu()
        await event.edit(txt, parse_mode="html", buttons=btns)
        return

    if data.startswith("set:ask:"):
        which = data.split(":")[2]
        pending_state = f"set_{which}"
        prompts = {
            "fixed": "Send fixed interval in <b>minutes</b> (example: <code>3</code>).",
            "rand": "Send random range in minutes as <code>min-max</code> (example: <code>5-15</code>).",
            "gap": "Send delay between groups in <b>seconds</b> for All mode (example: <code>15</code>).",
            "cap": "Send daily send cap (example: <code>50</code>). Send <code>0</code> for unlimited.",
            "quiet": "Send quiet hours as <code>start-end</code> 24h (example: <code>23-7</code>).",
            "rephr": "Send daily report hour (0-23, example: <code>22</code>).",
        }
        await event.respond(prompts[which] + "\nSend /cancel to cancel.", parse_mode="html")
        await event.answer()
        return

    # DM & AFK
    if data == "dm:menu":
        txt, btns = dm_menu()
        await event.edit(txt, parse_mode="html", buttons=btns)
        return

    if data.startswith("dm:toggle:"):
        key = data.split(":")[2]
        db.set(key, "0" if db.get_bool(key) else "1")
        txt, btns = dm_menu()
        await event.edit(txt, parse_mode="html", buttons=btns)
        return

    if data.startswith("dm:ask:"):
        which = data.split(":")[2]
        pending_state = f"dm_{which}"
        if which == "afkmsg":
            await event.respond("Send your AFK auto-reply message (Spintax supported).\nSend /cancel to cancel.")
        else:
            await event.respond("Send AFK cooldown in <b>hours</b> per user (example: <code>6</code>).\nSend /cancel to cancel.", parse_mode="html")
        await event.answer()
        return

    if data.startswith("dm:ignore:"):
        parts = data.split(":", 3)
        db.add_ignored_dm(int(parts[2]), parts[3] if len(parts) > 3 else parts[2])
        await event.answer("Ignored user from DM alerts.", alert=True)
        return

    if data == "dm:ignored":
        rows = db.list_ignored_dm()
        if not rows:
            await event.edit("<b>Ignored Users</b>\nNone.", parse_mode="html", buttons=[[Button.inline("⬅️ Back", b"dm:menu")]])
            return
        btns = [[Button.inline(f"Unignore {r['name']} ({r['user_id']})", f"dm:unignore:{r['user_id']}".encode())] for r in rows]
        btns.append([Button.inline("⬅️ Back", b"dm:menu")])
        await event.edit("<b>Ignored Users</b>\nTap to unignore:", parse_mode="html", buttons=btns)
        return

    if data.startswith("dm:unignore:"):
        db.remove_ignored_dm(int(data.split(":")[2]))
        txt, btns = dm_menu()
        await event.edit(txt, parse_mode="html", buttons=btns)
        return


@bot_client.on(events.NewMessage(incoming=True))
async def handle_owner_inputs(event):
    if not is_owner(event):
        return
    if event.raw_text and event.raw_text.startswith("/"):
        return

    global pending_state, pending_target_id
    raw = (event.raw_text or "").strip()

    # 1. Quick Reply to DM alert
    if event.is_reply and not pending_state:
        target_uid = db.get_dm_target(event.reply_to_msg_id)
        if target_uid:
            try:
                if event.media:
                    tmp = await event.download_media(file=str(MEDIA_DIR))
                    await user_client.send_file(target_uid, file=tmp, caption=event.raw_text or None)
                    Path(tmp).unlink(missing_ok=True)
                else:
                    await user_client.send_message(target_uid, event.raw_text)
                await event.reply(f"✅ Sent from your account to <code>{target_uid}</code>.", parse_mode="html")
                return
            except Exception as e:
                await event.reply(f"Failed: {e}")
                return

    if not pending_state:
        return

    # 2. Restore DB
    if pending_state == "restore_db":
        if event.document and event.document.attributes:
            tmp_path = BASE_DIR / "restore_tmp.db"
            await event.download_media(file=str(tmp_path))
            try:
                db.conn.close()
                shutil.move(str(tmp_path), str(DB_PATH))
                db.conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
                db.conn.row_factory = sqlite3.Row
                pending_state = None
                await event.respond("✅ Database restored successfully!", buttons=main_menu_buttons())
            except Exception as e:
                await event.respond(f"Restore failed: {e}")
            return
        await event.respond("Please send a valid .db file or /cancel.")
        return

    # 3. Add Text/Media Message
    if pending_state == "add_msg":
        media_path = await event.download_media(file=str(MEDIA_DIR)) if event.media else ""
        if not raw and not media_path:
            await event.respond("Empty message ignored. Try again or /cancel.")
            return
        camp_id = db.get_int("active_campaign_id", 1)
        mid = db.add_message(raw, media_path, campaign_id=camp_id, msg_type="normal")
        pending_state = None
        await event.respond(f"✅ Saved <b>Message #{mid}</b>!", parse_mode="html", buttons=messages_menu(0)[1])
        return

    # 4. Add Forward Post
    if pending_state == "add_fwd":
        camp_id = db.get_int("active_campaign_id", 1)
        # Check t.me link
        m = re.search(r"t\.me/(?:c/)?([\w\d_]+)/(\d+)", raw)
        if m:
            peer_raw, msg_num = m.group(1), int(m.group(2))
            try:
                peer = int(f"-100{peer_raw}") if peer_raw.isdigit() else peer_raw
                entity = await user_client.get_entity(peer)
                fetched = await user_client.get_messages(entity, ids=msg_num)
                if not fetched:
                    await event.respond("Message not found. Make sure your account can access that channel.")
                    return
                preview = (fetched.raw_text or "Forwarded Post")[:80]
                mid = db.add_message(preview, campaign_id=camp_id, msg_type="forward", fwd_chat_id=entity.id, fwd_msg_id=msg_num)
                pending_state = None
                await event.respond(f"✅ Saved <b>Forward Post #{mid}</b>!", parse_mode="html", buttons=messages_menu(0)[1])
                return
            except Exception as e:
                await event.respond(f"Failed to fetch post link: {e}")
                return
        # Check forwarded message header
        if event.fwd_from and event.fwd_from.from_id and event.fwd_from.channel_post:
            try:
                fwd_chat_id = event.fwd_from.from_id.channel_id
                fwd_msg_id = event.fwd_from.channel_post
                preview = (raw or "Forwarded Post")[:80]
                mid = db.add_message(preview, campaign_id=camp_id, msg_type="forward", fwd_chat_id=int(f"-100{fwd_chat_id}"), fwd_msg_id=fwd_msg_id)
                pending_state = None
                await event.respond(f"✅ Saved <b>Forward Post #{mid}</b>!", parse_mode="html", buttons=messages_menu(0)[1])
                return
            except Exception as e:
                await event.respond(f"Could not save forward: {e}")
                return
        await event.respond("Send a valid <code>https://t.me/...</code> post link or forward from a public channel. (/cancel to cancel)", parse_mode="html")
        return

    # 5. Add Group manually
    if pending_state == "add_group":
        try:
            target = int(raw) if re.fullmatch(r"-?\d+", raw) else raw
            entity = await user_client.get_entity(target)
            can_send = 1 if check_can_send(entity) else 0
            title = getattr(entity, "title", raw)
            chat_id = int(f"-100{entity.id}") if isinstance(entity, Channel) else -abs(entity.id) if isinstance(entity, Chat) else entity.id
            db.upsert_group(chat_id, title, getattr(entity, "username", "") or "", can_send, 0)
            if can_send:
                db.conn.execute("UPDATE groups SET enabled = 1 WHERE chat_id = ?", (chat_id,))
                db.conn.commit()
            pending_state = None
            await event.respond(f"✅ Added <b>{html.escape(title)}</b>.", parse_mode="html", buttons=groups_menu(0)[1])
        except Exception as e:
            await event.respond(f"Error: {e}\nTry again or /cancel.")
        return

    # 6. Per-group custom timer
    if pending_state == "grp_custom_timer":
        if raw.isdigit():
            db.set_group_custom_interval(pending_target_id, int(raw))
            pending_state = None
            txt, btns = groups_menu(0)
            await event.respond(txt, parse_mode="html", buttons=btns)
        else:
            await event.respond("Enter minutes as a number (0 = global timer).")
        return

    # 7. Add Campaign
    if pending_state == "add_campaign":
        cid = db.add_campaign(raw)
        if cid:
            db.set("active_campaign_id", cid)
            pending_state = None
            txt, btns = campaigns_menu()
            await event.respond(f"✅ Created campaign <b>{html.escape(raw)}</b>!\n\n" + txt, parse_mode="html", buttons=btns)
        else:
            await event.respond("Campaign name already exists or is invalid.")
        return

    # 8. Add Keyword
    if pending_state == "add_kw":
        parts = [p.strip() for p in raw.split("|", 1)]
        word = parts[0]
        ar = parts[1] if len(parts) > 1 else ""
        if word and db.add_keyword(word, ar):
            pending_state = None
            txt, btns = keywords_menu()
            await event.respond(txt, parse_mode="html", buttons=btns)
        else:
            await event.respond("Invalid or duplicate keyword.")
        return

    # 9. Settings & DM Inputs
    if pending_state == "set_fixed" and raw.isdigit() and int(raw) >= 1:
        db.set("fixed_minutes", int(raw))
        db.set("interval_mode", "fixed")
        wake_event.set()
        pending_state = None
        txt, btns = settings_menu()
        await event.respond(txt, parse_mode="html", buttons=btns)
        return

    if pending_state == "set_rand":
        m = re.fullmatch(r"(\d+)\s*[-–]\s*(\d+)", raw)
        if m and 1 <= int(m.group(1)) <= int(m.group(2)):
            db.set("rand_min_minutes", int(m.group(1)))
            db.set("rand_max_minutes", int(m.group(2)))
            db.set("interval_mode", "random")
            wake_event.set()
            pending_state = None
            txt, btns = settings_menu()
            await event.respond(txt, parse_mode="html", buttons=btns)
            return
        await event.respond("Use format min-max (example: 5-15).")
        return

    if pending_state == "set_gap" and raw.isdigit() and int(raw) >= 2:
        db.set("group_gap_seconds", int(raw))
        pending_state = None
        txt, btns = settings_menu()
        await event.respond(txt, parse_mode="html", buttons=btns)
        return

    if pending_state == "set_cap" and raw.isdigit():
        db.set("daily_cap", int(raw))
        pending_state = None
        txt, btns = settings_menu()
        await event.respond(txt, parse_mode="html", buttons=btns)
        return

    if pending_state == "set_quiet":
        m = re.fullmatch(r"(\d{1,2})\s*[-–]\s*(\d{1,2})", raw)
        if m and 0 <= int(m.group(1)) <= 23 and 0 <= int(m.group(2)) <= 23:
            db.set("quiet_start_hour", int(m.group(1)))
            db.set("quiet_end_hour", int(m.group(2)))
            db.set("quiet_hours_enabled", "1")
            pending_state = None
            txt, btns = settings_menu()
            await event.respond(txt, parse_mode="html", buttons=btns)
            return
        await event.respond("Use 24h format start-end (example: 23-7).")
        return

    if pending_state == "set_rephr" and raw.isdigit() and 0 <= int(raw) <= 23:
        db.set("daily_report_hour", int(raw))
        pending_state = None
        txt, btns = settings_menu()
        await event.respond(txt, parse_mode="html", buttons=btns)
        return

    if pending_state == "dm_afkmsg":
        db.set("afk_message", raw)
        pending_state = None
        txt, btns = dm_menu()
        await event.respond(txt, parse_mode="html", buttons=btns)
        return

    if pending_state == "dm_afkcd" and raw.isdigit() and int(raw) >= 1:
        db.set("afk_cooldown_hours", int(raw))
        pending_state = None
        txt, btns = dm_menu()
        await event.respond(txt, parse_mode="html", buttons=btns)
        return


# ============================================================
# MAIN ENTRYPOINT
# ============================================================
async def main():
    logger.info("Starting User Account client...")
    await user_client.start()
    me = await user_client.get_me()
    logger.info("USER online: %s (@%s)", me.first_name, me.username or "no_username")

    logger.info("Starting Control Bot client...")
    await bot_client.start(bot_token=BOT_TOKEN)
    bot_me = await bot_client.get_me()
    logger.info("CONTROL BOT online: @%s", bot_me.username)

    await notify_owner(
        f"⚡ <b>Auto-Poster Pro Online!</b>\n"
        f"User Account: <b>{html.escape(me.first_name or '')}</b>\n"
        "Send /menu anytime to open the animated control panel.",
        buttons=main_menu_buttons(),
    )

    t1 = asyncio.create_task(scheduler_loop())
    t2 = asyncio.create_task(daily_report_loop())
    try:
        await asyncio.gather(
            user_client.run_until_disconnected(),
            bot_client.run_until_disconnected(),
        )
    finally:
        t1.cancel()
        t2.cancel()


if __name__ == "__main__":
    asyncio.run(main())
