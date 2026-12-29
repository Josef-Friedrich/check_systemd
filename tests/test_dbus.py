"""Test the D-Bus API as a data source."""

from __future__ import annotations

from unittest.mock import Mock, patch

import check_systemd
from check_systemd import GiSource, Source
from tests.helper import freeze_time

Timer = Source.Timer

NOW = 1798543535
"""Seconds since the epoch"""

NOW_MONOTONIC = 348482
"""Seconds on the monotonic clock"""

NOT_SET = 2**64 - 1
"""The value of a timestamp that is not set (``USEC_INFINITY``)"""


def read_timer(
    next_realtime: int, next_monotonic: int, last: int, last_monotonic: int
) -> Timer:
    """Read one timer with the given D-Bus properties."""
    properties = {
        "NextElapseUSecRealtime": next_realtime,
        "NextElapseUSecMonotonic": next_monotonic,
        "LastTriggerUSec": last,
        "LastTriggerUSecMonotonic": last_monotonic,
    }
    path = "/org/freedesktop/systemd1/unit/test_2etimer"
    unit = ("test.timer", "", "loaded", "active", "waiting", "", path, 0, "", "/")
    with (
        patch.object(GiSource, "get_manager", return_value=Mock(units=[unit])),
        patch.object(GiSource.Proxy, "get", side_effect=properties.__getitem__),
        patch("time.monotonic", return_value=NOW_MONOTONIC),
        freeze_time(NOW),
    ):
        source = GiSource()
        source.set_user(False)
        return next(iter(source.timers))


class TestDbus:
    def test_mocking(self) -> None:
        with (
            patch("sys.exit"),
            patch("check_systemd.is_dbus"),
            patch("sys.argv", ["check_systemd.py", "--dbus"]),
        ):
            check_systemd.main()  # type: ignore

    def test_timer_proxy_uses_selected_bus(self) -> None:
        proxy = check_systemd.GiSource.TimerProxy(
            object_path="/org/freedesktop/systemd1/unit/test_2etimer",
            user=True,
        )
        assert proxy._user


class TestTimers:
    """``next`` and ``last`` are the seconds until the next run and the
    seconds since the last run, or ``None`` if there is no such run."""

    def test_calendar_timer(self) -> None:
        assert read_timer(
            next_realtime=1799022498613544,
            next_monotonic=0,
            last=1798412941030683,
            last_monotonic=217887742634,
        ) == Timer(name="test.timer", next=478963, last=130593)

    def test_calendar_timer_last_run_before_boot(self) -> None:
        """The monotonic timestamp of a run before the current boot is 0."""
        assert read_timer(
            next_realtime=1799022498613544,
            next_monotonic=0,
            last=1798171333080502,
            last_monotonic=0,
        ) == Timer(name="test.timer", next=478963, last=372201)

    def test_monotonic_timer(self) -> None:
        assert read_timer(
            next_realtime=0,
            next_monotonic=432902855117,
            last=1798541556121613,
            last_monotonic=346502833564,
        ) == Timer(name="test.timer", next=84420, last=1978)

    def test_earlier_next_run_counts(self) -> None:
        assert read_timer(
            next_realtime=1799022498613544,
            next_monotonic=432902855117,
            last=1798541556121613,
            last_monotonic=346502833564,
        ) == Timer(name="test.timer", next=84420, last=1978)

    def test_first_run_is_scheduled(self) -> None:
        assert read_timer(
            next_realtime=(NOW + 60) * 1_000_000,
            next_monotonic=(NOW_MONOTONIC + 120) * 1_000_000,
            last=0,
            last_monotonic=0,
        ) == Timer(name="test.timer", next=60, last=None)

    def test_dead_timer_that_never_ran(self) -> None:
        assert read_timer(
            next_realtime=NOT_SET,
            next_monotonic=NOT_SET,
            last=0,
            last_monotonic=0,
        ) == Timer(name="test.timer", next=None, last=None)

    def test_dead_timer_that_ran_before(self) -> None:
        assert read_timer(
            next_realtime=NOT_SET,
            next_monotonic=NOT_SET,
            last=1798541556121613,
            last_monotonic=346502833564,
        ) == Timer(name="test.timer", next=None, last=1978)
