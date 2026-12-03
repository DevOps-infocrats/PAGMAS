"""Whole-month generation: one Generate makes the weekly tickets of every week of the month – only the month's days, no GP
twice, no empty ticket, all or nothing; the weekly generation is unchanged. SME / COH tickets: one per SME / COH of a new
ticket, their own status, seen only by them and the people who see the whole ticket; older tickets get none."""

import datetime as dt

import pandas as pd
import pytest
from sqlalchemy import delete, func, select

from app.config import get_settings
from app.db import SessionLocal
from app.models import Ticket, TicketMonth, TicketTask, TicketTaskGp, TicketUnit
from app.tickets import period, units
from app.tickets import task as tasks

from .conftest import ADMIN, VIEWER, login
from .test_ticket_recipients import AM, SME, SME_R, _gen, org  # noqa: F401
from .test_ticket_tasks import am_week  # noqa: F401


def test_weeks_come_from_the_excel_column(imported):
    import dataclasses

    assert [period.week_code(v) for v in ("WK-50", "wk 5", "Week 12", "W-09", "", None, "50", "WK-60", "W")] == ["W-50", "W-5", "W-12", "W-9", None, None, None, None, None]
    codes = list(imported.gps.index[:6])
    d = dt.date
    plan = pd.DataFrame(
        {"category": ["x"] * 6, "planned_date": [d(2026, 12, 4), d(2026, 12, 13), d(2026, 12, 28), d(2026, 11, 29), d(2026, 12, 2), d(2027, 12, 8)], "ach_date": [None] * 6,
         "plan_week": ["WK-50", "WK-50", "WK-52", "WK-49", None, "WK-50"]},
        index=pd.Index(codes, name=imported.amc_plan.index.name),
    )
    st = dataclasses.replace(imported, amc_plan=plan, _memo={}, _memo_locks={})
    with SessionLocal() as db:
        ps = period.periods(db, st, "2026-12")
        assert [(p.week.code, p.week.start, p.week.end, sorted(p.codes)) for p in ps] == [
            ("W-50", d(2026, 12, 4), d(2026, 12, 13), sorted(map(str, codes[:2]))), ("W-52", d(2026, 12, 28), d(2026, 12, 28), [str(codes[2])])]
        assert period.no_week(st, "2026-12") == {str(codes[4])}  # no week in the sheet: no ticket, reported
        assert period.one_week(st, "W-50").week.start == d(2027, 12, 8)  # next year's W-50 is another week
        assert period.one_week(st, "W-1") is None  # nothing is made up
        # a file without the column: only its own weeks, never one after them
        none = dataclasses.replace(st, amc_plan=plan.drop(columns=["plan_week"]), _memo={}, _memo_locks={})
        assert all(p.week in none.weeks for m in ("2026-10", "2026-12", "2027-01") for p in period.periods(db, none, m))


@pytest.fixture
def month(imported, org, monkeypatch):  # noqa: F811
    """The two Area Managers' GPs planned over the month of the data date: two weeks, one shared with the next month."""
    m = f"{imported.data_as_of:%Y-%m}"
    a, b = period.bounds(m)
    codes = org["first"] + org["second"]
    for c in imported.gps.index:  # four GPs for the two AMs
        if len(codes) >= 4:
            break
        if c not in codes and str(imported.gps.at[c, "circle"]).title() == org["circle"]:
            codes.append(c)
    days = [a + dt.timedelta(days=9), b, b + dt.timedelta(days=1), a + dt.timedelta(days=9)]
    plan = imported.amc_plan.iloc[:0].reindex(pd.Index(codes[:4], name=imported.amc_plan.index.name)).astype(object).where(lambda x: x.notna(), None)
    plan["planned_date"] = pd.Series(days, index=plan.index, dtype=object)
    plan["category"] = "Additional Plan"
    plan["plan_week"] = pd.Series([f"WK-{imported.week_containing(x).number}" for x in days], index=plan.index, dtype=object)
    monkeypatch.setattr(imported, "amc_plan", plan)
    real = tasks._directory

    def two(store):
        d, src = real(store)
        d = d.copy()
        for c, who, mail in ((0, org["am"], VIEWER[0]), (1, org["am"], VIEWER[0]), (2, org["am"], VIEWER[0]), (3, "Second Area Manager", "second.am@pratap-test.in")):
            d.loc[codes[c], "am"], d.loc[codes[c], "email"] = who, mail
        return d, src

    monkeypatch.setattr(tasks, "_directory", two)
    with SessionLocal() as db:  # tickets of other tests must not hold these GPs
        ids = list(db.scalars(select(TicketTaskGp.ticket_id).where(TicketTaskGp.gp_code.in_([str(c) for c in codes]))))
        before = {i: db.get(Ticket, i).deleted_at for i in ids}
        for i in before:
            db.get(Ticket, i).deleted_at = dt.datetime.now(dt.UTC)
        db.commit()
    yield {"id": m, "codes": codes[:4], "days": days, "plan": plan}
    with SessionLocal() as db:
        for i in db.scalars(select(TicketMonth.ticket_id)):  # the month tickets of this test must not reach the next one
            db.get(Ticket, i).deleted_at = dt.datetime.now(dt.UTC)
        for i, v in before.items():
            if (t := db.get(Ticket, i)) is not None:
                t.deleted_at = v
        db.commit()


def _post(client, h, org, month, recipients, task=None):  # noqa: F811
    body = {"circle": org["circle"], "recipients": recipients, "subject": "GP work", "description": "Convert the GPs of the month.", "priority": "MEDIUM", "sendEmail": False}
    return client.post("/api/v1/tickets", json=body | {"task": {"month": month["id"]} if task is None else task}, headers=h)


def test_whole_month(client, imported, org, month):  # noqa: F811
    h = {"X-CSRF-Token": login(client, ADMIN)}
    offered = [x["id"] for x in client.get("/api/v1/tickets/task/months").json()["months"]]
    assert offered[:2] == [period.previous(month["id"]), month["id"]] and period.previous("2027-01") == "2026-12"
    pv = client.get("/api/v1/tickets/task/month-preview", params={"am": org["am"], "month": month["id"], "circle": org["circle"]}).json()["weeks"]
    assert sum(w["gps"] for w in pv) == 2 and sum(w["taken"] for w in pv) == 0  # the GP of the 1st of the next month is not in
    r = _post(client, h, org, month, [AM(org), SME_R])
    assert r.status_code == 201, r.text
    ids = [t["id"] for t in r.json()["tickets"]]
    with SessionLocal() as db:
        ks = {k.ticket_id: k for k in db.scalars(select(TicketTask).where(TicketTask.ticket_id.in_(ids)))}
        got = {g.gp_code: ks[g.ticket_id] for g in db.scalars(select(TicketTaskGp).where(TicketTaskGp.ticket_id.in_(ids)))}
    assert set(got) == {str(c) for c in month["codes"][:2]} and len(ids) == 2
    for code, day in zip(month["codes"][:2], month["days"]):
        w = imported.week_containing(day)
        k = got[str(code)]
        assert k.week_code == w.code and k.week_start <= day <= k.week_end  # the week of the sheet
    assert [w["taken"] for w in client.get("/api/v1/tickets/task/month-preview", params={"am": org["am"], "month": month["id"], "circle": org["circle"]}).json()["weeks"] if w["taken"]] == [1, 1]

    # again: nothing twice, nothing made
    with SessionLocal() as db:
        n = db.scalar(select(func.count()).select_from(Ticket))
    again = _post(client, h, org, month, [AM(org), SME_R])
    assert again.status_code == 422 and "Nothing to generate" in again.json()["detail"]
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(Ticket)) == n
    # a GP added to the file later: only that one
    month["plan"].at[month["codes"][2], "planned_date"] = month["days"][0] + dt.timedelta(days=1)
    month["plan"].at[month["codes"][2], "plan_week"] = f"WK-{imported.week_containing(month['days'][0] + dt.timedelta(days=1)).number}"
    r = _post(client, h, org, month, [AM(org)])
    assert r.status_code == 201, r.text
    with SessionLocal() as db:
        assert list(db.scalars(select(TicketTaskGp.gp_code).where(TicketTaskGp.ticket_id.in_([t["id"] for t in r.json()["tickets"]])))) == [str(month["codes"][2])]
    # the week and the report of these tickets
    lst = client.get("/api/v1/tickets", params={"scope": "all", "week": got[str(month["codes"][1])].week_code}).json()
    assert ids[1] in [t["id"] for t in lst["items"]]
    assert client.get("/api/v1/tickets/report", params={"week": got[str(month["codes"][1])].week_code}).status_code == 200


def test_all_or_nothing_and_validation(client, org, month, monkeypatch):  # noqa: F811
    h = {"X-CSRF-Token": login(client, ADMIN)}
    assert _post(client, h, org, month, [AM(org)], task={"month": month["id"], "week": org["week"]}).status_code == 422
    assert _post(client, h, org, month, [AM(org)], task={}).status_code == 422
    assert _post(client, h, org, month, [AM(org)], task={"month": "2031-01"}).status_code == 422
    with SessionLocal() as db:
        n = db.scalar(select(func.count()).select_from(Ticket))
    real, calls = tasks.attach, []

    def fail_second(*a, **k):
        calls.append(1)
        if len(calls) == 2:
            raise tasks.TaskError(409, "stop")
        return real(*a, **k)

    monkeypatch.setattr(tasks, "attach", fail_second)
    assert _post(client, h, org, month, [AM(org)]).status_code == 409 and len(calls) == 2
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(Ticket)) == n  # the first one is gone too


def test_several_area_managers(client, org, month):  # noqa: F811
    h = {"X-CSRF-Token": login(client, ADMIN)}
    r = _post(client, h, org, month, [AM(org)])
    assert r.status_code == 201
    pv = client.get("/api/v1/tickets/task/month-preview", params={"am": "Second Area Manager", "month": month["id"], "circle": org["circle"]}).json()["weeks"]
    assert sum(w["gps"] for w in pv) == 1  # the other AM's GP is untouched


def test_sme_coh_tickets(client, org, month, monkeypatch):  # noqa: F811
    h = {"X-CSRF-Token": login(client, ADMIN)}
    r = _post(client, h, org, month, [AM(org), SME_R])
    tid, code = r.json()["tickets"][0]["id"], r.json()["tickets"][0]["code"]
    tree = client.get(f"/api/v1/tickets/{tid}/hierarchy").json()
    assert [(u["level"], u["code"], u["person"], u["status"]) for u in tree["reviewers"]] == [("SME", f"{code}-SME-01", "Test SME", "OPEN")]
    assert not any(u["level"] == "SME" for f in tree["fe"] for u in [f, *f["frt"]])
    k = client.get("/api/v1/tickets/kpis", params={"scope": "all", "search": code}).json()
    assert k["units"]["SME"]["total"] == 1 and k["units"]["COH"]["total"] == 0
    hl = client.get("/api/v1/tickets/hierarchy", params={"search": code, "level": "SME"}).json()
    assert hl["total"] == 1 and hl["counts"]["SME"]["total"] == 1 and hl["items"][0]["targetGps"] is None
    login(client, SME)
    mine = next(t for t in client.get("/api/v1/tickets").json()["items"] if t["id"] == tid)
    assert mine["myUnit"]["code"] == f"{code}-SME-01"
    assert [u["code"] for u in client.get(f"/api/v1/tickets/{tid}/hierarchy").json()["reviewers"]] == [f"{code}-SME-01"]

    with SessionLocal() as db:  # idempotent, and the status rule
        units.sync(db, tid)
        db.commit()
        assert db.scalar(select(func.count()).select_from(TicketUnit).where(TicketUnit.ticket_id == tid, TicketUnit.level == "SME")) == 1
    from types import SimpleNamespace as G

    g1, g2 = G(id=1, review="AM_APPROVED", base_achieved=0, target=1), G(id=2, review=None, base_achieved=0, target=1)
    st = lambda acted, mine, all_, closed=False, cur="OPEN": units.reviewer_status("SME", cur, acted, mine, all_, closed)[0]  # noqa: E731
    assert st(False, [], [g1, g2]) == "OPEN" and st(True, [g1], [g1, g2]) == "IN_PROGRESS"
    g1.review = "SME_FORWARDED"
    assert st(True, [g1], [g1, g2]) == "IN_PROGRESS"  # another GP can still come
    assert st(True, [g1], [g1]) == "CLOSED" and st(True, [g1], [g1, g2], closed=True) == "CLOSED"
    g1.review = "COH_RETURNED"
    assert st(True, [g1], [g1], cur="CLOSED") == "IN_PROGRESS"
    g1.review = "SME_RETURNED"
    assert st(True, [g1], [g1]) == "IN_PROGRESS"

    # a ticket from before the start day gets none
    with SessionLocal() as db:
        db.execute(delete(TicketUnit).where(TicketUnit.ticket_id == tid, TicketUnit.level == "SME"))
        db.commit()
        monkeypatch.setattr(get_settings(), "ticket_sme_coh_from", dt.date.today() + dt.timedelta(days=2))
        units.sync(db, tid)
        db.commit()
        assert db.scalar(select(func.count()).select_from(TicketUnit).where(TicketUnit.ticket_id == tid, TicketUnit.level == "SME")) == 0


def test_weekly_generation_unchanged(client, org):  # noqa: F811
    h = {"X-CSRF-Token": login(client, ADMIN)}
    r = _gen(client, h, org, [AM(org)], task=True)
    assert r.status_code == 201 and len(r.json()["tickets"]) == 1
    with SessionLocal() as db:
        k = db.get(TicketTask, r.json()["tickets"][0]["id"])
        assert k.week_code == org["week"]
        assert set(db.scalars(select(TicketTaskGp.gp_code).where(TicketTaskGp.ticket_id == k.ticket_id))) == {str(c) for c in org["first"]}


def test_month_filter_and_month_report(client, imported, org, month):  # noqa: F811
    h = {"X-CSRF-Token": login(client, ADMIN)}
    ids = [t["id"] for t in _post(client, h, org, month, [AM(org)]).json()["tickets"]]
    get = lambda path, **p: client.get(f"/api/v1/tickets{path}", params=p).json()  # noqa: E731
    mine = get("", scope="all", month=month["id"], areaManager=org["am"], page_size=100)
    assert set(ids) <= {t["id"] for t in mine["items"]}
    assert not set(ids) & {t["id"] for t in get("", scope="all", month="2031-01", page_size=100)["items"]}
    with SessionLocal() as db:
        of = period.ticket_months(db)
    assert all(of[i] == month["id"] for i in ids)
    total = get("/kpis", scope="all")["total"]
    assert sum(get("/kpis", scope="all", month=m["id"])["total"] for m in get("/filter-options")["months"]) == sum(1 for _ in of) <= total  # each ticket in one month
    assert get("/hierarchy", month="2031-01")["total"] == 0 and get("/hierarchy", month=month["id"], level="AM")["total"] >= len(ids)
    r = get("/report", month=month["id"])
    a, b = period.bounds(month["id"])
    assert (r["month"], r["week"]["start"], r["week"]["end"], len(r["days"])) == (month["id"], a.isoformat(), b.isoformat(), (b - a).days + 1)
    assert r["cards"]["tickets"] == sum(1 for m in of.values() if m == month["id"]) and r["cards"]["weekPlanTarget"] == 3
    assert get("/report", month="2031-01")["week"] is None
    assert client.get("/api/v1/tickets/report.xlsx", params={"month": month["id"]}).status_code == 200
    assert get("/report")["month"] is None  # a week as before


def test_report_cards_match_admin_tickets(client, imported, org, month):  # noqa: F811
    h = {"X-CSRF-Token": login(client, ADMIN)}
    _post(client, h, org, month, [AM(org)])
    k = client.get("/api/v1/tickets/kpis", params={"scope": "all", "month": month["id"]}).json()
    roles = {r["role"]: r for r in client.get("/api/v1/tickets/report", params={"month": month["id"]}).json()["roles"]}
    assert roles["AM"]["generated"] == k["total"] - sum(k["noAm"].values())
    assert (roles["FE"]["generated"], roles["FRT"]["generated"]) == (k["units"]["FE"]["total"], k["units"]["FRT"]["total"])
