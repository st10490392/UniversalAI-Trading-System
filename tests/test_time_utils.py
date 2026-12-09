import pytest

from phantom_fund.time_utils import parse_aware_iso8601, parse_timestamp


@pytest.mark.parametrize("raw", [
    "1733644800",
    "20261208",
    "20261208T080000+0000",
    "2026-12-08T08:00:00",
    "2026-12-08 08:00:00+00:00",
])
def test_parse_aware_iso8601_rejects_non_explicit_or_unzoned_strings(raw):
    with pytest.raises(ValueError):
        parse_aware_iso8601(raw)


def test_parse_aware_iso8601_accepts_extended_iso_with_zone():
    assert parse_aware_iso8601("2026-12-08T08:00:00Z").isoformat() == "2026-12-08T08:00:00+00:00"
    assert parse_aware_iso8601("2026-12-08T10:00:00+02:00").utcoffset().total_seconds() == 7200


def test_parse_timestamp_accepts_native_epoch_only_when_enabled():
    from datetime import datetime, timezone

    assert parse_timestamp(1_733_644_800, allow_epoch=True) == datetime(2024, 12, 8, 8, tzinfo=timezone.utc)
    with pytest.raises(ValueError):
        parse_timestamp("1733644800", allow_epoch=True)
    with pytest.raises(ValueError):
        parse_timestamp(1_733_644_800, allow_epoch=False)
