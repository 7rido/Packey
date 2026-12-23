"""Misreadings found in the lookup methods: false deliveries, erased statuses,
dead pages read as news, and barcode prefixes kept as part of the number."""
import asyncio

import httpx
import pytest

import carriers
import refresh
import ui
import usps_api
import usps_browser as up
from wording import says_delivered

NUMBER = "9400111206200074888350"


@pytest.mark.parametrize("text", [
    "Your item could not be delivered on December 20.",
    "Your item has not yet been delivered.",
    "Your item will be delivered soon.",
    "Your item is being delivered today.",
    "It wasn't delivered.",
    "Your item will be delivered by the expected delivery date of May 2.",
    "Delivered by the expected delivery date",
    "Status: undelivered",
])
def test_the_word_alone_is_not_a_delivery(text):
    assert not says_delivered(text)
    assert carriers._map_usps_status(text) != "Delivered"
    assert up._classify(text) != "Delivered"


@pytest.mark.parametrize("text", [
    "Your item was delivered in or at the mailbox at 1:29 pm.",
    "Delivered, Front Door/Porch",
    "Your item has been delivered to the parcel locker.",
    "Expected delivery Dec 17\nDelivered, Front Desk",
])
def test_real_deliveries_still_read_as_delivered(text):
    assert carriers._map_usps_status(text) == "Delivered"


def test_the_ups_progress_rail_stays_out_of_the_detail():
    body = "\n".join([
        "Tracking Details", "Tracking No. or Delivery Notice", "Label Created",
        "1Z999AA10123456784", "content_copy", "Latest Update",
        "No Information Available", "Label Created", "active",
        "We Have Your Package", "inactive", "Delivery", "inactive",
        "Show Details keyboard_arrow_down", "Shipped / Billed On", "11/23/2026",
        "Help and Support Center"])
    status, detail = up._parse_ups_body(body, "1Z999AA10123456784")
    assert status == "Info Received"
    assert detail == ("Latest Update No Information Available · "
                      "Shipped / Billed On 11/23/2026")


@pytest.mark.parametrize("raw", ["42090210" + NUMBER,
                                 "420902101234" + NUMBER])
def test_a_label_barcode_loses_its_routing_prefix(raw):
    assert ui._clean_candidate(raw) == NUMBER


def test_other_numbers_are_left_alone():
    for number in (NUMBER, "1Z999AA10123456784", "420902101234"):
        assert ui._clean_candidate(number) == number


@pytest.mark.parametrize("known,expected", [
    ("In Transit", "In Transit"),
    ("Out for Delivery", "Out for Delivery"),
    ("Pending", "Pending"),
    (None, "Pending"),
])
def test_no_information_does_not_erase_what_was_seen(known, expected):
    info = {"status": known, "detail": "seen", "source": "Carrier page"}
    carrier = {"code": "ups", "name": "UPS", "url": "u"}
    refresh._apply_lookup(info, "Pending", carrier, "17TRACK", None)
    assert info["status"] == expected
    if known not in (None, "Pending"):
        assert info["source"] == "Carrier page"


def test_a_dead_ontrac_page_is_not_a_status(monkeypatch):
    class Client:
        async def get(self, *a, **kw):
            return httpx.Response(404, text="Not found. Delivered by us.")

    monkeypatch.setattr(carriers, "http_client", lambda: Client())
    assert asyncio.run(carriers._check_ontrac_direct("C11031500001879")) is None


@pytest.mark.parametrize("codes,calls,found", [
    ([503, 200], 2, True),       # a passing failure is retried once
    ([429, 429], 2, False),
    ([400, 200], 1, False),      # a refused number is not asked again
])
def test_usps_api_retries_only_passing_failures(monkeypatch, caplog, codes,
                                                calls, found):
    seen = []

    class Client:
        async def get(self, url, **kw):
            seen.append(url)
            return httpx.Response(
                codes[len(seen) - 1],
                json={"statusSummary": "Arrived", "statusCategory": ""},
                request=httpx.Request("GET", url))

    async def _token(client):
        return "t"

    monkeypatch.setattr(usps_api, "enabled", lambda: True)
    monkeypatch.setattr(usps_api, "_get_token", _token)
    monkeypatch.setattr(usps_api, "RETRY_PAUSE_S", 0)
    result = asyncio.run(usps_api.check_usps(NUMBER, Client()))
    assert len(seen) == calls
    assert (result is not None) is found
    assert NUMBER not in caplog.text


# Shapes from a live late parcel (2026-12-22), number and place replaced.
_LATE = "1Z999AA10123456784"


def test_a_late_ups_parcel_says_so_on_the_page():
    body = "\n".join([
        "Tracking Details", "Tracking No. or Delivery Notice", "Delay", _LATE,
        "content_copy", "Copy Tracking Number",
        "Check back here for delivery updates or select 'Notify me\u2019.",
        "Latest Update",
        "Your package is running late, but it\u2019s still on the way.",
        "Last Location:", "ANYTOWN, NY, 12/21/2026, 6:28 P.M.",
        "Label Created", "completed", "On the Way", "active", "Delivery",
        "inactive",
        "Show Details keyboard_arrow_down", "Help and Support Center"])
    status, detail = up._parse_ups_body(body, _LATE)
    assert status == "In Transit"
    assert detail == (
        "Delayed \u00b7 Your package is running late, but it\u2019s still on the "
        "way. Last Location: ANYTOWN, NY, 12/21/2026, 6:28 P.M.")


def test_a_late_ups_parcel_says_so_in_the_data_feed():
    data = {"trackDetails": [{
        "trackingNumber": _LATE, "packageStatus": "Delay",
        "progressBarType": "InTransit",
        "simplifiedText": "Your package is running late.",
        "milestones": [{"isCurrent": True, "name": "On the Way",
                        "nameKey": "cms.stapp.inTransit",
                        "location": "ANYTOWN, NY", "date": "12/21/2026",
                        "subMilestone": {"supplementaryText": "Delay"}}]}]}
    assert up._parse_ups_json(data, _LATE) == (
        "In Transit", "Delay \u00b7 Your package is running late. \u00b7 "
                      "ANYTOWN, NY \u00b7 12/21/2026")
    assert up.take_surprises() == [], "a delay is understood: no alarm"


@pytest.mark.parametrize("payload", ["42090210" + NUMBER,
                                     "42090210\x1d" + NUMBER])
def test_a_scanned_label_barcode_gives_the_real_number(payload):
    """zbar puts a group separator between the ZIP and the number."""
    assert ui.parse_track_args(payload, has_command=False)[0] == [NUMBER]


def _feed(status, step="On the Way", key="cms.stapp.inTransit", bar="InTransit"):
    return {"trackDetails": [{
        "trackingNumber": _LATE, "packageStatus": status, "progressBarType": bar,
        "simplifiedText": "Something new.",
        "milestones": [{"isCurrent": True, "name": step, "nameKey": key}]}]}


def test_a_word_never_seen_before_is_shown_and_reported_once():
    for _ in range(3):
        status, detail = up._parse_ups_json(_feed("Weather Hold"), _LATE)
    assert status == "In Transit", "an unknown word never becomes a status"
    assert detail.startswith("Weather Hold \u00b7 Something new.")
    assert up.take_surprises() == [("ups", "word", "Weather Hold")]
    assert up.take_surprises() == []


def test_familiar_wording_reports_nothing():
    up._parse_ups_json(_feed("On the Way"), _LATE)
    assert up.take_surprises() == []


def test_not_delivered_in_the_feed_is_not_a_delivery():
    res = up._parse_ups_json(_feed("Not Delivered"), _LATE)
    assert res is not None and res[0] != "Delivered"


@pytest.mark.parametrize("line", ["1Z999AA10123456784",
                                  "A very long line of page text " * 3])
def test_only_something_like_a_status_word_is_passed_on(line):
    up.note_surprise("ups", "word", line)
    assert up.take_surprises() == []


def test_an_unknown_word_on_the_page_is_reported_not_guessed():
    body = "\n".join(["Tracking Details", "Tracking No. or Delivery Notice",
                      "Held", _LATE, "Help and Support Center"])
    assert up._parse_ups_body(body, _LATE) is None
    assert up.take_surprises() == [("ups", "word", "Held")]


def test_the_date_is_not_cut_off_a_long_detail():
    body = "\n".join(["Tracking Details", "Tracking No. or Delivery Notice",
                      "On the Way", _LATE, "word " * 60, "Show Details",
                      "Shipped / Billed On", "12/18/2026",
                      "Help and Support Center"])
    detail = up._parse_ups_body(body, _LATE)[1]
    assert len(detail) <= 180
    assert detail.endswith("Shipped / Billed On 12/18/2026")


def test_the_operator_hears_the_news(monkeypatch):
    sent = []

    async def _notify(text, key="general"):
        sent.append(text)

    monkeypatch.setattr(refresh.botstate, "notify_admins", _notify)
    up.note_surprise("ups", "word", "Held")
    up.note_surprise("ups", "rescued")
    asyncio.run(refresh._alert_browser_news())
    assert len(sent) == 2
    assert "UPS" in sent[0] and "Held" in sent[0]
