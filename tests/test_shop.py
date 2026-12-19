"""P88 — shop tracking for 597.works (shop.py).

What these pin down:
  * the listener refuses anything without the shared token, and validates input;
  * sync makes the watched set equal the shop's list, and the store is encrypted;
  * a shop parcel's normal status changes never reach Telegram — nothing is queued
    in the shared notice queues and no message is sent;
  * a Delivered is only "confirmed" from an official source or after the bounded
    verification series (a false Delivered would email a customer);
  * problems (failed attempt, pickup point, exception, stuck) ping the owner once,
    with the order number and never the tracking number;
  * the shop's lookups never reach the paid tier.
"""
import asyncio
import json
import time
from datetime import datetime, timedelta, timezone

import pytest
from aiohttp.test_utils import TestClient, TestServer

import botstate
import carriers
import config
import refresh
import shop
import storage

TOKEN = "t" * 40
USPS = "9400111206200074888350"
UPS = "1Z999AA10123456784"


@pytest.fixture(autouse=True)
def _token(monkeypatch):
    monkeypatch.setattr(config, "SHOP_API_TOKEN", TOKEN)
    monkeypatch.setattr(config, "SHOP_STUCK_DAYS", 4)
    monkeypatch.setattr(config, "SHOP_ADMIN_URL", "https://597.works")


def _carrier(name="USPS"):
    return {"code": name.lower(), "name": name, "url": "https://example.test"}


def _fake_register(status="In Transit", source="USPS API"):
    async def _rf(number, is_pro=None, chat_id=None):
        assert is_pro is True and chat_id is None
        return ({"status": status, "source": source, "carrier": "usps", "carrier_name": "USPS",
                 "carrier_url": "https://example.test", "last_lookup_failed": False,
                 "last_checked": storage.now_iso(), "added_at": storage.now_iso()}, "registered")
    return _rf


def _fake_fetch(answers):
    """Each call pops the next (status, source, detail)."""
    async def _ff(number, allow_browser=None, is_pro=None):
        status, source, detail = answers.pop(0)
        return status, _carrier(), source, detail
    return _ff


async def _call(method, path, body=None, token=TOKEN):
    app = shop.build_app()
    async with TestClient(TestServer(app)) as c:
        headers = {"Authorization": "Bearer " + token} if token is not None else {}
        r = await c.request(method, path, json=body, headers=headers)
        return r.status, await r.json()


# ── the door ────────────────────────────────────────────────────────────────

def test_no_token_wrong_token_and_feature_off_are_all_refused(monkeypatch):
    assert asyncio.run(_call("GET", "/shop/health", token=None))[0] == 401
    assert asyncio.run(_call("GET", "/shop/health", token="x" * 40))[0] == 401
    assert asyncio.run(_call("GET", "/shop/health"))[0] == 200
    monkeypatch.setattr(config, "SHOP_API_TOKEN", "")
    assert asyncio.run(_call("GET", "/shop/health", token=""))[0] == 401


def test_bad_input_is_refused_with_a_reason():
    # One unusable entry is skipped; the good ones are still followed.
    st, body = asyncio.run(_call("POST", "/shop/sync", {"watch": [
        {"order": "JY-1", "number": "abc"}, {"order": "<b>", "number": USPS}, "junk",
        {"order": "JY-2", "number": " 9400 1112-0620 0074 000001 "}]}))
    assert st == 200 and body["skipped"] == 3 and body["watching"] == 1
    assert body["parcels"][0]["number"] == "9400111206200074000001"
    # A wrong shape is refused with a reason.
    many = [{"order": f"M-{i}", "number": f"9400111206200074{i:06d}"} for i in range(shop.MAX_PARCELS + 1)]
    assert asyncio.run(_call("POST", "/shop/sync", {"watch": many}))[0] == 422
    assert asyncio.run(_call("POST", "/shop/sync", {"watch": "nope"}))[0] == 422


# ── reconcile + store ───────────────────────────────────────────────────────

def test_sync_adds_drops_and_reports_every_parcel(tmp_path):
    st, body = asyncio.run(_call("POST", "/shop/sync", {"watch": [
        {"order": "JY-1015", "number": USPS, "carrier": "USPS"},
        {"order": "M-1014", "number": UPS.lower(), "carrier": "UPS"}]}))
    assert st == 200 and body["watching"] == 2
    assert {p["number"] for p in body["parcels"]} == {USPS, UPS}
    assert all(p["status"] == "Pending" and p["deliveredConfirmed"] is False for p in body["parcels"])
    # The shop stops listing one (delivered / cancelled / corrected): it is dropped.
    st, body = asyncio.run(_call("POST", "/shop/sync", {"watch": [{"order": "JY-1015", "number": USPS}]}))
    assert body["watching"] == 1 and set(shop._parcels) == {USPS}


def test_the_store_is_encrypted_and_survives_a_restart(monkeypatch):
    monkeypatch.setattr(config, "DATA_ENCRYPTION_KEY", "shop-test-key-" + "k" * 30)
    shop.sync([{"order": "JY-1015", "number": USPS, "carrier": "USPS"}])
    raw = open(shop.STATE_FILE, "rb").read()
    assert USPS.encode() not in raw and b"JY-1015" not in raw, "tracking data must be encrypted at rest"
    shop._parcels.clear()
    shop.load()
    assert USPS in shop._parcels and shop._parcels[USPS]["order"] == "JY-1015"


def test_the_payload_is_an_allowlist():
    shop.sync([{"order": "JY-1015", "number": USPS}])
    shop._parcels[USPS]["info"].update({"chat_secret": "x", "events": [1, 2]})
    p = shop.parcel_payload(USPS, shop._parcels[USPS])
    assert set(p) == {"order", "number", "status", "detail", "carrier", "lastEventAt",
                      "lastCheckedAt", "lookupFailed", "deliveredConfirmed", "problem"}


# ── lookups: no Telegram ────────────────────────────────────────────────────

class _Bot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, text))


def test_normal_status_changes_never_reach_telegram(monkeypatch):
    bot = _Bot()
    monkeypatch.setattr(botstate, "bot", bot)
    monkeypatch.setattr(config, "ADMIN_ALERTS", True)
    monkeypatch.setattr(config, "OWNER_CHAT_IDS", {111})
    botstate.reset_alert_throttle()
    monkeypatch.setattr(refresh, "_register_and_fetch", _fake_register("In Transit"))
    monkeypatch.setattr(carriers, "fetch_track_status", _fake_fetch([
        ("Out for Delivery", "USPS API", "Out for delivery, MEMPHIS TN"),
        ("Delivered", "USPS API", "Delivered, front door, MEMPHIS TN")]))
    before = (list(refresh._pending_porch_pings), list(refresh._pending_ofd_alerts),
              list(refresh._pending_lost_notices))
    shop.sync([{"order": "JY-1015", "number": USPS}])
    for _ in range(3):
        asyncio.run(shop.check_one(USPS))
        asyncio.run(shop._flush_pings())
    assert shop._parcels[USPS]["info"]["status"] == "Delivered"
    assert bot.sent == [], "a shop parcel's normal changes must not message anyone"
    assert (refresh._pending_porch_pings, refresh._pending_ofd_alerts,
            refresh._pending_lost_notices) == before


# ── confirmed delivery ──────────────────────────────────────────────────────

def test_an_official_delivered_is_confirmed_at_once(monkeypatch):
    monkeypatch.setattr(refresh, "_register_and_fetch", _fake_register("In Transit"))
    monkeypatch.setattr(carriers, "fetch_track_status", _fake_fetch([("Delivered", "USPS API", "Delivered")]))
    shop.sync([{"order": "JY-1015", "number": USPS}])
    asyncio.run(shop.check_one(USPS))
    asyncio.run(shop.check_one(USPS))
    p = shop.parcel_payload(USPS, shop._parcels[USPS])
    assert p["status"] == "Delivered" and p["deliveredConfirmed"] is True
    assert shop._due[USPS] == float("inf"), "a confirmed delivery is never looked up again"


def test_a_weak_source_delivered_waits_for_the_verification_series(monkeypatch):
    monkeypatch.setattr(refresh, "_register_and_fetch", _fake_register("In Transit", "17TRACK"))
    monkeypatch.setattr(carriers, "fetch_track_status", _fake_fetch(
        [("Delivered", "17TRACK", "Delivered")] * (refresh.DELIVERY_VERIFY_ATTEMPTS + 1)))
    shop.sync([{"order": "JY-1015", "number": UPS}])
    asyncio.run(shop.check_one(UPS))           # register: In Transit
    asyncio.run(shop.check_one(UPS))           # first Delivered claim (17TRACK)
    assert shop._parcels[UPS]["info"]["status"] == "Delivered"
    assert shop.parcel_payload(UPS, shop._parcels[UPS])["deliveredConfirmed"] is False
    assert shop._due[UPS] != float("inf"), "an unconfirmed claim must be looked at again"
    for _ in range(refresh.DELIVERY_VERIFY_ATTEMPTS):
        asyncio.run(shop.check_one(UPS))
    assert shop.parcel_payload(UPS, shop._parcels[UPS])["deliveredConfirmed"] is True


def test_a_retracted_claim_is_not_confirmed(monkeypatch):
    monkeypatch.setattr(refresh, "_register_and_fetch", _fake_register("In Transit", "17TRACK"))
    monkeypatch.setattr(carriers, "fetch_track_status", _fake_fetch([
        ("Delivered", "17TRACK", "Delivered"), ("In Transit", "USPS API", "Arrived at facility")]))
    shop.sync([{"order": "JY-1015", "number": USPS}])
    for _ in range(3):
        asyncio.run(shop.check_one(USPS))
    p = shop.parcel_payload(USPS, shop._parcels[USPS])
    assert p["status"] == "In Transit" and p["deliveredConfirmed"] is False


# ── problem pings ───────────────────────────────────────────────────────────

def test_a_failed_attempt_pings_the_owner_once_without_the_tracking_number(monkeypatch):
    bot = _Bot()
    monkeypatch.setattr(botstate, "bot", bot)
    monkeypatch.setattr(config, "ADMIN_ALERTS", True)
    monkeypatch.setattr(config, "OWNER_CHAT_IDS", {111})
    botstate.reset_alert_throttle()
    monkeypatch.setattr(refresh, "_register_and_fetch", _fake_register("In Transit"))
    monkeypatch.setattr(carriers, "fetch_track_status", _fake_fetch([
        ("Delivery Attempted", "USPS API", "Notice left"),
        ("Delivery Attempted", "USPS API", "Notice left")]))
    shop.sync([{"order": "JY-1015", "number": USPS}])
    for _ in range(3):
        asyncio.run(shop.check_one(USPS))
        asyncio.run(shop._flush_pings())
    assert len(bot.sent) == 1
    chat, text = bot.sent[0]
    assert chat == 111 and "JY-1015" in text and "/admin/orders/JY-1015" in text
    assert USPS not in text


def test_a_parcel_with_no_movement_for_days_is_stuck(monkeypatch):
    shop.sync([{"order": "M-1014", "number": UPS}])
    rec = shop._parcels[UPS]
    old = (datetime.now(timezone.utc) - timedelta(days=5)).isoformat()
    rec["info"].update({"status": "In Transit", "last_event_at": old})
    assert shop.problem_of(rec) == "Stuck"
    rec["info"]["last_event_at"] = storage.now_iso()
    assert shop.problem_of(rec) is None
    rec["info"].update({"status": "Delivered", "last_event_at": old})
    assert shop.problem_of(rec) is None, "a delivered parcel is never stuck"


# ── money ───────────────────────────────────────────────────────────────────

def test_shop_lookups_never_reach_the_paid_tier(monkeypatch):
    """Every free source fails; a normal Pro lookup would buy a Ship24 call — the
    shop's own task must not."""
    monkeypatch.setenv("SHIP24_API_KEY", "apik_test")
    monkeypatch.setattr(carriers.config, "track17_api_key", "default_api_key")
    monkeypatch.setattr(carriers.config, "USPS_API_USERID", None)
    monkeypatch.setattr(carriers.config, "USPS_BROWSER_TRACK", False)
    hits = []

    class _Client:
        async def post(self, url, **kw):
            hits.append(url)
            raise RuntimeError("no network in tests")

    monkeypatch.setattr(carriers, "http_client", lambda: _Client())

    async def as_shop():
        carriers.NO_PAID_LOOKUPS.set(True)
        return await carriers.fetch_track_status("RR123456789CN", is_pro=True)

    asyncio.run(as_shop())
    assert hits == [], "the shop's lookups must never buy a paid call"
    asyncio.run(carriers.fetch_track_status("RR123456789CN", is_pro=True))
    assert hits, "control: outside the shop task the paid tier is still reachable"


def test_check_all_now_is_floored():
    shop.sync([{"order": "JY-1015", "number": USPS}])
    shop._due[USPS] = time.monotonic() + 9999
    assert shop.request_refresh() == 1 and shop._due[USPS] == 0.0
    shop._due[USPS] = time.monotonic() + 9999
    assert shop.request_refresh() == 0, "a second press within the floor does nothing"


# ── P95: USPS parcels read the USPS page on repeat looks ─────────────────────

def test_a_repeat_look_may_use_the_carrier_page(monkeypatch):
    """M-1015 froze on "Info Received" for 8 days: repeat looks never allowed the browser, so with on-demand mode on,
    no USPS API keys and 17TRACK held back until after the browser, a USPS parcel had no source at all."""
    calls = []

    async def _ff(number, allow_browser=None, is_pro=None):
        calls.append((allow_browser, is_pro))
        return "In Transit", _carrier(), "USPS Browser", "Arrived at USPS facility"
    monkeypatch.setattr(refresh, "_register_and_fetch", _fake_register("Info Received", "17TRACK"))
    monkeypatch.setattr(carriers, "fetch_track_status", _ff)
    shop.sync([{"order": "M-1015", "number": USPS}])
    asyncio.run(shop.check_one(USPS))            # first look (already allowed the browser)
    asyncio.run(shop.check_one(USPS))            # repeat look
    assert calls == [(True, True)], "a repeat shop look must allow the carrier page, as a Telegram command does"
    assert shop._parcels[USPS]["info"]["status"] == "In Transit"


def test_with_todays_settings_a_usps_repeat_look_reaches_the_usps_page(monkeypatch):
    """The real routing with the live settings (on-demand on, no USPS keys): only the browser itself is faked."""
    monkeypatch.setattr(carriers.config, "USPS_BROWSER_ONDEMAND", True)
    monkeypatch.setattr(carriers.config, "USPS_BROWSER_TRACK", True)
    monkeypatch.setattr(carriers.config, "USPS_API_USERID", None)
    monkeypatch.setattr(carriers.usps_api, "enabled", lambda: False)
    monkeypatch.setattr(carriers.config, "track17_api_key", "default_api_key")
    pages = []

    async def _browser(tracking_id, slug):
        pages.append((tracking_id, slug))
        return "Delivered", "Your item was delivered in or at the mailbox at 1:29 pm on December 17"
    monkeypatch.setattr(carriers, "_check_browser", _browser)
    monkeypatch.setattr(refresh, "_register_and_fetch", _fake_register("Info Received", "17TRACK"))
    shop.sync([{"order": "M-1015", "number": USPS}])
    asyncio.run(shop.check_one(USPS))            # first look (faked)

    async def as_shop():
        carriers.NO_PAID_LOOKUPS.set(True)
        await shop.check_one(USPS)               # repeat look through the real routing
    asyncio.run(as_shop())
    info = shop._parcels[USPS]["info"]
    assert pages and pages[-1][1] == "usps", "the USPS page must be read on a repeat shop look"
    assert info["status"] == "Delivered" and info.get("source") == "USPS Browser"
    assert not shop.delivered_confirmed(info), "a page read is a weak source: the verification series still runs"


def test_a_failed_look_waits_at_least_15_minutes(monkeypatch):
    monkeypatch.setattr(refresh, "_register_and_fetch", _fake_register("In Transit"))
    monkeypatch.setattr(carriers, "fetch_track_status", _fake_fetch([
        ("Unavailable", None, None), ("In Transit", "USPS Browser", "Arrived")]))
    shop.sync([{"order": "M-1015", "number": USPS}])
    asyncio.run(shop.check_one(USPS))            # register
    before = time.monotonic()
    asyncio.run(shop.check_one(USPS))            # fails
    assert shop._parcels[USPS]["info"].get("last_lookup_failed")
    assert shop._due[USPS] - before >= shop.FAILED_RETRY_SECONDS - 1, "a failing page must not be retried every minute"
    asyncio.run(shop.check_one(USPS))            # works again: the normal lane, no floor
    expected = refresh.cadence_seconds("In Transit", True)
    assert abs((shop._due[USPS] - time.monotonic()) - expected) < 5
