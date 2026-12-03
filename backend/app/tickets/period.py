"""Whole-month ticket generation: the admin generates once, the tickets stay WEEKLY (one per Area Manager and week).

Weeks    the "Week" column of the GP sheet, next to the Planned Date (WK-50): a GP is on the ticket of the week written in
         its row; the week's dates are the first and last Planned Date of its GPs. No week is ever made up here: a GP
         without a week gets no ticket (counted as noWeek). A file without the column: only the weeks it has itself.
GPs      Planned Date inside the month (1st – last day). A week shared by two months keeps its full dates on the ticket,
         but each month takes only its own days, so a GP is taken by exactly one month.
Never    a GP that is already on a ticket of the same week, or on any ticket that is not closed, is left out – so
twice    generating a month again only makes tickets for the GPs that were added to the file since.
"""

from __future__ import annotations

import calendar
import datetime as dt
import re
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..analytics.store import Store, Week
from ..models import Ticket, TicketMonth, TicketTask, TicketTaskGp


@dataclass(frozen=True)
class TaskPeriod:
    """The part of a week a month takes (lo … hi) and the GP codes that already have a ticket."""

    week: Week
    lo: dt.date
    hi: dt.date
    taken: frozenset[str] = field(default=frozenset(), repr=False)
    codes: frozenset[str] | None = field(default=None, repr=False)  # the GPs of the week (Week column); None = by date


def ticket_months(db: Session) -> dict[int, str]:
    """Live GP-wise ticket -> its month: the month it was generated for (whole month), else the month most days of its week
    are in. Every ticket has exactly one month."""
    marks = dict(db.execute(select(TicketMonth.ticket_id, TicketMonth.month)).all())
    return {
        t: marks.get(t) or f"{a + (b - a) / 2:%Y-%m}"
        for t, a, b in db.execute(select(TicketTask.ticket_id, TicketTask.week_start, TicketTask.week_end).join(Ticket, Ticket.id == TicketTask.ticket_id).where(Ticket.deleted_at.is_(None)))
    }


def week_code(v: Any) -> str | None:
    """"WK-50" / "Week 50" / "W50" -> "W-50"."""
    m = re.fullmatch(r"\s*w(?:ee)?k?[\s\-_]*0*(\d{1,2})\s*", str(v or ""), re.IGNORECASE)
    return f"W-{int(m.group(1))}" if m and 1 <= int(m.group(1)) <= 53 else None


def excel_weeks(store: Store) -> dict[str, Week] | None:
    """GP code -> its week by the sheet's Week column (GPs with a Planned Date and a week). None: the file has no such
    column. The same week number far apart (another year) is another week."""
    p = store.amc_plan
    if p.empty or "plan_week" not in p.columns:
        return None
    rows = [(str(c), w, d) for c, w, d in zip(p.index, [week_code(v) for v in p["plan_week"]], p["planned_date"]) if w and isinstance(d, dt.date)]
    if not rows:
        return None
    out: dict[str, Week] = {}
    by: dict[str, list[tuple[dt.date, str]]] = {}
    for c, w, d in rows:
        by.setdefault(w, []).append((d, c))
    for w, items in by.items():
        items.sort()
        part: list[tuple[dt.date, str]] = []
        for it in [*items, None]:
            if part and (it is None or (it[0] - part[-1][0]).days > 90):
                wk = Week(w, int(w[2:]), part[0][0], part[-1][0])
                out.update({c: wk for _d, c in part})
                part = []
            if it is not None:
                part.append(it)
    return out


def gp_week(store: Store, planned: dt.date, code: str, weeks: dict[str, Week] | None) -> Week | None:
    """The week of one GP: the Week column; without the column the file's own week of the date. None = no week."""
    if weeks is not None:
        return weeks.get(code)
    return next((w for w in store.weeks if w.start <= planned <= w.end), None)


def one_week(store: Store, code: str, taken: frozenset[str] = frozenset()) -> TaskPeriod | None:
    """One week of the Week column (weekly generation); None = the column does not have it (the file's week as always)."""
    ew = excel_weeks(store) or {}
    ws = [w for w in ew.values() if w.code == code]
    if not ws:
        return None
    w = max(ws, key=lambda x: x.start)
    return TaskPeriod(w, w.start, w.end, taken, frozenset(c for c, x in ew.items() if x == w))


def bounds(month: str) -> tuple[dt.date, dt.date]:
    y, m = int(month[:4]), int(month[5:7])
    return dt.date(y, m, 1), dt.date(y, m, calendar.monthrange(y, m)[1])


def label(month: str) -> str:
    return f"{bounds(month)[0]:%b %Y}"


def previous(month: str) -> str:
    return f"{bounds(month)[0] - dt.timedelta(days=1):%Y-%m}"


def month_options(store: Store) -> list[dict[str, str]]:
    """Months that can be generated: the month before the file's data date up to the last month with a Planned Date."""
    last = f"{store.data_as_of:%Y-%m}"
    cur = previous(last)
    if not store.amc_plan.empty:
        last = max([last, *(f"{v:%Y-%m}" for v in store.amc_plan["planned_date"] if isinstance(v, dt.date))])
    out = []
    while cur <= last and len(out) < 12:
        out.append({"id": cur, "label": label(cur)})
        cur = f"{bounds(cur)[1] + dt.timedelta(days=1):%Y-%m}"
    return out


def periods(db: Session, store: Store, month: str) -> list[TaskPeriod]:
    """The weeks of a month in date order, each cut to the month's days, with the GPs that already have a ticket."""
    first, last = bounds(month)
    open_codes: set[str] = set()
    by_week: dict[str, set[str]] = {}
    for code, start, status in db.execute(
        select(TicketTaskGp.gp_code, TicketTask.week_code, Ticket.status)
        .join(TicketTask, TicketTask.ticket_id == TicketTaskGp.ticket_id).join(Ticket, Ticket.id == TicketTask.ticket_id)
        .where(Ticket.deleted_at.is_(None))
    ):
        by_week.setdefault(start, set()).add(code)
        if status != "CLOSED":
            open_codes.add(code)
    def taken(w: Week) -> frozenset[str]:
        return frozenset(open_codes | by_week.get(w.code, set()))

    ew = excel_weeks(store)
    if ew is not None:
        weeks = sorted({(w.code, w.start): w for w in ew.values() if w.start <= last and w.end >= first}.values(), key=lambda w: (w.start, w.number))
        return [TaskPeriod(w, max(w.start, first), min(w.end, last), taken(w), frozenset(c for c, x in ew.items() if x == w)) for w in weeks]
    return [TaskPeriod(w, max(w.start, first), min(w.end, last), taken(w)) for w in store.weeks if w.start <= last and w.end >= first]


def no_week(store: Store, month: str) -> set[str]:
    """GPs planned in the month without a week (they get no ticket)."""
    first, last = bounds(month)
    ew = excel_weeks(store)
    return {str(c) for c, d in store.amc_plan["planned_date"].items() if isinstance(d, dt.date) and first <= d <= last and gp_week(store, d, str(c), ew) is None} if not store.amc_plan.empty else set()


def lock(db: Session, month: str) -> None:
    """One whole-month generation at a time (two admins / a double click cannot both see the GPs as free)."""
    from sqlalchemy import text

    from ..db import is_postgres

    if is_postgres():
        db.execute(text("SELECT pg_advisory_xact_lock(hashtext('ticket-month-generate'))"))


def month_preview(db: Session, store: Store, month: str, am: str, circle: str, with_no_am: bool = False) -> dict[str, Any]:
    """What a month's generation makes for one Area Manager: per week the GPs of its ticket, per FE, and the GPs left
    out because they already have a ticket. Read only."""
    from . import task as tasks

    weeks = []
    for p in periods(db, store, month):
        every = tasks.preview(store, am, p.week.code, circle, with_no_am=with_no_am, period=TaskPeriod(p.week, p.lo, p.hi, codes=p.codes))
        rows = [r for r in every if r["gpCode"] not in p.taken]
        fes: dict[tuple[str | None, str | None], int] = {}
        for r in rows:
            k = (r["feName"], r["feEmail"])
            fes[k] = fes.get(k, 0) + 1
        weeks.append({
            "week": p.week.code, "number": p.week.number, "start": p.week.start.isoformat(), "end": p.week.end.isoformat(),
            "from": p.lo.isoformat(), "to": p.hi.isoformat(), "gps": len(rows), "taken": len(every) - len(rows),
            "ready": sum(1 for r in rows if r["readyDate"]), "amc": sum(1 for r in rows if r["achieved"]),
            "fes": [{"name": n, "email": m, "gps": k} for (n, m), k in fes.items()],
        })
    first, last = bounds(month)
    none = no_week(store, month)
    mine = tasks.preview(store, am, store.weeks[-1].code, circle, with_no_am=with_no_am, period=TaskPeriod(store.weeks[-1], first, last, codes=frozenset(none))) if none else []
    return {"month": month, "label": label(month), "weeks": weeks, "noWeek": len(mine)}
