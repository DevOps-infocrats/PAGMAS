"""AMC Conversion month close: a month that is over by the grace days is frozen once (Target / GP Ready / GP Achieved
per state) and the month-wise table then shows the frozen figures – a later file never changes them."""

import dataclasses
import datetime as dt

import pytest
from sqlalchemy import delete, select, update

from app.analytics.amc_plan import amc_plan_timeline, close_months
from app.config import get_settings
from app.db import SessionLocal
from app.models import AmcMonthClose


def _env(monkeypatch, name, value):
    """Change one setting on the shared settings object (the cache is never cleared: other modules hold the object)."""
    monkeypatch.setattr(get_settings(), name.lower(), value == "true" if value in ("true", "false") else int(value))


@pytest.fixture
def month_close(monkeypatch):
    _env(monkeypatch, "AMC_MONTH_CLOSE_ENABLED", "true")
    _env(monkeypatch, "AMC_MONTH_CLOSE_GRACE_DAYS", "3")
    with SessionLocal() as db:
        db.execute(delete(AmcMonthClose))
        db.commit()
    yield
    with SessionLocal() as db:
        db.execute(delete(AmcMonthClose))
        db.commit()


@pytest.fixture
def shifted(imported):
    """The test file has no GP-wise plan: a small plan in months that are over (Aug / Sep 2026) for two states."""
    import pandas as pd

    hr = list(imported.gps.index[imported.gps["circle"] == "HARYANA"][:3])
    rj = list(imported.gps.index[imported.gps["circle"] == "RAJASTHAN"][:2])
    d = dt.date
    plan = pd.DataFrame(
        {
            "category": ["Additional Plan"] * 5,
            "planned_date": [d(2026, 8, 10), d(2026, 8, 12), d(2026, 9, 5), d(2026, 8, 20), d(2026, 8, 21)],
            "ach_date": [d(2026, 8, 11), None, d(2026, 9, 6), d(2026, 8, 22), None],
            "current_status": [None] * 5,
            "letter_status": [None] * 5,
            "letter_date": [None] * 5,
            "approval_status": [None] * 5,
        },
        index=pd.Index(hr + rj, name=imported.amc_plan.index.name),
    )
    return dataclasses.replace(imported, amc_plan=plan, _memo={}, _memo_locks={})


def _cells(t, month_id):
    m = t["monthly"]
    k = [p["id"] for p in m["months"]].index(month_id)
    return {r["id"]: r["cells"][k] for r in [*m["rows"], m["total"]]}


def test_closed_month_is_frozen_once_and_shown(shifted, month_close):
    s = shifted
    week = s.weeks[-1].code
    live = amc_plan_timeline(s, week, use_closed=False)
    expect = [p["id"] for p in live["monthly"]["months"] if p["status"] == "done" and dt.date.fromisoformat(p["end"]) + dt.timedelta(days=3) <= s.data_as_of]
    assert expect, "the shifted plan must have a month over by the grace days"
    assert close_months(s) == sorted(expect)
    month = expect[-1]
    # frozen = exactly what the table showed for this file
    shown = _cells(amc_plan_timeline(s, week), month)
    before = _cells(live, month)
    for sid, c in shown.items():
        assert (c["target"], c["ready"], c["converted"], c["gap"]) == (before[sid]["target"], before[sid]["ready"], before[sid]["converted"], before[sid]["gap"])
        assert c["closed"] is True
        assert c["late"] == {"target": 0, "ready": 0, "achieved": 0}  # same file: nothing changed after the close

    # a later file with other figures (simulated by changing the frozen row) – the table keeps the frozen values
    with SessionLocal() as db:
        circle = db.scalars(select(AmcMonthClose.circle).where(AmcMonthClose.month == month)).first()
        db.execute(update(AmcMonthClose).where(AmcMonthClose.month == month, AmcMonthClose.circle == circle).values(target=AmcMonthClose.target + 5, achieved=AmcMonthClose.achieved + 2))
        db.commit()
    after = _cells(amc_plan_timeline(s, week), month)
    sid = next(r["id"] for r in live["monthly"]["rows"] if r["name"] == circle.title())
    assert after[sid]["target"] == before[sid]["target"] + 5
    assert after[sid]["converted"] == before[sid]["converted"] + 2
    assert after["all"]["target"] == before["all"]["target"] + 5  # the total adds up the states
    # late update = the current file minus the frozen figure (here the file has 5 / 2 fewer than frozen)
    assert after[sid]["late"] == {"target": -5, "ready": 0, "achieved": -2}
    assert after["all"]["late"] == {"target": -5, "ready": 0, "achieved": -2}

    # written once: closing again freezes nothing and changes nothing
    assert close_months(s) == []
    assert _cells(amc_plan_timeline(s, week), month)[sid]["target"] == before[sid]["target"] + 5
    # a viewer with part of a state never gets the whole-state frozen figures
    part = dataclasses.replace(s, full_circles=frozenset())
    assert _cells(amc_plan_timeline(part, week), month)[sid]["target"] == before[sid]["target"]


def test_month_inside_grace_days_is_not_frozen(shifted, month_close, monkeypatch):
    _env(monkeypatch, "AMC_MONTH_CLOSE_GRACE_DAYS", "400")
    assert close_months(shifted) == []
    t = amc_plan_timeline(shifted, shifted.weeks[-1].code)
    assert not any(c.get("closed") for r in t["monthly"]["rows"] for c in r["cells"])


def test_month_close_off_by_setting(shifted, month_close, monkeypatch):
    _env(monkeypatch, "AMC_MONTH_CLOSE_ENABLED", "false")
    assert close_months(shifted) == []
