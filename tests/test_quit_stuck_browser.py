"""P90: a lookup that stalls past the watchdog used to leave its Chrome open,
holding the carrier's profile lock, so every later lookup for that carrier
was skipped as "another session holds the profile lock" until the window was
quit by hand (seen live on a UPS lookup, Dec 11). The watchdog now quits that
Chrome — only the one on THIS carrier's Packey profile — before it rebuilds
the lock.

Every process here is fake: conftest makes _list_processes / _signal inert,
and these tests swap in their own recorders.
"""
import asyncio
import signal

import pytest

import carriers
import usps_browser as up


def _ps():
    ups = up._profile_copy_for("ups")
    usps = up._profile_copy_for("usps")
    return "\n".join([
        f"  101 /Applications/Google Chrome.app/Contents/MacOS/Google Chrome --disable-x --user-data-dir={ups} --remote-debugging-pipe about:blank",
        f"  102 /Applications/Google Chrome.app/.../Google Chrome Helper (Renderer) --type=renderer --user-data-dir={ups}",
        f"  103 /Applications/Google Chrome.app/Contents/MacOS/Google Chrome --user-data-dir={usps} about:blank",
        f"  104 /Applications/Google Chrome.app/Contents/MacOS/Google Chrome --user-data-dir={ups}2 about:blank",
        "  105 /Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        f"  106 /usr/bin/vim notes-about --user-data-dir={ups}x",
        "  garbage line",
    ])


def test_only_the_stuck_carriers_own_chrome_is_quit(monkeypatch):
    sent = []
    alive = {101}
    monkeypatch.setattr(up, "_list_processes", lambda: _ps())

    def fake_signal(pid, sig):
        sent.append((pid, sig))
        if sig == signal.SIGTERM:
            alive.discard(pid)  # exits politely
            return True
        return pid in alive

    monkeypatch.setattr(up, "_signal", fake_signal)
    assert up.quit_stuck_browser("ups", grace_s=1) == 1
    # the UPS browser only: not its helper (dies with it), not USPS's slot,
    # not a look-alike path, not the owner's own Chrome
    assert sent[0] == (101, signal.SIGTERM)
    assert {pid for pid, _ in sent} == {101}
    assert (101, signal.SIGKILL) not in sent


def test_a_chrome_that_ignores_the_polite_quit_is_killed(monkeypatch):
    sent = []
    monkeypatch.setattr(up, "_list_processes", lambda: _ps())

    def fake_signal(pid, sig):
        sent.append((pid, sig))
        return True  # never exits on its own

    monkeypatch.setattr(up, "_signal", fake_signal)
    assert up.quit_stuck_browser("ups", grace_s=0.3) == 1
    assert sent[0] == (101, signal.SIGTERM)
    assert sent[-1] == (101, signal.SIGKILL)


def test_nothing_running_and_errors_are_harmless(monkeypatch):
    monkeypatch.setattr(up, "_list_processes", lambda: "")
    assert up.quit_stuck_browser("ups") == 0

    def boom():
        raise RuntimeError("ps exploded")

    monkeypatch.setattr(up, "_list_processes", boom)
    assert up.quit_stuck_browser("ups") == 0  # never raises


def test_the_watchdog_quits_the_stuck_chrome_before_rebuilding_the_lock(monkeypatch):
    monkeypatch.setattr(carriers, "_browser_sems", {})
    order = []

    def fake_quit(slug):
        order.append(("quit", slug, carriers._browser_sems.get(slug)))
        return 1

    monkeypatch.setattr(up, "quit_stuck_browser", fake_quit)

    async def scenario():
        old = asyncio.Semaphore(1)
        carriers._browser_sems["ups"] = old
        with pytest.raises(asyncio.TimeoutError):
            async with carriers._browser_slot("ups"):
                raise asyncio.TimeoutError("wedged worker")
        return old

    old = asyncio.run(scenario())
    assert order == [("quit", "ups", old)]          # quit ran while the old lock was still in place
    assert carriers._browser_sems["ups"] is not old  # then the lock was rebuilt


def test_a_normal_lookup_quits_nothing(monkeypatch):
    monkeypatch.setattr(carriers, "_browser_sems", {})
    called = []
    monkeypatch.setattr(up, "quit_stuck_browser", lambda slug: called.append(slug) or 0)

    async def scenario():
        async with carriers._browser_slot("ups"):
            pass

    asyncio.run(scenario())
    assert called == []


def test_a_failing_cleanup_still_rebuilds_the_lock(monkeypatch):
    monkeypatch.setattr(carriers, "_browser_sems", {})

    def boom(slug):
        raise RuntimeError("cannot")

    monkeypatch.setattr(up, "quit_stuck_browser", boom)

    async def scenario():
        old = asyncio.Semaphore(1)
        carriers._browser_sems["ups"] = old
        with pytest.raises(asyncio.TimeoutError):
            async with carriers._browser_slot("ups"):
                raise asyncio.TimeoutError("wedged worker")
        return old

    old = asyncio.run(scenario())
    assert carriers._browser_sems["ups"] is not old
