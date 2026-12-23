"""The self-adjusting browser tier: a carrier that reads nothing is read a
different way at its next session, and what works is remembered."""
import asyncio

import pytest

import botstate
import refresh
import usps_browser as up
from test_usps_browser import _fake_playwright

UPS = "1Z999AA10123456784"


def _session(results, outcome="no_data", slug="ups"):
    """One finished session with the given result, as the engine records it.
    The number is one that has had a status before."""
    up.expect_data([UPS])
    index = up._approach_index(slug)
    up._note_outcome(UPS, "ok" if results else outcome)
    up._record_approach(slug, index, [UPS], results)
    return index


def test_one_empty_read_changes_nothing_two_move_on():
    assert _session({}) == 0
    assert up._approach_index("ups") == 0, "a single flaky page is not a change"
    assert _session({}) == 0
    assert up._approach_index("ups") == 1


def test_what_worked_is_remembered_across_restarts(monkeypatch):
    _session({})
    _session({})
    assert _session({UPS: ("In Transit", "x")}) == 1
    assert up._approach_index("ups") == 1
    monkeypatch.setattr(up, "_approach", {})
    up._load_approach_state()
    assert up._approach_index("ups") == 1


@pytest.mark.parametrize("outcome", ["blocked", "error", "timeout",
                                     "no_playwright"])
def test_only_an_unreadable_page_is_a_reason_to_switch(outcome):
    for _ in range(6):
        _session({}, outcome=outcome)
    assert up._approach_index("ups") == 0
    assert not up.is_stuck("ups")


def test_a_detour_is_not_for_ever():
    """One bad number can force a switch: after a day, normal is tried again."""
    _session({})
    _session({})
    _session({UPS: ("In Transit", "x")})
    assert up._approach_index("ups") == 1
    up._approach["ups"]["since"] -= up._APPROACH_REVISIT_S + 1
    _session({UPS: ("In Transit", "x")})
    assert up._approach_index("ups") == 0


def test_the_ladder_wraps_and_reports_stuck_once():
    steps = len(up._APPROACHES["ups"])
    for _ in range(steps * up._FAILS_PER_STEP):
        _session({})
    assert up.is_stuck("ups")
    assert up._approach_index("ups") == 0, "back to normal and keeps trying"
    assert up.claim_stuck_alert("ups") is True
    assert up.claim_stuck_alert("ups") is False
    _session({UPS: ("In Transit", "x")})
    assert not up.is_stuck("ups")


def test_every_carrier_page_has_a_ladder_starting_at_normal():
    assert set(up._APPROACHES) == set(up._CARRIER_PAGES)
    assert all(ladder[0] == {} for ladder in up._APPROACHES.values())


def test_a_session_really_is_made_the_chosen_way(monkeypatch):
    """Not just bookkeeping: approach 1 must rebuild the profile."""
    removed = []
    monkeypatch.setattr(up, "_PROFILE_COPY", "/nonexistent/profile")
    monkeypatch.setattr(up, "_ensure_profile_copy", lambda copy_dir=None: "/tmp")
    monkeypatch.setattr(up, "_profile_copy_is_warm", lambda copy_dir=None: True)
    monkeypatch.setattr(up.shutil, "rmtree",
                        lambda path, **kw: removed.append(path))
    monkeypatch.setattr(up, "_human_pause", lambda page, moves=8: None)
    monkeypatch.setattr(up.time, "sleep", lambda s: None)
    monkeypatch.setattr(up, "_poll_page",
                        lambda *a: ("In Transit", "from the page"))

    class Page:
        def add_init_script(self, script):
            pass

        def goto(self, url, **kw):
            return None

    _fake_playwright(monkeypatch, Page())
    up._check_batch_chunk_locked([UPS], 120, "ups")
    assert removed == [], "normal approach keeps the warm profile"

    up._approach["ups"] = {"good": 1, "fails": 0, "alerted": False}
    up._check_batch_chunk_locked([UPS], 120, "ups")
    assert removed == ["/nonexistent/profile-ups"]


@pytest.mark.parametrize("status,expected", [("In Transit", 1), ("Pending", 0)])
def test_the_operator_is_told_only_when_there_was_something_to_read(
        monkeypatch, status, expected):
    sent = []

    async def _notify(text, key="general"):
        sent.append(key)

    monkeypatch.setattr(botstate, "notify_admins", _notify)
    monkeypatch.setattr(refresh.storage, "track_sessions",
                        {7: {UPS: {"status": status}}})
    up._approach["ups"] = {"good": 0, "fails": 99, "alerted": False}
    asyncio.run(refresh._alert_stuck_browsers())
    asyncio.run(refresh._alert_stuck_browsers())
    assert len(sent) == expected


def test_a_number_with_nothing_to_show_changes_nothing():
    """A typo or an unscanned label must not change how a carrier is read."""
    for _ in range(6):
        index = up._approach_index("ups")
        up._note_outcome("1ZNEVERSEEN", "no_data")
        up._record_approach("ups", index, ["1ZNEVERSEEN"], {})
    assert up._approach_index("ups") == 0


def test_a_fallback_that_errors_is_moved_on_from():
    """Above the normal approach an error counts, or a broken one would pin."""
    up._approach["ups"] = {"good": 1, "fails": 0, "alerted": False}
    _session({}, outcome="error")
    _session({}, outcome="error")
    assert up._approach_index("ups") == 2


@pytest.mark.parametrize("slug,index", [
    (slug, i) for slug, ladder in up._APPROACHES.items()
    for i in range(len(ladder))])
def test_every_approach_of_every_carrier_runs(monkeypatch, slug, index):
    """No rung is only theory: each gets through a session without raising."""
    visited = []

    class Loc:
        first = property(lambda self: self)

        def count(self):
            return 1

        def click(self):
            pass

        def fill(self, text):
            visited.append(text)

    class NoAnswer:
        value = None

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class Page:
        def add_init_script(self, script):
            pass

        def goto(self, url, **kw):
            visited.append(url)

        def expect_response(self, match, timeout=None):
            return NoAnswer()

        def inner_text(self, selector):
            return ""

        def locator(self, selector):
            return Loc()

    monkeypatch.setattr(up, "UPS_BROWSER_JSON", True)
    monkeypatch.setattr(up, "_PROFILE_COPY", "/nonexistent/profile")
    monkeypatch.setattr(up, "_ensure_profile_copy", lambda copy_dir=None: "/tmp")
    monkeypatch.setattr(up, "_human_pause", lambda page, moves=8: None)
    monkeypatch.setattr(up.time, "sleep", lambda s: None)
    monkeypatch.setattr(up, "_poll_page",
                        lambda *a: ("In Transit", "from the page"))
    _fake_playwright(monkeypatch, Page())
    up._approach[slug] = {"good": index, "fails": 0, "alerted": False,
                          "since": 1e12}
    result = up._check_batch_chunk_locked([UPS], 120, slug)
    assert result[UPS][0] == "In Transit"
    assert any(UPS in item for item in visited), "the number was asked about"
