"""Plan changes of whole-month tickets: what the latest master data says differently from the tickets, approved by an
admin. Only tickets generated for a whole month (ticket_months) – weekly tickets are never touched.

NEW      planned in the month, its Area Manager has tickets of the month, on no ticket yet -> added to the open ticket of
         its week (a new ticket like the AM's others when there is none, or it is closed)
DATE     Planned Date changed, still in the month -> other week and no work started: moved to the ticket of that week;
         otherwise it stays and only its Planned Date is updated
REMOVED  Planned Date outside the month / gone -> no work started: cancelled (taken off the ticket, the full row kept in
         ticket_plan_changes); work started: stays (kept)
Started  anything recorded on the GP (category, progress, proof, review, Non-Doable, its FRT ticket not Open any more), a
         GP added in the field, or a closed ticket. Such a GP never leaves its ticket.

`diff` only reads. `apply` works on a fresh diff under a lock, so a change that is no longer true is skipped; everything
is one transaction.
"""

from __future__ import annotations

import datetime as dt
import json
import shutil
from dataclasses import dataclass
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from ..analytics.store import Store
from ..models import (
    NdCase,
    Ticket,
    TicketGpForward,
    TicketGpReview,
    TicketMonth,
    TicketPlanChange,
    TicketProgressFile,
    TicketProgressLine,
    TicketRecipient,
    TicketTask,
    TicketTaskGp,
    TicketUnit,
    TicketUnitEvent,
)
from . import period as periods

WORK = (TicketProgressLine, TicketProgressFile, TicketGpReview, TicketGpForward, NdCase)


def _key(v: Any) -> str:
    return " ".join(str(v or "").split()).lower()


def month_codes(db: Session) -> frozenset[str]:
    """GP codes on a live whole-month ticket (the weekly generation leaves them out)."""
    return frozenset(
        db.scalars(
            select(TicketTaskGp.gp_code).join(TicketMonth, TicketMonth.ticket_id == TicketTaskGp.ticket_id)
            .join(Ticket, Ticket.id == TicketTaskGp.ticket_id).where(Ticket.deleted_at.is_(None))
        )
    )


@dataclass
class _Tk:
    t: Ticket
    task: TicketTask
    recs: list[TicketRecipient]

    @property
    def has_am(self) -> bool:
        return any(r.role == "AM" for r in self.recs)

    def fes(self) -> set:
        from .task import fe_key

        return {fe_key(r.name, r.fe_mail) for r in self.recs if r.role == "FE"}

    def typed_fe(self) -> TicketRecipient | None:
        return next((r for r in self.recs if r.role == "FE" and r.typed), None)

    def takes(self, x: dict[str, Any]) -> bool:
        """This ticket's people are the ones of the GP (its week not considered)."""
        from .task import NO_AM, fe_key

        if _key(self.task.circle) != _key(x["circle"]):
            return False
        src, am = self.task.gp_source, x["am"]
        if not ((src != "NO_AM" and self.task.am_name == am) or (am == NO_AM and src in ("NO_AM", "AM+NO_AM"))):
            return False
        return self.has_am or (x["fe"] is not None and fe_key(x["fe"], x["feEmail"]) in self.fes())


def _tickets(db: Session, month: str) -> list[_Tk]:
    out = [
        _Tk(t, k, [])
        for t, k in db.execute(
            select(Ticket, TicketTask).join(TicketTask, TicketTask.ticket_id == Ticket.id).join(TicketMonth, TicketMonth.ticket_id == Ticket.id)
            .where(TicketMonth.month == month, Ticket.deleted_at.is_(None)).order_by(Ticket.id)
        )
    ]
    by = {x.t.id: x for x in out}
    for r in db.scalars(select(TicketRecipient).where(TicketRecipient.ticket_id.in_(list(by))).order_by(TicketRecipient.id)):
        by[r.ticket_id].recs.append(r)
    return out


def _expected(store: Store, month: str) -> dict[str, dict[str, Any]]:
    """GP code -> what the master data says now, of the GPs planned in the month."""
    from . import task as tasks

    d = tasks._grouped(tasks._directory(store)[0])
    rows = tasks._task_rows(store, d, None, *periods.bounds(month))
    rows = rows[rows["kind"] == "WEEK"]
    names = store.gps.loc[rows.index, ["name", "circle"]]
    ew = periods.excel_weeks(store)
    return {
        str(c): {
            "am": r["am"], "planned": r["planned"], "amc": r["amc"], "fe": r["fe"] if isinstance(r["fe"], str) else None,
            "feEmail": r["fe_email"] if isinstance(r["fe_email"], str) else None, "circle": str(names.at[c, "circle"]).title(),
            "name": str(names.at[c, "name"]).title(), "week": periods.gp_week(store, r["planned"], str(c), ew),
        }
        for c, r in rows.iterrows()
    }


def _started(db: Session, gps: list[TicketTaskGp], closed: set[int]) -> set[int]:
    ids = [g.id for g in gps]
    out = {g.id for g in gps if g.ticket_id in closed or g.kind == "ADDED" or g.gp_category or g.review or g.frt_stage or g.reported or g.remarks}
    for m in WORK:
        out |= set(db.scalars(select(m.task_gp_id).where(m.task_gp_id.in_(ids))))
    out |= set(db.scalars(select(TicketUnit.task_gp_id).where(TicketUnit.task_gp_id.in_(ids), TicketUnit.status != "OPEN")))
    return out


def _open_of(tks: list[_Tk], x: dict[str, Any]) -> _Tk | None:
    """The open ticket of the GP's week for its people (an Area Manager's ticket first)."""
    c = [y for y in tks if y.t.status != "CLOSED" and y.task.week_code == x["week"].code and y.takes(x)]
    return next((y for y in c if y.has_am), c[0] if c else None)


def diff(db: Session, store: Store, month: str) -> list[dict[str, Any]]:
    """The changes of one month (read only). `do` = what approving does: ADD | MOVE | DATE | CANCEL | KEEP."""
    tks = _tickets(db, month)
    if not tks or store.amc_plan.empty:
        return []
    by = {x.t.id: x for x in tks}
    gps = list(db.scalars(select(TicketTaskGp).where(TicketTaskGp.ticket_id.in_(list(by)), TicketTaskGp.kind != "ADDED").order_by(TicketTaskGp.id)))
    started = _started(db, gps, {x.t.id for x in tks if x.t.status == "CLOSED"})
    exp = _expected(store, month)
    plan = {str(c): v if isinstance(v, dt.date) else None for c, v in store.amc_plan["planned_date"].items()}
    kept = {(c.from_ticket_id, c.gp_code, c.new_date) for c in db.scalars(select(TicketPlanChange).where(TicketPlanChange.month == month, TicketPlanChange.action == "KEPT"))}
    out: list[dict[str, Any]] = []

    def item(kind: str, do: str, code: str, name: str, circle: str, am: str, fe: str | None, old: dt.date | None, new: dt.date | None, frm: _Tk | None, work: bool, note: str) -> None:
        out.append({
            "id": f"{kind}:{frm.t.id if frm else 0}:{code}:{old or ''}:{new or ''}", "kind": kind, "do": do, "gpCode": code, "gpName": name, "circle": circle,
            "am": am, "fe": fe, "oldDate": old.isoformat() if old else None, "newDate": new.isoformat() if new else None,
            "ticketId": frm.t.id if frm else None, "ticket": frm.t.code if frm else None, "week": frm.task.week_code if frm else None, "newWeek": exp[code]["week"].code if code in exp and exp[code]["week"] else None, "started": work, "note": note,
        })

    for g in gps:
        x, tk = exp.get(g.gp_code), by[g.ticket_id]
        new = plan.get(g.gp_code)
        if x is not None and x["week"] is None:
            continue  # no week in the sheet: nothing is decided for it
        if (new == g.planned_date and (x is None or x["week"].code == tk.task.week_code)) or (tk.t.id, g.gp_code, new) in kept or tk.t.status == "CLOSED":
            continue
        work = g.id in started
        base = (g.gp_code, g.gp_name, g.circle)
        if x is None:
            why = "moved out of the month" if new else "no Planned Date in the plan any more"
            note = f"{why} – work started: stays on {tk.t.code}" if work else f"{why} – cancelled, off the target"
            item("REMOVED", "KEEP" if work else "CANCEL", *base, tk.task.am_name, g.fe_name, g.planned_date, new, tk, work, note)
        elif x["week"].code == tk.task.week_code:
            item("DATE", "DATE", *base, tk.task.am_name, g.fe_name, g.planned_date, new, tk, work, f"same week – stays on {tk.t.code}, date updated")
        elif work or not any(y.takes(x) for y in tks):
            why = "work started" if work else "its Area Manager / FE has no ticket of this month"
            same = new == g.planned_date  # only its week changed in the sheet
            item("DATE", "KEEP" if same else "DATE", *base, tk.task.am_name, g.fe_name, g.planned_date, new, tk, work, f"{why} – stays on {tk.t.code}" + (f" (the sheet says {x['week'].code})" if same else ", date updated"))
        else:
            to = _open_of(tks, x)
            item("DATE", "MOVE", *base, x["am"], x["fe"], g.planned_date, new, tk, work, f"{tk.t.code} ({tk.task.week_code}) → {to.t.code if to else 'a new ticket'} ({x['week'].code})")
    weeks_of: dict[str, set[str]] = {}
    on_open: set[str] = set()
    for code, start, st in db.execute(
        select(TicketTaskGp.gp_code, TicketTask.week_code, Ticket.status).join(TicketTask, TicketTask.ticket_id == TicketTaskGp.ticket_id)
        .join(Ticket, Ticket.id == TicketTask.ticket_id).where(Ticket.deleted_at.is_(None))
    ):
        weeks_of.setdefault(code, set()).add(start)
        if st != "CLOSED":
            on_open.add(code)
    mine = {g.gp_code for g in gps}
    for code, x in exp.items():
        if x["week"] is None:
            continue
        done = x["amc"] is not None and x["amc"] <= store.data_as_of
        if code in on_open or code in mine or x["week"].code in weeks_of.get(code, ()) or done or not any(y.takes(x) for y in tks):
            continue
        to = _open_of(tks, x)
        item("NEW", "ADD", code, x["name"], x["circle"], x["am"], x["fe"], None, x["planned"], None, False, f"→ {to.t.code if to else 'a new ticket'} ({x['week'].code})")
    order = {"NEW": 0, "DATE": 1, "REMOVED": 2}
    return sorted(out, key=lambda i: (order[i["kind"]], i["circle"], i["am"], i["gpCode"]))


def _clone(db: Session, r: TicketRecipient, ticket_id: int) -> None:
    db.add(
        TicketRecipient(
            ticket_id=ticket_id, role=r.role, name=r.name, email=r.email, user_id=r.user_id, can_work=r.can_work, attach_workbook=r.attach_workbook,
            email_status="NONE", am_name=r.am_name, fe_mail=r.fe_mail, typed=r.typed,
        )
    )


def _date(v: str | None) -> dt.date | None:
    return dt.date.fromisoformat(v) if v else None


def apply(db: Session, store: Store, admin: Any, month: str, ids: list[str], circles: frozenset[str] | None = None) -> dict[str, Any]:
    """Apply the chosen changes (their ids from `diff`). Returns how many were applied and how many were no longer true."""
    from ..config import get_settings
    from . import service as sv
    from . import task as tasks

    periods.lock(db, month)
    want = set(ids)
    items = [i for i in diff(db, store, month) if i["id"] in want and (circles is None or _key(i["circle"]) in circles)]
    exp = _expected(store, month)
    tks = _tickets(db, month)
    by = {x.t.id: x for x in tks}
    done = 0
    notes: dict[int, list[str]] = {}
    folders: list[int] = []

    def row_of(i: dict[str, Any]) -> TicketTaskGp:
        return db.scalars(select(TicketTaskGp).where(TicketTaskGp.ticket_id == i["ticketId"], TicketTaskGp.gp_code == i["gpCode"])).one()

    def log(action: str, i: dict[str, Any], frm: int | None, to: int | None, unit: str | None = None, snap: str | None = None) -> None:
        nonlocal done
        done += 1
        db.add(
            TicketPlanChange(
                month=month, at=sv.now(), actor_id=admin.id, actor_name=admin.name[:120], action=action, gp_code=i["gpCode"], gp_name=(i["gpName"] or "")[:160],
                from_ticket_id=frm, to_ticket_id=to, old_date=_date(i["oldDate"]), new_date=_date(i["newDate"]), unit_code=unit, snapshot=snap,
            )
        )

    def take_off(i: dict[str, Any]) -> tuple[str | None, str]:
        """Remove a GP nobody worked on from its ticket; its full row and FRT ticket ID go to the record."""
        g = row_of(i)
        snap = json.dumps({c.key: getattr(g, c.key) for c in TicketTaskGp.__table__.columns}, default=str)
        u = db.scalar(select(TicketUnit).where(TicketUnit.task_gp_id == g.id))
        code = u.code if u is not None else None
        if u is not None:
            db.execute(delete(TicketUnitEvent).where(TicketUnitEvent.unit_id == u.id))
            db.execute(delete(TicketUnit).where(TicketUnit.id == u.id))
        db.delete(g)
        db.flush()
        return code, snap

    try:
        moves: list[tuple[dict[str, Any], str | None, str | None]] = []
        for i in items:
            if i["do"] in ("DATE", "KEEP"):
                if i["do"] == "DATE":
                    row_of(i).planned_date = _date(i["newDate"])
                log("DATE" if i["do"] == "DATE" else "KEPT", i, i["ticketId"], i["ticketId"])
                notes.setdefault(i["ticketId"], []).append(f"GP {i['gpCode']} planned {i['oldDate']} → {i['newDate'] or 'no date'} (stays on the ticket)")
            elif i["do"] == "CANCEL":
                log("CANCELLED", i, i["ticketId"], None, *take_off(i))
                notes.setdefault(i["ticketId"], []).append(f"GP {i['gpCode']} cancelled – planned {i['oldDate']} → {i['newDate'] or 'no date'}")
            elif i["do"] == "MOVE":
                moves.append((i, *take_off(i)))
            else:
                moves.append((i, None, None))
        # added / moved GPs, together per target ticket
        groups: dict[tuple[int, str], list[tuple[dict[str, Any], str | None, str | None]]] = {}
        for m in moves:
            x = exp[m[0]["gpCode"]]
            src = _open_of(tks, x) or next((y for y in tks if y.takes(x) and y.has_am), None) or next(y for y in tks if y.takes(x))
            groups.setdefault((src.t.id, x["week"].code), []).append(m)
        first, last = periods.bounds(month)
        for (src_id, start), ms in groups.items():
            src = by[src_id]
            codes = {m[0]["gpCode"] for m in ms}
            w = exp[ms[0][0]["gpCode"]]["week"]
            per = periods.TaskPeriod(w, first, last, codes=frozenset(codes))
            am = tasks.NO_AM if src.task.gp_source == "NO_AM" else src.task.am_name
            fes = None if src.has_am else [tasks.FeScope(r.name, r.fe_mail) for r in src.recs if r.role == "FE"]
            typed = src.typed_fe()
            kw: dict[str, Any] = {"with_no_am": src.task.gp_source == "AM+NO_AM", "period": per}
            if src.t.status != "CLOSED" and src.task.week_code == start:
                t = src.t
                n = db.scalar(select(func.max(TicketTaskGp.sort)).where(TicketTaskGp.ticket_id == t.id)) or 0
                for r in tasks.preview(store, am, w.code, src.task.circle, fes, **kw):
                    n += 1
                    if typed is not None and not r["feName"]:
                        r["feName"], r["feEmail"] = typed.name, typed.fe_mail
                    db.add(tasks.gp_row(t.id, r, n))
            else:
                t = Ticket(
                    subject=src.t.subject, description=src.t.description, priority=src.t.priority, status="OPEN", assignee_id=src.t.assignee_id,
                    assignee_name=src.t.assignee_name, assignee_email=src.t.assignee_email, created_by_id=admin.id, created_by_name=admin.name,
                    created_at=sv.now(), updated_at=sv.now(), circle=src.t.circle,
                )
                db.add(t)
                db.flush()
                t.code = sv.code_of(t.id)
                folders.append(t.id)
                need = {tasks.fe_key(exp[c]["fe"], exp[c]["feEmail"]) for c in codes if exp[c]["fe"]}
                for r in src.recs:
                    if r.role != "FRT" and (r.role != "FE" or r.typed or tasks.fe_key(r.name, r.fe_mail) in need):
                        _clone(db, r, t.id)
                db.add(TicketMonth(ticket_id=t.id, month=month))
                db.flush()
                task = tasks.attach(
                    db, store, t, am, w.code, src.task.circle, src.task.am_email, fes, acting=src.task.am_name if src.task.gp_source == "NO_AM" else None,
                    typed_fe=tasks.FeScope(typed.name, typed.fe_mail) if typed is not None else None, **kw,
                )
                t.subject = tasks.task_subject(task, [r.name for r in src.recs if r.role == "FE"] if fes else None)
                sv._event(db, t, admin, "CREATED", None, "OPEN", f"Plan change {periods.label(month)} – like {src.t.code}")
            db.flush()
            # the FE of an added GP joins the ticket when they are on another ticket of this Area Manager in the month
            have = {tasks.fe_key(r.name, r.fe_mail) for r in db.scalars(select(TicketRecipient).where(TicketRecipient.ticket_id == t.id, TicketRecipient.role == "FE"))}
            mails = {_key(m) for m in db.scalars(select(TicketRecipient.email).where(TicketRecipient.ticket_id == t.id))}
            for c in sorted(codes):
                k = tasks.fe_key(exp[c]["fe"], exp[c]["feEmail"]) if exp[c]["fe"] else None
                if k is None or k in have:
                    continue
                rec = next((r for y in tks if y.takes(exp[c]) for r in y.recs if r.role == "FE" and tasks.fe_key(r.name, r.fe_mail) == k), None)
                if rec is not None and _key(rec.email) not in mails:
                    _clone(db, rec, t.id)
                    have.add(k)
                    mails.add(_key(rec.email))
            db.flush()
            sv._frt_on(db, t, admin, t.priority)
            got = set(db.scalars(select(TicketTaskGp.gp_code).where(TicketTaskGp.ticket_id == t.id)))
            if not codes <= got:  # never leave a GP off both tickets
                raise sv.TicketError(409, f"GP {', '.join(sorted(codes - got))} could not be added to {t.code} – reload and try again")
            for i, unit, snap in ms:
                old = by.get(i["ticketId"]) if i["ticketId"] else None
                log("MOVED" if old else "ADDED", i, old.t.id if old else None, t.id, unit, snap)
                notes.setdefault(t.id, []).append(f"GP {i['gpCode']} " + (f"moved here from {old.t.code}" if old else "added") + f" (planned {i['newDate']})")
                if old:
                    notes.setdefault(old.t.id, []).append(f"GP {i['gpCode']} moved to {t.code} (planned {i['oldDate']} → {i['newDate']})")
        for tid, lines in notes.items():
            t = db.get(Ticket, tid)
            t.updated_at = sv.now()
            sv._event(db, t, admin, "TASK", None, None, f"Plan change approved: {'; '.join(lines)}")
            people = set(db.scalars(select(TicketRecipient.user_id).where(TicketRecipient.ticket_id == tid, TicketRecipient.user_id.is_not(None), TicketRecipient.role.in_(("AM", "FE")))))
            sv._notify(db, people, t, "ASSIGNED", f"Plan changed on {t.code}", "; ".join(lines))
        db.commit()
    except BaseException:
        db.rollback()
        for tid in folders:
            shutil.rmtree(get_settings().ticket_dir / str(tid), ignore_errors=True)
        raise
    return {"applied": done, "skipped": len(want) - done}


def totals(db: Session, ticket_id: int) -> dict[str, int] | None:
    """Original + added − moved − cancelled = GPs of a ticket with approved plan changes (None = none)."""
    rows = list(db.scalars(select(TicketPlanChange).where((TicketPlanChange.from_ticket_id == ticket_id) | (TicketPlanChange.to_ticket_id == ticket_id))))
    rows = [c for c in rows if c.from_ticket_id != c.to_ticket_id]
    if not rows:
        return None
    added = sum(1 for c in rows if c.to_ticket_id == ticket_id)
    moved = sum(1 for c in rows if c.from_ticket_id == ticket_id and c.action == "MOVED")
    cancelled = sum(1 for c in rows if c.from_ticket_id == ticket_id and c.action == "CANCELLED")
    now = db.scalar(select(func.count()).select_from(TicketTaskGp).where(TicketTaskGp.ticket_id == ticket_id, TicketTaskGp.kind != "ADDED")) or 0
    return {"original": now - added + moved + cancelled, "added": added, "moved": moved, "cancelled": cancelled, "now": now}
