"""Ticket Management endpoints (any signed-in user; admin-only actions are marked).

Permissions are enforced here and in app.tickets.service, never only in the browser: a user sees and changes only
tickets assigned to them (other IDs answer 404), only admins create and review tickets, and attachments are
streamed only after the same check.
"""

from __future__ import annotations

import datetime as dt
import json
from typing import Annotated, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, Path, Query, Request, UploadFile, status
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..analytics.store import Store, get_store
from ..db import get_db
from ..models import Ticket, TicketAttachment, TicketMonth, TicketProgressFile, TicketRecipient, TicketTask, TicketTaskGp
from ..security.deps import CurrentUser, audit
from ..security.deps import get_current_user as _session_user
from ..security.roles import area_circles, as_ticket_admin, circle_key, require_page
from ..tickets import directory, files, mailer, monitor, period, plan_changes, service, units  # units: also registers the hierarchy Session hook
from ..tickets import task as tasks
from ..tickets.service import PRIORITIES, STATUSES, TicketError, Upload

router = APIRouter(prefix="/tickets", tags=["tickets"], dependencies=[Depends(_session_user)])


# Roles & Access: a role that shows "Admin Tickets" acts as an admin on the ticket endpoints below, only for the
# tickets of the circles of the user's areas (user.circles; app.security.roles.as_ticket_admin). On a ticket of
# another circle the user keeps only their own rights (as a recipient of it, if they are one).
def get_current_user(request: Request, user: CurrentUser = Depends(_session_user), db: Session = Depends(get_db)) -> CurrentUser:
    eff = as_ticket_admin(db, user)
    if eff is not user and eff.circles is not None and "ticket_id" in request.path_params:
        try:
            t = db.get(Ticket, int(request.path_params["ticket_id"]))
        except (TypeError, ValueError):
            return user
        if t is None or not service.ticket_in_circles(db, t, eff.circles):
            return user
    return eff


def _own_circle(user: CurrentUser, circle: str | None) -> None:
    """Admin Tickets of a role: a ticket / preview / directory only for a circle of the user's areas."""
    if user.circles is None:
        return
    if not circle or circle_key(circle) not in user.circles:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Choose a circle of your own areas")


def require_admin(user: CurrentUser = Depends(get_current_user)) -> CurrentUser:
    if not user.is_admin:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Admin role required")
    return user


Scope = Literal["all", "mine"]
INLINE_CSP = "default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'; object-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"


def _fail(exc: TicketError) -> HTTPException:
    return HTTPException(exc.status, exc.message)


def _scope_user(scope: Scope, user: CurrentUser) -> int | None:
    """`all` (every ticket) is for admins only; `mine` = tickets assigned to the signed-in user."""
    if scope == "all":
        if not user.is_admin:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Admin role required")
        return None
    return user.id


class TaskIn(BaseModel):
    """GP-wise weekly task: the reporting week, and – for a ticket without recipients – the Area Manager (Escalation
    Matrix name). With recipients, every selected Area Manager gets their own task ticket."""

    amName: str | None = Field(default=None, min_length=1, max_length=160)
    week: str | None = Field(default=None, pattern=r"^W-\d{1,2}$")
    # whole month ("2026-12") instead of a week: the weekly tickets of every week of the month (app.tickets.period)
    month: str | None = Field(default=None, pattern=r"^20\d{2}-(0[1-9]|1[0-2])$")

    @model_validator(mode="after")
    def _one_period(self) -> TaskIn:
        if (self.week is None) == (self.month is None):
            raise ValueError("Select either a week or a month")
        return self


class RecipientIn(BaseModel):
    role: Literal["CBH", "SME", "COH", "AM", "FE", "OTHER"]  # OTHER = name + e-mail typed by the admin
    name: str = Field(min_length=1, max_length=160)
    email: str = Field(min_length=3, max_length=254)
    # FE only: the Escalation Matrix mapping that decides the FE's GPs (parent Area Manager + FE e-mail of the rows;
    # null = rows without an FE e-mail). `email` is the delivery address (from the matrix or typed by the admin).
    am: str | None = Field(default=None, max_length=160)
    feEmail: str | None = Field(default=None, max_length=200)
    # typed by the admin (the role has nobody, or not this person, in the matrix): SME / COH / CBH work in that role; an
    # Area Manager of a GP-wise task is the acting AM of the circle's GPs without an AM; an FE (`am` = the Area Manager
    # of the ticket they work on) gets that ticket's GPs without an FE
    typed: bool = False
    # Area Manager of the matrix: also take the circle's GPs without an Area Manager (and their FEs) on this ticket
    withNoAm: bool = False


class TicketIn(BaseModel):
    assigneeId: int | None = Field(default=None, ge=1)
    subject: str = Field(min_length=3, max_length=200)
    description: str = Field(min_length=10, max_length=10_000)
    priority: Literal["LOW", "MEDIUM", "HIGH", "CRITICAL"]
    task: TaskIn | None = None
    # Generate Ticket with Circle → CBH / SME / Area Manager (optional; without it the ticket goes to assigneeId only)
    circle: str | None = Field(default=None, min_length=1, max_length=80)
    recipients: list[RecipientIn] = Field(default_factory=list, max_length=60)
    sendEmail: bool = False


class ProgressItem(BaseModel):
    taskGpId: int = Field(ge=1)
    # DONE / PENDING per GP (Daily Achievement); achievedToday 1 / 0 is the older form of the same choice
    status: Literal["DONE", "PENDING"] | None = None
    achievedToday: int | None = Field(default=None, ge=0, le=1)
    # GP classification A–E (tasks.CATEGORIES) – the Daily Achievement dropdown; replaces the GP's previous category
    category: Literal["A", "B", "C", "D", "E"] | None = None
    remark: str | None = Field(default=None, max_length=tasks.MAX_REMARK)
    # corrections of the GP by the FE / Area Manager / FRT (null = unchanged); kept in the GP's history
    gpCode: str | None = Field(default=None, min_length=1, max_length=40)
    gpName: str | None = Field(default=None, max_length=160)
    block: str | None = Field(default=None, max_length=160)


class NewGpIn(BaseModel):
    gpCode: str = Field(min_length=1, max_length=40)
    gpName: str | None = Field(default=None, max_length=160)
    block: str | None = Field(default=None, max_length=160)
    category: Literal["A", "C", "D"] | None = None
    remark: str | None = Field(default=None, max_length=tasks.MAX_REMARK)


class ProgressIn(BaseModel):
    items: list[ProgressItem] = Field(default_factory=list, max_length=2000)
    newGps: list[NewGpIn] = Field(default_factory=list, max_length=tasks.MAX_NEW_GPS)
    note: str | None = Field(default=None, max_length=2000)


class ReviewTo(BaseModel):
    name: str | None = Field(default=None, max_length=160)
    email: str = Field(min_length=3, max_length=254)


class ReviewIn(BaseModel):
    taskGpIds: list[int] = Field(min_length=1, max_length=500)
    # SME_RETURN = SME sends back to the Area Manager · COH_RETURN = COH sends back to the SME (reason = remark)
    action: Literal["AM_APPROVE", "AM_RETURN", "SME_FORWARD", "SME_RETURN", "COH_LETTER", "COH_AMC", "COH_RETURN"]
    remark: str | None = Field(default=None, max_length=1000)
    category: Literal["B", "D"] | None = None
    date: dt.date | None = None
    # AM approve -> the SME, SME forward -> the COH: chosen from the Escalation Matrix or typed (name + e-mail)
    to: list[ReviewTo] = Field(default_factory=list, max_length=10)


def _week_ok(store: Store, week: str) -> None:
    if week not in {w.code for w in store.weeks}:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"Unknown week {week}")


def _month_ok(store: Store, month: str) -> None:
    if month not in {m["id"] for m in period.month_options(store)}:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"No tickets can be generated for {period.label(month)}")


class CloseIn(BaseModel):
    comment: str | None = Field(default=None, max_length=5_000)
    # GP-wise task with GPs the Area Manager has not approved yet: close anyway (comment = the reason, recorded)
    force: bool = False


class ChangesIn(BaseModel):
    comment: str = Field(min_length=5, max_length=5_000)


def _list_filters(
    search: Annotated[str | None, Query(max_length=100)] = None,
    status_: Annotated[Literal[STATUSES] | None, Query(alias="status")] = None,  # type: ignore[valid-type]
    priority: Annotated[Literal[PRIORITIES] | None, Query()] = None,  # type: ignore[valid-type]
    date_from: dt.date | None = None,
    date_to: dt.date | None = None,
    circle: Annotated[str | None, Query(max_length=80)] = None,
    area_manager: Annotated[str | None, Query(alias="areaManager", max_length=160)] = None,
    week: Annotated[str | None, Query(pattern=r"^W-\d{1,2}$")] = None,
    gp: Annotated[str | None, Query(max_length=100)] = None,
    progress_date: Annotated[dt.date | None, Query(alias="progressDate")] = None,
    month: Annotated[str | None, Query(pattern=r"^20\d{2}-(0[1-9]|1[0-2])$")] = None,
) -> dict:
    """The Admin Tickets list filters (same names as GET /tickets) – for its KPIs and GP categories; only those given."""
    if date_from and date_to and date_from > date_to:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The 'from' date is after the 'to' date")
    f = {"search": search, "status": status_, "priority": priority, "date_from": date_from, "date_to": date_to, "circle": circle,
         "area_manager": area_manager, "week": week, "gp": gp, "progress_date": progress_date, "month": month}
    return {k: v for k, v in f.items() if v not in (None, "")}


@router.get("/kpis")
def kpis(scope: Scope = "mine", f: dict = Depends(_list_filters), user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> dict:
    """Tickets per status; with the list filters (Admin Tickets): only the tickets the list shows. Admin Tickets
    (scope=all) also: the people of those tickets – AM, FEs, FRT teams – and how many of them worked (work)."""
    out = service.kpis(db, _scope_user(scope, user), user.circles if scope == "all" else None, f or None)
    if scope == "all":
        ids = service.filtered_ids(db, user.circles, f)
        out["work"] = service.work_totals(db, ids)
        # "Team on these tickets": each person / FRT team once – the same people as the Ticket Report (a new field)
        out["people"] = service.people_totals(db, ids)
        # every AM / FE / FRT team of the Escalation Matrix (of the circle filter, or the user's circles) – a new field
        out["people"]["matrix"] = _matrix_totals(f.get("circle"), user.circles)
        # ticket hierarchy: the FE / FRT tickets under these AM tickets, per status (a new field – nothing above changes)
        out["units"] = units.level_counts(db, ids)
        # tickets without an Area Manager per status: the cards do not count them as AM tickets (a new field)
        out["noAm"] = {}
        for st in service.no_am_ids(db, ids).values():
            out["noAm"][st] = out["noAm"].get(st, 0) + 1
    return out


def _matrix_totals(circle: str | None, circles: frozenset[str] | None) -> dict[str, int] | None:
    """Area Managers, Field Engineers and FRT teams in the active Escalation Matrix – each person / team once, a vacant
    AM post not counted (the Field Team & Escalation summary). For one circle (the filter), the user's circles, or all.
    None when no Escalation Matrix has been uploaded."""
    from ..analytics import escalation
    from ..analytics.store import NoDataError

    try:
        store = get_store()
        s = escalation.summary(store, store.weeks[-1].code)
    except (escalation.NoEscalationData, NoDataError, IndexError):
        return None
    key = lambda v: " ".join(str(v or "").split()).lower()  # noqa: E731
    if circle and circle.strip():
        rows = [x for x in s["states"] if key(x["name"]) == key(circle)]
    elif circles is not None:
        rows = [x for x in s["states"] if key(x["name"]) in circles]
    else:
        rows = [s["total"]]
    return {"am": sum(x["ams"] for x in rows), "fe": sum(x["fes"] for x in rows), "frt": sum(x["frtTeams"] for x in rows)}


@router.get("/gp-categories")
def gp_categories(f: dict = Depends(_list_filters), user: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)) -> dict:
    """Admin Tickets: category-wise (A–E) GPs of the tickets the list shows for these filters (each GP code once);
    no filter = every GP-wise task ticket (the same as /gp-monitor/summary?basis=category)."""
    mf: dict = {"circles": user.circles, "withOwners": True}
    if f:
        mf["ticketIds"] = service.filtered_ids(db, user.circles, f)
    return monitor.summary(db, mf, "category")


@router.get("/working")
def working(f: dict = Depends(_list_filters), user: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)) -> dict:
    """Admin Tickets – "Tickets in Progress": the tickets (of the list filters) someone works on – who, what was done."""
    ids = service.filtered_ids(db, user.circles, f)
    no_am = service.no_am_ids(db, ids)
    # items: the AM tickets someone has worked on, with who / what (as before); tickets: exactly the tickets the
    # "Tickets in Progress" card counts – AM, FE and FRT (ticket hierarchy, app.tickets.units)
    return {"items": service.working_tickets(db, ids), "tickets": [r for r in units.in_progress(db, ids) if r["level"] != "AM" or r["ticketId"] not in no_am]}


# ---------------------------------------------------------------- ticket hierarchy: AM -> FE -> FRT (app.tickets.units)
@router.get("/hierarchy")
def hierarchy(
    level: Annotated[Literal["AM", "FE", "FRT", "SME", "COH"] | None, Query()] = None,
    status_: Annotated[Literal["OPEN", "IN_PROGRESS", "PENDING_REVIEW", "CHANGES_REQUESTED", "CLOSED"] | None, Query(alias="status")] = None,
    search: Annotated[str | None, Query(max_length=100)] = None,
    am: Annotated[str | None, Query(max_length=160)] = None,
    fe: Annotated[str | None, Query(max_length=160)] = None,
    frt: Annotated[str | None, Query(max_length=60)] = None,
    month: Annotated[str | None, Query(pattern=r"^20\d{2}-(0[1-9]|1[0-2])$")] = None,
    gp: Annotated[str | None, Query(max_length=100)] = None,
    circle: Annotated[str | None, Query(max_length=80)] = None,
    week: Annotated[str | None, Query(pattern=r"^W-\d{1,2}$")] = None,
    date_from: Annotated[dt.date | None, Query(alias="dateFrom")] = None,
    date_to: Annotated[dt.date | None, Query(alias="dateTo")] = None,
    page: Annotated[int, Query(ge=1, le=100_000)] = 1,
    page_size: Annotated[int, Query(alias="pageSize", ge=1, le=200)] = 50,
    user: CurrentUser = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict:
    """Admin: every AM, FE and FRT ticket in one list (read only) – search by any ticket ID, filters, counts per level."""
    if date_from and date_to and date_from > date_to:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The 'from' date is after the 'to' date")
    f = {"month": month, "level": level, "status": status_, "search": search, "am": am, "fe": fe, "frt": frt, "gp": gp, "circle": circle, "week": week, "date_from": date_from, "date_to": date_to}
    return units.listing(db, user.circles, f, page, page_size)


@router.get("/{ticket_id}/hierarchy")
def ticket_hierarchy(ticket_id: int, user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> dict:
    """One AM ticket with its FE tickets and their FRT tickets – what this user may see of it."""
    try:
        t = service.visible(db, ticket_id, user)
    except TicketError as exc:
        raise _fail(exc) from None
    return units.tree(db, t, user)


@router.get("/{ticket_id}/units/{unit_id}")
def unit_detail(ticket_id: int, unit_id: int, user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> dict:
    """One FE / FRT ticket: its details, its parent, its FRT tickets (FE) and its own history."""
    try:
        t = service.visible(db, ticket_id, user)
        return units.detail(db, t, unit_id, user)
    except TicketError as exc:
        raise _fail(exc) from None
    except units.UnitError as exc:
        raise HTTPException(exc.status, exc.message) from None


class UnitCloseIn(BaseModel):
    remark: str | None = Field(default=None, max_length=1000)
    force: bool = False  # close although GPs of the FE are not approved yet – the remark (reason) is then required


@router.post("/{ticket_id}/units/{unit_id}/close")
def close_unit(ticket_id: int, unit_id: int, body: UnitCloseIn, request: Request, user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> dict:
    """The ticket's Area Manager closes one FE ticket. Nothing else changes (not the AM ticket, not the FRT tickets)."""
    try:
        t = service.visible(db, ticket_id, user)
        u = units.close_fe(db, t, unit_id, user, body.remark, body.force)
    except TicketError as exc:
        raise _fail(exc) from None
    except units.UnitError as exc:
        raise HTTPException(exc.status, exc.message) from None
    audit(db, "ticket.unit.close", request, user.id, f"{u.code}" + (" (forced)" if body.force else ""))
    return units.detail(db, t, u.id, user)


@router.get("")
def list_tickets(
    scope: Scope = "mine",
    search: Annotated[str | None, Query(max_length=100)] = None,
    status_: Annotated[Literal[STATUSES] | None, Query(alias="status")] = None,  # type: ignore[valid-type]
    priority: Annotated[Literal[PRIORITIES] | None, Query()] = None,  # type: ignore[valid-type]
    date_from: dt.date | None = None,
    date_to: dt.date | None = None,
    circle: Annotated[str | None, Query(max_length=80)] = None,
    area_manager: Annotated[str | None, Query(alias="areaManager", max_length=160)] = None,
    week: Annotated[str | None, Query(pattern=r"^W-\d{1,2}$")] = None,
    gp: Annotated[str | None, Query(max_length=100)] = None,
    progress_date: Annotated[dt.date | None, Query(alias="progressDate")] = None,
    month: Annotated[str | None, Query(pattern=r"^20\d{2}-(0[1-9]|1[0-2])$")] = None,
    page: Annotated[int, Query(ge=1, le=100_000)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    user: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    if date_from and date_to and date_from > date_to:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The 'from' date is after the 'to' date")
    return service.list_tickets(
        db,
        assignee_id=_scope_user(scope, user),
        search=search,
        status=status_,
        priority=priority,
        date_from=date_from,
        date_to=date_to,
        circle=circle,
        area_manager=area_manager,
        week=week,
        gp=gp,
        progress_date=progress_date,
        month=month,
        page=page,
        page_size=page_size,
        circles=user.circles if scope == "all" else None,
    )


@router.get("/my-weeks")
def my_weeks(user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> dict:
    """Weeks of the signed-in user's GP-wise task tickets (User Tickets week filter); declared before /{ticket_id}."""
    return service.my_weeks(db, user.id)


@router.get("/coh-gps")
def coh_gps(user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> dict:
    """COH: the Letter Submitted / AMC Converted GPs of their tickets (KPIs + lists); declared before /{ticket_id}."""
    from ..tickets import coh

    return coh.gp_lists(db, user)


@router.get("/coh-gps.xlsx")
def coh_gps_xlsx(kind: Literal["letter", "amc"], user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> Response:
    """COH: the Letter Submitted / AMC Converted GP list as Excel."""
    from ..tickets import coh

    data = coh.gp_lists(db, user)
    body = coh.workbook(data["letter" if kind == "letter" else "amc"], kind, user.name)
    name = f"{'Letter_Submitted' if kind == 'letter' else 'AMC_Converted'}_GPs_{dt.date.today():%Y%m%d}.xlsx"
    return Response(body, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})


@router.get("/filter-options")
def filter_options(user: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)) -> dict:
    return service.filter_options(db, user.circles)


@router.get("/directory")
def ticket_directory(
    circle: Annotated[str | None, Query(max_length=80)] = None,
    week: Annotated[str | None, Query(pattern=r"^W-\d{1,2}$")] = None,
    user: CurrentUser = Depends(require_admin),
    db: Session = Depends(get_db),
    store: Store = Depends(get_store),
) -> dict:
    """Circles, and for the chosen circle its CBH / SME / Area Managers with e-mails and matching dashboard accounts."""
    wk = week or store.weeks[-1].code
    _week_ok(store, wk)
    if circle:
        _own_circle(user, circle)
    out = directory.directory(db, store, circle, wk)
    if user.circles is not None:  # Admin Tickets of a role: only the circles of their areas
        out["circles"] = [c for c in out.get("circles", []) if circle_key(c.get("name") if isinstance(c, dict) else c) in user.circles]
    return out


@router.get("/assignees", dependencies=[Depends(require_admin)])
def assignees(user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> list[dict]:
    """Active registered users a ticket can be assigned to (not the admin creating it)."""
    return [{"id": u.id, "name": u.name, "email": u.email, "role": u.role} for u in service.active_users(db) if u.id != user.id]


@router.post("", status_code=status.HTTP_201_CREATED)
def create(body: TicketIn, request: Request, background: BackgroundTasks, admin: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)) -> dict:
    _own_circle(admin, body.circle)  # Admin Tickets of a role: only for a circle of their areas
    if body.circle or body.recipients:
        return _generate(body, request, background, admin, db)
    if body.assigneeId is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Select the user or the Circle and recipients of the ticket")
    if body.task is not None and body.task.month:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "A whole month is generated with a Circle and its recipients")
    if body.task is not None and not body.task.amName:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Select the Area Manager of the GP-wise task")
    task = None
    if body.task is not None:
        store = get_store()  # the whole dataset (admins are never limited to areas)
        _week_ok(store, body.task.week)
        task = (store, body.task.amName, body.task.week)
    try:
        t = service.create(db, admin, body.assigneeId, body.subject, body.description, body.priority, task)
    except TicketError as exc:
        raise _fail(exc) from None
    audit(db, "ticket_create", request, admin.id, f"{t.code} -> user {t.assignee_id} ({t.priority})" + (f" · GP task {body.task.amName} {body.task.week}" if body.task else ""))
    return service.summary_json(t) | {"tickets": [service.summary_json(t)], "emailQueued": 0}


def _generate(body: TicketIn, request: Request, background: BackgroundTasks, admin: CurrentUser, db: Session) -> dict:
    """Generate Ticket with Circle + CBH / SME / Area Manager recipients (several tickets for several AMs' tasks)."""
    if not body.circle:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Select the Circle / State")
    store = get_store()  # the whole dataset (admins are never limited to areas)
    month = body.task.month if body.task else None
    if month:
        _month_ok(store, month)
    week = (body.task.week if body.task else None) or store.weeks[-1].code  # whole month: only to check the names
    _week_ok(store, week)
    try:
        made = service.generate(
            db, admin, store, subject=body.subject, description=body.description, priority=body.priority, circle=body.circle,
            items=[r.model_dump() for r in body.recipients], assignee_id=body.assigneeId, week=week, task=body.task is not None, send_email=body.sendEmail, month=month,
        )
    except TicketError as exc:
        raise _fail(exc) from None
    queued: list[int] = []
    if body.sendEmail:
        queued = list(db.scalars(select(TicketRecipient.id).where(TicketRecipient.ticket_id.in_([t.id for t in made]), TicketRecipient.email_status == "PENDING")))
        background.add_task(mailer.deliver, queued)
    for t in made:
        n = db.scalar(select(func.count()).where(TicketRecipient.ticket_id == t.id)) or 0
        audit(db, "ticket_create", request, admin.id, f"{t.code} -> {n} recipients, {t.circle} ({t.priority})" + (f" · GP task {month or week}" if body.task else "") + (" · e-mail" if body.sendEmail else ""))
    first = made[0]
    return service.summary_json(first) | {"tickets": [service.summary_json(t) for t in made], "emailQueued": len(queued)}


@router.get("/task/area-managers")
def task_area_managers(week: Annotated[str, Query(pattern=r"^W-\d{1,2}$")], user: CurrentUser = Depends(require_admin), db: Session = Depends(get_db), store: Store = Depends(get_store)) -> dict:
    """Area Managers (Escalation Matrix) with their GP counts for the week and the dashboard user matching their e-mail."""
    _week_ok(store, week)
    out = tasks.area_managers(db, store, week)
    if user.circles is not None:  # Admin Tickets of a role: the Area Managers with GPs in their circles
        out["areaManagers"] = [a for a in out["areaManagers"] if any(circle_key(c) in user.circles for c in a.get("circles", []))]
    return out


@router.get("/task/preview")
def task_preview(
    am: Annotated[str, Query(min_length=1, max_length=160)],
    week: Annotated[str, Query(pattern=r"^W-\d{1,2}$")],
    circle: Annotated[str | None, Query(max_length=80)] = None,
    withNoAm: bool = False,
    user: CurrentUser = Depends(require_admin),
    store: Store = Depends(get_store),
    db: Session = Depends(get_db),
) -> dict:
    """The GPs a task ticket for this Area Manager would get (only the selected circle's when one is given). am = "No
    Area Manager": the circle's GPs without an AM (an acting AM's ticket); withNoAm: the AM's GPs plus those.
    summary.frts: FRT-wise target, each with the FRT accounts (User Management → FRT code) that join the ticket."""
    _week_ok(store, week)
    _own_circle(user, circle)
    try:
        wp = period.one_week(store, week)  # the sheet's Week column (None: the file's week as always)
        rows = tasks.preview(store, am, week, circle, with_no_am=withNoAm, period=wp)
        # GPs on a whole-month ticket are left out of a weekly ticket
        taken = plan_changes.month_codes(db)
        left_out = sum(1 for r in rows if r["gpCode"] in taken)
        rows = [r for r in rows if r["gpCode"] not in taken]
        summary = tasks.breakdown(store, am, week, circle, rows, with_no_am=withNoAm)
        if wp is not None:  # AMC Conversion counts its own 7-day week – not the same GPs, so nothing to compare
            summary["page"] = None
            summary["week"] |= {"start": wp.week.start.isoformat(), "end": wp.week.end.isoformat()}
    except tasks.TaskError as exc:
        raise HTTPException(exc.status, exc.message) from None
    logins: dict[str, list[str]] = {}
    for u in tasks.frt_users_for(db, {f["code"] for f in summary["frts"]}):
        logins.setdefault(tasks.frt_norm(u.frt_code), []).append(u.name)
    for f in summary["frts"]:
        f["logins"] = logins.get(f["code"], [])
    return {"rows": rows, "dataAsOf": store.data_as_of.isoformat(), "emails": tasks.am_emails(store, am), "summary": summary, "leftOut": left_out}


@router.get("/task/months")
def task_months(user: CurrentUser = Depends(require_admin), store: Store = Depends(get_store)) -> dict:
    """Generate Ticket → Whole month: the months that can be chosen."""
    return {"months": period.month_options(store)}


@router.get("/task/month-preview")
def task_month_preview(
    am: Annotated[str, Query(min_length=1, max_length=160)],
    month: Annotated[str, Query(pattern=r"^20\d{2}-(0[1-9]|1[0-2])$")],
    circle: Annotated[str, Query(min_length=1, max_length=80)],
    withNoAm: bool = False,
    user: CurrentUser = Depends(require_admin),
    store: Store = Depends(get_store),
    db: Session = Depends(get_db),
) -> dict:
    """Whole month: the weekly tickets an Area Manager would get (GPs per week, GPs that already have a ticket)."""
    _own_circle(user, circle)
    _month_ok(store, month)
    try:
        return period.month_preview(db, store, month, am, circle, withNoAm)
    except tasks.TaskError as exc:
        raise HTTPException(exc.status, exc.message) from None


class PlanChangesIn(BaseModel):
    month: str = Field(pattern=r"^20\d{2}-(0[1-9]|1[0-2])$")
    ids: list[str] = Field(min_length=1, max_length=5000)


@router.get("/plan-changes")
def plan_changes_list(user: CurrentUser = Depends(require_admin), store: Store = Depends(get_store), db: Session = Depends(get_db)) -> dict:
    """Whole-month tickets (last month and later): what the latest master data says differently. Read only."""
    this = period.previous(f"{dt.date.today():%Y-%m}")
    out = []
    for m in sorted({m for m in db.scalars(select(TicketMonth.month).distinct()) if m >= this}):
        items = [i for i in plan_changes.diff(db, store, m) if user.circles is None or circle_key(i["circle"]) in user.circles]
        if items:
            out.append({"month": m, "label": period.label(m), "items": items})
    return {"months": out, "dataAsOf": store.data_as_of.isoformat()}


@router.post("/plan-changes")
def plan_changes_apply(body: PlanChangesIn, request: Request, admin: CurrentUser = Depends(require_admin), store: Store = Depends(get_store), db: Session = Depends(get_db)) -> dict:
    """Approve plan changes (ids of the list). A change that is no longer true is skipped."""
    try:
        out = plan_changes.apply(db, store, admin, body.month, body.ids, admin.circles)
    except TicketError as exc:
        raise _fail(exc) from None
    except tasks.TaskError as exc:
        raise HTTPException(exc.status, exc.message) from None
    audit(db, "ticket_plan_changes", request, admin.id, f"{body.month}: {out['applied']} applied, {out['skipped']} no longer true")
    return out


@router.get("/notifications")
def notifications(user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> dict:
    return service.notifications(db, user)


@router.post("/notifications/read")
def notifications_read(user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> dict:
    return {"updated": service.mark_read(db, user)}


@router.get("/attachments/{attachment_id}")
def attachment(attachment_id: int, inline: bool = False, user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> FileResponse:
    a = db.get(TicketAttachment, attachment_id)
    if a is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "File not found")
    try:
        service.visible(db, a.ticket_id, user)  # same rule as the ticket: admin or the assigned user
        path = files.path_of(a.ticket_id, a.stored_name)
    except TicketError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "File not found") from exc
    except files.AttachmentError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "File not found") from None
    if not path.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "The stored file is missing")
    show = inline and a.content_type in files.INLINE_TYPES
    headers = {"Cache-Control": "private, no-store"}
    if show:
        headers["Content-Security-Policy"] = INLINE_CSP
    return FileResponse(path, media_type=a.content_type, filename=a.file_name, content_disposition_type="inline" if show else "attachment", headers=headers)


def _monitor_filters(
    circle: Annotated[str | None, Query(max_length=80)] = None,
    areaManager: Annotated[str | None, Query(max_length=160)] = None,
    fe: Annotated[str | None, Query(max_length=160)] = None,
    block: Annotated[str | None, Query(max_length=160)] = None,
    week: Annotated[str | None, Query(pattern=r"^W-\d{1,2}$")] = None,
    ticket: Annotated[str | None, Query(max_length=20)] = None,
    gpCode: Annotated[str | None, Query(max_length=40)] = None,
    gpName: Annotated[str | None, Query(max_length=160)] = None,
    search: Annotated[str | None, Query(max_length=100)] = None,
    dateFrom: dt.date | None = None,
    dateTo: dt.date | None = None,
) -> dict:
    if dateFrom and dateTo and dateFrom > dateTo:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The 'from' date is after the 'to' date")
    return {"circle": circle, "areaManager": areaManager, "fe": fe, "block": block, "week": week, "ticket": ticket, "gpCode": gpCode, "gpName": gpName, "search": search, "dateFrom": dateFrom, "dateTo": dateTo}


ReportWeek = Annotated[str | None, Query(pattern=r"^W-\d{1,2}$")]
ReportMonth = Annotated[str | None, Query(pattern=r"^20\d{2}-(0[1-9]|1[0-2])$")]
ReportCircle = Annotated[str | None, Query(min_length=1, max_length=80)]


_report_page = require_page("tickets-report")


@router.get("/report")
def ticket_report(week: ReportWeek = None, month: ReportMonth = None, circle: ReportCircle = None, user: CurrentUser = Depends(_report_page), db: Session = Depends(get_db)) -> dict:
    """Ticket Report (read only): tickets generated in a ticket week per role (AM / FE / FRT / SME / COH), the daily
    submissions per person and day of that week, and what was completed in it (app.tickets.report)."""
    from ..tickets import report

    # a non-admin sees only the circles of their areas (User Management; no areas = every circle)
    allowed = area_circles(db, user)
    data = report.build(db, week, circle, allowed, month=month)
    if data.get("cards") is not None and data.get("week"):
        data["cards"]["weekPlanTarget"] = _month_plan_target(month, circle, allowed) if month else _week_plan_target(data["week"]["code"], circle, allowed, data["week"])
    return data


def _month_plan_target(month: str, circle: str | None, allowed: frozenset[str] | None) -> int | None:
    """GPs whose Planned Date falls in the month (the Month target of AMC Conversion)."""
    from ..analytics.store import NoDataError

    key = lambda v: " ".join(str(v or "").split()).lower()  # noqa: E731
    try:
        store = get_store()
    except NoDataError:
        return None
    if store.amc_plan.empty:
        return None
    a, b = period.bounds(month)
    of = store.gps["circle"].reindex(store.amc_plan.index).map(key)
    return sum(1 for d, c in zip(store.amc_plan["planned_date"], of) if isinstance(d, dt.date) and a <= d <= b and (c == key(circle) if circle else allowed is None or c in allowed))


def _week_plan_target(week_code: str, circle: str | None, allowed: frozenset[str] | None, w: dict | None = None) -> int | None:
    """The week's GP target of the AMC plan – GPs whose Planned Date falls in the week (the Week target of AMC
    Conversion → Summary / Weekly Plan vs Execution), for the chosen circle or the circles the user may see.
    None when the master data has no GP-wise plan or not this week."""
    from ..analytics.amc_plan import amc_plan_summary, targets_stamp
    from ..analytics.store import NoDataError

    key = lambda v: " ".join(str(v or "").split()).lower()  # noqa: E731
    try:
        store = get_store()
        ew = period.excel_weeks(store)
        if ew is not None and any(x.code == week_code for x in ew.values()):
            # the tickets' week = the Week column of the sheet
            of = {str(c): key(v) for c, v in store.gps["circle"].reindex(store.amc_plan.index).items()}
            latest = max((x for x in ew.values() if x.code == week_code), key=lambda x: x.start)
            return sum(1 for c, x in ew.items() if x == latest and (of.get(c) == key(circle) if circle else allowed is None or of.get(c) in allowed))
        store.week(week_code)
        s = store.memo(("amc-plan", week_code, None, targets_stamp()), lambda: amc_plan_summary(store, week_code, None))
    except (NoDataError, KeyError, ValueError):
        return None
    if not s.get("hasPlan"):
        return None
    rows = s["rows"]
    if circle:
        rows = [r for r in rows if key(r["name"]) == key(circle)]
    elif allowed is not None:
        rows = [r for r in rows if key(r["name"]) in allowed]
    else:
        return int(s["total"]["weekTarget"])
    return sum(int(r["weekTarget"]) for r in rows)


@router.get("/report.xlsx")
def ticket_report_xlsx(week: ReportWeek = None, month: ReportMonth = None, circle: ReportCircle = None, user: CurrentUser = Depends(_report_page), db: Session = Depends(get_db)) -> Response:
    from ..tickets import report

    # the Excel: the days from the ticket's generation to today (work after the week counts), every GP once, who acts
    data = report.build(db, week, circle, area_circles(db, user), extend=True, with_ids=True, month=month)
    code = (data.get("week") or {}).get("code", "no-week").replace(" ", "-")
    import re

    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", circle).strip("_") if circle else ""
    name = f"Ticket_Report_{code}" + (f"_{safe}" if safe else "") + ".xlsx"
    return Response(report.xlsx(data, report.excel_details(db, data)), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})


@router.get("/gp-monitor/summary")
def gp_monitor_summary(f: dict = Depends(_monitor_filters), basis: Literal["status", "category"] = "status", user: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)) -> dict:
    """Done / Pending and category-wise (A–E) GPs of all GP-wise task tickets (each GP code once) for the filters.
    basis "category": the date filter means the day the category was chosen (as in the category tables)."""
    return monitor.summary(db, f | {"circles": user.circles}, "category" if basis == "category" else None)


@router.get("/gp-monitor")
def gp_monitor(
    f: dict = Depends(_monitor_filters),
    gp_status: Annotated[Literal["DONE", "PENDING"] | None, Query(alias="status")] = None,
    category: Literal["A", "B", "C", "D", "E"] | None = None,
    sort: Annotated[Literal[monitor.SORTS], Query()] = "date",  # type: ignore[valid-type]
    desc: bool = True,
    page: Annotated[int, Query(ge=1, le=100_000)] = 1,
    page_size: Annotated[int, Query(ge=1, le=200)] = 25,
    user: CurrentUser = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict:
    if (gp_status is None) == (category is None):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Choose either a status (Done / Pending) or a category (A–E)")
    return monitor.listing(db, f | {"circles": user.circles}, gp_status, sort, desc, page, page_size, category)


@router.get("/gp-monitor/gps/{gp_code}")
def gp_monitor_detail(gp_code: Annotated[str, Path(min_length=1, max_length=40)], user: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)) -> dict:
    d = monitor.gp_detail(db, gp_code, user.circles)
    if d is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "This GP is not in any GP-wise task ticket")
    return d


@router.get("/progress-files/{file_id}")
def progress_file(file_id: int, inline: bool = False, user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> FileResponse:
    """A proof document of a GP (daily progress) – same permission rule as the ticket (admin or a recipient of it); an
    FE only of their GPs, an SME only of the GPs forwarded to them."""
    f = db.get(TicketProgressFile, file_id)
    if f is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "File not found")
    try:
        t = service.visible(db, f.ticket_id, user)
        scope = tasks.view_of(db, t, user)
        if scope is not None and not scope.owns(db.get(TicketTaskGp, f.task_gp_id)):  # another FE's GP / not forwarded to this SME
            raise TicketError(404, "File not found")
        path = files.path_of(f.ticket_id, f.stored_name)
    except TicketError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "File not found") from exc
    except files.AttachmentError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "File not found") from None
    if not path.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "The stored file is missing")
    show = inline and f.content_type in files.INLINE_TYPES
    headers = {"Cache-Control": "private, no-store"}
    if show:
        headers["Content-Security-Policy"] = INLINE_CSP
    return FileResponse(path, media_type=f.content_type, filename=f.file_name, content_disposition_type="inline" if show else "attachment", headers=headers)


@router.get("/{ticket_id}")
def detail(ticket_id: int, user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> dict:
    try:
        t = service.visible(db, ticket_id, user)
    except TicketError as exc:
        raise _fail(exc) from None
    return service.detail_json(db, t, user)


@router.post("/{ticket_id}/start")
def start(ticket_id: int, request: Request, user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> dict:
    try:
        t = service.start(db, service.visible(db, ticket_id, user), user)
    except TicketError as exc:
        raise _fail(exc) from None
    audit(db, "ticket_start", request, user.id, t.code)
    return service.detail_json(db, t, user)


@router.post("/{ticket_id}/submit")
def submit(
    ticket_id: int,
    request: Request,
    description: Annotated[str, Form(max_length=10_000)] = "",
    attachments: Annotated[list[UploadFile] | None, File()] = None,
    user: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """Sync endpoint (thread pool): files are validated and written without blocking the event loop."""
    try:
        t = service.visible(db, ticket_id, user)
        uploads = [Upload(f.filename, f.content_type, f.file) for f in (attachments or [])]
        t = service.submit(db, t, user, description, uploads)
    except TicketError as exc:
        raise _fail(exc) from None
    audit(db, "ticket_submit", request, user.id, f"{t.code} ({len(uploads)} files)")
    return service.detail_json(db, t, user)


def _store_for(body: ProgressIn) -> Store | None:
    """The master data – only needed to fill in the details of added GPs."""
    return get_store() if body.newGps else None


def _mail_am(db: Session, t, user: CurrentUser, progress_id: int, background: BackgroundTasks) -> None:
    """An FE's daily progress is e-mailed to the Area Manager of the ticket (the dashboard notification is already saved).
    An FRT's goes to their FE first (dashboard notification only) – never e-mailed to the Area Manager."""
    if isinstance(tasks.scope_of(db, t, user), tasks.FeScope):
        background.add_task(mailer.progress_mail, progress_id)


@router.get("/{ticket_id}/review-contacts")
def review_contacts(ticket_id: int, role: Literal["SME", "COH"], user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> dict:
    """SME (Area Manager approval) / COH (SME forward) of the ticket's circle in the Escalation Matrix."""
    from ..tickets import review

    try:
        return review.contacts(db, service.visible(db, ticket_id, user), user, role)
    except TicketError as exc:
        raise _fail(exc) from None
    except review.ReviewError as exc:
        raise HTTPException(exc.status, exc.message) from None


@router.post("/{ticket_id}/review")
def review_gps(ticket_id: int, body: ReviewIn, request: Request, background: BackgroundTasks, user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> dict:
    """Review chain of the GPs: AM approve (to the SME) / return, SME forward to the COH, COH letter submission / AMC
    conversion. The SME / COH chosen in `to` are put on the ticket and e-mailed the GP list."""
    from ..tickets import review

    try:
        t = service.visible(db, ticket_id, user)
        n, ids = review.apply(db, t, user, body.taskGpIds, body.action, body.remark, body.category, body.date, [x.model_dump() for x in body.to])
    except TicketError as exc:
        raise _fail(exc) from None
    except review.ReviewError as exc:
        raise HTTPException(exc.status, exc.message) from None
    if ids:
        background.add_task(mailer.review_mail, ids, body.taskGpIds, body.action, user.name, (body.remark or "").strip() or None)
    notice = review.notice_to(db, t, body.taskGpIds, body.action, user)  # return → FE, letter / AMC → Area Manager
    if notice:
        background.add_task(mailer.review_notice_mail, t.id, body.taskGpIds, body.action, user.name, (body.remark or "").strip() or None, body.date, notice)
    audit(db, "ticket_review", request, user.id, f"{t.code} {body.action} · {n} GPs" + (f" · e-mail to {len(ids)}" if ids else ""))
    db.refresh(t)
    return service.detail_json(db, t, user)


@router.post("/{ticket_id}/review-form")
def review_gps_form(
    ticket_id: int,
    request: Request,
    payload: Annotated[str, Form(max_length=200_000)],
    background: BackgroundTasks,
    proofs: Annotated[list[UploadFile] | None, File()] = None,
    user: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """A review step with the reviewer's proof documents: `payload` = the JSON of /review; `proofs` = the AM's
    verification proof (AM_APPROVE) / the SME's review proof (SME_FORWARD), attached to every selected GP of the step.
    Sync endpoint (thread pool): files are validated and written without blocking."""
    from ..tickets import review

    try:
        body = ReviewIn.model_validate_json(payload)
    except ValueError:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The review step could not be read") from None
    uploads = [Upload(f.filename, f.content_type, f.file) for f in (proofs or []) if f.filename]
    try:
        t = service.visible(db, ticket_id, user)
        n, ids = review.apply(db, t, user, body.taskGpIds, body.action, body.remark, body.category, body.date, [x.model_dump() for x in body.to], uploads)
    except TicketError as exc:
        raise _fail(exc) from None
    except review.ReviewError as exc:
        raise HTTPException(exc.status, exc.message) from None
    if ids:
        background.add_task(mailer.review_mail, ids, body.taskGpIds, body.action, user.name, (body.remark or "").strip() or None)
    notice = review.notice_to(db, t, body.taskGpIds, body.action, user)
    if notice:
        background.add_task(mailer.review_notice_mail, t.id, body.taskGpIds, body.action, user.name, (body.remark or "").strip() or None, body.date, notice)
    audit(db, "ticket_review", request, user.id, f"{t.code} {body.action} · {n} GPs · {len(uploads)} proof files" + (f" · e-mail to {len(ids)}" if ids else ""))
    db.refresh(t)
    return service.detail_json(db, t, user)


class CohCloseIn(BaseModel):
    comment: str | None = Field(default=None, max_length=5_000)


@router.post("/{ticket_id}/coh-close")
def coh_close(ticket_id: int, body: CohCloseIn, request: Request, user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> dict:
    """COH of a GP-wise task: close the ticket once every GP is finished (letter / AMC / Non-Doable / achieved)."""
    from ..tickets import coh

    try:
        t = coh.close(db, service.visible(db, ticket_id, user), user, body.comment)
    except TicketError as exc:
        raise _fail(exc) from None
    except coh.CohError as exc:
        raise HTTPException(exc.status, exc.message) from None
    audit(db, "ticket_close_coh", request, user.id, t.code)
    return service.detail_json(db, t, user)


class ReassignIn(BaseModel):
    recipientId: int = Field(ge=1)  # the FE recipient of this ticket who takes the GP
    remark: str | None = Field(default=None, max_length=tasks.MAX_REMARK)


@router.get("/{ticket_id}/gps/{gp_id}/timeline")
def gp_timeline(ticket_id: int, gp_id: int, user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> dict:
    """GP Timeline: everything that happened to one GP of the ticket – who, when, what, remark, proof (read only).
    The same rule as the GP detail: the ticket's people; an FE only their GPs, an SME / COH the GPs sent to them."""
    from ..security.roles import can_open
    from ..tickets import timeline

    try:
        t = service.visible(db, ticket_id, user)
        scope = tasks.view_of(db, t, user)
    except TicketError as exc:
        # the Ticket Report (a role with that page): the GPs of the report's tickets – only of the user's circles
        t = db.get(Ticket, ticket_id)
        if t is None or t.deleted_at is not None or not can_open(db, user, ("tickets-report",)) or not service.ticket_in_circles(db, t, area_circles(db, user)):
            raise _fail(exc) from None
        scope = None
    g = db.get(TicketTaskGp, gp_id)
    if g is None or g.ticket_id != t.id or (scope is not None and not scope.owns(g)):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "GP not found on this ticket")
    return timeline.build(db, t, g)


@router.post("/{ticket_id}/gps/{gp_id}/reassign")
def reassign_gp(ticket_id: int, gp_id: int, body: ReassignIn, request: Request, user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> dict:
    """Area Manager / admin: give a GP of the ticket to another Field Engineer of the ticket (history kept)."""
    try:
        t = service.visible(db, ticket_id, user)
        g = tasks.reassign_gp(db, t, user, gp_id, body.recipientId, body.remark)
    except TicketError as exc:
        raise _fail(exc) from None
    except tasks.TaskError as exc:
        raise HTTPException(exc.status, exc.message) from None
    audit(db, "ticket_gp_reassign", request, user.id, f"{t.code} GP {g.gp_code} → FE {g.fe_name}")
    db.refresh(t)
    return service.detail_json(db, t, user)


class FeCheckIn(BaseModel):
    taskGpIds: list[int] = Field(min_length=1, max_length=tasks.MAX_FE_STEP_GPS)
    action: Literal["FE_VERIFY", "FE_RETURN"]
    remark: str = Field(min_length=1, max_length=tasks.MAX_REMARK)


@router.post("/{ticket_id}/fe-check")
def fe_check(ticket_id: int, body: FeCheckIn, request: Request, user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> dict:
    """The FE checks the FRT's Daily Achievement of their GPs: FE_VERIFY sends them to the Area Manager, FE_RETURN back
    to the FRT (remark required)."""
    try:
        t = service.visible(db, ticket_id, user)
        n = tasks.fe_check(db, t, user, body.taskGpIds, body.action, body.remark)
    except TicketError as exc:
        raise _fail(exc) from None
    except tasks.TaskError as exc:
        raise HTTPException(exc.status, exc.message) from None
    audit(db, "ticket_fe_check", request, user.id, f"{t.code} {body.action} · {n} GPs")
    db.refresh(t)
    return service.detail_json(db, t, user)


@router.post("/{ticket_id}/progress")
def progress(ticket_id: int, body: ProgressIn, request: Request, background: BackgroundTasks, user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> dict:
    """Daily progress of a GP-wise task (assigned Area Manager / FE); every submission is kept as its own record."""
    try:
        t = service.visible(db, ticket_id, user)
        sub = tasks.submit_progress(db, t, user, [i.model_dump() for i in body.items], body.note, new_gps=[n.model_dump() for n in body.newGps], store=_store_for(body))
    except TicketError as exc:
        raise _fail(exc) from None
    except tasks.TaskError as exc:
        raise HTTPException(exc.status, exc.message) from None
    _mail_am(db, t, user, sub.id, background)
    audit(db, "ticket_progress", request, user.id, f"{t.code} daily progress #{sub.id}")
    db.refresh(t)
    return service.detail_json(db, t, user)


@router.post("/{ticket_id}/progress-form")
def progress_form(
    ticket_id: int,
    request: Request,
    payload: Annotated[str, Form(max_length=500_000)],
    background: BackgroundTasks,
    proofs: Annotated[list[UploadFile] | None, File()] = None,
    proofGps: Annotated[list[int] | None, Form()] = None,
    proofMeta: Annotated[str | None, Form(max_length=50_000)] = None,
    user: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """Daily progress with proof documents: `payload` = the JSON of /progress (items + note); `proofs[i]` belongs to the
    GP `proofGps[i]` (task GP id); `proofMeta` = optional JSON list, item i = the camera location / time of proofs[i]
    ({lat, lng, accuracy, capturedAt}) or null. Sync endpoint (thread pool): files are validated and written without
    blocking."""
    try:
        body = ProgressIn.model_validate_json(payload)
    except ValueError:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The daily progress could not be read") from None
    files_in = [f for f in (proofs or []) if f.filename]
    gps_in = list(proofGps or [])
    if len(files_in) != len(gps_in):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Every proof document must name its GP")
    metas: list = [None] * len(files_in)
    if proofMeta:
        try:
            metas = json.loads(proofMeta)
        except ValueError:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The photo locations could not be read") from None
        if not isinstance(metas, list) or len(metas) != len(files_in):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Every photo location must belong to one proof document")
    try:
        t = service.visible(db, ticket_id, user)
        uploads = [(gid, Upload(f.filename, f.content_type, f.file, m if isinstance(m, dict) else None)) for gid, f, m in zip(gps_in, files_in, metas)]
        sub = tasks.submit_progress(db, t, user, [i.model_dump() for i in body.items], body.note, uploads, [n.model_dump() for n in body.newGps], _store_for(body))
    except TicketError as exc:
        raise _fail(exc) from None
    except tasks.TaskError as exc:
        raise HTTPException(exc.status, exc.message) from None
    _mail_am(db, t, user, sub.id, background)
    audit(db, "ticket_progress", request, user.id, f"{t.code} daily progress #{sub.id} ({len(files_in)} proof files)")
    db.refresh(t)
    return service.detail_json(db, t, user)


@router.get("/{ticket_id}/task/{kind}.xlsx")
def task_workbook(ticket_id: int, kind: Literal["assignment", "progress"], user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> Response:
    """The original assignment workbook (as generated) or the latest progress report (built from the database now)."""
    try:
        t = service.visible(db, ticket_id, user)
    except TicketError as exc:
        raise _fail(exc) from None
    task = db.get(TicketTask, t.id)
    if task is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "This ticket has no GP-wise task")
    original = kind == "assignment"
    scope = tasks.view_of(db, t, user)  # a Field Engineer downloads only their own GPs, an SME only the GPs forwarded to them
    path = tasks.assignment_path(t, task) if original and scope is None else None
    data = path.read_bytes() if path is not None and path.is_file() else tasks.workbook(db, t, task, original=original, scope=scope)
    name = tasks.file_name(task, original, scope)
    return Response(
        data,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "private, no-store"},
    )


@router.post("/{ticket_id}/recipients/{recipient_id}/email")
def resend_email(ticket_id: int, recipient_id: int, request: Request, background: BackgroundTasks, admin: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)) -> dict:
    """Send (or retry) the e-mail of one recipient. The ticket itself is never changed by this."""
    try:
        t = service.visible(db, ticket_id, admin)
    except TicketError as exc:
        raise _fail(exc) from None
    r = db.get(TicketRecipient, recipient_id)
    if r is None or r.ticket_id != t.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Recipient not found")
    ids = mailer.queue(db, [t.id], r.id)
    background.add_task(mailer.deliver, ids)
    audit(db, "ticket_email", request, admin.id, f"{t.code} recipient #{r.id} ({r.role})")
    return service.detail_json(db, t, admin)


class ShareTo(BaseModel):
    role: Literal["CBH", "SME"]
    name: str = Field(min_length=1, max_length=160)
    email: str = Field(min_length=3, max_length=254)


class ShareIn(BaseModel):
    recipients: list[ShareTo] = Field(min_length=1, max_length=20)
    remark: str = Field(min_length=3, max_length=2000)


@router.get("/{ticket_id}/share-contacts")
def share_contacts(ticket_id: int, user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> dict:
    """CBH / SME of the ticket's circle (Escalation Matrix) the Area Manager can share the ticket with."""
    try:
        t = service.visible(db, ticket_id, user)
        return service.share_contacts(db, t, user)
    except TicketError as exc:
        raise _fail(exc) from None


@router.post("/{ticket_id}/share")
def share(ticket_id: int, body: ShareIn, request: Request, background: BackgroundTasks, user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> dict:
    """Area Manager -> CBH / SME: the latest GP sheet and a remark by e-mail (read-only access with an account)."""
    try:
        t = service.visible(db, ticket_id, user)
        ids = service.share(db, t, user, [r.model_dump() for r in body.recipients], body.remark)
    except TicketError as exc:
        raise _fail(exc) from None
    background.add_task(mailer.deliver, ids, shared=(user.name, body.remark.strip()))
    audit(db, "ticket_share", request, user.id, f"{t.code} shared with {len(ids)} CBH / SME")
    return service.detail_json(db, t, user) | {"emailQueued": len(ids)}


class DeleteIn(BaseModel):
    reason: str | None = Field(default=None, max_length=500)


@router.delete("/{ticket_id}")
def delete_ticket(ticket_id: int, request: Request, body: DeleteIn | None = None, admin: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)) -> dict:
    """Admin only: soft-delete a ticket (see service.delete). AM / FE / other users get 403."""
    try:
        t = service.delete(db, service.visible(db, ticket_id, admin), admin, body.reason if body else None)
    except TicketError as exc:
        raise _fail(exc) from None
    audit(db, "ticket_delete", request, admin.id, f"{t.code} ({t.status}, {t.subject[:60]})")
    return {"deleted": True, "id": t.id, "code": t.code}


@router.post("/{ticket_id}/close")
def close(ticket_id: int, body: CloseIn, request: Request, admin: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)) -> dict:
    try:
        t = service.close(db, service.visible(db, ticket_id, admin), admin, body.comment, body.force)
    except TicketError as exc:
        raise _fail(exc) from None
    audit(db, "ticket_close", request, admin.id, t.code)
    return service.detail_json(db, t, admin)


@router.post("/{ticket_id}/request-changes")
def request_changes(ticket_id: int, body: ChangesIn, request: Request, admin: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)) -> dict:
    try:
        t = service.request_changes(db, service.visible(db, ticket_id, admin), admin, body.comment)
    except TicketError as exc:
        raise _fail(exc) from None
    audit(db, "ticket_request_changes", request, admin.id, t.code)
    return service.detail_json(db, t, admin)
