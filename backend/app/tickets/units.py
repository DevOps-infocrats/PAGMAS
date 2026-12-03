"""Ticket hierarchy: AM ticket -> FE tickets -> FRT (GP-wise) tickets.

The AM ticket is the existing GP-wise task ticket (tickets row, TKT-000123) and keeps its own status, rules and
history unchanged. Under it:

  FE ticket   TKT-000123-FE-01            one per Field Engineer on the ticket (ticket_recipients role FE)
  FRT ticket  TKT-000123-FE-01-FRT-001    one per GP row with an FRT team (ticket_task_gps.frt_code), under the FE
              TKT-000123-FRT-001          ticket of the GP's FE – or directly under the AM ticket (GP without an FE ticket)

  SME ticket  TKT-000123-SME-01            one per SME on the ticket, COH ticket TKT-000123-COH-01 one per COH – only
                                          for tickets generated from settings.ticket_sme_coh_from on (older tickets
                                          keep exactly what they have). Person = fe_name / fe_email of the row.

IDs are built on the backend from the parent's ID and a running number per parent, under a lock on the AM ticket
row; the unique constraints (code, ticket + level + key, task_gp_id) make a duplicate impossible. An ID never
changes – a GP reassigned to another FE keeps its FRT ID, only the parent link moves (history: MOVED).

Every unit has its own status and history; NO status is ever copied up or down:

  FRT ticket  follows ITS GP's FE step (decided with the business): the FRT's Daily Achievement waiting for the FE =
              Pending FE Verification; returned by the FE = In Progress (reopened if it was closed); verified by the
              FE = Closed. A GP the FE (or the AM) reported itself and sent on to the AM (FRT without a login) is
              Closed the same way. Nothing else reopens a closed FRT ticket.
  FE ticket   In Progress once the FE works on the ticket (their own Daily Achievement / verification / review
              step). Closed only by the ticket's Area Manager (close_fe) – once the AM has reviewed the FE's GPs, or
              with a written reason. Closing it never closes the AM ticket or the FRT tickets.
  SME / COH   Open until they act; In Progress once they reviewed a GP; Closed when every GP of the ticket has passed
              them, or the AM ticket is closed and nothing waits for them. Reopened when a GP comes (back) to them.
  AM ticket   unchanged (Admin closes it, app.tickets.service.close); closing it changes no FE / FRT ticket.

Units are kept in step by a Session hook: every commit that touched a ticket (a GP, a progress line, a review step,
a recipient …) re-checks that ticket's units in the same transaction. A failure in the hook is logged and never
blocks the existing workflow.
"""

from __future__ import annotations

import datetime as dt
import logging
from itertools import chain
from typing import Any

from sqlalchemy import event, func, select, update
from sqlalchemy.orm import Session

from ..models import (
    NdEvent,
    Ticket,
    TicketEvent,
    TicketGpReview,
    TicketPlanChange,
    TicketProgress,
    TicketProgressLine,
    TicketRecipient,
    TicketTask,
    TicketTaskGp,
    TicketUnit,
    TicketUnitEvent,
)

log = logging.getLogger(__name__)

LEVELS = ("AM", "FE", "FRT", "SME", "COH")
REVIEWERS = ("SME", "COH")
WAITS = {"SME": ("AM_APPROVED", "COH_RETURNED"), "COH": ("SME_FORWARDED", "LETTER_SUBMITTED")}  # GP stages waiting for them
STATUSES = ("OPEN", "IN_PROGRESS", "PENDING_REVIEW", "CLOSED")
STATUS_LABEL = {"OPEN": "Open", "IN_PROGRESS": "In Progress", "PENDING_REVIEW": "Pending FE Verification", "CLOSED": "Closed"}
MIN_FORCE_REMARK = 10


class UnitError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def iso(v: dt.datetime | None) -> str | None:
    if v is None:
        return None
    return (v if v.tzinfo else v.replace(tzinfo=dt.UTC)).isoformat()


# ---------------------------------------------------------------- keys and IDs


def fe_unit_key(name: Any, mail: Any) -> str:
    from .task import fe_key

    n, m = fe_key(name, mail)
    return f"fe:{n}|{m}"[:420]


def gp_unit_key(task_gp_id: int) -> str:
    return f"gp:{task_gp_id}"


def fe_code(ticket_code: str, seq: int) -> str:
    return f"{ticket_code}-FE-{seq:02d}"


def frt_code_of(parent_code: str, seq: int) -> str:
    return f"{parent_code}-FRT-{seq:03d}"


# ---------------------------------------------------------------- keeping the units in step


def _actor(db: Session) -> tuple[int | None, str]:
    a = db.info.get("actor")
    return (a[0], a[1]) if a else (None, "System")


def _log(db: Session, u: TicketUnit, action: str, frm: str | None, to: str | None, note: str | None = None, actor: tuple[int | None, str] | None = None, at: dt.datetime | None = None) -> None:
    aid, aname = actor or _actor(db)
    db.add(TicketUnitEvent(unit_id=u.id, at=at or now(), actor_id=aid, actor_name=aname, action=action, from_status=frm, to_status=to, note=note))


def _set_status(db: Session, u: TicketUnit, to: str, action: str, note: str | None = None, actor: tuple[int | None, str] | None = None) -> None:
    frm = u.status
    if frm == to:
        return
    at = now()
    u.status, u.updated_at = to, at
    if to == "CLOSED":
        aid, aname = actor or _actor(db)
        u.closed_at, u.closed_by_id, u.closed_by_name = at, aid, aname
    elif frm == "CLOSED":
        u.closed_at = u.closed_by_id = u.closed_by_name = None
    if to != "OPEN" and u.started_at is None:
        u.started_at = at
    _log(db, u, action, frm, to, note, actor)


def frt_status(g: TicketTaskGp, current: str, active: bool) -> tuple[str, str, str | None]:
    """(status, history action, note) of the FRT ticket of GP `g` – see the module docstring."""
    from .review import AM_REVIEWED, stage_of

    if g.frt_stage == "FE_VERIFIED":
        return "CLOSED", "CLOSED", "Verified by the FE"
    if g.frt_stage == "PENDING_FE":
        return "PENDING_REVIEW", "SUBMITTED", "Daily Achievement submitted – waiting for the FE to verify"
    if g.frt_stage == "RETURNED_FRT":
        return "IN_PROGRESS", ("REOPENED" if current == "CLOSED" else "RETURNED"), "Returned to the FRT by the FE"
    # no FRT step on the GP: the FE (or the AM) reported it – it passed the FE once it is with the AM or beyond
    if stage_of(g) == "PENDING_AM" or g.review in AM_REVIEWED or g.review == "SME_RETURNED":
        return "CLOSED", "CLOSED", "Reported by the FE / AM and sent to the Area Manager"
    if current == "CLOSED":
        return "CLOSED", "CLOSED", None  # only the FRT step (returned by the FE) reopens a closed FRT ticket
    if active or current == "IN_PROGRESS":
        return "IN_PROGRESS", "STARTED", "Work started on the GP"
    return "OPEN", "CREATED", None


def sync(db: Session, ticket_id: int) -> None:
    """Create the missing FE / FRT tickets of one AM ticket, re-link moved GPs and bring every FRT / FE status in line
    with what happened on the ticket. Idempotent; only units are written."""
    from .task import FeScope, frt_norm

    t = db.get(Ticket, ticket_id)
    if t is None or not t.code or db.get(TicketTask, ticket_id) is None:
        return  # a normal ticket (no GP-wise task) has no hierarchy
    # one writer per AM ticket at a time: the running numbers are taken under this lock (PostgreSQL; SQLite writes
    # one transaction at a time anyway)
    db.execute(select(Ticket.id).where(Ticket.id == ticket_id).with_for_update())
    units = list(db.scalars(select(TicketUnit).where(TicketUnit.ticket_id == ticket_id)))
    by_key = {(u.level, u.unit_key): u for u in units}
    # FRT ticket IDs of GPs taken off by a plan change are never used again
    codes = {u.code for u in units} | set(db.scalars(select(TicketPlanChange.unit_code).where(TicketPlanChange.from_ticket_id == ticket_id, TicketPlanChange.unit_code.is_not(None))))

    def next_id(level: str, parent_id: int | None, prefix: str) -> tuple[int, str]:
        """The next running number under this parent whose ID is still free (a GP moved to another FE keeps its ID,
        so the number after the highest one is taken, skipping any ID that already exists)."""
        seq = max((u.seq for u in units if u.level == level and (level == "FE" or u.parent_id == parent_id)), default=0) + 1
        while (code := (fe_code(prefix, seq) if level == "FE" else frt_code_of(prefix, seq))) in codes:
            seq += 1
        return seq, code

    def add(u: TicketUnit, note: str) -> TicketUnit:
        db.add(u)
        db.flush()
        units.append(u)
        codes.add(u.code)
        by_key[(u.level, u.unit_key)] = u
        _log(db, u, "CREATED", None, u.status, note)
        return u

    # FE tickets: every Field Engineer the AM ticket went to
    fes = list(db.scalars(select(TicketRecipient).where(TicketRecipient.ticket_id == ticket_id, TicketRecipient.role == "FE").order_by(TicketRecipient.id)))
    fe_unit_of: dict[str, TicketUnit] = {}
    for r in fes:
        key = fe_unit_key(r.name, r.fe_mail)
        u = by_key.get(("FE", key))
        if u is None:
            seq, code = next_id("FE", None, t.code)
            u = add(TicketUnit(ticket_id=ticket_id, level="FE", parent_id=None, seq=seq, code=code, unit_key=key, recipient_id=r.id,
                               fe_name=r.name, fe_email=r.fe_mail, status="OPEN", created_at=now(), updated_at=now()), f"FE ticket of {r.name} under {t.code}")
        fe_unit_of[key] = u

    # FRT tickets: every GP row with an FRT team, under its FE's ticket
    gps = list(db.scalars(select(TicketTaskGp).where(TicketTaskGp.ticket_id == ticket_id).order_by(TicketTaskGp.sort, TicketTaskGp.id)))
    worked = set(db.scalars(select(TicketProgressLine.task_gp_id).join(TicketProgress, TicketProgress.id == TicketProgressLine.progress_id).where(TicketProgress.ticket_id == ticket_id)))
    for g in gps:
        code = frt_norm(g.frt_code)
        if not code:
            continue
        parent = next((fu for key, fu in fe_unit_of.items() if fu.fe_name is not None and FeScope(fu.fe_name, fu.fe_email).owns(g)), None)
        pid = parent.id if parent is not None else None
        u = by_key.get(("FRT", gp_unit_key(g.id)))
        if u is None:
            seq, uid_code = next_id("FRT", pid, parent.code if parent is not None else t.code)
            u = add(TicketUnit(ticket_id=ticket_id, level="FRT", parent_id=pid, seq=seq, code=uid_code,
                               unit_key=gp_unit_key(g.id), task_gp_id=g.id, frt_code=code, fe_name=g.fe_name, fe_email=g.fe_email, status="OPEN",
                               created_at=now(), updated_at=now()), f"FRT ticket of GP {g.gp_code} (FRT {code})")
        elif u.parent_id != pid:
            old = next((x.code for x in units if x.id == u.parent_id), t.code)
            u.parent_id, u.fe_name, u.fe_email, u.updated_at = pid, g.fe_name, g.fe_email, now()
            _log(db, u, "MOVED", u.status, u.status, f"GP moved from {old} to {parent.code if parent is not None else t.code} (the ticket ID stays {u.code})")
        status, action, note = frt_status(g, u.status, g.id in worked or g.gp_category is not None or g.review is not None)
        if status != u.status:
            _set_status(db, u, status, action, note)

    # FE tickets: In Progress once the FE themselves worked on the ticket (never because of an FRT ticket)
    acted: set[int] = set()
    for q in (
        select(TicketProgress.submitted_by_id).where(TicketProgress.ticket_id == ticket_id),
        select(TicketGpReview.actor_id).where(TicketGpReview.ticket_id == ticket_id),
        select(NdEvent.actor_id).where(NdEvent.ticket_id == ticket_id),
        select(TicketEvent.actor_id).where(TicketEvent.ticket_id == ticket_id, TicketEvent.action == "STARTED"),
    ):
        acted |= {x for x in db.scalars(q) if x is not None}
    by_id = {r.id: r for r in fes}
    for u in units:
        if u.level != "FE" or u.status != "OPEN":
            continue
        r = by_id.get(u.recipient_id) if u.recipient_id else None
        if r is not None and r.user_id is not None and r.user_id in acted:
            _set_status(db, u, "IN_PROGRESS", "STARTED", f"{r.name} started working on the ticket", actor=(r.user_id, r.name))

    # SME / COH tickets: every SME / COH the AM ticket went to (tickets generated since the feature)
    if not has_reviewer_tickets(t):
        return
    recs = list(db.scalars(select(TicketRecipient).where(TicketRecipient.ticket_id == ticket_id, TicketRecipient.role.in_(REVIEWERS)).order_by(TicketRecipient.id)))
    mine = reviewer_gps(db, ticket_id, recs, gps)
    for r in recs:
        key = f"{r.role.lower()}:{(r.email or '').strip().lower() or r.id}"[:420]
        u = by_key.get((r.role, key))
        if u is None:
            seq = max((x.seq for x in units if x.level == r.role), default=0) + 1
            u = add(TicketUnit(ticket_id=ticket_id, level=r.role, parent_id=None, seq=seq, code=f"{t.code}-{r.role}-{seq:02d}", unit_key=key, recipient_id=r.id,
                               fe_name=r.name, fe_email=r.email, status="OPEN", created_at=now(), updated_at=now()), f"{r.role} ticket of {r.name} under {t.code}")
        status, action, note = reviewer_status(r.role, u.status, r.user_id is not None and r.user_id in acted, mine[r.id], gps, t.status == "CLOSED")
        if status != u.status:
            _set_status(db, u, status, action, note)


def reviewer_gps(db: Session, ticket_id: int, recs: list[TicketRecipient], gps: list[TicketTaskGp]) -> dict[int, list[TicketTaskGp]]:
    """SME / COH recipient id -> the GPs handed to them now (the rule of task.reviewer_view, per recipient)."""
    from ..models import TicketGpForward
    from .task import HANDED_BY, STAGES_FROM

    out: dict[int, list[TicketTaskGp]] = {r.id: [] for r in recs}
    for role in {r.role for r in recs}:
        latest = dict(db.execute(select(TicketGpReview.task_gp_id, func.max(TicketGpReview.id)).where(TicketGpReview.ticket_id == ticket_id, TicketGpReview.action == HANDED_BY[role]).group_by(TicketGpReview.task_gp_id)).all())
        to: dict[int, set[int]] = {}
        for rid, rec in db.execute(select(TicketGpForward.review_id, TicketGpForward.recipient_id).where(TicketGpForward.ticket_id == ticket_id, TicketGpForward.role == role)):
            to.setdefault(rid, set()).add(rec)
        for g in gps:
            if g.id in latest and g.review in STAGES_FROM[role]:
                sent = to.get(latest[g.id])
                for r in recs:
                    if r.role == role and (sent is None or r.id in sent):
                        out[r.id].append(g)
    return out


def reviewer_status(role: str, current: str, acted: bool, mine: list[TicketTaskGp], gps: list[TicketTaskGp], am_closed: bool) -> tuple[str, str, str | None]:
    """(status, history action, note) of an SME / COH ticket – see the module docstring."""
    waiting = [g for g in mine if g.review in WAITS[role]]
    ids = {g.id for g in mine if g.review != f"{role}_RETURNED"}  # sent back by them: it can come again
    passed = bool(mine) and all(g.id in ids or g.review == "ND_APPROVED" or g.base_achieved >= g.target for g in gps)
    if not waiting and (am_closed or passed):
        return "CLOSED", "CLOSED", "Every GP has passed" if passed else "AM ticket closed – nothing waits here"
    if acted:
        return "IN_PROGRESS", ("REOPENED" if current == "CLOSED" else "STARTED"), "GPs to review" if waiting else None
    return "OPEN", ("REOPENED" if current == "CLOSED" else "CREATED"), None


def has_reviewer_tickets(t: Ticket) -> bool:
    from ..config import get_settings

    return _local_day(t.created_at) >= get_settings().ticket_sme_coh_from


def _local_day(v: dt.datetime) -> dt.date:
    from .monitor import _local_date

    return _local_date(v)


def backfill(db: Session) -> int:
    """Start-up: the FE / FRT tickets of every live GP-wise task ticket (new rows only). Returns the tickets checked."""
    ids = list(db.scalars(select(TicketTask.ticket_id).join(Ticket, Ticket.id == TicketTask.ticket_id).where(Ticket.deleted_at.is_(None)).order_by(TicketTask.ticket_id)))
    for tid in ids:
        try:
            sync(db, tid)
            db.commit()
        except Exception:  # never block the start-up of the API
            db.rollback()
            log.exception("ticket hierarchy: backfill of ticket %s failed", tid)
    return len(ids)


@event.listens_for(Session, "after_flush")
def _mark_tickets(session: Session, _ctx: Any) -> None:
    if session.info.get("units_syncing"):
        return
    ids = session.info.setdefault("unit_tickets", set())
    for obj in chain(session.new, session.dirty):
        if isinstance(obj, (TicketUnit, TicketUnitEvent)):
            continue
        tid = obj.id if isinstance(obj, Ticket) else getattr(obj, "ticket_id", None)
        if isinstance(tid, int):
            ids.add(tid)


@event.listens_for(Session, "before_commit")
def _sync_tickets(session: Session) -> None:
    if session.info.get("units_syncing"):
        return
    session.flush()  # the last changes of the transaction mark their tickets (after_flush)
    ids = session.info.pop("unit_tickets", None)
    if not ids:
        return
    from ..db import is_postgres

    session.info["units_syncing"] = True
    try:
        for tid in sorted(ids):
            # PostgreSQL: in a savepoint, so a failing sync is undone alone and the transaction (the user's action)
            # still commits; SQLite (tests / local fallback) runs it directly
            sp = session.begin_nested() if is_postgres() else None
            try:
                sync(session, tid)
                session.flush()
                if sp is not None:
                    sp.commit()
            except Exception:  # the hierarchy must never block the existing workflow
                if sp is not None and sp.is_active:
                    sp.rollback()
                log.exception("ticket hierarchy: sync of ticket %s failed", tid)
    finally:
        session.info.pop("units_syncing", None)


@event.listens_for(Session, "after_rollback")
def _forget(session: Session) -> None:
    session.info.pop("unit_tickets", None)


# ---------------------------------------------------------------- who may see / act


def _visible_units(db: Session, t: Ticket, user: Any, units: list[TicketUnit]) -> list[TicketUnit]:
    """The units of this AM ticket the user may see: the whole tree for an admin of the ticket, its Area Manager and
    anybody who sees the whole ticket; an FE their FE ticket and its FRT tickets; an FRT team their FRT tickets; an SME
    / COH the FRT tickets of the GPs handed to them."""
    from .service import admin_of
    from .task import FeScope, FrtScope, ReviewerView, view_of

    if admin_of(db, t, user):
        return units
    scope = view_of(db, t, user)
    if scope is None:
        return units
    gp_ids = {u.task_gp_id for u in units if u.task_gp_id}
    gps = {g.id: g for g in db.scalars(select(TicketTaskGp).where(TicketTaskGp.id.in_(gp_ids)))} if gp_ids else {}
    if isinstance(scope, FeScope):
        mine = {u.id for u in units if u.level == "FE" and u.unit_key == fe_unit_key(scope.name, scope.mail)}
        return [u for u in units if u.id in mine or (u.level == "FRT" and (u.parent_id in mine or scope.owns(gps.get(u.task_gp_id))))]
    if isinstance(scope, (FrtScope, ReviewerView)):
        own = set(db.scalars(select(TicketRecipient.id).where(TicketRecipient.ticket_id == t.id, TicketRecipient.user_id == user.id, TicketRecipient.role.in_(REVIEWERS)))) if isinstance(scope, ReviewerView) else set()
        return [u for u in units if (u.level == "FRT" and scope.owns(gps.get(u.task_gp_id))) or (u.level in REVIEWERS and u.recipient_id in own)]
    return []


def is_area_manager(db: Session, t: Ticket, user: Any) -> bool:
    """The ticket's Area Manager: the assigned user, or the AM recipient allowed to work on it."""
    if t.assignee_id == user.id:
        return True
    return db.scalar(select(TicketRecipient.id).where(TicketRecipient.ticket_id == t.id, TicketRecipient.user_id == user.id, TicketRecipient.role == "AM", TicketRecipient.can_work.is_(True)).limit(1)) is not None


def _fe_gps(db: Session, u: TicketUnit) -> list[TicketTaskGp]:
    from .task import FeScope

    sc = FeScope(u.fe_name or "", u.fe_email)
    return [g for g in db.scalars(select(TicketTaskGp).where(TicketTaskGp.ticket_id == u.ticket_id)) if sc.owns(g)]


def close_fe(db: Session, t: Ticket, unit_id: int, user: Any, remark: str | None, force: bool = False) -> TicketUnit:
    """The Area Manager closes one FE ticket of their AM ticket. Same SOP rule as the Admin's close of the AM ticket:
    every GP of the FE reviewed by the AM (or achieved at assignment), otherwise only with a written reason. Changes
    nothing else – not the AM ticket, not the FRT tickets, not the GPs."""
    from .review import AM_REVIEWED
    from .task import cumulative

    u = db.get(TicketUnit, unit_id)
    if u is None or u.ticket_id != t.id or u.level != "FE":
        raise UnitError(404, "FE ticket not found on this ticket")
    if not is_area_manager(db, t, user):
        raise UnitError(403, "Only the ticket's Area Manager can close an FE ticket")
    if u.status == "CLOSED":
        raise UnitError(409, f"{u.code} is already closed")
    note = " ".join((remark or "").split()) or None
    open_gps = [g for g in _fe_gps(db, u) if g.review not in AM_REVIEWED and cumulative(g) < g.target]
    if open_gps:
        what = f"{len(open_gps)} GP{'s' if len(open_gps) != 1 else ''} of {u.fe_name} {'are' if len(open_gps) != 1 else 'is'} not yet approved by you (the Area Manager)"
        if not force:
            raise UnitError(409, f"{what}. Close after approving them, or close anyway with a written reason.")
        if note is None or len(note) < MIN_FORCE_REMARK:
            raise UnitError(422, f"Write the reason for closing without approving every GP (at least {MIN_FORCE_REMARK} characters)")
        note = f"Closed with {len(open_gps)} GP{'s' if len(open_gps) != 1 else ''} not approved – reason: {note}"
    frm = u.status
    at = now()
    res = db.execute(
        update(TicketUnit).where(TicketUnit.id == u.id, TicketUnit.status != "CLOSED")
        .values(status="CLOSED", updated_at=at, closed_at=at, closed_by_id=user.id, closed_by_name=user.name, close_remark=note, started_at=func.coalesce(TicketUnit.started_at, at))
    )
    if res.rowcount != 1:
        db.rollback()
        raise UnitError(409, f"{u.code} was closed meanwhile – reload")
    _log(db, u, "CLOSED", frm, "CLOSED", note or "Closed by the Area Manager", actor=(user.id, user.name), at=at)
    db.commit()
    db.refresh(u)
    return u


# ---------------------------------------------------------------- JSON


def unit_json(u: TicketUnit, t: Ticket, task: TicketTask | None, parent: TicketUnit | None, g: TicketTaskGp | None) -> dict[str, Any]:
    return {
        "id": u.id, "level": u.level, "code": u.code, "ticketId": t.id, "amCode": t.code, "parentCode": parent.code if parent is not None else t.code,
        "parentId": u.parent_id, "status": u.status, "statusLabel": STATUS_LABEL.get(u.status, u.status),
        "am": task.am_name if task else t.assignee_name, "fe": None if u.level in REVIEWERS else u.fe_name, "frt": u.frt_code,
        "person": u.fe_name if u.level in REVIEWERS else None,
        "gpId": g.id if g is not None else None, "gpCode": g.gp_code if g is not None else None, "gpName": g.gp_name if g is not None else None,
        "block": g.block if g is not None else None, "circle": (g.circle if g is not None else None) or t.circle, "week": task.week_code if task else None,
        "createdAt": iso(u.created_at), "updatedAt": iso(u.updated_at), "startedAt": iso(u.started_at), "closedAt": iso(u.closed_at),
        "closedBy": u.closed_by_name, "closeRemark": u.close_remark,
    }


def am_json(t: Ticket, task: TicketTask | None) -> dict[str, Any]:
    from .service import STATUS_LABEL as TICKET_LABEL

    return {
        "id": t.id, "level": "AM", "code": t.code, "ticketId": t.id, "amCode": t.code, "parentCode": None, "parentId": None,
        "status": t.status, "statusLabel": TICKET_LABEL.get(t.status, t.status), "am": task.am_name if task else t.assignee_name, "fe": None, "frt": None, "person": None,
        "gpId": None, "gpCode": None, "gpName": None, "block": None, "circle": t.circle, "week": task.week_code if task else None,
        "createdAt": iso(t.created_at), "updatedAt": iso(t.updated_at), "startedAt": iso(t.started_at), "closedAt": iso(t.closed_at),
        "closedBy": t.closed_by_name, "closeRemark": None,
    }


def _context(db: Session, ticket_ids: list[int]) -> tuple[dict[int, Ticket], dict[int, TicketTask], list[TicketUnit], dict[int, TicketTaskGp]]:
    tickets = {t.id: t for t in db.scalars(select(Ticket).where(Ticket.id.in_(ticket_ids)))} if ticket_ids else {}
    tasks = {k.ticket_id: k for k in db.scalars(select(TicketTask).where(TicketTask.ticket_id.in_(ticket_ids)))} if ticket_ids else {}
    units = list(db.scalars(select(TicketUnit).where(TicketUnit.ticket_id.in_(ticket_ids)).order_by(TicketUnit.ticket_id, TicketUnit.level, TicketUnit.parent_id, TicketUnit.seq))) if ticket_ids else []
    gp_ids = [u.task_gp_id for u in units if u.task_gp_id]
    gps = {g.id: g for g in db.scalars(select(TicketTaskGp).where(TicketTaskGp.id.in_(gp_ids)))} if gp_ids else {}
    return tickets, tasks, units, gps


def tree(db: Session, t: Ticket, user: Any) -> dict[str, Any]:
    """One AM ticket with the FE tickets under it and the FRT tickets under each FE ticket (what this user may see)."""
    tickets, tasks, units, gps = _context(db, [t.id])
    task = tasks.get(t.id)
    seen = _visible_units(db, t, user, units)
    by_id = {u.id: u for u in units}
    out_fe = []
    for u in (x for x in seen if x.level == "FE"):
        kids = [unit_json(c, t, task, u, gps.get(c.task_gp_id)) for c in seen if c.level == "FRT" and c.parent_id == u.id]
        out_fe.append(unit_json(u, t, task, None, None) | {"frt": kids, "counts": _counts(kids)})
    direct = [unit_json(c, t, task, by_id.get(c.parent_id) if c.parent_id else None, gps.get(c.task_gp_id))
              for c in seen if c.level == "FRT" and (c.parent_id is None or c.parent_id not in {f.id for f in seen if f.level == "FE"})]
    top = am_json(t, task) | {"hasTask": task is not None}
    reviewers = [unit_json(u, t, task, None, None) for u in seen if u.level in REVIEWERS]
    add_targets(db, [top, *out_fe, *direct, *reviewers])
    return {
        "ticket": top,
        "fe": out_fe,
        "frtDirect": direct,
        "reviewers": reviewers,
        "canCloseFe": task is not None and is_area_manager(db, t, user),
    }


def _counts(items: list[dict[str, Any]]) -> dict[str, int]:
    c = {s: 0 for s in STATUSES}
    for x in items:
        c[x["status"]] = c.get(x["status"], 0) + 1
    return c | {"total": len(items)}


def history(db: Session, u: TicketUnit) -> list[dict[str, Any]]:
    return [
        {"at": iso(e.at), "by": e.actor_name, "action": e.action, "from": e.from_status, "to": e.to_status, "note": e.note}
        for e in db.scalars(select(TicketUnitEvent).where(TicketUnitEvent.unit_id == u.id).order_by(TicketUnitEvent.at, TicketUnitEvent.id))
    ]


def detail(db: Session, t: Ticket, unit_id: int, user: Any) -> dict[str, Any]:
    tickets, tasks, units, gps = _context(db, [t.id])
    u = next((x for x in _visible_units(db, t, user, units) if x.id == unit_id), None)
    if u is None:
        raise UnitError(404, "Ticket not found")
    parent = next((x for x in units if x.id == u.parent_id), None)
    out = unit_json(u, t, tasks.get(t.id), parent, gps.get(u.task_gp_id)) | {"history": history(db, u)}
    if u.level == "FE":
        out["frtTickets"] = [unit_json(c, t, tasks.get(t.id), u, gps.get(c.task_gp_id)) for c in units if c.level == "FRT" and c.parent_id == u.id]
        out["canClose"] = u.status != "CLOSED" and is_area_manager(db, t, user)
    if u.level == "FRT" and (g := gps.get(u.task_gp_id)) is not None:
        from .review import stage_label, stage_of

        out["gpStage"] = stage_label(stage_of(g))
    add_targets(db, [out, *out.get("frtTickets", [])])
    return out


def _brief(u: TicketUnit) -> dict[str, Any]:
    return {"id": u.id, "code": u.code, "level": u.level, "status": u.status, "statusLabel": STATUS_LABEL.get(u.status, u.status)}


def my_units(db: Session, user_id: int, ticket_ids) -> dict[int, dict[str, Any]]:
    """The signed-in user's OWN ticket under each AM ticket (shown instead of the AM ticket's ID in their lists and
    header): an FE their FE ticket; an FRT team the FRT tickets of their GPs (how many, how many still open, the IDs).
    Tickets where the user is neither FE nor FRT are not in the result (they keep the AM ticket's ID). Read only."""
    from .task import frt_norm

    ids = list(ticket_ids)
    if not ids:
        return {}
    recs = list(db.scalars(select(TicketRecipient).where(TicketRecipient.ticket_id.in_(ids), TicketRecipient.user_id == user_id, TicketRecipient.role.in_(("FE", "FRT", *REVIEWERS)))))
    if not recs:
        return {}
    out: dict[int, dict[str, Any]] = {}
    fe_rec = {r.id: r for r in recs if r.role == "FE"}
    if fe_rec:
        for u in db.scalars(select(TicketUnit).where(TicketUnit.level == "FE", TicketUnit.recipient_id.in_(list(fe_rec)))):
            out[u.ticket_id] = _brief(u) | {"count": 1, "open": int(u.status != "CLOSED"), "codes": [u.code]}
    frt_of: dict[int, set[str]] = {}
    for r in recs:
        if r.role == "FRT" and r.ticket_id not in out and (c := frt_norm(r.frt_code)):
            frt_of.setdefault(r.ticket_id, set()).add(c)
    if frt_of:
        rows = db.scalars(select(TicketUnit).where(TicketUnit.level == "FRT", TicketUnit.ticket_id.in_(list(frt_of))).order_by(TicketUnit.code))
        mine: dict[int, list[TicketUnit]] = {}
        for u in rows:
            if u.frt_code in frt_of.get(u.ticket_id, set()):
                mine.setdefault(u.ticket_id, []).append(u)
        for tid, us in mine.items():
            first = next((u for u in us if u.status != "CLOSED"), us[0])
            out[tid] = _brief(first) | {"count": len(us), "open": sum(1 for u in us if u.status != "CLOSED"), "codes": [u.code for u in us], "gpIds": [u.task_gp_id for u in us]}
    rev = {r.id: r for r in recs if r.role in REVIEWERS and r.ticket_id not in out}
    if rev:
        for u in db.scalars(select(TicketUnit).where(TicketUnit.level.in_(REVIEWERS), TicketUnit.recipient_id.in_(list(rev))).order_by(TicketUnit.level.desc())):
            out.setdefault(u.ticket_id, _brief(u) | {"count": 1, "open": int(u.status != "CLOSED"), "codes": [u.code]})
    if out:  # target GPs: an FE ticket = the FE's GPs; FRT tickets = their GPs (one each)
        _am_t, fe_t, _fe_of, gps_of = _targets(db, list(out))
        gp_t = {g.id: g.target for gs in gps_of.values() for g in gs}
        for x in out.values():
            if x["level"] in REVIEWERS:
                continue  # no target of their own – the GPs handed to them
            x["targetGps"] = fe_t.get(x["id"]) if x["level"] == "FE" else sum(gp_t.get(i, 0) for i in x.pop("gpIds", []))
    return out


def gp_units(db: Session, t: Ticket, user: Any) -> dict[int, dict[str, Any]]:
    """GP row id -> its FRT ticket (ID and status), only those this user may see (the GP tables of the ticket)."""
    us = list(db.scalars(select(TicketUnit).where(TicketUnit.ticket_id == t.id, TicketUnit.level == "FRT")))
    if not us:
        return {}
    return {u.task_gp_id: _brief(u) for u in _visible_units(db, t, user, us) if u.task_gp_id}


# ---------------------------------------------------------------- ticket IDs and target GPs of each level

# Excel columns added at the END of every GP-wise sheet (existing columns keep their place)
HIER_COLS: list[tuple[str, int]] = [("AM Ticket ID", 14), ("AM target (GPs)", 10), ("FE Ticket ID", 19), ("FE target (GPs)", 10), ("FRT Ticket ID", 26), ("FRT target (GPs)", 10)]
HIER_NOTE = "AM ticket = one per Area Manager (target = all its GPs) · FE ticket = one per Field Engineer under it (target = that FE's GPs) · FRT ticket = one per GP of an FRT team (target = that GP)"


def _targets(db: Session, ticket_ids) -> tuple[dict[int, int], dict[int, int], dict[int, list[TicketUnit]], dict[int, list[TicketTaskGp]]]:
    """(AM ticket id -> target GPs, FE unit id -> target GPs, AM ticket id -> its FE units, AM ticket id -> its GP rows).
    Target GPs = the sum of the GP rows' weekly targets (1 per GP), never counted twice."""
    from .task import FeScope

    ids = list(ticket_ids)
    if not ids:
        return {}, {}, {}, {}
    gps_of: dict[int, list[TicketTaskGp]] = {}
    for g in db.scalars(select(TicketTaskGp).where(TicketTaskGp.ticket_id.in_(ids))):
        gps_of.setdefault(g.ticket_id, []).append(g)
    fe_of: dict[int, list[TicketUnit]] = {}
    for u in db.scalars(select(TicketUnit).where(TicketUnit.ticket_id.in_(ids), TicketUnit.level == "FE").order_by(TicketUnit.seq)):
        fe_of.setdefault(u.ticket_id, []).append(u)
    am_t = {tid: sum(g.target for g in gs) for tid, gs in gps_of.items()}
    fe_t: dict[int, int] = {}
    for tid, us in fe_of.items():
        for u in us:
            sc = FeScope(u.fe_name or "", u.fe_email)
            fe_t[u.id] = sum(g.target for g in gps_of.get(tid, []) if sc.owns(g))
    return am_t, fe_t, fe_of, gps_of


def add_targets(db: Session, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Adds `targetGps` to AM / FE / FRT rows (unit_json / am_json, nested lists included): AM = all GPs of the
    ticket, FE = the FE's GPs, FRT = its one GP's target."""
    flat: list[dict[str, Any]] = []

    def walk(xs):
        for x in xs:
            flat.append(x)
            if isinstance(x.get("frt"), list):
                walk(x["frt"])

    walk(rows)
    am_t, fe_t, _fe_of, gps_of = _targets(db, {x["ticketId"] for x in flat})
    gp_t = {g.id: g.target for gs in gps_of.values() for g in gs}
    for x in flat:
        x["targetGps"] = am_t.get(x["ticketId"]) if x["level"] == "AM" else fe_t.get(x["id"]) if x["level"] == "FE" else gp_t.get(x.get("gpId")) if x["level"] == "FRT" else None
    return rows


class PersonTickets:
    """The ID of the FE / FRT / SME / COH ticket of one person on one GP – shown next to that person instead of the AM
    ticket's ID. None = the AM ticket itself (the AM, the Corporate Team, or no such ticket). Read only."""

    def __init__(self, db: Session, ticket_ids):
        ids = {i for i in ticket_ids if i}
        self._of: dict[tuple[int, str], list[TicketUnit]] = {}
        self._frt: dict[int, str] = {}
        self._frt_names: set[tuple[int, str, str]] = set()
        if not ids:
            return
        from .task import frt_norm

        for u in db.scalars(select(TicketUnit).where(TicketUnit.ticket_id.in_(ids)).order_by(TicketUnit.id)):
            self._of.setdefault((u.ticket_id, u.level), []).append(u)
            if u.level == "FRT" and u.task_gp_id:
                self._frt[u.task_gp_id] = u.code
        for r in db.scalars(select(TicketRecipient).where(TicketRecipient.ticket_id.in_(ids), TicketRecipient.role == "FRT")):
            if c := frt_norm(r.frt_code):
                self._frt_names.add((r.ticket_id, c, self._key(r.name)))

    @staticmethod
    def _key(name: str | None) -> str:
        return " ".join((name or "").split()).lower()

    def code(self, g: TicketTaskGp | None, role: str | None, name: str | None = None) -> str | None:
        """`name`: the person who did it (else the GP's own FE / every SME or COH of the ticket)."""
        if g is None:
            return None
        if role == "FRT":
            return self._frt.get(g.id)
        if role not in ("FE", *REVIEWERS):
            return None
        us = self._of.get((g.ticket_id, role), [])
        same = [u for u in us if name and self._key(u.fe_name) == self._key(name)]
        if len(same) == 1:
            return same[0].code
        if role == "FE":
            from .task import FeScope

            return next((u.code for u in same or us if FeScope(u.fe_name or "", u.fe_email).owns(g)), None)
        return ", ".join(u.code for u in same or us) or None

    def of_submitter(self, g: TicketTaskGp, name: str | None, am: str | None) -> str | None:
        """The ticket of the person who submitted a daily line of this GP (only the name is stored on the line)."""
        from .task import frt_norm

        k = self._key(name)
        if not k or k == self._key(am):
            return None
        if (g.ticket_id, frt_norm(g.frt_code) or "", k) in self._frt_names:
            return self._frt.get(g.id)
        return next((u.code for u in self._of.get((g.ticket_id, "FE"), []) if self._key(u.fe_name) == k), None)


def gp_tickets(db: Session, gp_ids) -> dict[int, dict[str, Any]]:
    """GP row id -> its AM / FE / FRT ticket IDs and target GPs (the Excel sheets). Read only."""
    from .task import FeScope

    ids = [i for i in set(gp_ids) if i]
    if not ids:
        return {}
    gps = {g.id: g for g in db.scalars(select(TicketTaskGp).where(TicketTaskGp.id.in_(ids)))}
    tids = {g.ticket_id for g in gps.values()}
    am_t, fe_t, fe_of, _gps_of = _targets(db, tids)
    codes = dict(db.execute(select(Ticket.id, Ticket.code).where(Ticket.id.in_(tids))).all())
    frt = {u.task_gp_id: u for u in db.scalars(select(TicketUnit).where(TicketUnit.task_gp_id.in_(ids)))}
    out = {}
    for gid, g in gps.items():
        fe = next((u for u in fe_of.get(g.ticket_id, []) if FeScope(u.fe_name or "", u.fe_email).owns(g)), None)
        fu = frt.get(gid)
        out[gid] = {
            "amCode": codes.get(g.ticket_id), "amTarget": am_t.get(g.ticket_id),
            "feCode": fe.code if fe is not None else None, "feTarget": fe_t.get(fe.id) if fe is not None else None,
            "frtCode": fu.code if fu is not None else None, "frtTarget": g.target if fu is not None else None,
        }
    return out


def hier_values(info: dict[str, Any] | None) -> list[Any]:
    """The six Excel cells of HIER_COLS for one GP ("—" = no such ticket: no FE / no FRT team on the GP)."""
    i = info or {}
    return [i.get("amCode") or "—", i.get("amTarget") if i.get("amTarget") is not None else "", i.get("feCode") or "—",
            i.get("feTarget") if i.get("feTarget") is not None else "", i.get("frtCode") or "—", i.get("frtTarget") if i.get("frtTarget") is not None else ""]


AM_ACTIVE = ("IN_PROGRESS", "PENDING_REVIEW", "CHANGES_REQUESTED")  # AM ticket: work started, not closed
UNIT_ACTIVE = ("IN_PROGRESS", "PENDING_REVIEW")  # FE / FRT ticket: work started, not closed


def in_progress(db: Session, ticket_ids) -> list[dict[str, Any]]:
    """Admin Tickets – "Tickets in Progress": exactly the tickets the KPI card counts – AM tickets In Progress / Pending
    Review / Changes Requested and FE / FRT tickets In Progress / Pending FE Verification – under these AM tickets.
    AM first, then FE, then FRT; latest activity first within a level. Read only."""
    ids = list(ticket_ids)
    if not ids:
        return []
    tickets, tasks, units, gps = _context(db, ids)
    by_id = {u.id: u for u in units}
    rows = [am_json(t, tasks.get(t.id)) for t in tickets.values() if t.status in AM_ACTIVE]
    rows += [unit_json(u, tickets[u.ticket_id], tasks.get(u.ticket_id), by_id.get(u.parent_id) if u.parent_id else None, gps.get(u.task_gp_id))
             for u in units if u.status in UNIT_ACTIVE and u.ticket_id in tickets]
    order = {lv: i for i, lv in enumerate(LEVELS)}
    rows.sort(key=lambda r: r["updatedAt"] or "", reverse=True)
    rows.sort(key=lambda r: order[r["level"]])  # stable: latest first within each level
    return add_targets(db, rows)


def level_counts(db: Session, ticket_ids) -> dict[str, dict[str, int]]:
    """Admin Tickets KPIs: the FE and FRT tickets under these AM tickets, per status (each ticket once). Read only."""
    ids = list(ticket_ids)
    out = {lv: {s: 0 for s in STATUSES} | {"total": 0} for lv in LEVELS if lv != "AM"}
    if not ids:
        return out
    for level, status, n in db.execute(
        select(TicketUnit.level, TicketUnit.status, func.count()).where(TicketUnit.ticket_id.in_(ids)).group_by(TicketUnit.level, TicketUnit.status)
    ):
        if level in out:
            out[level][status] = out[level].get(status, 0) + n
            out[level]["total"] += n
    return out


# ---------------------------------------------------------------- Admin: every ticket of every level


def _match(text: str | None, term: str) -> bool:
    return term in (text or "").lower()


def listing(db: Session, circles: frozenset[str] | None, f: dict[str, Any], page: int = 1, page_size: int = 50) -> dict[str, Any]:
    """Admin: AM, FE and FRT tickets in one list – filters: level, status, search (any ticket ID, AM / FE / FRT / GP),
    am, fe, frt, gp, circle, week, dateFrom / dateTo (the AM ticket's generation day). Counts per level and status
    are of the filtered tickets (each ticket once; parent and child are never added together)."""
    from .service import _local_day_start, in_circles, live

    q = select(Ticket.id).join(TicketTask, TicketTask.ticket_id == Ticket.id).where(live())
    if circles is not None:
        q = q.where(in_circles(circles))
    if f.get("date_from"):
        q = q.where(Ticket.created_at >= _local_day_start(f["date_from"]))
    if f.get("date_to"):
        q = q.where(Ticket.created_at < _local_day_start(f["date_to"] + dt.timedelta(days=1)))
    if f.get("week"):
        q = q.where(TicketTask.week_code == f["week"])
    if f.get("month"):
        from .service import _month_ids

        q = q.where(Ticket.id.in_(_month_ids(db, f["month"])))
    ids = list(db.scalars(q))
    tickets, tasks, units, gps = _context(db, ids)
    by_id = {u.id: u for u in units}
    rows: list[dict[str, Any]] = [am_json(tickets[i], tasks.get(i)) for i in ids if i in tickets]
    for u in units:
        t = tickets.get(u.ticket_id)
        if t is not None:
            rows.append(unit_json(u, t, tasks.get(u.ticket_id), by_id.get(u.parent_id) if u.parent_id else None, gps.get(u.task_gp_id)))
    # children per AM / FE ticket (for the drill-down)
    kids: dict[tuple[str, int], dict[str, int]] = {}
    for u in units:
        if u.level in REVIEWERS:
            continue
        kids.setdefault(("AM", u.ticket_id), {"fe": 0, "frt": 0, "open": 0})[u.level.lower()] += 1
        if u.level == "FRT" and u.parent_id:
            kids.setdefault(("FE", u.parent_id), {"fe": 0, "frt": 0, "open": 0})["frt"] += 1
        if u.status != "CLOSED":
            kids[("AM", u.ticket_id)]["open"] += 1
            if u.level == "FRT" and u.parent_id:
                kids[("FE", u.parent_id)]["open"] += 1
    for r in rows:
        r["children"] = kids.get((r["level"], r["id"]), {"fe": 0, "frt": 0, "open": 0})

    def keep(r: dict[str, Any]) -> bool:
        if (s := (f.get("search") or "").strip().lower()) and not any(_match(r.get(k), s) for k in ("code", "amCode", "parentCode", "am", "fe", "frt", "person", "gpCode", "gpName")):
            return False
        for key, field in (("am", "am"), ("fe", "fe"), ("frt", "frt"), ("circle", "circle")):
            if (v := (f.get(key) or "").strip().lower()) and not _match(r.get(field), v):
                return False
        if (v := (f.get("gp") or "").strip().lower()) and not (_match(r.get("gpCode"), v) or _match(r.get("gpName"), v)):
            return False
        return True

    rows = [r for r in rows if keep(r)]
    counts = {lv: {s: 0 for s in (*STATUSES, "CHANGES_REQUESTED")} | {"total": 0} for lv in LEVELS}
    # a ticket without an Area Manager (sent FE-wise) is listed, but it is not an AM ticket (as on Admin Tickets)
    from .service import no_am_ids

    no_am = no_am_ids(db, ids)
    for r in rows:
        if r["level"] == "AM" and r["ticketId"] in no_am:
            continue
        c = counts[r["level"]]
        c["total"] += 1
        c[r["status"]] = c.get(r["status"], 0) + 1
    if f.get("level") in LEVELS:
        rows = [r for r in rows if r["level"] == f["level"] and not (r["level"] == "AM" and r["ticketId"] in no_am)]
    if f.get("status"):
        rows = [r for r in rows if r["status"] == f["status"]]
    rows.sort(key=lambda r: (-r["ticketId"], r["code"]))  # newest AM ticket first; its ID prefix keeps FE -> FRT under it
    total = len(rows)
    start = (page - 1) * page_size
    return {"items": add_targets(db, rows[start:start + page_size]), "total": total, "page": page, "pageSize": page_size, "counts": counts}
