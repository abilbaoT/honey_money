"""US equity market calendar in New York time: sessions, full-day holidays and the last completed close.

One calendar for every consumer (Macro freshness, price age in FAST and Cartera, weekly closes in Técnico)."""
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from typing import Optional
from zoneinfo import ZoneInfo

NEW_YORK = ZoneInfo("America/New_York")
CLOSE_NY = time(16, 30)   # 16:00 close plus a margin for the final print


@lru_cache(maxsize=32)
def market_holidays(year: int) -> frozenset:
    """Recurring full-day US equity market closures. Early closes count as sessions."""
    from pandas.tseries.holiday import (
        AbstractHolidayCalendar, GoodFriday, Holiday, USLaborDay, USMartinLutherKingJr,
        USMemorialDay, USPresidentsDay, USThanksgivingDay, nearest_workday, sunday_to_monday,
    )
    cal = AbstractHolidayCalendar(rules=[
        Holiday("New Year", month=1, day=1, observance=sunday_to_monday),
        USMartinLutherKingJr, USPresidentsDay, GoodFriday, USMemorialDay,
        Holiday("Juneteenth", month=6, day=19, start_date="2022-01-01", observance=nearest_workday),
        Holiday("Independence", month=7, day=4, observance=nearest_workday),
        USLaborDay, USThanksgivingDay,
        Holiday("Christmas", month=12, day=25, observance=nearest_workday),
    ])
    return frozenset(cal.holidays(f"{year}-01-01", f"{year}-12-31").date)


def is_session(day: date) -> bool:
    return day.weekday() < 5 and day not in market_holidays(day.year)


@lru_cache(maxsize=2048)
def week_end_session(friday: date) -> date:
    while not is_session(friday):
        friday -= timedelta(days=1)
    return friday


def session_on_or_before(day: date) -> date:
    while not is_session(day):
        day -= timedelta(days=1)
    return day


def add_sessions(day: date, n: int) -> date:
    """The session `n` sessions after `day` (n > 0) or before it (n < 0); `day` need not be a session."""
    step = 1 if n >= 0 else -1
    left = abs(n)
    while left:
        day += timedelta(days=step)
        if is_session(day):
            left -= 1
    return day


def sessions_between(start: date, end: date) -> int:
    """Sessions in `(start, end]`: 0 when `end` is not after `start`."""
    if end <= start:
        return 0
    return sum(1 for i in range(1, (end - start).days + 1) if is_session(start + timedelta(days=i)))


def now_new_york(now: Optional[datetime] = None) -> datetime:
    if now is None:
        return datetime.now(NEW_YORK)
    return now.astimezone(NEW_YORK) if now.tzinfo else now.replace(tzinfo=NEW_YORK)


def last_closed_session(now: Optional[datetime] = None) -> date:
    """Last completed New York session, including shortened sessions."""
    ny = now_new_york(now)
    today = ny.date()
    if is_session(today) and ny >= close_time(today):
        return today
    return session_on_or_before(today - timedelta(days=1))


def price_age_sessions(price_date: Optional[str], as_of: str, now: Optional[datetime] = None) -> Optional[int]:
    """Sessions a close dated `price_date` is behind the last session closed by `as_of` (None without date)."""
    if not price_date:
        return None
    ref = min(date.fromisoformat(as_of[:10]), last_closed_session(now))
    return sessions_between(date.fromisoformat(price_date[:10]), session_on_or_before(ref))


def close_time(day: date) -> datetime:
    # NYSE equity calendar: July 3 and Christmas Eve when open, and the Friday after
    # the fourth Thursday of November. Keep the same final-print margin as on a full day.
    short = ((day.month, day.day) in {(7, 3), (12, 24)}
             or (day.month == 11 and day.weekday() == 4 and 23 <= day.day <= 29))
    return datetime.combine(day, time(13, CLOSE_NY.minute) if short else CLOSE_NY, NEW_YORK)


def closed_since(moment: datetime, now: Optional[datetime] = None) -> bool:
    """True when a session closed after `moment` (an intraday download is stale at the next close)."""
    last = last_closed_session(now)
    return close_time(last) > now_new_york(moment)
