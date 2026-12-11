import os
import asyncio
import argparse
import fcntl
import logging
import logging.handlers
import re
import shutil
import sys
import tempfile
import time
from html import escape
from pathlib import Path
from typing import Dict, List, NamedTuple, Optional, Set, Tuple

import usps_api  # USPS Tracking API v3 (OAuth2) — optional; enabled via .env
import ship24  # Ship24 per-call fallback — optional AND paid; enabled via .env

# Load .env early (done inside config.py, which also holds every
# env-driven constant) and re-import the names here so the rest of
# main.py keeps referencing them unqualified, exactly as before.
import config  # noqa: E402  (must precede anything that reads config)
import botstate  # noqa: E402  (single owner of the live Bot handle)
from config import (  # noqa: E402,F401  (re-exports keep tests/call sites unchanged)
    ACCEPTED_MINTS, BOT_USDC_ADDRESS, DATA_FILE, FREE_INTL_LIMIT,
    FREE_PACKAGE_LIMIT, HTTP_TIMEOUT, INIT_DATA_MAX_AGE,
    LOST_AFTER_DAYS,
    MINI_APP_HOST, MINI_APP_PORT, MINI_APP_URL, MODEL_NAME, OWNER_CHAT_IDS,
    PAYMENT_EXPIRY_SECONDS, PRO_INTL_LIMIT, PRO_PACKAGE_LIMIT,
    PRO_PRICE_USD, PRO_USERS_FILE,
    REFRESH_CONCURRENCY, REFRESH_LIMITS_FILE,
    REGISTER_RETRY_INTERVAL, RETENTION_DAYS, SHARE_LINK_TTL_DAYS, SOL_POLL_SECONDS,
    SOLANA_RPC_URL,
    SUBSCRIPTION_DAYS, UNLIMITED, USDC_MINT, USPS_API_PASSWORD,
    USPS_API_USERID, USPS_AUTH_BACKOFF, USPS_BROWSER_ONDEMAND,
    USPS_BROWSER_TRACK, USPS_WEBTOOLS_URL, USDT_MINT, WEBAPP_DIR,
    track17_api_key,
)
# Mutable runtime config state lives in config.py; main.py rebinds its own
# copies via `global` assignments (same names, same behavior as before).
from config import _bot_token  # noqa: E402,F401

from aiohttp import web
from aiogram import Bot, Dispatcher, Router, F
from aiogram.types import (
    Message,
    CallbackQuery,
    ForceReply,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    BotCommand,
    BotCommandScopeChat,
    MenuButtonDefault,
    WebAppInfo,
)
from aiogram.filters import Command
from aiogram.enums import ParseMode, ChatType

# Disk persistence + encryption now live in storage.py (Session 2 of
# EXTRACTION_PLAN.md). Names are re-imported here so every call site and
# test keeps addressing main.<name> exactly as before.
import storage  # noqa: E402
from storage import (  # noqa: E402,F401  (re-exports; see storage.py docstring)
    CONFIRM_TTL, _ENCRYPTION_AVAILABLE, _register_blocked_until,
    _registration_on_cooldown, _read_protected, _write_protected, drop_confirmation, format_ts,
    get_confirmation, now_iso, pending_confirmations, prune_confirmations,
    store_confirmation, time_since, track_sessions, _trim_sentence,
)

# Thin wrappers: storage functions take their target file as an argument,
# but every caller here (and the tests) uses the bare names together with
# main.DATA_FILE / main.REG_COOLDOWN_FILE — so the paths stay main-owned.
REG_COOLDOWN_FILE = Path("register_cooldown.json")


def load_data():
    storage.load_data(DATA_FILE)


def save_data():
    storage.save_data(DATA_FILE)


def load_cooldown():
    storage.load_cooldown(REG_COOLDOWN_FILE)


def load_share_links():
    # Share links survive a restart: the sidecar is read here, once.
    share_links.load()


def save_cooldown():
    storage.save_cooldown(REG_COOLDOWN_FILE)


# ──────────────────────────────────────────────
# Logging — console + rotating file
# ──────────────────────────────────────────────
LOG_FILE = Path("tracker.log")

_SECRET_RE = re.compile(
    r"(?<![A-Za-z0-9_-])"
    r"((?:api[-_]?key|apikey|access[-_]?token|token|key|secret|password)=)"
    r"[^&\s\"']+", re.IGNORECASE)
# Capability URLs: /share/<token> and /pay/<invoice-id> hand over their page to
# whoever holds the path. They must travel in a USER's chat — that is how the link
# reaches them — but never in tracker.log, where aiohttp's access log writes every
# request path through the root logger (measured: aiohttp.access lines are in
# tracker.log). Without this, the first share-link click would write the bearer
# token to disk.
_PATH_SECRET_RE = re.compile(r"(/(?:share|pay|webhook/17track)/)([A-Za-z0-9_-]{4,})")
# The pre-Bot operator-alert path (botstate.notify_admins before set_bot() exists)
# posts to https://api.telegram.org/bot<TOKEN>/sendMessage with plain httpx, and
# httpx logs every request line at INFO — the same path-embedded-secret leak the
# capability URLs above guard against, except this one is the bot's master
# credential (audit 2026-10-04).
_BOT_TOKEN_RE = re.compile(r"/bot(\d+:[A-Za-z0-9_-]{20,})")


def _redact_text(text: str) -> str:
    text = _SECRET_RE.sub(r"\1<redacted>", text)
    text = _PATH_SECRET_RE.sub(r"\1<redacted>", text)
    return _BOT_TOKEN_RE.sub(r"/bot<redacted>", text)


class _SecretRedactor(logging.Filter):
    """Scrub URL-embedded secrets from every record before it reaches disk.

    httpx logs full request URLs at INFO, and providers like Helius carry the
    API key as a query parameter — without this filter, every 10-second RPC
    poll wrote the key into tracker.log (585 lines in the first hours).
    Redacting here keeps the useful request log while making sure a secret can
    never reach the disk, whatever future provider embeds one: the parameter
    name is the defence, so every spelling a provider might use is matched, not
    just the api-key= that was measured.
    """

    def filter(self, record):
        try:
            msg = record.getMessage()
        except Exception:
            return True
        red = _redact_text(msg)
        if red != msg:
            record.msg = red
            record.args = None
        return True


class _RedactingFormatter(logging.Formatter):
    """Redact the final rendered text — tracebacks included.

    A Filter runs before Handler.emit renders exc_info, so a secret inside an
    exception's own text (an httpx error quoting the request URL) sailed past the
    filter into tracker.log. Redacting in the formatter closes that: by then the
    message and the traceback are both final text.
    """

    def format(self, record):
        return _redact_text(super().format(record))

    def formatException(self, ei):
        return _redact_text(super().formatException(ei))


def _chmod_logs_0600() -> None:
    """Privacy: the log masks chat IDs and tracking numbers — keep it
    owner-only, including every rotation-shifted copy."""
    for _p in (LOG_FILE, f"{LOG_FILE}.1", f"{LOG_FILE}.2", f"{LOG_FILE}.3"):
        try:
            os.chmod(_p, 0o600)
        except OSError:
            pass


class _OwnerOnlyRotatingHandler(logging.handlers.RotatingFileHandler):
    """Rollover recreates the log file with the process umask (0644 here), and
    the startup chmod never runs again — within a day of rotation all four
    tracker.log* were world-readable (2026-10-04 audit). Re-assert owner-only
    after every rollover."""

    def doRollover(self):
        super().doRollover()
        _chmod_logs_0600()


def setup_logging():
    """Idempotent console + rotating-file logging setup."""
    root = logging.getLogger()
    if root.handlers:
        return
    fmt = _RedactingFormatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    sh.addFilter(_SecretRedactor())
    root.addHandler(sh)
    try:
        fh = _OwnerOnlyRotatingHandler(
            LOG_FILE, maxBytes=1_000_000, backupCount=3, encoding="utf-8"
        )
        fh.setFormatter(fmt)
        fh.addFilter(_SecretRedactor())
        root.addHandler(fh)
        _chmod_logs_0600()
    except OSError as e:
        root.warning("Could not create log file %s: %s", LOG_FILE, e)
    root.setLevel(logging.INFO)


logger = logging.getLogger("tracker")


# ──────────────────────────────────────────────
# Operational state (exposed by /status)
# ──────────────────────────────────────────────
# Lookup counters are carriers-owned, re-exported below. (Refresh timing
# state — START_TS / LAST_CYCLE_AT — lives in refresh.py since Session 7a;
# /status reads refresh.* qualified.)


# Lookup backends + carrier detection now live in carriers.py (Session 3 of
# EXTRACTION_PLAN.md). Names are re-imported here so handlers, logging code,
# and tests keep addressing main.<name> exactly as before. carriers.py
# persists cooldowns through the wrapper below (main owns REG_COOLDOWN_FILE),
# so no module needs to import main — the graph stays acyclic and this file
# also runs as a script (__main__).
import carriers  # noqa: E402
from carriers import (  # noqa: E402,F401  (re-exports; see carriers.py docstring)
    CARRIER_NAMES, CARRIER_URL_TEMPLATES, LOOKUP_FAIL, LOOKUP_OK,
    TRACK17_BASE_URL, USER_AGENTS, RateLimiter, _17track_headers,
    _already_registered, _browser_allowed, _check_17track,
    _check_ontrac_direct, _check_browser, _check_usps_webtools,
    _extract_status, _map_17track_status, _map_ship24_status, _map_usps_status, _post_17track,
    _sanitize_tracking_id, _usps_auth_failed_until, _usps_browser_sem,
    detect_carrier, fetch_track_status, http_client, random_user_agent,
    re_register_all_17track, register_17track, track17_rate_limiter,
    usps_rate_limiter,
)
carriers.configure(save_cooldown=save_cooldown)

# Formatting, parsing and message helpers now live in ui.py (Session 6 ran
# BEFORE Session 5 per the user's option-C call, so the Mini App views can
# import them directly). Re-exported here so handlers and tests keep
# addressing main.<name> exactly as before.
import ui  # noqa: E402
from ui import (  # noqa: E402,F401  (re-exports; see ui.py docstring)
    PRIVACY_PARTS, PRIVACY_TEXT, FakeMessage, _clean_tracking_id,
    _format_duration, _is_tracking_like,
    build_confirm_keyboard, build_package_keyboard, can_manage_package,
    extract_recipient_name, get_chat_id, is_admin, package_card, parse_track_args,
    privacy_parts, safe_edit_text, send_ephemeral, sort_packages, status_badge,
)

# Everyday package card = the redesigned tracking card (screens.py, screen 1),
# used at the send sites below via _screens.live_*; it falls back to the classic
# card if a render ever fails. ui.package_card itself is unchanged.
import screens as _screens  # noqa: E402


# Refresh plumbing now lives in refresh.py (Session 7a). Timing state, the
# adaptive-cadence table and the per-package due map live there too; /status
# reads refresh.* qualified. The LOOKUP_* counters stay carriers-owned,
# re-exported above.
import refresh  # noqa: E402
import shop  # noqa: E402  (P88: 597.works shipped-order tracking)
from refresh import (  # noqa: E402,F401  (re-exports; see refresh.py docstring)
    ALERT_STATUSES, _apply_lookup, _log_17track_quota,
    _refresh_browser_batch,
    _register_and_fetch, background_updater,
)
refresh.configure(save_data=save_data)

# Public share links (share_links.py): its own encrypted sidecar of disposable
# bearer tokens, loaded once at startup (see load_share_links).
import share_links  # noqa: E402


# ──────────────────────────────────────────────
# Handlers
# ──────────────────────────────────────────────
router = Router()
bot: Optional[Bot] = None


# ──────────────────────────────────────────────
# Chat-side tidy-up: the message the bot ran on does not stay in history
# ──────────────────────────────────────────────
# The bot's own messages that carry package data are ephemeral (ui.send_ephemeral),
# but the user's side was not: a /track line, a pasted number or a label photo sat
# in chat history forever — and chat history is the one store we don't control,
# group history especially. So a message is deleted once it has been recognized and
# run: a bot command, a photo, or any text carrying a tracking number (a pasted
# number is precisely what /forget's reasoning says must not linger).
#
# Three deliberate exclusions. Ordinary chat in a group is left alone — this deletes
# what the bot acted on, not the conversation. A message the bot did NOT act on
# (a usage reply, an unreadable photo, an unknown command) stays, so the user can
# read what they sent and fix it rather than wonder where it went — handlers mark
# those with keep_input(). And a run that raised also leaves the message.
# The ☰ menu: (command, description) — ONE source of truth. Three things read it:
# the global menu (built from it in main()), the operator's menu (/ping added ON
# TOP of it — a chat-scoped menu REPLACES the default one, Telegram does not merge
# scopes, so the first version registered only /ping and the operator's menu lost
# the other thirteen commands), and the tidy middleware's MENU_COMMANDS below.
MENU_ITEMS = (
    ("track", "Add packages"),
    ("list", "Show all packages"),
    ("info", "One package's card"),
    ("name", "Rename a package"),
    ("mute", "Mute or unmute a package"),
    ("remove", "Remove a package"),
    ("forget", "Remove a package without its number"),
    ("purge", "Remove delivered packages"),
    ("clear", "Remove all packages"),
    ("settings", "Notification settings"),
    ("status", "Bot health & stats"),
    ("privacy", "Privacy & data policy"),
    ("cancel", "Cancel a pending action"),
    ("help", "Help & examples"),
)
MENU_COMMANDS = frozenset(
    [name for name, _ in MENU_ITEMS]
    # Handler aliases that share a command but have no menu row of their own,
    # plus /start (handled, deliberately absent from the menu) and /ping
    # (operator-only, layered onto the operator's menu).
    + ["start", "add", "packages", "rename", "unmute", "ping"])

_KEEP_INPUT_MAX = 500
_keep_input: Set[Tuple[int, int]] = set()

# The backup watchdog: hours after which the newest archive counts as stale, and
# the directory it watches (run.sh and the launchd job both write here).
_BACKUP_STALE_HOURS = 48
_BACKUP_DIR = Path.home() / "Backups" / "packey"


async def check_backup_staleness() -> None:
    """The backup watchdog: the backup script alerts when a run FAILS, but nothing
    alerts when the job never RUNS (the Mac asleep through every scheduled
    window). Stale hours — or no archive at all — means 'not being backed up'.
    Called at startup; see _BACKUP_STALE_HOURS for the threshold."""
    stale = _backup_stale_hours(_BACKUP_DIR)
    if stale is None:
        await botstate.notify_admins(
            "⚠️ No backup archive was found in ~/Backups/packey — the backup job "
            "has never produced one, or the directory moved. Run "
            "./scripts/backup_state.sh to take a snapshot.", key="backup-stale")
    elif stale > _BACKUP_STALE_HOURS:
        await botstate.notify_admins(
            f"⚠️ The newest backup archive is {stale:.0f} h old — the scheduled "
            "backup job may not be running (asleep through every window?). Run "
            "./scripts/backup_state.sh manually or check backup.log.",
            key="backup-stale")


def _backup_stale_hours(backup_dir: Path) -> Optional[float]:
    """Hours since the newest backup archive, or None when there is none — both
    mean 'this machine is not being backed up right now'."""
    try:
        archives = list(backup_dir.glob("*.tar.enc"))
    except OSError:
        return None
    if not archives:
        return None
    newest = max(a.stat().st_mtime for a in archives)
    return (time.time() - newest) / 3600.0


def keep_input(message: Message) -> None:
    """Mark a message as 'not acted on': the tidy middleware must leave it in place."""
    _keep_input.add((message.chat.id, message.message_id))
    if len(_keep_input) > _KEEP_INPUT_MAX:
        # Crude bound; the current message is re-added so it is never the victim.
        _keep_input.clear()
        _keep_input.add((message.chat.id, message.message_id))


def _is_bot_input(message: Message) -> bool:
    """True for the messages this bot is expected to act on."""
    if message.photo:
        return True          # handlers keep_input() when they cannot read one
    text = (message.text or "").strip()
    if not text:
        return False
    if text.startswith("/"):
        # Only OUR commands count: an unknown /word is not one of ours, and
        # /cmd@otherbot is aimed at another bot — both stay in the chat.
        first = text.split()[0] if text.split() else ""
        cmd = first[1:].split("@", 1)[0].lower()
        return cmd in MENU_COMMANDS
    return bool(parse_track_args(text, has_command=False)[0])


@router.message.outer_middleware()
async def tidy_user_message(handler, event: Message, data):
    """Run the handler first, then clear the message it acted on."""
    result = await handler(event, data)
    if _is_bot_input(event) and (event.chat.id, event.message_id) not in _keep_input:
        try:
            await event.delete()
        except Exception as e:
            # A group needs the "delete messages" right for this, and Telegram
            # refuses messages that are already too old — neither may break the
            # command the user actually asked for.
            logger.debug("Could not delete the handled message: %s", type(e).__name__)
    return result


_recent_starts: Dict[Tuple[int, int], float] = {}
_start_last_response: Dict[int, float] = {}
START_THROTTLE_SECONDS = 60  # max one /start greeting per chat per minute


def _start_seen(chat_id: int, message_id: int) -> bool:
    """True if this exact /start message was already answered. Telegram can
    redeliver an update (e.g. the bot restarted before acknowledging it),
    which made /start greet twice; this guards against that."""
    now = time.monotonic()
    for key, ts in list(_recent_starts.items()):
        if now - ts > 600:
            _recent_starts.pop(key, None)
    key = (chat_id, message_id)
    if key in _recent_starts:
        return True
    _recent_starts[key] = now
    return False


# /start is deliberately silent: the button does the talking.

@router.message(Command("start"))
async def start_handler(message: Message):
    chat_id = get_chat_id(message)
    # No username: a handle names a person, and the log is the one file that is
    # never meant to hold one. The masked chat tag is enough to follow a story.
    logger.info("START cmd from chat=%s msg_id=%s",
                storage.mask_chat(chat_id), message.message_id)
    if _start_seen(chat_id, message.message_id):
        logger.info("START duplicate suppressed (chat=%s msg_id=%s) — deleting",
                    storage.mask_chat(chat_id), message.message_id)
        try:
            await message.delete()
        except Exception as e:
            logger.debug("Could not delete duplicate /start: %s", e)
        return  # duplicate delivery — already greeted once
    # Time-based throttle: Telegram's iOS client can auto-send /start twice
    # (two distinct messages, milliseconds apart) when the bot is opened.
    # Record BEFORE the await so a concurrent duplicate can't slip through.
    now = time.monotonic()
    # Same self-prune as _recent_starts above, for the same reason: this table
    # is keyed by chat and nothing ever removed a key, so it grew for the life
    # of the process. An entry older than the throttle window is
    # indistinguishable from "never greeted" (the check below only ever reads
    # `now - last` against START_THROTTLE_SECONDS), so dropping it cannot change
    # whether this greeting is sent.
    for cid, ts in list(_start_last_response.items()):
        if now - ts > START_THROTTLE_SECONDS:
            _start_last_response.pop(cid, None)
    # `last is None` means "never greeted" — NOT "greeted at clock zero". Using
    # 0.0 as the default made a fresh chat look like a duplicate whenever the
    # monotonic clock happens to be small (e.g. right after boot), and the
    # greeting was then deleted as spam.
    last = _start_last_response.get(chat_id)
    if last is not None and now - last < START_THROTTLE_SECONDS:
        logger.warning("START throttled: chat=%s sent duplicate after %.0fs — deleting",
                       storage.mask_chat(chat_id), now - last)
        try:
            await message.delete()
        except Exception as e:
            logger.debug("Could not delete throttled /start: %s", e)
        return
    _start_last_response[chat_id] = now
    logger.info("START processing: chat=%s (last greeting was %.0fs ago)",
                storage.mask_chat(chat_id), now - last if last is not None else -1)
    is_group = message.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP)
    # Every number here is derived from config or the cadence table — copy that
    # hardcodes a schedule drifts the moment the schedule changes.
    # Every number below is read from config at call time, so an operator who
    # edits .env cannot leave the greeting advertising the old figure. The
    # cadence values (refresh.CADENCE) are deliberately NOT quoted: "faster
    # checks" is what the pitch now says, and /help carries the schedule.
    retention_line = (
        f"• Delivered packages are forgotten after {config.RETENTION_DAYS} days; "
        f"<code>/forget</code> removes one sooner\n"
        if config.RETENTION_DAYS > 0 else
        "• Delivered packages stay until you delete them\n")
    # What SURVIVES the package, stated rather than left implied. The pitch above
    # says a number is forgotten after RETENTION_DAYS, and a reader could
    # reasonably conclude everything is — three small records outlive it, none of
    # them holding a tracking number. Built from the live values like the lines
    # above, and only when retention is actually on: with it off, "kept N days"
    # would be a lie.
    outlives_line = (
        "• A few small records outlive the package — your Pro payment records, "
        "your reserved payment address, and a record of the international "
        "packages you've registered this period (which holds those numbers, so "
        "re-adding one is free); "
        "<code>/privacy</code> lists them\n"
        if config.RETENTION_DAYS > 0 else "")
    # The price the bot actually sells, quoted per week when the term divides
    # evenly (7 days reads as "$1 per week", not "$1 per 7 days") and as days
    # otherwise. Never hardcoded: an owner who edits PRO_PRICE_USD or
    # SUBSCRIPTION_DAYS must not leave the greeting advertising the old figure.
    def _price() -> str:
        amount = f"{config.PRO_PRICE_USD:g}"
        days = config.SUBSCRIPTION_DAYS
        if days == 7:
            return f"${amount} per week"
        if days % 7 == 0 and days >= 7:
            return f"${amount} per {days // 7} weeks"
        return f"${amount} per {days} days"
    text = (
        "\U0001f4e6 <b>Packey</b> \u2014 Your packages, none of our business.\n\n"
        "Send a tracking number. I detect the carrier and ping you when the "
        "status changes. No account, no refresh buttons.\n\n"

        "<b>\U0001f512 Privacy by default</b>\n"
        "• Pings never include your tracking number, your name, or what's "
        "inside \u2014 groups included\n"
        + retention_line +
        "• Encrypted at rest (AES + HMAC) \u00b7 logs mask identifiers\n"
        + outlives_line + "\n"

        "<b>\U0001f193 FREE</b> \u2014 "
        f"{FREE_PACKAGE_LIMIT} packages \u00b7 send a photo of the barcode \u00b7 "
        "Porch Guard delivery alerts\n"

        "<b>\U0001f31f PRO</b> \u2014 "
        f"{PRO_PACKAGE_LIMIT} packages, faster checks, 3,000+ carriers, "
        "the \U0001f30d International tab for national posts "
        f"({PRO_INTL_LIMIT} international package"
        f"{'s' if PRO_INTL_LIMIT != 1 else ''}), in/out "
        f"direction, haptics &amp; themes \u2014 "
        f"{_price()}\n\n"

        "Privacy: /privacy \u00b7 Help: /help"
    )
    if is_group:
        text += (
            "\n\n\U0001f465 <b>Group mode active</b>\n"
            "\u2022 Everyone can add packages\n"
            "\u2022 Only admins (or original adder) can rename/remove\n"
            "\u2022 Only admins can use /clear"
        )
    kwargs = {}
    if MINI_APP_URL and not is_group:
        kwargs["reply_markup"] = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Open the app", web_app=WebAppInfo(url=MINI_APP_URL)),
        ]])
    await message.answer(text, parse_mode=ParseMode.HTML, **kwargs)


@router.message(Command("privacy"))
async def privacy_handler(message: Message):
    """What the bot does with package data, in the owner's own words. Kept
    honest about the limits (Telegram the platform, public blockchains) — the
    claims a user can check are pinned by tests/test_privacy.py.

    The text itself lives in ui.PRIVACY_TEXT so the Mini App's privacy sheet
    (GET /api/privacy) cannot drift away from what /privacy promises here.

    Sent as several messages: the policy is 5,131 chars and Telegram rejects
    anything over 4,096, so a single send failed outright and the user saw
    nothing at all. Every part stays persistent (it is the consent text, meant
    to be re-read minutes later) — ui.privacy_parts() keeps each one under the
    cap even after a later copy edit.
    """
    for part in PRIVACY_PARTS:
        await message.answer(part, parse_mode=ParseMode.HTML)


@router.message(Command("help"))
async def help_handler(message: Message):
    text = (
        "\U0001f4d6 <b>Help &amp; examples</b>\n"
        "<i>All commands below — <code>/start</code> for the overview, "
        "<code>/help</code> any time.</i>\n\n"
        "<b>ADD</b>\n"
        "<code>/track 9300111043900023959782</code>\n"
        "<code>/track 9300111043900023959782 Mom gift</code>\n"
        "<code>/track \"9400 1112 0620 0074 8883 50\" \"Mom's gift\"</code> (quotes work, alias: /add)\n"
        "<code>/track 9300… 9400… 1Z…</code> (several at once)\n"
        "📸 Send a label photo — the tracking number is decoded from its barcode "
        "and nothing else in the photo is read. I show you the number first, and "
        "only register it when you confirm.\n\n"
        "<b>VIEW</b>\n"
        "/list \u2013 all packages (alias: /packages)\n"
        "/info &lt;id or name&gt; \u2013 one package's card\n"
        "/status \u2013 bot health &amp; lookup stats\n"
        "/settings \u2013 choose which notifications you get\n\n"
        "<b>MANAGE</b>\n"
        "/name &lt;id&gt; New Name \u2013 rename (alias: /rename; or tap Rename and reply)\n"
        "/mute &lt;id&gt; \u2013 notifications on/off (alias: /unmute)\n"
        "/remove &lt;id&gt; \u2013 delete one (asks first)\n"
        "/forget \u2013 delete one without typing its number (asks first)\n"
        "/purge \u2013 delete delivered (asks first)\n"
        "/clear \u2013 delete all (admin only in groups)\n"
        "/cancel \u2013 drop a pending action\n\n"
        "<b>UPDATES</b>\n"
        "Automatic, paced by each package \u2014 there is no /update or /refresh.\n"
        f"In transit every {refresh.CADENCE['In Transit'][1] // 60} min (free) / "
        f"{refresh.CADENCE['In Transit'][0] // 60} min (Pro); delivered packages are never "
        "checked again. Manual refresh was removed by design: it let a busy chat "
        "burn the shared carrier quota, and checking on a package meant retyping "
        "its number into the chat.\n\n"
        "\U0001f4e6 <b>Porch Guard</b> \u2014 instant \u201cit's at your door\u201d "
        "ping on delivery, with a \u2705 ack; toggle per package on its card.\n\n"
        "<b>COLORS</b>\n"
        "\U0001f7e2 Delivered \u00b7 \U0001f7e3 Info Received \u00b7 \U0001f535 In Transit \u00b7 "
        "\U0001f7e0 Out for Delivery \u00b7 \U0001f7e1 Pickup \u00b7 \U0001f536 Attempted \u00b7 "
        "\U0001f534 Exception \u00b7 \u26aa Pending/Unavailable\n\n"
        "Carriers are auto-detected and links open the official carrier page. "
        "Some numbers show no status until the first scan — tracking starts by itself after that.\n\n"
        "\U0001f512 <b>Privacy:</b> what's collected, where it goes, how to delete it \u2014 "
        "<code>/privacy</code>"
    )
    if get_chat_id(message) in OWNER_CHAT_IDS:
        # Operator-only: this command is not in a user's menu and does nothing for
        # them, so it must not appear in the help they read either.
        text += (
            "\n\n<b>OPERATOR</b>\n"
            "/ping &lt;text&gt; \u2013 send it to every known chat now (no confirm)\n"
            "/ping \u2013 how many chats that would reach\n"
        )
    await message.answer(text, parse_mode=ParseMode.HTML)


@router.message(Command("track", "add"))
async def track_handler(message: Message):
    tracking_ids, custom_name = parse_track_args(message.text)
    if not tracking_ids:
        keep_input(message)     # nothing parsed — the user needs their own text back
        await send_ephemeral(message, 
            "Usage:\n<code>/track TRACKING_NUMBER [name]</code>\n"
            "Quotes work: <code>/track \"9400 1112 0620 0074 8883 50\" \"Mom's gift\"</code>\n"
            "Add several at once:\n<code>/track 9300… 9400… 1Z…</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    await _add_packages(message, tracking_ids, custom_name)


async def _add_packages(message: Message, tracking_ids: List[str],
                        custom_name: str = None) -> None:
    """The add pipeline, shared by /track and the screenshot path.

    Limits, the per-chat lock, registration and the cards all live here, so the
    two entry points cannot drift apart. Every branch answers the user itself.

    custom_name applies to the first package only (a /track name argument). The
    screenshot path passes the name it read from the label's ship-to block
    (ui.extract_recipient_name), or None when the label printed no readable
    name — the package then falls back to the user's own default.
    """
    chat_id = get_chat_id(message)
    if chat_id not in track_sessions:
        track_sessions[chat_id] = {}

    # Two identical IDs in one command are ONE package: dedupe (order-preserving)
    # before the limit check, or a pasted duplicate would double-count against
    # the chat's quota. The custom name stays on the first survivor.
    tracking_ids = list(dict.fromkeys(tracking_ids))

    # The check → lookup → insert sequence must be atomic per chat: the lookup
    # awaits the network, and two adds for the same chat interleaved across it
    # both pass the limit check and both insert (over the cap, and burning a
    # duplicate 17TRACK registration). Same lock the Mini App add path takes.
    async with storage.get_chat_lock(chat_id):

        # Enforce package limit before doing any work
        new_ids = [t for t in tracking_ids if t not in track_sessions[chat_id]]
        can_add, limit_err = check_package_limit(chat_id, adding=len(new_ids))
        if not can_add:
            await send_ephemeral(message, 
                "⚠️ " + escape(limit_err) + "\n\n🌟 <b>Pro</b>: "
                f"{PRO_PACKAGE_LIMIT} packages · in-transit every "
                f"{refresh.CADENCE['In Transit'][0] // 60} min · delivery day "
                f"every {refresh.CADENCE['Out for Delivery'][0] // 60} min · themes\n"
                "Open the Mini App → Upgrade.",
                parse_mode=ParseMode.HTML,
            )
            return
        # International posts spend the bot's shared 17TRACK quota, so Pro covers a
        # fixed number of them (checked before the first lookup, from the format).
        can_add, intl_err = check_intl_limit(chat_id, new_ids)
        if not can_add:
            await send_ephemeral(message, "⚠️ " + escape(intl_err), parse_mode=ParseMode.HTML)
            return

        user_id = message.from_user.id if message.from_user else None
        multi = len(tracking_ids) > 1
        await send_ephemeral(message, "Looking up carrier and live status\u2026")

        skipped = []
        for idx, tracking_id in enumerate(tracking_ids):
            if tracking_id in track_sessions[chat_id]:
                skipped.append(tracking_id)
                continue

            info, reg_result = await _register_and_fetch(
                tracking_id, is_pro=pro.is_pro(chat_id), chat_id=chat_id)

            if custom_name and idx == 0:
                info["name"] = custom_name
            else:
                info["name"] = (f"{message.from_user.first_name}'s package" if message.from_user else "Package")
            info["added_by"] = user_id
            track_sessions[chat_id][tracking_id] = info
            save_data()

            text = _screens.live_card_text(tracking_id, info)
            prefix = "\u2705 Package added!\n\n"
            if reg_result == "skipped":
                prefix = (
                    "🌍 Package added — this carrier's tracking runs through 17TRACK, "
                    "which is a <b>Pro</b> feature. The package is saved and your last "
                    "known status is kept; it starts updating the moment you upgrade. "
                    "Tap Upgrade in the app.\n\n"
                )
            elif reg_result == "blocked":
                prefix = (
                    "\u23f3 Package added \u2014 17TRACK can't accept this number yet "
                    "(carrier first-scan policy). Tracking starts automatically after "
                    "the first acceptance scan \u2014 the app shows the same note.\n\n"
                )
            elif reg_result == "failed" and track17_api_key != "default_api_key":
                prefix += "\u26a0\ufe0f <i>Could not register with 17TRACK \u2014 check console/quota.</i>\n\n"

            # The tier surfaces quote the tally, not the stored count: the gate
            # spends slots on registrations, so "used" must be that number.
            if carriers.is_international_number(tracking_id):
                pro_chat = is_pro(chat_id)
                prefix += (
                    f"\n\ud83c\udf0d <i>International allowance: "
                    f"{count_international(chat_id)}/"
                    f"{PRO_INTL_LIMIT if pro_chat else FREE_INTL_LIMIT} used "
                    f"this {'period' if pro_chat else 'month'}.</i>")

            if multi:
                prefix = f"📦 {idx + 1} / {len(tracking_ids)}\n\n{prefix}"
            sent = await send_ephemeral(
                message,
                prefix + text,
                parse_mode=ParseMode.HTML,
                reply_markup=_screens.live_card_keyboard(tracking_id, info, is_pro(chat_id)),
                disable_web_page_preview=False,
            )
            info["card_msg_id"] = sent.message_id

        save_data()
    if skipped:
        # Same rule as /list: never re-print a tracking number into the chat.
        await send_ephemeral(
            message,
            (f"Already tracking {len(skipped)} of those — nothing added.\n"
             "<i>The app shows which ones.</i>"),
            parse_mode=ParseMode.HTML,
        )


# ──────────────────────────────────────────────
# Screenshot add path (OCR, local)
# ──────────────────────────────────────────────
# Free for everyone: this is an add-path convenience, not a Pro feature. The
# image is read on this machine with the system Tesseract binary (no Python OCR
# dependency), and it is deleted before the handler returns — the screenshot is
# a user's own document, and it must not outlive the request. Neither the image
# nor the recognised text is ever logged: only what was read out of it is
# kept — the numbers, and the recipient's name when the label prints one —
# exactly like a typed /track.
#
# One segmentation mode is not enough for the two shapes this path actually
# receives. --psm 6 ("a uniform block of text") suits a screenshot of a
# confirmation; a PHOTO of a shipping label has columns, boxes, a barcode and a
# logo, and psm 6 then garbles or interleaves the number line — the failure looks
# exactly like "no number in the picture". Sparse (11) and automatic (3) recover
# what 6 loses often enough to be worth a second and third read, and each mode's
# text is parsed on its own so fragments from two readings can never be butted
# together into a number that was never printed.
_OCR_PSMS = (6, 11, 3)
_OCR_TIMEOUT = 20        # the primary read: a screenshot needs well under a second
_OCR_EXTRA_TIMEOUT = 10  # the second opinions: bounded tighter on purpose


async def _ocr_file(path: str, psm: int = 6) -> str:
    """Tesseract over one image at one page-segmentation mode; '' on any failure.

    The timeout keeps one pathological image from pinning the handler, and it is
    shorter for the extra modes because only the primary read is what the user is
    waiting on.
    """
    timeout = _OCR_TIMEOUT if psm == _OCR_PSMS[0] else _OCR_EXTRA_TIMEOUT
    try:
        proc = await asyncio.create_subprocess_exec(
            "tesseract", path, "stdout", "-l", "eng", "--psm", str(psm),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError as e:
        logger.warning("Screenshot OCR could not start tesseract: %s", e)
        return ""
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        logger.warning("Screenshot OCR timed out after %ss (psm %s)", timeout, psm)
        return ""
    return out.decode("utf-8", "replace")


# ──────────────────────────────────────────────
# Barcode reads (the primary read — OCR is the fallback)
# ──────────────────────────────────────────────
# A printed number line is 40-odd small glyphs that Telegram's re-compression can
# smear: measured on a real label, tesseract read the number in 6/6 modes on the
# original file and in 0/60 reads on 1280-2560 px re-encodes, where "1Z 1E8" came
# back as "1Z 168". The barcode above that line carries the same number with a
# symbology check digit and survived every one of those re-encodes (3024 px down
# to 800 px, JPEG quality 30-95). So the barcode is read first, and when it yields
# a number Tesseract is not run at all: the number is exact AND the label's
# printed name and address are never turned into text in the first place.
_BARCODE_BIN = "zbarimg"
_BARCODE_TIMEOUT = 10    # one pass; zbar is well under a second on a phone photo

# BARCODE-ONLY is the shipping behaviour (the user's call, 2026-09-23): a photo is
# read from its barcodes and nothing else, so no label is ever OCR'd and no printed
# text is extracted. Setting this False restores the OCR fallback — the whole
# reversal. It is a flag rather than a deleted branch for two reasons: OCR is still
# the only reader that can add a text-only screenshot (an order confirmation has no
# barcode at all), and the retained `_ocr_file`/`_OCR_PSMS` code and its tests are
# kept honest by the `ocr_fallback` fixture in tests/test_photo_ocr.py flipping it.
_BARCODE_ONLY = True

# A parcel carries a second barcode besides the tracking one: the destination
# routing, "420" + ZIP(+4) — on the label this was built against, 420115504703.
# Twelve bare digits, so detect_carrier calls it fedex and the parser would take
# it, storing a FedEx-looking number for a UPS parcel. Refused by name, before the
# parser is consulted.
_ROUTING_BARCODE = re.compile(r"^420\d{5}(?:\d{4})?$")


def _barcode_supported() -> bool:
    """True when a barcode decoder is installed (zbar's own CLI)."""
    return shutil.which(_BARCODE_BIN) is not None


async def _decode_barcodes(path: str) -> List[str]:
    """Raw payloads of every barcode on the image; [] on any failure.

    zbar's CLI rather than the pyzbar binding, deliberately: `brew install zbar`
    ships this binary, while the binding has to locate libzbar through ctypes and
    on this Mac `ctypes.util.find_library("zbar")` returns None even with
    DYLD_FALLBACK_LIBRARY_PATH set — `import pyzbar.pyzbar` then raises
    ImportError. One subprocess also costs nothing next to the OCR reads that
    already run here, and it matches _ocr_file's shape exactly.

    --raw prints the payload alone, --quiet drops the progress chatter. A label's
    second barcode is its routing data ("420" + ZIP), so every payload still goes
    through the parser; nothing here decides what counts as a tracking number,
    and no payload is ever logged.
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            _BARCODE_BIN, "--quiet", "--raw", path,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError as e:
        logger.warning("Barcode read could not start zbarimg: %s", e)
        return []
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=_BARCODE_TIMEOUT)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        logger.warning("Barcode read timed out after %ss", _BARCODE_TIMEOUT)
        return []
    return [line.strip() for line in out.decode("utf-8", "replace").splitlines()
            if line.strip()]


async def _read_photo(message: Message) -> Tuple[List[str], List[str]]:
    """Download the largest photo once, read its barcode, then OCR if needed.

    Returns (numbers read from barcodes, one text per OCR mode). The deletion is
    in a finally so the image is gone on success AND on failure (download error,
    decode crash, timeout). The temp file lives in the private per-user temp dir
    rather than shared /tmp — same throwaway lifetime, less exposure for someone
    else's screenshot. One download for the whole read: the barcode pass and every
    OCR mode re-use the same file.

    OCR is skipped entirely once a barcode has produced a number: the barcode is
    exact, and skipping Tesseract means the label's printed name and address are
    never turned into text at all. A payload that does not parse as a tracking
    number is dropped here — never stored, logged or handed on.
    """
    tmp = tempfile.NamedTemporaryFile(prefix="packey_shot_", suffix=".jpg",
                                      delete=False)
    path = tmp.name
    tmp.close()
    try:
        await message.bot.download(message.photo[-1], destination=path)
        barcode_ids: List[str] = []
        for payload in await _decode_barcodes(path):
            if _ROUTING_BARCODE.fullmatch(payload):
                continue
            for tid in parse_track_args(payload, has_command=False)[0]:
                if tid not in barcode_ids:
                    barcode_ids.append(tid)
        if barcode_ids or _BARCODE_ONLY:
            # BARCODE-ONLY (see _BARCODE_ONLY): a photo without a barcode yields no
            # number — the sentence the user gets then says as much.
            return barcode_ids, []
        return barcode_ids, [await _ocr_file(path, psm) for psm in _OCR_PSMS]
    except Exception as e:
        # Type only: the exception can carry the file path, not the content.
        logger.warning("Screenshot read failed: %s", type(e).__name__)
        return [], []
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


@router.message(F.photo)
async def photo_handler(message: Message):
    """Add packages from a photo of a shipping label.

    Caption first: a forwarded confirmation usually carries the number verbatim,
    which is both cheaper and more accurate than reading anything. Otherwise the
    image is decoded locally — its barcode only, never its printed text — and the
    number is shown back for confirmation before it costs a registration. Once
    confirmed, the numbers go through the same pipeline as /track: same limits,
    same lock, same cards, so an approved photo behaves like typing the number.
    """
    caption = (message.caption or "").strip()
    if caption:
        caption_ids, caption_name = parse_track_args(caption, has_command=False)
        if caption_ids:
            await _add_packages(message, caption_ids, caption_name or None)
            return

    # Photos are read from their barcodes, so zbar is the one reader that matters
    # (the OCR fallback is stashed — see _read_photo). Tesseract is deliberately
    # not mentioned: asking a user to install a tool this path never calls would
    # put a lie in the one message that exists to be true.
    if not _barcode_supported():
        # One-time setup, said once — never a crash or a retry loop.
        keep_input(message)     # the photo stays so it can be retried after setup
        await send_ephemeral(message, 
            "📸 I can't read photos on this machine yet — the barcode reader "
            "isn't installed.\nOne-time setup: <code>brew install zbar</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    barcode_ids, texts = await _read_photo(message)
    # Every mode's text is parsed on its own, and the numbers are unioned: one
    # mode's garbled line is another mode's clean one, but joining two texts
    # would let a fragment of one meet a fragment of the other and spell a
    # number that was never printed. The text is noise as a name (it holds an
    # address), so only the ship-to block — extract_recipient_name — names the
    # package, and only from a mode that ALSO read a number: a reading too poor
    # to find the number is not trusted to name anyone. Barcode numbers lead and
    # are used exactly as decoded (no confusable repair — the symbology already
    # checked them). texts is always empty today: the OCR fallback is stashed, so
    # this loop and the name extraction in it are dormant alongside it, waiting for
    # the one-line reversal in _read_photo.
    tracking_ids: List[str] = list(barcode_ids)
    label_name = ""
    for text in texts:
        ids = parse_track_args(text, has_command=False)[0]
        if ids and not label_name:
            label_name = extract_recipient_name(text)
        for tid in ids:
            if tid not in tracking_ids:
                tracking_ids.append(tid)
    if not tracking_ids:
        keep_input(message)     # the photo stays so the user can retake or reframe it
        await send_ephemeral(message, 
            "Couldn't find a tracking number in that photo — the number has to be "
            "in one of the label's barcodes. Get the whole barcode in frame, or "
            "add it with <code>/track</code>.",
            parse_mode=ParseMode.HTML,
        )
        return
    # The number came out of a machine, so it is quoted back before anything is
    # spent: adding it here would burn quota (17TRACK registration / a paid Ship24
    # call / a browser fetch) on whatever the decoder produced, before any human
    # agreed it was the right number.
    await _ask_barcode_add(message, tracking_ids, label_name)


# A pending photo add waits for a tap, so whatever it needs to finish has to
# survive that wait: the confirmation store holds (user_id, ts) only, so the
# ship-to name — which only the stashed OCR fallback can read, the barcode path
# never has one — waits here, keyed exactly like its confirmation. Entries
# carry their own timestamp and are pruned on the same TTL, so a name read off
# a shipping label (user PII) never outlives its prompt (2026-10-04 audit).
_pending_photo_names: Dict[Tuple[int, str], Tuple[str, float]] = {}


def _prune_photo_names() -> None:
    """Drop photo names whose confirmation already expired. The confirmation
    store prunes lazily on access (storage.prune_confirmations); this rides
    the same rhythm instead of growing unbounded."""
    now = time.monotonic()
    for key, (_name, ts) in list(_pending_photo_names.items()):
        if now - ts > CONFIRM_TTL:
            del _pending_photo_names[key]


async def _ask_barcode_add(message: Message, tracking_ids: List[str],
                           label_name: str = "", source: str = "barcode") -> None:
    """Quote the number back and wait for a tap. Nothing is looked up here.

    Registering a number costs: a 17TRACK registration out of the bot's shared
    quota, sometimes a paid Ship24 call, otherwise a browser fetch. The number came
    out of a machine or was pasted, so showing it back before anything is spent is
    what makes a misread — or a typo — free, which is the whole reason this step
    exists. The prompt stays until it is tapped (as /privacy says); the card that
    follows is ephemeral. `source` only picks the heading: a photo's barcode, or the
    message the user typed.
    """
    chat_id = get_chat_id(message)
    user_id = message.from_user.id if message.from_user else 0
    heading = ("🔎 <b>Read from the barcode</b>" if source == "barcode"
               else "🔎 <b>From your message</b>")
    _prune_photo_names()
    for tracking_id in tracking_ids:
        store_confirmation((chat_id, "add", tracking_id), user_id)
        if label_name:
            _pending_photo_names[(chat_id, tracking_id)] = (label_name,
                                                            time.monotonic())
        carrier = carriers.detect_carrier(tracking_id)
        await message.answer(
            f"{heading}\n"
            f"<code>{escape(tracking_id)}</code> — {escape(carrier['name'])}\n\n"
            "Nothing has been looked up yet. Confirm and I'll register it and "
            "start tracking.",
            parse_mode=ParseMode.HTML,
            reply_markup=build_confirm_keyboard("add", tracking_id),
        )


async def _confirm_dead(callback: CallbackQuery, again: str) -> None:
    """A prompt whose confirmation is gone — cancelled, expired, pruned, or the bot
    restarted (the confirmation store is in memory) — is a dead button, not a way
    to run the action without a confirmation. Before this refused, /cancel left a
    working Confirm button behind: tapping it ran the action anyway."""
    await safe_edit_text(callback.message,
                         "\u23f3 That prompt is no longer active \u2014 " + again)
    await callback.answer("Prompt expired", show_alert=True)


@router.callback_query(F.data.startswith("confirm_add:"))
async def callback_confirm_add(callback: CallbackQuery):
    """The tap is the first thing that costs quota: before it, a photo only decoded."""
    tracking_id = callback.data.split(":", 1)[1]
    chat_id = callback.message.chat.id

    key = (chat_id, "add", tracking_id)
    requester_id = get_confirmation(key)
    if requester_id is None:
        await _confirm_dead(callback, "run /track again (or resend the photo).")
        return
    if callback.from_user.id != requester_id:
        await callback.answer("Only the person who sent the photo can confirm it.",
                              show_alert=True)
        return

    drop_confirmation(key)
    label_name = _pending_photo_names.pop((chat_id, tracking_id), ("", 0.0))[0]
    # The prompt carries the number; blank it out before the card lands.
    await safe_edit_text(callback.message, "✅ Confirmed — registering it now.")
    await callback.answer()
    await _add_packages(FakeMessage(callback), [tracking_id], label_name or None)


@router.message(Command("name", "rename"))
async def name_handler(message: Message):
    parts = message.text.split(maxsplit=2)
    if len(parts) < 3:
        keep_input(message)
        await send_ephemeral(message, 
            "Usage:\n<code>/name TRACKING_NUMBER New Name</code>", parse_mode=ParseMode.HTML
        )
        return
    tracking_id = _clean_tracking_id(parts[1])
    chat_id = get_chat_id(message)
    if chat_id not in track_sessions or tracking_id not in track_sessions[chat_id]:
        await send_ephemeral(message, f"\u274c Package <code>{escape(tracking_id)}</code> not found.", parse_mode=ParseMode.HTML)
        return
    if not await can_manage_package(message, tracking_id):
        await send_ephemeral(message, "\u274c Only admins or the person who added this package can rename it.")
        return
    new_name = parts[2].strip()[:64]
    track_sessions[chat_id][tracking_id]["name"] = new_name
    save_data()
    await send_ephemeral(message, f"\u270f\ufe0f Renamed to <b>{escape(new_name)}</b>", parse_mode=ParseMode.HTML)


@router.message(Command("list", "packages"))
async def list_handler(message: Message):
    """Compact roster: name, tracking number, status — nothing else.
    The Mini App is the dashboard; this is the quick glance."""
    chat_id = get_chat_id(message)
    packages = track_sessions.get(chat_id, {})
    if not packages:
        await send_ephemeral(message, 
            "\U0001f4e6 No packages yet \u2014 add one with <code>/track &lt;number&gt;</code>.",
            parse_mode=ParseMode.HTML,
        )
        return
    text = f"\U0001f4e6 <b>{len(packages)} package{'s' if len(packages) != 1 else ''}</b>\n"
    for idx, (tid, info) in enumerate(packages.items(), start=1):
        name = escape((info.get("name") or "").strip() or "Unnamed")
        status = escape(info.get("status") or "Pending")
        carrier = (info.get("carrier_name") or "").strip()
        # No tracking numbers here: /list lands in the same permanent chat
        # history the notifications avoid. Numbers live in the app (copy button)
        # and on a card, which is ephemeral.
        suffix = f" · {escape(carrier)}" if carrier else ""
        text += f"\n{idx}. <b>{name}</b> — {status}{suffix}\n"
    text = text.rstrip("\n")
    text += "\n\n\U0001f512 <i>Numbers and links stay in the app — nothing here.</i>"
    kwargs = {}
    if MINI_APP_URL and message.chat.type == ChatType.PRIVATE:
        kwargs["reply_markup"] = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Open the app", web_app=WebAppInfo(url=MINI_APP_URL)),
        ]])
    await send_ephemeral(message, text, parse_mode=ParseMode.HTML, **kwargs)


def build_status_text() -> str:
    """The /status report, assembled here so tests can pin what it claims
    without faking Telegram messages. Read-only: it never mutates state and
    never spends a lookup (the quota reading is the hourly watch's cache)."""
    total_pkgs = sum(len(p) for p in track_sessions.values())
    chats = len(track_sessions)
    lines = ["\U0001f4ca <b>Bot status</b>\n"]
    lines.append(f"Uptime: {_format_duration(time.monotonic() - refresh.START_TS)}")
    lines.append(f"Packages tracked: {total_pkgs} (across {chats} chat{'s' if chats != 1 else ''})")
    lines.append(f"Last background cycle: {time_since(refresh.LAST_CYCLE_AT) if refresh.LAST_CYCLE_AT else 'never'}")

    # Health: when the next lookups happen, what the browser sweep last did.
    next_in = refresh.next_due_in()
    if next_in is not None:
        lines.append(f"Next lookups: in {_format_duration(next_in)} "
                     f"({refresh.pending_due()} due)")
    if refresh.LAST_SWEEP.get("at"):
        lines.append(
            f"Browser sweep: read {int(refresh.LAST_SWEEP['read'])}, "
            f"changed {int(refresh.LAST_SWEEP['changed'])} — "
            f"{_format_duration(max(0.0, time.time() - refresh.LAST_SWEEP['at']))} ago")

    # Lookups by tier: the gate keeps FREE off 17TRACK — this line makes that
    # auditable instead of a matter of trust (post-mortem 2026-09-18).
    lines.append("\n<b>Lookups (ok / fail):</b>")
    for src in sorted(set(LOOKUP_OK) | set(LOOKUP_FAIL)):
        ok, fail = LOOKUP_OK.get(src, 0), LOOKUP_FAIL.get(src, 0)
        if ok or fail:
            lines.append(f"\u2022 {escape(src)}: {ok} ok / {fail} fail")
    tier_bits = []
    for tier in ("pro", "free", "unknown"):
        t = carriers.LOOKUP_TIER[tier]
        if t["ok"] or t["fail"]:
            tier_bits.append(f"{tier}: {t['ok']} ok / {t['fail']} fail")
    if tier_bits:
        tier_line = " \u00b7 ".join(tier_bits)
        lines.append(f"\u2022 by tier — {escape(tier_line)}")

    # Quota + paid spend, from cached readings (never a live billed call).
    quota = carriers.quota_dict()
    if quota.get("known"):
        pct = quota["percent"] or 0.0
        pressure = ("critical" if pct >= carriers.TRACK17_HARD_PCT
                    else "high" if pct >= carriers.TRACK17_SOFT_PCT else "healthy")
        lines.append(f"17TRACK quota: {quota['used']}/{quota['total']} "
                     f"({pct}%) — {pressure}")
    lines.append(
        f"Ship24 today: {ship24.calls_today()}/{config.SHIP24_DAILY_MAX} paid calls"
        + (" — self-paused" if ship24.paused() else ""))

    # Package mix: the group words mirror the Mini App's summary line.
    mix = {"transit": 0, "delivered": 0, "attention": 0}
    needs_pro = muted = 0
    for packages in track_sessions.values():
        for info in packages.values():
            status = info.get("status", "Pending")
            if status == "Delivered":
                mix["delivered"] += 1
            elif status in ("Exception", "Delivery Attempted"):
                mix["attention"] += 1
            else:
                mix["transit"] += 1
            if info.get("needs_pro"):
                needs_pro += 1
            if info.get("muted"):
                muted += 1
    bits = [f"{mix['transit']} in transit", f"{mix['delivered']} delivered"]
    if mix["attention"]:
        bits.append(f"{mix['attention']} need attention")
    if needs_pro:
        bits.append(f"{needs_pro} paused (Pro)")
    if muted:
        bits.append(f"{muted} muted")
    lines.append("\n<b>Package mix:</b> " + escape(" \u00b7 ".join(bits)))

    carrier_hist: Dict[str, int] = {}
    for packages in track_sessions.values():
        for info in packages.values():
            name = info.get("carrier_name") or "Unknown"
            carrier_hist[name] = carrier_hist.get(name, 0) + 1
    if carrier_hist:
        lines.append("\n<b>Carriers:</b>")
        for name, count in sorted(carrier_hist.items(), key=lambda kv: kv[1], reverse=True):
            lines.append(f"\u2022 {escape(name)}: {count}")
    return "\n".join(lines)


@router.message(Command("status"))
async def status_handler(message: Message):
    chat_id = get_chat_id(message)
    if message.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP) and not await is_admin(message):
        await send_ephemeral(message, "\u274c Only group admins can view /status.")
        return
    if chat_id not in OWNER_CHAT_IDS:
        # The full report is the operator's view: totals across every chat, the
        # carrier mix, the quota and the paid spend. A user gets their own slice —
        # enough to answer "is the bot working for me?", nothing about anyone else.
        mine = track_sessions.get(chat_id, {})
        muted = sum(1 for info in mine.values() if info.get("muted"))
        await send_ephemeral(
            message,
            f"\U0001f7e2 Operational \u00b7 {len(mine)} package(s) tracked for you"
            + (f" \u00b7 {muted} muted" if muted else ""),
            parse_mode=ParseMode.HTML)
        return
    await send_ephemeral(message, build_status_text(), parse_mode=ParseMode.HTML)


@router.message(Command("settings"))
async def settings_handler(message: Message):
    """Notification toggles and quiet hours (screens.py, screen 5)."""
    await _screens.screen_settings(message)


@router.message(Command("mute", "unmute"))
async def mute_handler(message: Message):
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        keep_input(message)
        await send_ephemeral(message, "Usage:\n<code>/mute TRACKING_NUMBER</code>", parse_mode=ParseMode.HTML)
        return
    tracking_id = _clean_tracking_id(args[1])
    chat_id = get_chat_id(message)

    if chat_id not in track_sessions or tracking_id not in track_sessions[chat_id]:
        await send_ephemeral(message, f"\u274c Package <code>{escape(tracking_id)}</code> not found.", parse_mode=ParseMode.HTML)
        return
    if not await can_manage_package(message, tracking_id):
        await send_ephemeral(message, "\u274c Only admins or the person who added this package can change its notifications.")
        return

    info = track_sessions[chat_id][tracking_id]
    info["muted"] = not info.get("muted")
    save_data()
    await send_ephemeral(message, 
        "\U0001f515 Notifications <b>muted</b> for this package." if info["muted"]
        else "\U0001f514 Notifications <b>enabled</b> for this package.",
        parse_mode=ParseMode.HTML,
    )


def _name_forms(info: dict) -> Tuple[str, ...]:
    """Every spelling of a package's name that the bot itself has printed for it.

    Two surfaces disagree about a blank name — the card prints its own "Package"
    placeholder, while /list and /forget print "Unnamed" — so a blank package
    answers to either, because the user can only type what they were shown. A name
    someone actually chose has exactly one spelling: its own.
    """
    name = str(info.get("name") or "").strip()
    return (name.casefold(),) if name else ("package", "unnamed")


class _PackageLookup(NamedTuple):
    """What an /info query found: one package, nothing, or a name shared by many.

    A tiny result object rather than an id-or-None because the third outcome is
    real: two packages can be named the same thing, and the answer to that is to
    ask, never to pick one.
    """

    tracking_id: Optional[str] = None
    matches: Tuple[Tuple[str, str], ...] = ()     # (tracking_id, name) pairs

    @property
    def status(self) -> str:
        if self.tracking_id:
            return "found"
        return "ambiguous" if self.matches else "missing"


def _resolve_package(chat_id: int, query: str) -> _PackageLookup:
    """Find a package by tracking number first, then by the name it is shown under.

    The number stays exactly as it was — it is what the Mini App, the callbacks and
    the other commands use. The name is the second chance, because retyping a
    number just to see a card is a copy-paste round trip, and /forget's own
    reasoning applies here too: typing a number into chat re-leaks it at the worst
    moment. Nothing about it is a guess — the name must match what the cards show.

    Matching is per chat and never crosses into another chat's packages, and a name
    matches every spelling the bot itself prints for that package (_name_forms), so
    whatever the user reads on screen is what they can type. A blank query resolves
    to nothing rather than to the first blank name.
    """
    packages = track_sessions.get(chat_id, {})

    cleaned = _clean_tracking_id(query)
    if cleaned in packages:
        return _PackageLookup(tracking_id=cleaned)

    wanted = query.strip().strip('"').strip("'").strip().casefold()
    if not wanted:
        return _PackageLookup()

    matches = tuple(
        (tid, str(info.get("name") or "").strip() or "Unnamed")
        for tid, info in packages.items()
        if wanted in _name_forms(info)
    )
    if len(matches) == 1:
        return _PackageLookup(tracking_id=matches[0][0])
    return _PackageLookup(matches=matches)


@router.message(Command("info"))
async def info_handler(message: Message):
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        keep_input(message)
        await send_ephemeral(message, 
            "Usage:\n<code>/info TRACKING_NUMBER_OR_NAME</code>", parse_mode=ParseMode.HTML
        )
        return
    chat_id = get_chat_id(message)
    lookup = _resolve_package(chat_id, args[1])

    if lookup.status == "missing":
        # Both routes, because a user who tried the number should learn the name
        # works, and the other way round.
        await send_ephemeral(message, 
            "\u274c No package with that tracking number or name.",
            parse_mode=ParseMode.HTML,
        )
        return

    if lookup.status == "ambiguous":
        # Never guess: the same name can cover two parcels, and a card for the
        # wrong one is worse than a question. The numbers ride an ephemeral message
        # like every other number-bearing reply.
        lines = ["\U0001f50d <b>Several packages share that name</b>", "",
                 "<i>Re-run /info with the tracking number to pick one.</i>"]
        for tid, name in lookup.matches:
            lines.append(f"\u2022 <b>{escape(name)}</b> \u2014 <code>{escape(tid)}</code>")
        await send_ephemeral(message, "\n".join(lines), parse_mode=ParseMode.HTML)
        return

    tracking_id = lookup.tracking_id
    info = track_sessions[chat_id][tracking_id]
    sent = await send_ephemeral(
        message,
        _screens.live_card_text(tracking_id, info),
        parse_mode=ParseMode.HTML,
        reply_markup=_screens.live_card_keyboard(tracking_id, info, is_pro(chat_id)),
        disable_web_page_preview=False,
    )
    info["card_msg_id"] = sent.message_id
    save_data()


@router.message(Command("forget"))
async def forget_handler(message: Message):
    """Privacy-first removal: pick a package from a list instead of typing its
    tracking number into the chat (typing it re-leaks it at the moment you're
    trying to delete it). The buttons carry the id in callback_data, which is
    never rendered in the chat — only the index is."""
    chat_id = get_chat_id(message)
    packages = track_sessions.get(chat_id, {})
    if not packages:
        await send_ephemeral(message, "\U0001f4e6 No packages yet — nothing to forget.")
        return

    ordered = sort_packages(packages)
    lines = ["\U0001f9f9 <b>Forget a package</b>", "",
             "<i>Pick one below — no tracking number needed.</i>"]
    rows = []
    for idx, (tid, info) in enumerate(ordered, start=1):
        name = (info.get("name") or "").strip() or "Unnamed"
        status = info.get("status") or "Pending"
        lines.append(f"{idx}. <b>{escape(name)}</b> — {escape(status)}")
        rows.append([InlineKeyboardButton(text=str(idx), callback_data=f"forget:{tid}")])
    if any(info.get("status") == "Delivered" for _, info in ordered):
        rows.append([InlineKeyboardButton(text="\U0001f9f9 Forget all delivered",
                                          callback_data="forget_all_delivered")])

    # Longer than a card's TTL: this list is something the user has to act on.
    await send_ephemeral(
        message, "\n".join(lines), ttl=max(config.EPHEMERAL_TTL, 300),
        parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


@router.callback_query(F.data.startswith("forget:"))
async def callback_forget_pick(callback: CallbackQuery):
    """A picked index → the standard removal confirmation (same flow, same
    permissions, same /cancel support as /remove)."""
    tracking_id = callback.data.split(":", 1)[1]
    chat_id = callback.message.chat.id
    if tracking_id not in track_sessions.get(chat_id, {}):
        await callback.answer("Package not found", show_alert=True)
        return
    if not await can_manage_package(FakeMessage(callback), tracking_id):
        await callback.answer("No permission", show_alert=True)
        return

    name = track_sessions[chat_id][tracking_id]["name"]
    store_confirmation((chat_id, "remove", tracking_id), callback.from_user.id)
    await callback.answer()
    await safe_edit_text(
        callback.message,
        f"\U0001f5d1 Are you sure you want to forget <b>{escape(name)}</b>?",
        parse_mode=ParseMode.HTML,
        reply_markup=build_confirm_keyboard("remove", tracking_id),
    )


@router.callback_query(F.data == "forget_all_delivered")
async def callback_forget_all_delivered(callback: CallbackQuery):
    """Same confirmation the /purge command uses."""
    chat_id = callback.message.chat.id
    if callback.message.chat.type != ChatType.PRIVATE:
        if not await is_admin(FakeMessage(callback)):
            await callback.answer("\u274c Only group admins can forget delivered packages.",
                                  show_alert=True)
            return

    delivered = [tid for tid, info in track_sessions.get(chat_id, {}).items()
                 if info.get("status") == "Delivered"]
    if not delivered:
        await callback.answer("\U0001f7e2 Nothing delivered to forget", show_alert=True)
        return

    store_confirmation((chat_id, "purge", ""), callback.from_user.id)
    await callback.answer()
    await safe_edit_text(
        callback.message,
        f"\U0001f5d1 Are you sure you want to remove <b>{len(delivered)}</b> delivered package(s)?",
        parse_mode=ParseMode.HTML,
        reply_markup=build_confirm_keyboard("purge"),
    )


@router.message(Command("purge"))
async def purge_handler(message: Message):
    chat_id = get_chat_id(message)
    if message.chat.type != ChatType.PRIVATE:
        if not await is_admin(message):
            await send_ephemeral(message, "\u274c Only group admins can purge delivered packages.")
            return

    delivered = [tid for tid, info in track_sessions.get(chat_id, {}).items()
                 if info.get("status") == "Delivered"]
    if not delivered:
        await send_ephemeral(message, "\U0001f7e2 No delivered packages to clean up.")
        return

    store_confirmation((chat_id, "purge", ""), message.from_user.id)
    await message.answer(
        f"\U0001f5d1 Are you sure you want to remove <b>{len(delivered)}</b> delivered package(s)?",
        parse_mode=ParseMode.HTML,
        reply_markup=build_confirm_keyboard("purge"),
    )


@router.message(Command("cancel"))
async def cancel_handler(message: Message):
    chat_id = get_chat_id(message)
    cancelled = False
    for key in list(pending_confirmations):
        if key[0] == chat_id and key[1] in ("add", "remove", "purge", "clear"):
            del pending_confirmations[key]
            cancelled = True
    if cancelled:
        await send_ephemeral(message, "\u2705 Cancelled \u2014 nothing changed.")
    else:
        await send_ephemeral(message, "Nothing to cancel.")


# ── /ping — operator broadcast ──────────────────────────────────────────────
# Admin-only, and deliberately NOT confirmed: the operator asked for the text to
# go out the moment it is sent (2026-09-26). What is left are the guards that stop
# accidents rather than ask questions — the command is registered only in the
# operator's own menu, a cooldown blocks a double-tap or a retry loop, sends are
# paced under Telegram's ceiling, and every recipient is counted back so a mistake
# is visible immediately.
_PING_MIN_GAP = 300.0
# None = "never sent", not 0.0: time.monotonic() is process-relative on this
# platform, so a fresh process starts near zero and every first /ping looked like
# it was inside the cooldown (measured: 1.9s). Same trap refresh.py documents.
_ping_last_sent: Optional[float] = None


def _ping_targets(exclude: Optional[int] = None) -> List[int]:
    """Every chat the bot knows: holds packages, or is Pro. Never the caller."""
    chats = set(track_sessions) | set(_pro_users)
    if exclude is not None:
        chats.discard(exclude)
    return sorted(chats)


@router.message(Command("ping"))
async def ping_handler(message: Message):
    global _ping_last_sent
    chat_id = get_chat_id(message)
    if chat_id not in OWNER_CHAT_IDS:
        return                 # silent on purpose: users never learn it exists
    args = (message.text or "").split(maxsplit=1)
    targets = _ping_targets(exclude=chat_id)
    text = args[1].strip() if len(args) > 1 else ""

    if not text:
        await send_ephemeral(
            message,
            f"\U0001f4e3 <b>Broadcast</b> \u2014 <b>{len(targets)}</b> chat(s) "
            "would receive it (\u2248 "
            f"{max(1, round(len(targets) / 20))}s to send).\n"
            "<code>/ping your message</code> sends it to all of them right away, "
            "as plain text \u2014 there is no confirmation step.",
            parse_mode=ParseMode.HTML)
        return

    if len(text) > 4096:
        await send_ephemeral(message, "\u274c Too long \u2014 Telegram caps one "
                                      "message at 4096 characters.")
        return

    # Paste-guard: /ping delivers to EVERY chat, so a chat ID or a tracking number
    # pasted into the text would be broadcast to all of them. Both look like a long
    # digit run; rewording (a comma, a word between the digits) clears the check.
    if re.search(r"\d{9,}", text):
        keep_input(message)
        await send_ephemeral(
            message,
            "\U0001f6d1 That text contains a long digit run \u2014 it looks like a "
            "chat ID or a tracking number, and /ping delivers to every chat. Edit "
            "it (a comma or a word between the digits is enough) and send again.",
            parse_mode=ParseMode.HTML)
        return

    now = time.monotonic()
    if _ping_last_sent is not None and now - _ping_last_sent < _PING_MIN_GAP:
        await send_ephemeral(
            message,
            f"\u23f3 The last broadcast went out {int(now - _ping_last_sent)}s ago "
            f"\u2014 wait {int(_PING_MIN_GAP - (now - _ping_last_sent)) + 1}s before "
            "sending another.",
            parse_mode=ParseMode.HTML)
        return
    # Stamped before the loop: a crash halfway through must not let a retry send
    # the whole thing a second time to everyone who already got it.
    _ping_last_sent = now

    if botstate.bot is None:
        await send_ephemeral(message, "\u274c No live Bot handle \u2014 nothing sent.")
        return

    sent = blocked = failed = 0
    for target in targets:
        try:
            await botstate.bot.send_message(target, text)
            sent += 1
        except Exception as e:
            # 403 = they blocked the bot. Normal, and not something to act on.
            if "blocked" in str(e).lower() or "forbidden" in str(e).lower():
                blocked += 1
            else:
                failed += 1
                logger.info("Broadcast could not reach a chat: %s", type(e).__name__)
        await asyncio.sleep(0.05)   # ~20/s, comfortably under Telegram's ~30/s
    logger.info("Operator broadcast: sent=%d blocked=%d failed=%d", sent, blocked, failed)
    # Persistent on purpose (not send_ephemeral): the counts are the point, and
    # they hold no identifiers — only how many chats took the message.
    await message.answer(
        f"\U0001f4e3 Sent to <b>{sent}</b> \u00b7 blocked <b>{blocked}</b> \u00b7 "
        f"failed <b>{failed}</b> \u00b7 of {len(targets)} target(s).",
        parse_mode=ParseMode.HTML)


@router.message(Command("remove"))
async def remove_handler(message: Message):
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        keep_input(message)
        await send_ephemeral(message, "Usage:\n<code>/remove TRACKING_NUMBER</code>", parse_mode=ParseMode.HTML)
        return

    tracking_id = _clean_tracking_id(args[1])
    chat_id = get_chat_id(message)

    if chat_id not in track_sessions or tracking_id not in track_sessions[chat_id]:
        await send_ephemeral(message, f"\u274c Package <code>{escape(tracking_id)}</code> not found.", parse_mode=ParseMode.HTML)
        return

    if not await can_manage_package(message, tracking_id):
        await send_ephemeral(message, "\u274c Only admins or the person who added this package can remove it.")
        return

    name = track_sessions[chat_id][tracking_id]["name"]
    store_confirmation((chat_id, "remove", tracking_id), message.from_user.id)
    await message.answer(
        f"\U0001f5d1 Are you sure you want to remove <b>{escape(name)}</b>?",
        parse_mode=ParseMode.HTML,
        reply_markup=build_confirm_keyboard("remove", tracking_id),
    )


@router.message(Command("clear"))
async def clear_handler(message: Message):
    chat_id = get_chat_id(message)
    if message.chat.type != ChatType.PRIVATE:
        if not await is_admin(message):
            await send_ephemeral(message, "\u274c Only group admins can clear all packages.")
            return

    if chat_id not in track_sessions or not track_sessions[chat_id]:
        await send_ephemeral(message, "\U0001f4e6 No packages to clear.")
        return

    count = len(track_sessions[chat_id])
    store_confirmation((chat_id, "clear", ""), message.from_user.id)
    await message.answer(
        f"\U0001f5d1 Are you sure you want to clear <b>{count}</b> package(s)?",
        parse_mode=ParseMode.HTML,
        reply_markup=build_confirm_keyboard("clear"),
    )


@router.message()
async def unknown_handler(message: Message):
    """Friendly fallback for anything that isn't one of the bot's commands.

    It finishes a rename too: after Rename, the next ordinary message IS the new
    name — that is what the button promises, and a bare name is not a command, so
    this is the only place it can arrive.
    """
    if not message.text:
        return
    text = message.text.strip()
    first = text.split()[0] if text.split() else ""
    if first.startswith("/") and "@" in first:
        # /cmd@otherbot is addressed to another bot — answering it would talk over
        # a conversation that is not ours. get_me is cached: one call per process.
        target = first.split("@", 1)[1].lower()
        ours = await _bot_username()
        if ours and target != ours:
            return
    chat_id = get_chat_id(message)
    user_id = message.from_user.id if message.from_user else 0
    if not text.startswith("/"):
        tracking_id = _take_pending_rename(chat_id, user_id)
        if tracking_id and tracking_id in track_sessions.get(chat_id, {}):
            new_name = message.text.strip()[:64]
            track_sessions[chat_id][tracking_id]["name"] = new_name
            save_data()
            await send_ephemeral(
                message,
                f"\u270f\ufe0f Renamed to <b>{escape(new_name)}</b>",
                parse_mode=ParseMode.HTML,
            )
            return
        # "Send a tracking number — that's it." (/start) was not implemented until
        # 2026-09-26: a pasted number fell through to "I don't understand", and the
        # tidy middleware deleted the user's message with it. It now goes through the
        # SAME confirm-then-register prompt as a barcode read, because that step is
        # what makes a typo free — registering spends a 17TRACK slot (sometimes a
        # paid lookup). Caps and the per-chat lock are enforced inside _add_packages,
        # so this path cannot bypass them. A rename answer wins above on purpose: the
        # prompt asked for a name, so a number-looking reply IS the name.
        import screens  # screen 4's "Custom name" answer (inert unless one is pending)
        if await screens.apply_custom_name(message):
            return
        ids = parse_track_args(message.text, has_command=False)[0]
        if ids:
            await _ask_barcode_add(message, ids, source="message")
            return
    # Nothing was acted on: the message stays so the user can see what they sent.
    keep_input(message)
    await send_ephemeral(message,
        "\U0001f9e0 I don't understand that \u2014 I'm just a package tracker.\n"
        "Use <code>/help</code> to see my commands.",
        parse_mode=ParseMode.HTML,
    )


_bot_username_cache: Optional[str] = None


async def _bot_username() -> Optional[str]:
    """Our own @handle, fetched once. Telegram routes a group's /cmd@otherbot to
    every bot that can see it, so the mention is the only way to know a command is
    not ours — and replying to it would talk over someone else's bot."""
    global _bot_username_cache
    if _bot_username_cache is None and botstate.bot is not None:
        try:
            me = await botstate.bot.get_me()
            _bot_username_cache = (me.username or "").lower()
        except Exception as e:
            logger.debug("get_me failed: %s", type(e).__name__)
    return _bot_username_cache


@router.callback_query(F.data.startswith("mute:"))
async def callback_mute(callback: CallbackQuery):
    tracking_id = callback.data.split(":", 1)[1]
    chat_id = callback.message.chat.id

    if tracking_id not in track_sessions.get(chat_id, {}):
        await callback.answer("Package not found", show_alert=True)
        return
    if not await can_manage_package(FakeMessage(callback), tracking_id):
        await callback.answer("No permission", show_alert=True)
        return

    info = track_sessions[chat_id][tracking_id]
    info["muted"] = not info.get("muted")
    save_data()
    await safe_edit_text(
        callback.message,
        _screens.live_card_text(tracking_id, info),
        parse_mode=ParseMode.HTML,
        reply_markup=_screens.live_card_keyboard(tracking_id, info, is_pro(chat_id)),
    )
    await callback.answer("Notifications muted" if info["muted"] else "Notifications on")


@router.callback_query(F.data.startswith("pg:"))
async def callback_porch_guard(callback: CallbackQuery):
    """Flip Porch Guard for one package.

    Not Pro-gated (unlike the direction toggle): a free chat gets the ping on the
    slow cadence and a Pro chat gets it webhook-fast, and that difference is the
    upsell rather than a locked switch. Needs can_manage_package, like mute.
    """
    tracking_id = callback.data.split(":", 1)[1]
    chat_id = callback.message.chat.id

    if tracking_id not in track_sessions.get(chat_id, {}):
        await callback.answer("Package not found", show_alert=True)
        return
    if not await can_manage_package(FakeMessage(callback), tracking_id):
        await callback.answer("No permission", show_alert=True)
        return

    info = track_sessions[chat_id][tracking_id]
    info["porch_guard"] = not info.get("porch_guard", True)
    save_data()
    await safe_edit_text(
        callback.message,
        _screens.live_card_text(tracking_id, info),
        parse_mode=ParseMode.HTML,
        reply_markup=_screens.live_card_keyboard(tracking_id, info, is_pro(chat_id)),
    )
    await callback.answer(
        "🔔 Porch guard on — I'll shout the moment it's delivered"
        if info["porch_guard"] else "🔕 Porch guard off")


@router.callback_query(F.data.startswith("pg_ack:"))
async def callback_porch_ack(callback: CallbackQuery):
    """The delivery ping's ✅ Got it.

    Deliberately no permission check: whoever taps it is standing at the door with
    the parcel, and "it's inside" changes nothing but a notification flag. The
    only guard is that the package must still exist.
    """
    tracking_id = callback.data.split(":", 1)[1]
    chat_id = callback.message.chat.id
    info = track_sessions.get(chat_id, {}).get(tracking_id)
    if info is None:
        await callback.answer("Package not found", show_alert=True)
        return

    info["porch_acked"] = True
    save_data()
    await safe_edit_text(
        callback.message,
        refresh.PORCH_ACKED.format(name=escape(info.get("name", "Package"))),
        parse_mode=ParseMode.HTML,
    )
    await callback.answer("Nice — marked safe.")


@router.callback_query(F.data.startswith("direction:"))
async def callback_direction(callback: CallbackQuery):
    """Flip a package between incoming and outgoing.

    Display-only metadata, and Pro-gated: a free chat never sees the button
    (and this refuses anyway). An existing "outgoing" is grandfathered — a
    downgraded member keeps reading it, they just cannot set it.
    """
    tracking_id = callback.data.split(":", 1)[1]
    chat_id = callback.message.chat.id

    if tracking_id not in track_sessions.get(chat_id, {}):
        await callback.answer("Package not found", show_alert=True)
        return
    if not is_pro(chat_id):
        await callback.answer("Outgoing is a Pro feature", show_alert=True)
        return
    if not await can_manage_package(FakeMessage(callback), tracking_id):
        await callback.answer("No permission", show_alert=True)
        return

    info = track_sessions[chat_id][tracking_id]
    info["direction"] = ("incoming" if info.get("direction") == "outgoing"
                         else "outgoing")
    save_data()
    await safe_edit_text(
        callback.message,
        _screens.live_card_text(tracking_id, info),
        parse_mode=ParseMode.HTML,
        reply_markup=_screens.live_card_keyboard(tracking_id, info, is_pro(chat_id)),
    )
    await callback.answer("\U0001f4e5 Marked incoming"
                          if info["direction"] == "incoming" else "\U0001f4e4 Marked outgoing")


@router.callback_query(F.data.startswith("share:"))
async def callback_share(callback: CallbackQuery):
    """Mint a public status link for one package.

    The link is a bearer token, so the reply that carries it is ephemeral: chat
    history — a group's especially — is permanent, and a leaked URL keeps
    working. The button on that reply is the only way to revoke.
    """
    tracking_id = callback.data.split(":", 1)[1]
    chat_id = callback.message.chat.id

    if tracking_id not in track_sessions.get(chat_id, {}):
        await callback.answer("Package not found", show_alert=True)
        return
    if not await can_manage_package(FakeMessage(callback), tracking_id):
        await callback.answer("No permission", show_alert=True)
        return
    if not MINI_APP_URL:
        # No public URL configured: say so instead of minting a dead link.
        await callback.answer("Public links aren't available right now",
                              show_alert=True)
        return

    token = share_links.mint(chat_id, tracking_id)
    url = f"{MINI_APP_URL.rstrip('/')}/share/{token}"
    lifetime = (f"expires in {SHARE_LINK_TTL_DAYS} days"
                if SHARE_LINK_TTL_DAYS > 0 else "does not expire")
    await send_ephemeral(
        callback.message,
        f"\U0001f517 <b>Share link</b> ({lifetime}):\n{escape(url)}\n\n"
        "Anyone with this link can see the package's status — never its "
        "tracking number. This message deletes itself; the link keeps working, "
        "and pressing Share again replaces it.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="\U0001f6ab Revoke link",
                                 callback_data=f"share_revoke:{token}"),
        ]]),
        disable_web_page_preview=True,
    )
    await callback.answer("Link created")


@router.callback_query(F.data.startswith("share_revoke:"))
async def callback_share_revoke(callback: CallbackQuery):
    """Kill a share link.

    Guarded like minting: in a group, a member who can see the link message
    must not be able to revoke someone else's link (the message is ephemeral,
    so this window is short — the guard still belongs here).
    """
    token = callback.data.split(":", 1)[1]
    record = share_links.lookup(token)
    if record is None:
        await callback.answer("That link is already gone", show_alert=True)
        return
    if not await can_manage_package(FakeMessage(callback),
                                    record.get("tracking_id", "")):
        await callback.answer("No permission", show_alert=True)
        return

    share_links.revoke(token)
    await send_ephemeral(
        callback.message,
        "\U0001f6ab <b>Link revoked.</b> Anyone who had that URL can no longer "
        "open the page. Press Share again for a new link.",
        parse_mode=ParseMode.HTML,
    )
    await callback.answer("Link revoked")


@router.callback_query(F.data.startswith("remove:"))
async def callback_remove_ask(callback: CallbackQuery):
    tracking_id = callback.data.split(":", 1)[1]
    chat_id = callback.message.chat.id

    # Guard: package may have been removed since this button was rendered.
    if tracking_id not in track_sessions.get(chat_id, {}):
        await callback.answer("Package not found", show_alert=True)
        return

    if not await can_manage_package(FakeMessage(callback), tracking_id):
        await callback.answer("No permission", show_alert=True)
        return

    name = track_sessions[chat_id][tracking_id]["name"]
    store_confirmation((chat_id, "remove", tracking_id), callback.from_user.id)
    await safe_edit_text(
        callback.message,
        f"Are you sure you want to remove <b>{escape(name)}</b>?",
        parse_mode=ParseMode.HTML,
        reply_markup=build_confirm_keyboard("remove", tracking_id),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("confirm_remove:"))
async def callback_confirm_remove(callback: CallbackQuery):
    tracking_id = callback.data.split(":", 1)[1]
    chat_id = callback.message.chat.id

    key = (chat_id, "remove", tracking_id)
    requester_id = get_confirmation(key)
    if requester_id is None:
        await _confirm_dead(callback, "run /remove again if you still want that.")
        return
    if callback.from_user.id != requester_id:
        await callback.answer("Only the person who requested this can confirm it.", show_alert=True)
        return
    if not await can_manage_package(FakeMessage(callback), tracking_id):
        await callback.answer("No permission", show_alert=True)
        return

    drop_confirmation(key)

    if tracking_id in track_sessions.get(chat_id, {}):
        name = track_sessions[chat_id][tracking_id]["name"]
        del track_sessions[chat_id][tracking_id]
        save_data()
        await carriers.stop_17track_if_unshared([tracking_id], chat_id)
        await safe_edit_text(callback.message, f"\U0001f5d1 Removed <b>{escape(name)}</b>", parse_mode=ParseMode.HTML)
    else:
        await safe_edit_text(callback.message, "Package already removed.")
    await callback.answer()


@router.callback_query(F.data == "confirm_purge")
async def callback_confirm_purge(callback: CallbackQuery):
    chat_id = callback.message.chat.id

    key = (chat_id, "purge", "")
    requester_id = get_confirmation(key)
    if requester_id is None:
        await _confirm_dead(callback, "run /purge again if you still want that.")
        return
    if callback.from_user.id != requester_id:
        await callback.answer("Only the person who requested this can confirm it.", show_alert=True)
        return
    if callback.message.chat.type != ChatType.PRIVATE:
        if not await is_admin(FakeMessage(callback)):
            await callback.answer("\u274c Only group admins can purge delivered packages.", show_alert=True)
            return

    drop_confirmation(key)

    removed = [tid for tid, info in track_sessions.get(chat_id, {}).items()
               if info.get("status") == "Delivered"]
    for tid in removed:
        del track_sessions[chat_id][tid]
    save_data()
    await carriers.stop_17track_if_unshared(removed, chat_id)
    await safe_edit_text(
        callback.message,
        f"\U0001f5d1 Removed <b>{len(removed)}</b> delivered package(s).",
        parse_mode=ParseMode.HTML,
    )
    await callback.answer()


@router.callback_query(F.data == "confirm_clear")
async def callback_confirm_clear(callback: CallbackQuery):
    chat_id = callback.message.chat.id

    key = (chat_id, "clear", "")
    requester_id = get_confirmation(key)
    if requester_id is None:
        await _confirm_dead(callback, "run /clear again if you still want that.")
        return
    if callback.from_user.id != requester_id:
        await callback.answer("Only the person who requested this can confirm it.", show_alert=True)
        return
    if callback.message.chat.type != ChatType.PRIVATE:
        if not await is_admin(FakeMessage(callback)):
            await callback.answer("\u274c Only group admins can clear all packages.", show_alert=True)
            return

    drop_confirmation(key)

    if chat_id in track_sessions:
        count = len(track_sessions[chat_id])
        to_stop = list(track_sessions[chat_id])
        track_sessions[chat_id].clear()
        save_data()
        await carriers.stop_17track_if_unshared(to_stop, chat_id)
        await safe_edit_text(callback.message, f"\U0001f5d1 Cleared <b>{count}</b> package(s).", parse_mode=ParseMode.HTML)
    else:
        await safe_edit_text(callback.message, "Nothing to clear.")
    await callback.answer()


@router.callback_query(F.data == "cancel_action")
async def callback_cancel(callback: CallbackQuery):
    await safe_edit_text(callback.message, "\u274c Action cancelled.")
    await callback.answer()


# The rename hand-off. "Reply with the new name" has to know WHICH package the
# answer is for, and the prompt must NOT carry the tracking number: this bot keeps
# numbers out of permanent history (cards are ephemeral, /list omits them) and this
# prompt stays until it is answered. So the target waits here, keyed by chat, bound
# to the user who tapped — the confirmation handlers' requester rule — and with a
# deadline, so a stale prompt cannot capture an unrelated later message.
# In memory on purpose: this is UI state, not data. A restart costs one re-tap.
_RENAME_TTL_SECONDS = 600
_pending_renames: Dict[int, Tuple[str, int, float]] = {}


def _take_pending_rename(chat_id: int, user_id: int) -> Optional[str]:
    """The live rename target for this chat+user, consumed; None if none or expired.

    Consuming on lookup is the point: one message is one attempt, so a leftover
    target cannot rename with whatever arrives after it. Another user's message does
    NOT consume it — in a group they would otherwise spend a rename they never asked
    for.
    """
    entry = _pending_renames.get(chat_id)
    if entry is None or entry[1] != user_id:
        return None
    tracking_id, _requester, deadline = entry
    _pending_renames.pop(chat_id, None)
    return tracking_id if deadline > time.monotonic() else None


@router.callback_query(F.data.startswith("rename:"))
async def callback_rename(callback: CallbackQuery):
    """Ask for the new name and remember which package the answer belongs to.

    What this replaced (reported 2026-09-26): the button replied with a
    "<code>/name &lt;id&gt; New Name Here</code>" block to copy, edit and send. It
    looked like something had been renamed — while a tap on that block only COPIES
    it, and a user who sent it verbatim named their package the literal words
    "New Name Here". ForceReply makes it one typed answer, applied by
    unknown_handler (a bare name is not a command, so that is the only handler it
    can reach).
    """
    tracking_id = callback.data.split(":", 1)[1]
    chat_id = callback.message.chat.id
    if not await can_manage_package(FakeMessage(callback), tracking_id):
        await callback.answer("No permission", show_alert=True)
        return
    info = track_sessions.get(chat_id, {}).get(tracking_id) or {}
    label = (info.get("name") or "").strip() or "this package"
    _pending_renames[chat_id] = (
        tracking_id,
        callback.from_user.id if callback.from_user else 0,
        time.monotonic() + _RENAME_TTL_SECONDS,
    )
    await callback.message.answer(
        f"\u270f\ufe0f Rename <b>{escape(label)}</b>\nReply with the new name.",
        parse_mode=ParseMode.HTML,
        reply_markup=ForceReply(selective=True),
    )
    await callback.answer()


# Pro tier (limits, quotas, Solana payments) now lives in pro.py (Session 4
# of EXTRACTION_PLAN.md). Names are re-imported here so handlers and the
# Mini App views keep addressing main.<name> exactly as before.
import pro  # noqa: E402
from pro import (  # noqa: E402,F401  (re-exports; see pro.py docstring)
    _expiry_warned, _pending_payments, _pro_users,
    _activate_pro, _pro_expiry_task, _sol_rpc, _tx_payment_info,
    check_intl_limit, check_package_limit, count_international, is_pro,
    load_pro_state, monitor_solana_payments, pkg_limit,
    save_pro_users,
)


# Mini App backend (validation, views, app assembly) now lives in miniapp.py
# (Session 5 of EXTRACTION_PLAN.md). Re-exported here so tests and startup
# keep addressing main.<name> exactly as before. miniapp reaches refresh
# plumbing itself (lazy import) — no configure() wiring needed anymore.
import miniapp  # noqa: E402
from miniapp import (  # noqa: E402,F401  (re-exports; see miniapp.py docstring)
    _api_add, _api_check_payment, _api_create_invoice, _api_direction,
    _api_international,
    _api_mute, _api_packages, _api_remove, _api_rename,
    _build_miniapp_app, _miniapp_chat_id, _miniapp_user, _package_payload,
    _validate_init_data, _webapp_index, _webapp_share,
    announce_miniapp_url, load_miniapp_url_state, maybe_announce_miniapp_url,
    save_miniapp_url_state,
)


# ──────────────────────────────────────────────
# Startup
# ──────────────────────────────────────────────
async def check_17track_key() -> bool:
    """Verifies TRACK17_API_KEY against /getquota. Returns True if the key is
    valid or not set, False if set but invalid — the bot carries on without
    17TRACK rather than hard-failing. If the quota field names differ from
    what we expect, print the raw payload instead of '?' placeholders."""
    if track17_api_key == "default_api_key":
        return True

    try:
        resp = await http_client().post(
            f"{TRACK17_BASE_URL}/getquota",
            headers=_17track_headers(),
            json=[],
        )
        data = resp.json()
    except Exception as e:
        logger.warning("\u26a0\ufe0f Could not reach 17TRACK to verify TRACK17_API_KEY: %s", e)
        return False

    if data.get("code") == 0:
        q = data.get("data") or {}
        used, total, remain = q.get("quota_used"), q.get("quota_total"), q.get("quota_remain")
        if used is None or total is None:
            logger.info("\u2705 17TRACK key verified \u2014 quota data (raw): %s", q)
        else:
            logger.info("\u2705 17TRACK key verified \u2014 quota: %s/%s used, %s remaining.",
                        used, total, remain)
        return True

    logger.error("\u274c 17TRACK key check FAILED: %s", data)
    # The paid source going offline is invisible otherwise: lookups quietly fall
    # back to the slower tiers, so nobody notices until statuses get stale.
    await botstate.notify_admins(
        "⚠️ 17TRACK rejected our API key — the paid source is offline and lookups "
        "fall back to the slower tiers. See tracker.log.", key="17track-key")
    return False


async def main(token: str):
    global bot, _bot_token
    _bot_token = token
    # storage.py derives the encryption key from the token; keep its view
    # in sync with the rebind above (same value, assigned once, here).
    config._bot_token = token
    setup_logging()
    # ── Single-instance guard (cross-folder) ─────────────────────────────
    # A fixed lock path — NOT relative — so a second copy of this bot in any
    # directory (e.g. an old backup) can't poll the same token concurrently.
    lock_dir = Path.home() / "Library" / "Caches" / "packeybot"
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_fh = open(lock_dir / "instance.lock", "a")
    try:
        fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        logger.error("❌ Another packeybot instance is already running "
                     "(lock: %s) — exiting so it isn't interfered with.",
                     lock_dir / "instance.lock")
        # This runs before the Bot exists, so the alert goes out over the token.
        await botstate.notify_admins(
            "⚠️ A second Packey instance started and exited — another instance "
            "already holds the lock, so this one did not run. See tracker.log.",
            key="instance")
        return
    lock_fh.write(str(os.getpid()))
    lock_fh.flush()
    load_data()
    load_cooldown()
    load_share_links()
    load_pro_state()
    # The receipt trail is the durable proof of payment: restore any Pro that a
    # crash between the two writes left out of pro_users (2026-10-04 audit).
    # Runs before the Bot exists, so the alert rides the pre-Bot path — whose
    # token-in-URL leak the redactor now covers.
    fixed = pro.reconcile_receipts()
    if fixed:
        await botstate.notify_admins(
            "PRO reconciled from the receipt trail for "
            f"{len(fixed)} chat(s) — details in tracker.log.")
    # Privacy: never leave a browser-cookie snapshot on disk between runs.
    # Cleanup also runs on shutdown; the startup pass covers ungraceful exits.
    try:
        import usps_browser
        usps_browser.cleanup_profile_copy()
    except Exception:
        pass

    dp = Dispatcher()
    import screens  # six review-able screens (screens.py); own router, own callbacks
    # screens.router goes FIRST: the main router ends in a catch-all
    # (unknown_handler) that would otherwise swallow /screens.
    dp.include_router(screens.router)
    dp.include_router(router)

    bot = Bot(token=token)
    # botstate owns the live handle read by pro/ui/refresh; refresh.save_now
    # was already wired to main's save_data wrapper at import time.
    botstate.set_bot(bot)
    logger.info("Bot started (%s)", MODEL_NAME)

    # A state file that could not be decrypted was preserved as .locked and its
    # store started empty. The loaders do that on purpose (better than refusing to
    # start), which makes this the only place the operator can hear about it.
    if storage.locked_preserved:
        await botstate.notify_admins(
            "⚠️ " + ", ".join(sorted(set(storage.locked_preserved))) +
            " could not be decrypted (wrong DATA_ENCRYPTION_KEY or bot token?) — "
            "preserved as .locked and skipped, so that state started empty. "
            "See tracker.log.", key="locked-state")

    # The backup watchdog (the backup script alerts on failure; this catches the
    # "job never ran" case — asleep through every scheduled window).
    await check_backup_staleness()

    # Tell the operator the bot is up, and what is new since the last start: new
    # code (fingerprint) and a new Mini App URL. Counts only — see
    # botstate.startup_note, which also debounces a crash loop.
    _note = botstate.startup_note(
        os.getpid(),
        {"chats": len(track_sessions),
         "packages": sum(len(pkgs) for pkgs in track_sessions.values()),
         "pro": sum(1 for expiry in _pro_users.values() if expiry > time.time())},
        (MINI_APP_URL or "").strip() or None)
    if _note:
        await botstate.notify_admins(_note, key="startup")

    # Mini App backend — always starts locally so a tunnel has a target.
    web_runner: Optional[web.AppRunner] = None
    try:
        web_runner = web.AppRunner(_build_miniapp_app())
        await web_runner.setup()
        await web.TCPSite(web_runner, MINI_APP_HOST, MINI_APP_PORT).start()
        where = f" (public: {MINI_APP_URL})" if MINI_APP_URL else \
            " (local only — set MINI_APP_URL to your public HTTPS URL to expose it)"
        logger.info("\U0001f5a5\ufe0f Mini App backend on http://%s:%d%s",
                    MINI_APP_HOST, MINI_APP_PORT, where)
    except OSError as e:
        logger.warning("\u26a0\ufe0f Mini App backend not started: %s", e)
        web_runner = None

    # P88: the shop's private listener + loop (597.works' shipped orders). Its own
    # port on 127.0.0.1 only — never the Mini App port, which a tunnel serves.
    shop_runner: Optional[web.AppRunner] = None
    _shop_task = None
    if shop.enabled():
        shop.load()
        try:
            shop_runner = web.AppRunner(shop.build_app())
            await shop_runner.setup()
            await web.TCPSite(shop_runner, "127.0.0.1", config.SHOP_API_PORT).start()
            logger.info("\U0001f6cd\ufe0f Shop tracking listener on http://127.0.0.1:%d", config.SHOP_API_PORT)
            _shop_task = asyncio.create_task(shop.run_loop())  # keep a reference
        except OSError as e:
            logger.warning("\u26a0\ufe0f Shop tracking not started: %s", e)
            shop_runner = None

    # Populate the Telegram "☰ commands" menu (shown on the text-input bar).
    menu_commands = [BotCommand(command=name, description=desc)
                     for name, desc in MENU_ITEMS]
    try:
        await bot.set_my_commands(menu_commands)
    except Exception as e:
        logger.warning("Could not set the commands menu: %s", e)

    # The operator's menu: /ping ON TOP of the full list — a chat-scoped menu
    # REPLACES the default one (Telegram picks the most specific scope and never
    # merges), so the registration must carry the whole list.
    for _owner in sorted(OWNER_CHAT_IDS):
        try:
            await bot.set_my_commands(
                [BotCommand(command="ping", description="Broadcast to every chat")]
                + menu_commands,
                scope=BotCommandScopeChat(chat_id=_owner))
        except Exception as e:
            logger.warning("Could not set the operator commands menu: %s", e)

    if not config.WEBHOOK_TOKEN:
        await botstate.notify_admins(
            "⚠️ The 17TRACK webhook is DISABLED (no WEBHOOK_TOKEN set) — push "
            "events are off and tracking runs on the poller alone. Set it in "
            ".env and update the URL in 17TRACK's console to re-enable pushes.",
            key="webhook")

    # The persistent "📦 Packages" menu button was removed as redundant —
    # /start and /list already carry the "Open the app" button. Actively
    # reset to the default button in case the old one is still set.
    try:
        await bot.set_chat_menu_button(menu_button=MenuButtonDefault())
    except Exception as e:
        logger.warning("Could not reset the menu button: %s", e)

    # The Mini App button bakes MINI_APP_URL into each message at send time —
    # if the tunnel URL changed since last run, ship one fresh button to
    # every chat with packages so stale buttons self-heal (no-op otherwise).
    _announce = maybe_announce_miniapp_url(bot)
    if _announce is not None:
        try:
            await _announce
        except Exception as e:
            logger.warning("Mini App URL announcement failed: %s", e)

    track17_ok = await check_17track_key()
    sources = []
    if track17_api_key != 'default_api_key' and track17_ok:
        # Register only what 17TRACK will actually serve: a free chat's numbers
        # can't use it (Pro perk), and a number routed to an official API doesn't
        # need it — either way a slot spent there is a slot wasted.
        await re_register_all_17track(
            eligible=lambda cid, tid: carriers._use_17track(
                carriers.detect_carrier(tid)["code"], pro.is_pro(cid)))
        sources.append("17TRACK")
    if usps_api.enabled():
        sources.append("USPS API v3 (official)")
    if USPS_API_USERID:
        sources.append("USPS Web Tools (USPS packages)")
    if USPS_BROWSER_TRACK:
        try:
            import usps_browser
            tiers = ", ".join(
                f"{usps_browser.page_label(slug)}"
                for slug in usps_browser.browser_slugs())
            sources.append(f"carrier-site browser ({tiers})")
        except ImportError:
            sources.append("USPS browser (experimental)")
    if ship24.enabled():
        # Listed last on purpose: it is the paid last resort, not a first choice.
        sources.append("Ship24 (paid fallback)")
    if sources:
        logger.info("\U0001f4e1 Status sources active: %s (plus direct scraping for non-blocked carriers).",
                    ", ".join(sources))
    else:
        logger.info("\U0001f4e1 No TRACK17_API_KEY set \u2014 most "
                    "carriers will show 'Unavailable'. Set TRACK17_API_KEY for "
                    "full coverage.")

    _updater_task = asyncio.create_task(background_updater())  # keep a reference
    _sol_task = asyncio.create_task(monitor_solana_payments())  # keep a reference
    _expiry_task = asyncio.create_task(_pro_expiry_task())      # keep a reference
    try:
        await dp.start_polling(bot)
    finally:
        _updater_task.cancel()
        # These two are long-lived too: cancel them so shutdown is complete
        # instead of leaving them to be torn down with the loop.
        _sol_task.cancel()
        _expiry_task.cancel()
        save_data()
        save_cooldown()
        try:
            import usps_browser
            usps_browser.cleanup_profile_copy()  # privacy: drop the cookie snapshot
        except Exception:
            pass
        if carriers._http is not None and not carriers._http.is_closed:
            await carriers._http.aclose()
        await bot.session.close()
        if web_runner is not None:
            await web_runner.cleanup()
        if _shop_task is not None:
            _shop_task.cancel()
        if shop_runner is not None:
            shop.save()
            await shop_runner.cleanup()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Telegram Package Tracker Bot")
    parser.add_argument(
        "token", nargs="?", default=os.getenv("TELEGRAM_BOT_API_TOKEN"),
        help="Telegram bot token (or set TELEGRAM_BOT_API_TOKEN env var)",
    )
    parser.add_argument(
        "--track17-key", dest="track17_key", default=None,
        help="17TRACK API key (or set TRACK17_API_KEY env var)",
    )
    args = parser.parse_args()

    if not args.token:
        print("Error: Bot token required")
        print("Usage: python3 main.py <BOT_TOKEN> [--track17-key KEY]")
        sys.exit(1)

    # CLI flags take priority over the env vars read at module load time.
    if args.track17_key:
        track17_api_key = args.track17_key
        # config.py holds the copy the backends read at call time
        # (carriers._17track_headers / register_17track / _check_17track), so the
        # override has to land there. The old carriers.track17_api_key assignment
        # was dead: nothing ever read that attribute.
        config.track17_api_key = args.track17_key

    asyncio.run(main(args.token))