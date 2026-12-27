"""Regression tests for the Workspace's verified 2027 Oslo session calendar."""
import csv
import io
from datetime import date, datetime, timedelta

import pytest

from app import market_health, server


def _csv(session, generated_at, **changes):
    row = dict.fromkeys(market_health.REQUIRED_NUMBERS, 1)
    row.update(ticker="MOWI.OL", date=session, snapshot_id="calendar-fixture",
               data_status="current", close=200, signal="BUY")
    row.update(changes)
    out = io.StringIO()
    out.write(
        "# oslo-screener schema=oslo_screener.health.v1 "
        f"snapshot_id=calendar-fixture generated_at={generated_at} "
        f"expected_session={session} universe_count=1 status=current\n"
    )
    writer = csv.DictWriter(out, fieldnames=list(row))
    writer.writeheader()
    writer.writerow(row)
    return out.getvalue()


def _parse(now, session, generated_at, **changes):
    return server.parse_technical_csv(
        _csv(session, generated_at, **changes), "calendar-fixture.csv",
        datetime.fromisoformat(now),
    )


@pytest.mark.parametrize("now", [
    "2026-12-31T22:59:59+00:00",
    "2026-12-31T23:00:00+00:00",
    "2027-01-04T15:44:59+00:00",
])
def test_completed_december_snapshot_remains_eligible_until_january_session(now):
    result = _parse(now, "2026-12-30", "2026-12-30T16:00:00Z")
    health = result["sourceHealth"]
    assert health["status"] == "current"
    assert health["calendar_verified_through"] == 2027
    assert health["expected_session"] == "2026-12-30"
    assert health["valid_until"] == "2027-01-04T16:45:00+01:00"
    assert result["rows"][0]["signal"] == "BUY"


def test_january_session_expiry_and_new_snapshot():
    result = _parse("2027-01-04T15:45:00+00:00", "2026-12-30",
                    "2026-12-30T16:00:00Z")
    assert result["sourceHealth"]["status"] == "blocked"
    assert "snapshot_session_is_not_current" in result["sourceHealth"]["reasons"]
    assert result["rows"][0]["signal"] == "WITHHELD"
    assert result["rows"][0]["positionPct"] is None
    assert result["rows"][0]["stopLossPct"] is None
    fresh = _parse("2027-01-04T15:47:00+00:00", "2027-01-04",
                   "2027-01-04T15:46:00Z")
    assert fresh["sourceHealth"]["status"] == "current"
    assert fresh["rows"][0]["signal"] == "BUY"


def test_all_2027_weekday_closures_match_euronext_erratum():
    # Euronext 8 December 2026 erratum: Oslo cash-market column.
    expected = {date.fromisoformat(day) for day in (
        "2027-01-01", "2027-03-25", "2027-03-26", "2027-03-29",
        "2027-05-06", "2027-05-17", "2027-12-24", "2027-12-31",
    )}
    start = date(2027, 1, 1)
    weekdays = [start + timedelta(days=i) for i in range(365)
                if (start + timedelta(days=i)).weekday() < 5]
    assert {day for day in weekdays if not market_health.is_ose_trading_day(day)} == expected


def test_easter_half_day_keeps_existing_feed_buffer():
    # 24 March: cash equity trading-at-last ends 13:10, plus our 15-min buffer.
    prior = _parse("2027-03-24T12:24:59+00:00", "2027-03-23",
                   "2027-03-23T16:00:00Z")
    assert prior["sourceHealth"]["status"] == "current"
    assert prior["sourceHealth"]["valid_until"] == "2027-03-24T13:25:00+01:00"
    old = _parse("2027-03-24T12:25:00+00:00", "2027-03-23",
                 "2027-03-23T16:00:00Z")
    assert old["rows"][0]["signal"] == "WITHHELD"
    fresh = _parse("2027-03-24T12:27:00+00:00", "2027-03-24",
                   "2027-03-24T12:26:00Z")
    assert fresh["sourceHealth"]["status"] == "current"
    assert fresh["sourceHealth"]["valid_until"] == "2027-03-30T16:45:00+02:00"


def test_unverified_2028_still_fail_closed():
    before = _parse("2027-12-31T22:59:59+00:00", "2027-12-30",
                    "2027-12-30T16:00:00Z")
    assert before["sourceHealth"]["status"] == "current"
    assert before["sourceHealth"]["valid_until"] == "2028-01-01T00:00:00+01:00"
    after = _parse("2027-12-31T23:00:00+00:00", "2027-12-30",
                   "2027-12-30T16:00:00Z")
    assert after["sourceHealth"]["status"] == "blocked"
    assert "exchange_calendar_requires_annual_verification" in after["sourceHealth"]["reasons"]
    assert after["rows"][0]["signal"] == "WITHHELD"


def test_calendar_extension_does_not_accept_mismatched_snapshot():
    result = _parse("2027-01-04T15:47:00+00:00", "2027-01-04",
                    "2027-01-04T15:46:00Z", snapshot_id="other")
    assert result["sourceHealth"]["status"] == "blocked"
    assert result["rows"][0]["signal"] == "WITHHELD"
    assert result["rows"][0]["withheldReason"] == "row_snapshot_mismatch"
