"""Firefly schedules are read in the configured time zone, across DST changes."""

from datetime import datetime
from zoneinfo import ZoneInfo

from backend.scheduler import _cron_next


def test_cron_next_keeps_local_time_across_dst() -> None:
    tz = ZoneInfo("Europe/Berlin")
    winter = _cron_next("40 7 * * *", datetime(2026, 1, 10, 12, tzinfo=tz))
    summer = _cron_next("40 7 * * *", datetime(2026, 7, 10, 12, tzinfo=tz))
    assert winter is not None and summer is not None
    assert (winter.hour, winter.minute) == (7, 40) and (summer.hour, summer.minute) == (7, 40)
    assert winter.utcoffset() != summer.utcoffset()
