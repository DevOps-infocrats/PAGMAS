"""Plan changes of whole-month tickets: nothing changes before the approval; a new GP joins the open ticket of its week; a
changed date moves a GP nobody worked on; a started GP never leaves its ticket; a removed GP is cancelled with its full
row kept; a weekly generation never makes a second ticket; all or nothing."""

import datetime as dt
import json

from sqlalchemy import select

from app.db import SessionLocal
from app.models import Ticket, TicketPlanChange, TicketTask, TicketTaskGp, TicketUnit
from app.tickets import period, plan_changes
from app.tickets import task as tasks

from .conftest import ADMIN, login
from .test_ticket_month import _post, month  # noqa: F401
from .test_ticket_recipients import AM, org  # noqa: F401
from .test_ticket_tasks import am_week  # noqa: F401


def _plan(store, month, code, day):  # noqa: F811
    """A new Excel: the Planned Date of a GP and its Week column."""
    month["plan"].at[code, "planned_date"] = day
    month["plan"].at[code, "plan_week"] = f"WK-{store.week_containing(day).number}" if day else None


class _Admin:
    id, name = 1, "Admin"


def _setup(client, org, month):  # noqa: F811
    h = {"X-CSRF-Token": login(client, ADMIN)}
    r = _post(client, h, org, month, [AM(org)])
    assert r.status_code == 201, r.text
    return h, [t["id"] for t in r.json()["tickets"]]


def _diff(store, month):  # noqa: F811
    with SessionLocal() as db:
        return plan_changes.diff(db, store, month["id"])


def _apply(store, month, items):  # noqa: F811
    with SessionLocal() as db:
        return plan_changes.apply(db, store, _Admin, month["id"], [i["id"] for i in items])


def _where():
    """GP code -> live ticket ids of month tickets."""
    with SessionLocal() as db:
        out: dict[str, list[int]] = {}
        for g in db.scalars(select(TicketTaskGp).join(Ticket, Ticket.id == TicketTaskGp.ticket_id).where(Ticket.deleted_at.is_(None))):
            out.setdefault(g.gp_code, []).append(g.ticket_id)
        return out


def test_new_gp_joins_the_week_ticket(client, imported, org, month):  # noqa: F811
    _h, ids = _setup(client, org, month)
    assert _diff(imported, month) == []  # same file: nothing to approve
    c = month["codes"][2]
    _plan(imported, month, c, month["days"][0] + dt.timedelta(days=0))
    items = _diff(imported, month)
    assert [(i["kind"], i["do"], i["gpCode"]) for i in items] == [("NEW", "ADD", str(c))]
    assert str(c) not in _where()  # nothing before the approval
    assert _apply(imported, month, items) == {"applied": 1, "skipped": 0}
    assert _where()[str(c)] == [ids[0]]  # the same ticket, no second one
    assert _diff(imported, month) == []
    assert _apply(imported, month, items) == {"applied": 0, "skipped": 1}  # twice: nothing
    with SessionLocal() as db:
        assert plan_changes.totals(db, ids[0]) == {"original": 1, "added": 1, "moved": 0, "cancelled": 0, "now": 2}
    d = client.get(f"/api/v1/tickets/{ids[0]}").json()
    assert d["task"]["planTotals"]["added"] == 1 and d["task"]["totals"]["target"] == 2


def test_new_gp_of_a_week_without_ticket_or_closed(client, imported, org, month):  # noqa: F811
    _h, ids = _setup(client, org, month)
    c, a = month["codes"][2], period.bounds(month["id"])[0]
    other = next(a + dt.timedelta(days=i) for i in range(27) if imported.week_containing(a + dt.timedelta(days=i)).start not in {imported.week_containing(d).start for d in month["days"]})
    _plan(imported, month, c, other)
    assert _apply(imported, month, _diff(imported, month))["applied"] == 1
    tid = _where()[str(c)][0]
    assert tid not in ids
    with SessionLocal() as db:
        k = db.get(TicketTask, tid)
        assert (k.week_code, k.am_name) == (imported.week_containing(other).code, org["am"]) and k.week_start <= other <= k.week_end
        assert db.get(Ticket, tid).code and k.assignment_file
    # a month ticket too: a later change of the GP is found
    _plan(imported, month, c, None)
    assert [i["do"] for i in _diff(imported, month)] == ["CANCEL"]


def test_changed_date_moves_only_without_work(client, imported, org, month):  # noqa: F811
    _h, ids = _setup(client, org, month)
    c = month["codes"][0]
    last = month["days"][1]
    _plan(imported, month, c, last)
    items = _diff(imported, month)
    assert [i["do"] for i in items] == ["MOVE"]
    with SessionLocal() as db:  # work started on the GP: it stays
        g = db.scalars(select(TicketTaskGp).where(TicketTaskGp.ticket_id == ids[0], TicketTaskGp.gp_code == str(c))).one()
        g.gp_category = "C"
        db.commit()
    now = _diff(imported, month)
    assert [(i["do"], i["started"]) for i in now] == [("DATE", True)]
    with SessionLocal() as db:
        g = db.scalars(select(TicketTaskGp).where(TicketTaskGp.ticket_id == ids[0], TicketTaskGp.gp_code == str(c))).one()
        g.gp_category = None
        db.commit()
    assert _apply(imported, month, items) == {"applied": 1, "skipped": 0}
    assert _where()[str(c)] == [ids[1]]  # on exactly one ticket
    with SessionLocal() as db:
        log = db.scalars(select(TicketPlanChange).where(TicketPlanChange.gp_code == str(c), TicketPlanChange.to_ticket_id == ids[1])).one()
        assert (log.action, log.from_ticket_id, log.actor_name) == ("MOVED", ids[0], "Admin") and json.loads(log.snapshot)["gp_code"] == str(c)
        assert plan_changes.totals(db, ids[0]) == {"original": 1, "added": 0, "moved": 1, "cancelled": 0, "now": 0}
        assert plan_changes.totals(db, ids[1]) == {"original": 1, "added": 1, "moved": 0, "cancelled": 0, "now": 2}
    assert _diff(imported, month) == []


def test_started_gp_never_leaves(client, imported, org, month):  # noqa: F811
    _h, ids = _setup(client, org, month)
    c = month["codes"][0]
    with SessionLocal() as db:
        g = db.scalars(select(TicketTaskGp).where(TicketTaskGp.ticket_id == ids[0], TicketTaskGp.gp_code == str(c))).one()
        g.gp_category, gid = "C", g.id
        db.commit()
    _plan(imported, month, c, month["days"][1])  # other week: only the date
    assert _apply(imported, month, _diff(imported, month))["applied"] == 1
    _plan(imported, month, c, month["days"][2])  # next month: kept, and not asked again
    items = _diff(imported, month)
    assert [i["do"] for i in items] == ["KEEP"]
    assert _apply(imported, month, items)["applied"] == 1 and _diff(imported, month) == []
    with SessionLocal() as db:
        g = db.get(TicketTaskGp, gid)
        assert (g.ticket_id, g.gp_category, g.target, g.planned_date) == (ids[0], "C", 1, month["days"][1])


def test_removed_gp_is_cancelled_and_its_frt_id_never_reused(client, imported, org, month, monkeypatch):  # noqa: F811
    real = tasks._directory

    def with_frt(store):
        d, src = real(store)
        d = d.copy()
        d["frt"] = "FRT-PLAN-1"
        return d, src

    monkeypatch.setattr(tasks, "_directory", with_frt)
    _h, ids = _setup(client, org, month)
    c = month["codes"][0]
    with SessionLocal() as db:
        old = db.scalars(select(TicketUnit.code).where(TicketUnit.ticket_id == ids[0], TicketUnit.level == "FRT")).one()
    _plan(imported, month, c, month["days"][2])
    items = _diff(imported, month)
    assert [i["do"] for i in items] == ["CANCEL"]
    assert _apply(imported, month, items)["applied"] == 1
    assert str(c) not in _where()
    with SessionLocal() as db:
        assert plan_changes.totals(db, ids[0])["cancelled"] == 1
        log = db.scalars(select(TicketPlanChange).where(TicketPlanChange.from_ticket_id == ids[0], TicketPlanChange.action == "CANCELLED")).one()
        assert log.unit_code == old
    _plan(imported, month, c, month["days"][0])  # it comes back: added again, a new FRT ticket ID
    assert _apply(imported, month, _diff(imported, month))["applied"] == 1
    with SessionLocal() as db:
        new = db.scalars(select(TicketUnit.code).where(TicketUnit.ticket_id == ids[0], TicketUnit.level == "FRT")).one()
    assert new != old


def test_weekly_generation_makes_no_second_ticket(client, imported, org, month):  # noqa: F811
    h, ids = _setup(client, org, month)
    wk = imported.week_containing(month["days"][0])
    if wk.code not in {w.code for w in imported.weeks}:  # a week of the file is needed for the weekly generation
        c = month["codes"][0]
        day = next(d for d in (period.bounds(month["id"])[0] + dt.timedelta(days=i) for i in range(20)) if any(w.start <= d <= w.end for w in imported.weeks))
        _plan(imported, month, c, day)
        _apply(imported, month, _diff(imported, month))
        wk = imported.week_containing(day)
    pv = client.get("/api/v1/tickets/task/preview", params={"am": org["am"], "week": wk.code, "circle": org["circle"]}).json()
    assert pv["rows"] == [] and pv["leftOut"] == 1
    r = client.post(
        "/api/v1/tickets", headers=h,
        json={"circle": org["circle"], "recipients": [AM(org)], "subject": "Weekly", "description": "Weekly work of the GPs.", "priority": "LOW", "sendEmail": False, "task": {"week": wk.code}},
    )
    assert r.status_code == 422 and "already has a ticket" in r.json()["detail"]
    assert all(len(v) == 1 for k, v in _where().items() if k in {str(c) for c in month["codes"]})


def test_api_and_all_or_nothing(client, imported, org, month, monkeypatch):  # noqa: F811
    h, _ids = _setup(client, org, month)
    for c, d in ((month["codes"][0], month["days"][2]), (month["codes"][2], month["days"][0])):
        _plan(imported, month, c, d)
    monkeypatch.setattr("app.api.tickets.dt", _Dt(month["id"]))
    got = client.get("/api/v1/tickets/plan-changes").json()["months"]
    items = next(m for m in got if m["month"] == month["id"])["items"]
    assert sorted(i["do"] for i in items) == ["ADD", "CANCEL"]
    before = _where()
    from app.tickets import service

    real = service._notify
    monkeypatch.setattr(service, "_notify", lambda *a, **k: (_ for _ in ()).throw(service.TicketError(409, "stop")))
    body = {"month": month["id"], "ids": [i["id"] for i in items]}
    assert client.post("/api/v1/tickets/plan-changes", json=body, headers=h).status_code == 409
    assert _where() == before  # nothing half done
    monkeypatch.setattr(service, "_notify", real)
    assert client.post("/api/v1/tickets/plan-changes", json=body, headers=h).json() == {"applied": 2, "skipped": 0}
    login(client, ("viewer@pratap-test.in", "V1ewer!Secure-Pass"))
    assert client.get("/api/v1/tickets/plan-changes").status_code == 403


class _Dt:
    """`datetime` module whose date.today() is in the test month (the list shows this month and later)."""

    def __init__(self, month_id):
        a = period.bounds(month_id)[0]
        self.date = type("date", (dt.date,), {"today": classmethod(lambda cls: a)})

    def __getattr__(self, k):
        return getattr(dt, k)


def test_only_the_week_of_the_sheet_changed(client, imported, org, month):  # noqa: F811
    _h, ids = _setup(client, org, month)
    c = month["codes"][0]
    month["plan"].at[c, "plan_week"] = month["plan"].at[month["codes"][1], "plan_week"]  # same date, other week
    items = _diff(imported, month)
    assert [i["do"] for i in items] == ["MOVE"]
    assert _apply(imported, month, items)["applied"] == 1 and _where()[str(c)] == [ids[1]] and _diff(imported, month) == []
    month["plan"].at[c, "plan_week"] = None  # no week in the sheet: nothing is decided
    assert _diff(imported, month) == []
