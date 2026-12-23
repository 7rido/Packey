"""Shop tracking (P88): Packey watches the parcels of your shop's shipped orders.

The shop (running on this same machine) owns the list. Every couple of
minutes it POSTs the full set of parcels it wants watched to /shop/sync and gets
back each parcel's latest status. Packey reconciles: new numbers are added, numbers
the shop no longer lists are dropped (delivered and confirmed, cancelled, a number
that was corrected). One direction, one idempotent call — a restart on either side
loses nothing, and a missed call is simply the next call.

Kept apart from the Telegram side on purpose:
  * its own store (shop_parcels.json, encrypted at rest like every state file),
    never storage.track_sessions — so no shop parcel shows in anyone's list, counts
    against a limit, or reaches the Mini App, the purge, the lost-package detector
    or a Telegram chat;
  * its own listener on 127.0.0.1:SHOP_API_PORT — never the Mini App port, which a
    public tunnel serves; every request needs the shared bearer token;
  * its own loop, which looks parcels up with the owner's (Pro) sources but never
    the paid tier (carriers.NO_PAID_LOOKUPS).

What the shop is told is exactly what Packey knows: status, the carrier's last
line, when it last moved, and whether a Delivered claim is CONFIRMED (official
source, or Packey's bounded verification series passed). The shop only acts on a
confirmed delivery — a false Delivered would email a customer.

The owner gets one Telegram ping per problem (failed attempt, waiting at a pickup
point, carrier exception, no movement for SHOP_STUCK_DAYS) — order number and a
link to the order, never a tracking number or a customer detail.
"""
import asyncio
import hmac
import json
import logging
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from aiohttp import web

import botstate
import carriers
import config
import refresh
import storage

logger = logging.getLogger("tracker")

STATE_FILE = "shop_parcels.json"
MAX_PARCELS = 200                 # the shop never ships this many at once
LOOP_SECONDS = 30                 # how often the loop looks for due parcels
CHECKS_PER_TICK = 10              # lookups per tick, so one tick stays short
REFRESH_FLOOR_SECONDS = 120       # "check all now" can't be spammed into a lookup storm
# P95: a failed look waits at least this long. The shared Unavailable lane retries a Pro number after 60 s, and a shop
# look may open the carrier's page in (headless) Chrome, so a page that keeps failing must not start Chrome every minute.
FAILED_RETRY_SECONDS = 900
ORDER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,39}$")
NUMBER_RE = re.compile(r"^[A-Z0-9]{8,40}$")
PROBLEM_STATUSES = {
    "Delivery Attempted": "delivery attempted, nobody got it",
    "Available for Pickup": "waiting at a pickup point",
    "Exception": "carrier exception (returned, damaged or address problem)",
}

# tracking number -> {"order", "carrier_hint", "added_at", "info": {...}, "pinged": [...]}
_parcels: Dict[str, dict] = {}
_due: Dict[str, float] = {}       # monotonic due time per number; inf = nothing to do
_last_sync_at: Optional[str] = None
# None, not 0.0: time.monotonic() can be process-relative (it is on the system
# Python 3.9), and 0.0 would then floor away the first press after a start.
_last_refresh_at = None
_pending_pings: List[tuple] = []  # (order, kind, text) — drained by the loop


# ── store ───────────────────────────────────────────────────────────────────

def _path() -> Path:
    return Path(STATE_FILE)


def load() -> None:
    """Tolerant load, like the other sidecars: an unreadable file warns and starts
    empty — the shop re-sends its whole list on the next sync anyway."""
    _parcels.clear()
    _due.clear()
    path = _path()
    if not path.exists():
        return
    try:
        text, _enc = storage._read_protected(path)
        data = json.loads(text) if text else {}
    except (SystemExit, ValueError, TypeError, OSError) as e:
        logger.warning("Shop parcels could not be read (%s) — starting empty", type(e).__name__)
        return
    for number, rec in (data.get("parcels") or {}).items():
        if isinstance(rec, dict) and isinstance(rec.get("info"), dict):
            _parcels[number] = rec
            _due[number] = 0.0      # look again soon after a restart
    logger.info("Shop tracking: %d parcel(s) loaded", len(_parcels))


def save() -> None:
    try:
        storage._write_protected(_path(), json.dumps({"parcels": _parcels}))
    except OSError as e:
        logger.warning("Shop parcels could not be saved: %s", e)


# ── what the shop is told ───────────────────────────────────────────────────

def delivered_confirmed(info: dict) -> bool:
    """A Delivered the shop may act on: claimed by an official source, or by a
    known source whose bounded verification series has passed. Mirrors the
    claimant rules in refresh._delivered_verify_secs (an unknown claimant's
    'verified' flag carries no weight)."""
    if info.get("status") != "Delivered":
        return False
    claimant = refresh._source_authority(info.get("delivered_by") or "")
    if claimant >= refresh._SOURCE_AUTHORITY["USPS API"]:
        return True
    return claimant > 0 and bool(info.get("delivery_verified"))


def _parse_iso(ts: Optional[str]) -> Optional[float]:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def problem_of(rec: dict, now: Optional[float] = None) -> Optional[str]:
    """The parcel's current problem kind, or None."""
    info = rec.get("info") or {}
    status = info.get("status") or "Pending"
    if status in PROBLEM_STATUSES:
        return status
    if status == "Delivered":
        return None
    now = time.time() if now is None else now
    moved = _parse_iso(info.get("last_event_at")) or _parse_iso(rec.get("added_at"))
    if moved is not None and now - moved >= config.SHOP_STUCK_DAYS * 86400:
        return "Stuck"
    return None


def parcel_payload(number: str, rec: dict) -> dict:
    """Explicit allowlist — the stored record is never handed out as-is."""
    info = rec.get("info") or {}
    return {
        "order": rec.get("order"),
        "number": number,
        "status": info.get("status") or "Pending",
        "detail": info.get("detail") or None,
        "carrier": info.get("carrier_name") or rec.get("carrier_hint") or None,
        "lastEventAt": info.get("last_event_at") or None,
        "lastCheckedAt": info.get("last_checked") or None,
        "lookupFailed": bool(info.get("last_lookup_failed")),
        "deliveredConfirmed": delivered_confirmed(info),
        "problem": problem_of(rec),
    }


# ── reconcile ───────────────────────────────────────────────────────────────

def _clean_watch(raw) -> Tuple[List[dict], int]:
    """Validate the shop's list: (clean entries, how many were skipped).
    A wrong SHAPE (not a list, too long) raises ValueError with a reason; one
    bad ENTRY is skipped, so a single odd tracking number never stops every
    other order from being followed."""
    if not isinstance(raw, list):
        raise ValueError("watch must be a list")
    if len(raw) > MAX_PARCELS:
        raise ValueError(f"at most {MAX_PARCELS} parcels")
    out, seen, skipped = [], set(), 0
    for item in raw:
        if not isinstance(item, dict):
            skipped += 1
            continue
        order = str(item.get("order") or "").strip()
        number = "".join(str(item.get("number") or "").upper().split()).replace("-", "")
        hint = str(item.get("carrier") or "").strip()[:40] or None
        if not ORDER_RE.match(order) or not NUMBER_RE.match(number):
            skipped += 1
            continue
        if number in seen:
            continue
        seen.add(number)
        out.append({"order": order, "number": number, "carrier": hint})
    return out, skipped


def sync(watch: List[dict]) -> List[dict]:
    """Make the watched set equal the shop's list; return every parcel's status."""
    global _last_sync_at
    wanted = {w["number"]: w for w in watch}
    changed = False
    for number in list(_parcels):
        if number not in wanted:
            _parcels.pop(number, None)
            _due.pop(number, None)
            changed = True
    for number, w in wanted.items():
        rec = _parcels.get(number)
        if rec is None:
            _parcels[number] = {"order": w["order"], "carrier_hint": w.get("carrier"),
                                "added_at": storage.now_iso(), "registered": False,
                                "info": {"status": "Pending", "name": f"Order {w['order']}"},
                                "pinged": []}
            _due[number] = 0.0
            changed = True
        elif rec.get("order") != w["order"] or rec.get("carrier_hint") != w.get("carrier"):
            rec["order"], rec["carrier_hint"] = w["order"], w.get("carrier")
            changed = True
    _last_sync_at = storage.now_iso()
    if changed:
        save()
    return [parcel_payload(n, _parcels[n]) for n in wanted]


def request_refresh() -> int:
    """'Run a tracking check': every watched parcel is due now (floored)."""
    global _last_refresh_at
    now = time.monotonic()
    if _last_refresh_at is not None and now - _last_refresh_at < REFRESH_FLOOR_SECONDS:
        return 0
    _last_refresh_at = now
    for number, rec in _parcels.items():
        if not delivered_confirmed(rec.get("info") or {}):
            _due[number] = 0.0
    return len(_parcels)


# ── the loop ────────────────────────────────────────────────────────────────

def _schedule(number: str, info: dict) -> None:
    """Same rules as refresh._check_one: from the fresh state; a failed lookup
    retries on the Unavailable lane; terminal Delivered gets the verification
    series until it is confirmed, then nothing."""
    st = info.get("status") or "Pending"
    schedule_from = "Unavailable" if info.get("last_lookup_failed") else st
    secs = refresh.cadence_seconds(schedule_from, True)
    if secs is not None and info.get("last_lookup_failed"):
        secs = max(secs, FAILED_RETRY_SECONDS)   # P95: no Chrome-every-minute on a failing page
    if secs is None:
        secs = None if delivered_confirmed(info) else (refresh._delivered_verify_secs(info) or refresh.DELIVERY_VERIFY_SECS)
    _due[number] = float("inf") if secs is None else time.monotonic() + secs


async def check_one(number: str) -> None:
    rec = _parcels.get(number)
    if rec is None:
        return
    if not rec.get("registered"):
        # First look: the shared add flow (17TRACK registration + live fetch).
        info, _reg = await refresh._register_and_fetch(number, is_pro=True, chat_id=None)
        if _parcels.get(number) is not rec:      # dropped by a sync meanwhile
            return
        info["name"] = f"Order {rec.get('order')}"
        info["porch_guard"] = False
        if not info.get("last_lookup_failed"):
            info["last_event_at"] = storage.now_iso()
        rec["info"] = info
        rec["registered"] = True
    else:
        info = rec["info"]
        refresh._expect_browser_data(number, info)
        # P95: allow_browser=True, as the first look (_register_and_fetch) and a Telegram command already do. Without it,
        # USPS_BROWSER_ONDEMAND skipped the USPS page on every repeat look; with no USPS API keys and 17TRACK held back
        # until after the browser, a USPS parcel got no source at all and froze on its first status (one parcel: "Info
        # Received" for 8 days while USPS said Delivered). UPS/FedEx already read their page here (PRO_BROWSER_FIRST).
        status, carrier, source, detail = await carriers.fetch_track_status(number, allow_browser=True, is_pro=True)
        if _parcels.get(number) is not rec:
            return
        # notify=None: no Telegram notice of any kind from the shared machinery.
        refresh._apply_lookup(info, status, carrier, source, detail, changed_only=True, notify=None)
        refresh._store_scan_extras(number, info)
        info.pop("events", None)                 # the shop shows the last line only
    _schedule(number, rec["info"])
    _note_problem(number, rec)
    save()


def _note_problem(number: str, rec: dict) -> None:
    kind = problem_of(rec)
    pinged = rec.setdefault("pinged", [])
    if kind is None:
        # Moving again / delivered: a later stall pings afresh.
        if "Stuck" in pinged and (rec.get("info") or {}).get("status") != "Delivered":
            pinged.remove("Stuck")
        return
    if kind in pinged:
        return
    pinged.append(kind)
    order = rec.get("order") or "?"
    what = (PROBLEM_STATUSES.get(kind)
            or f"no carrier movement for {config.SHOP_STUCK_DAYS}+ days")
    text = f"\U0001f4e6 Shop order {order}: {what}."
    if config.SHOP_ADMIN_URL:
        text += f"\n{config.SHOP_ADMIN_URL}/admin/orders/{order}"
    _pending_pings.append((order, kind, text))


async def _flush_pings() -> None:
    while _pending_pings:
        order, kind, text = _pending_pings.pop(0)
        await botstate.notify_admins(text, key=f"shop:{order}:{kind}")


async def tick() -> int:
    """One pass: look up the parcels that are due (a bounded number)."""
    now = time.monotonic()
    due = [n for n in list(_parcels) if _due.get(n, 0.0) <= now][:CHECKS_PER_TICK]
    for number in due:
        try:
            await check_one(number)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("Shop lookup failed for %s: %s",
                           carriers._sanitize_tracking_id(number), type(e).__name__)
            _due[number] = time.monotonic() + 600
    await _flush_pings()
    return len(due)


async def run_loop() -> None:
    carriers.NO_PAID_LOOKUPS.set(True)        # this task's lookups never pay
    logger.info("\U0001f6cd️ Shop tracking loop started (%d parcel(s))", len(_parcels))
    while True:
        try:
            await tick()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("Shop tracking tick failed: %s", type(e).__name__)
            await botstate.notify_admins(
                "⚠️ Shop tracking loop error: " + type(e).__name__ + " (see tracker.log)",
                key="shop-loop")
        await asyncio.sleep(LOOP_SECONDS)


# ── the private listener ────────────────────────────────────────────────────

@web.middleware
async def _auth(request, handler):
    token = config.SHOP_API_TOKEN
    given = request.headers.get("Authorization", "")
    if not token or not hmac.compare_digest(given.encode(), ("Bearer " + token).encode()):
        return web.json_response({"error": "unauthorized"}, status=401)
    return await handler(request)


async def _api_health(_request):
    return web.json_response({"ok": True, "watching": len(_parcels), "lastSyncAt": _last_sync_at})


async def _api_sync(request):
    try:
        body = await request.json()
        watch, skipped = _clean_watch((body or {}).get("watch"))
    except ValueError as e:
        return web.json_response({"error": str(e)}, status=422)
    except Exception:
        return web.json_response({"error": "bad json"}, status=400)
    if skipped:
        logger.warning("Shop sync: %d unusable entr%s skipped", skipped, "y" if skipped == 1 else "ies")
    parcels = sync(watch)
    return web.json_response({"ok": True, "watching": len(parcels), "skipped": skipped,
                              "parcels": parcels, "syncedAt": _last_sync_at})


async def _api_refresh(_request):
    n = request_refresh()
    return web.json_response({"ok": True, "queued": n})


def build_app() -> web.Application:
    app = web.Application(middlewares=[_auth], client_max_size=256 * 1024)
    app.router.add_get("/shop/health", _api_health)
    app.router.add_post("/shop/sync", _api_sync)
    app.router.add_post("/shop/refresh", _api_refresh)
    return app


def enabled() -> bool:
    return bool(config.SHOP_API_TOKEN)
