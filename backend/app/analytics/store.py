"""In-memory analytical snapshot of the active dataset.

The active dataset (~16k GPs) is loaded once into pandas/numpy and reused for
every request. After a new import the next snapshot is built in the background
and swapped in (requests keep using the previous one meanwhile). A dataset
activated by another process (CLI import) is noticed within CHECK_EVERY_S.
Computed API payloads are memoised on the snapshot, so they are dropped with it.
"""

from __future__ import annotations

import datetime as dt
import re
import logging
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import cached_property
from typing import Any, TypeVar

import numpy as np
import pandas as pd
from sqlalchemy import func, insert, select, text

from ..db import SessionLocal, engine
from ..ingestion.history import history_frame
from ..ingestion.packs import KINDS, pack, unpack, wide_frames
from ..models import Dataset, DatasetWeek, GpAmcPlan, GpAvailabilityPack, MasterBlock, ReportedNumber

log = logging.getLogger(__name__)
T = TypeVar("T")
MEMO_MAX = 256  # computed payloads kept per snapshot (overview / circle / block pages, reconciliation …)
WEEKS_PER_YEAR = 52
CHECK_EVERY_S = 30.0  # how often a request checks whether another process activated a new dataset
RETRY_AFTER_S = 10.0  # back-off after a failed snapshot load

CIRCLE_CODES = {"RAJASTHAN": "RJ", "HARYANA": "HR", "ASSAM": "AS"}


class NoDataError(Exception):
    pass


def slug(text_: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text_.lower()).strip("-") or "na"


def circle_id(name: str) -> str:
    return slug(name)


def circle_code(name: str) -> str:
    return CIRCLE_CODES.get(name.upper(), name[:2].upper())


def lifecycle_of(np_status: object) -> str:
    if not isinstance(np_status, str) or not np_status.strip():
        return "ACTIVE"
    s = np_status.lower()
    if "nagar" in s or "np" in s.split():
        return "CONVERTED_NP"
    if "deduction" in s:
        return "DEDUCTED"
    return "PERMANENTLY_CLOSED"


@dataclass
class Week:
    code: str
    number: int
    start: dt.date
    end: dt.date


@dataclass
class Store:
    dataset_id: int
    file_name: str
    imported_at: dt.datetime | None
    data_as_of: dt.date
    gps: pd.DataFrame  # index gp_code
    daily: pd.DataFrame  # gp_code x date (float, NaN = NA)
    weekly: pd.DataFrame  # gp_code x "W-nn"
    monthly: pd.DataFrame  # gp_code x "YYYY-MM" (all GPs)
    monthly_amc: pd.DataFrame  # gp_code x "YYYY-MM" (AMC period only)
    weeks: list[Week]
    reported: pd.DataFrame
    master_blocks: pd.DataFrame
    # GP-wise AMC conversion plan (index gp_code): category, planned_date, ach_date, current_status, letter_status, letter_date, approval_status
    amc_plan: pd.DataFrame = field(default_factory=pd.DataFrame)
    # days in `daily` that come from the upload history (earlier files), not from the active file
    history_days: list[dt.date] = field(default_factory=list)
    # weeks ("W-44") and months ("2026-10") in weekly / monthly that come from earlier uploads (period_history), not
    # from the active file – a file that starts at W-45 still shows W-40 … W-44
    history_weeks: list[str] = field(default_factory=list)
    history_months: list[str] = field(default_factory=list)
    # last change of period_history when the snapshot was built: a history change by another process (CLI
    # backfill-periods) is noticed like a newly activated dataset
    history_stamp: Any = None
    # Data access (see scoped_store): None = the whole dataset. Otherwise the viewer's areas, and the circles
    # (upper-case names) given in full – state-level reference values (O&M numbers, plan targets, circle sheets)
    # are kept only for those, never applied to part of a state.
    scope_key: tuple[tuple[str, str], ...] | None = None
    full_circles: frozenset[str] | None = None
    _week_cache: dict[str, pd.DataFrame] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _memo: OrderedDict[tuple, Any] = field(default_factory=OrderedDict)
    _memo_locks: dict[tuple, threading.Lock] = field(default_factory=dict)

    # ---------------------------------------------------------------- memo
    def memo(self, key: tuple, compute: Callable[[], T]) -> T:
        """Compute once per snapshot; concurrent identical requests wait for the first one instead of
        recomputing. Callers must not mutate the returned value."""
        with self._lock:
            if key in self._memo:
                self._memo.move_to_end(key)
                return self._memo[key]
            key_lock = self._memo_locks.setdefault(key, threading.Lock())
        with key_lock:
            with self._lock:
                if key in self._memo:
                    return self._memo[key]
            value = compute()
            with self._lock:
                self._memo[key] = value
                while len(self._memo) > MEMO_MAX:
                    self._memo.popitem(last=False)
                self._memo_locks.pop(key, None)
            return value

    # ---------------------------------------------------------------- periods
    # `weeks` is in chronological order (start date). Never order by Week.number: numbers wrap W-52 -> W-1.
    def week(self, code: str) -> Week:
        for w in self.weeks:
            if w.code == code:
                return w
        raise KeyError(code)

    def week_index(self, code: str) -> int:
        """Chronological position of a week (use this, not the number, to compare / order weeks)."""
        for i, w in enumerate(self.weeks):
            if w.code == code:
                return i
        raise KeyError(code)

    @property
    def latest_week(self) -> Week:
        return self.weeks[-1]

    def week_containing(self, d: dt.date) -> Week:
        """The file's week (as in the master data sheet) holding `d`; outside the file's weeks the 7-day rhythm continues (numbers 1..52)."""
        for w in self.weeks:
            if w.start <= d <= w.end:
                return w
        anchor = self.weeks[-1] if d > self.weeks[-1].end else self.weeks[0]
        k = (d - anchor.start).days // 7
        n = (anchor.number - 1 + k) % WEEKS_PER_YEAR + 1
        start = anchor.start + dt.timedelta(days=7 * k)
        return Week(f"W-{n}", n, start, start + dt.timedelta(days=6))

    def week_by_number(self, n: int) -> Week:
        """Week "W-n": the file's own week, else the nearest W-n (either side of the file's last week, across the
        year end) on the file's 7-day rhythm."""
        for w in self.weeks:
            if w.number == n:
                return w
        last = self.weeks[-1]
        k = (n - last.number + WEEKS_PER_YEAR // 2) % WEEKS_PER_YEAR - WEEKS_PER_YEAR // 2
        return Week(f"W-{n}", n, last.start + dt.timedelta(days=7 * k), last.end + dt.timedelta(days=7 * k))

    # ---------------------------------------------------------------- availability
    def mtd(self, end: dt.date) -> pd.Series:
        """AMC month-to-date availability as of `end` (inclusive).

        Matches the source formulas: mean of daily values from the later of the
        1st of the month and the GP's AMC date, up to `end`. GPs not under AMC
        by `end` are NaN. `end` is clamped to the last day with data.
        """
        end = min(end, self.data_as_of)
        start = end.replace(day=1)
        dates = [d for d in self.daily.columns if start <= d <= end]
        if not dates or start < self.daily.columns.min():
            return pd.Series(np.nan, index=self.gps.index)
        vals = self.daily[dates].to_numpy(dtype=float)
        amc = self.gps["amc_date"].to_numpy()
        day_arr = np.array(dates, dtype="datetime64[D]")
        amc_arr = np.array([np.datetime64(a, "D") if isinstance(a, dt.date) else np.datetime64("NaT", "D") for a in amc])
        in_amc = day_arr[None, :] >= amc_arr[:, None]  # NaT compares False
        masked = np.where(in_amc, vals, np.nan)
        with np.errstate(all="ignore"):
            counts = np.sum(~np.isnan(masked), axis=1)
            sums = np.nansum(masked, axis=1)
            res = np.where(counts > 0, sums / np.maximum(counts, 1), np.nan)
        is_amc = pd.Series([isinstance(a, dt.date) and a <= end for a in amc], index=self.gps.index)
        return pd.Series(res, index=self.gps.index).where(is_amc)

    def week_frame(self, code: str) -> pd.DataFrame:
        """Per-GP status for a reporting week (cached)."""
        with self._lock:
            if code in self._week_cache:
                return self._week_cache[code]
        w = self.week(code)
        g = self.gps
        end = np.datetime64(w.end, "D")
        hoto = g["hoto_np"] <= end
        amc = g["amc_np"] <= end
        weekly = self.weekly[code] if code in self.weekly.columns else pd.Series(np.nan, index=g.index)
        frame = pd.DataFrame(
            {
                "hoto_done": hoto.to_numpy(),
                "amc": amc.to_numpy(),
                "mtd": self.mtd(w.end).to_numpy(),
                "weekly": weekly.reindex(g.index).where(amc).to_numpy(),
            },
            index=g.index,
        )
        with self._lock:
            self._week_cache[code] = frame
        return frame

    @cached_property
    def one_time_up_sept(self) -> pd.Series:
        """GP had availability > 0 during September (all GPs, monthly column) – the latest September column not after
        the data date (in Jan 2027 that is 2026-09)."""
        limit = f"{self.data_as_of:%Y-%m}"
        cols = [c for c in self.monthly.columns if re.fullmatch(r"\d{4}-09", str(c)) and str(c) <= limit]
        if not cols:
            return pd.Series(False, index=self.gps.index)
        return self.monthly[max(cols)].fillna(0) > 0


_cache: Store | None = None
_cache_lock = threading.Lock()  # guards the variables below; held only for quick reads / swaps, never during a load
_load_lock = threading.Lock()  # single flight: at most one snapshot load at a time
_generation = 0  # bumped on every swap / invalidation so a slower, older load never overwrites a newer state
_checked_at = 0.0  # time.monotonic() of the last active-dataset check
_failed_at = float("-inf")  # time.monotonic() of the last failed load
_last_error: Exception | None = None


def _swap(store: Store | None) -> None:
    global _cache, _generation, _checked_at
    with _cache_lock:
        _cache = store
        _generation += 1
        _checked_at = time.monotonic()


def invalidate_cache() -> None:
    global _failed_at
    _swap(None)
    with _cache_lock:
        _failed_at = float("-inf")


def reload_store() -> None:
    """Build the snapshot of the (new) active dataset and swap it in. Requests keep being served from the
    previous snapshot while it loads. Falls back to a lazy load on the next request if it fails."""
    with _load_lock:
        try:
            fresh = _load()
        except NoDataError:
            invalidate_cache()
            return
        except Exception:
            log.exception("Snapshot reload failed - next request will load it")
            invalidate_cache()
            return
        _swap(fresh)
    warm(fresh)


def warm(store: Store) -> None:
    """Pre-compute what the first dashboard visit asks for (latest week vs previous)."""
    from . import views  # local: views imports this module

    started = time.perf_counter()
    try:
        codes = [w.code for w in store.weeks]
        week, compare = codes[-1], codes[max(0, len(codes) - 2)]
        store.memo(("overview", week, compare), lambda: views.overview(store, week, compare))
        views.meta(store)
    except Exception:  # warming is an optimisation only
        log.exception("Snapshot warm-up failed")
        return
    log.info("Snapshot of dataset %s warmed in %.1fs", store.dataset_id, time.perf_counter() - started)


def get_store() -> Store:
    """The current snapshot. At most every CHECK_EVERY_S a request also checks (one cheap query) whether another
    process – e.g. a CLI import – activated a different dataset; the new snapshot is then built in the background
    while requests keep the current one."""
    global _checked_at
    cached = _cache
    if cached is not None:
        now = time.monotonic()
        with _cache_lock:
            due = now - _checked_at >= CHECK_EVERY_S and now - _failed_at >= RETRY_AFTER_S
            if due:
                _checked_at = now
        if due:
            _check_active(cached)
        return _cache or cached
    return _cold_load()


def _active_dataset_id() -> int | None:
    with SessionLocal() as db:
        row = db.execute(select(Dataset.id, Dataset.data_as_of).where(Dataset.is_active.is_(True)).order_by(Dataset.id.desc()).limit(1)).first()
    return row.id if row is not None and row.data_as_of is not None else None


def _history_stamp() -> Any:
    from ..models import PeriodHistory

    try:
        with SessionLocal() as db:
            return db.scalar(select(func.max(PeriodHistory.updated_at)))
    except Exception:  # the history is an addition – never a reason to fail
        return None


def _check_active(cached: Store) -> None:
    try:
        active = _active_dataset_id()
        stamp = _history_stamp()
    except Exception:
        log.warning("Active dataset check failed", exc_info=True)
        return
    if (active == cached.dataset_id and stamp == cached.history_stamp) or not _load_lock.acquire(blocking=False):
        return  # unchanged, or a load is already running
    if active == cached.dataset_id:
        log.info("Period history changed – reloading the snapshot in the background")
    else:
        log.info("Active dataset changed (%s -> %s) – reloading the snapshot in the background", cached.dataset_id, active)
    try:
        threading.Thread(target=_background_reload, args=(_generation,), name="snapshot-reload", daemon=True).start()
    except Exception:
        _load_lock.release()
        raise


def _background_reload(generation: int) -> None:
    """Runs with _load_lock held (acquired by _check_active)."""
    global _failed_at
    fresh = None
    try:
        fresh = _load()
    except NoDataError:
        with _cache_lock:
            stale = generation != _generation
        if not stale:
            _swap(None)
    except Exception:
        log.exception("Background snapshot reload failed – keeping the current snapshot, retrying later")
        with _cache_lock:
            _failed_at = time.monotonic()
    finally:
        _load_lock.release()
    if fresh is not None:
        with _cache_lock:
            stale = generation != _generation
        if not stale:
            _swap(fresh)
            warm(fresh)


def _cold_load() -> Store:
    """No snapshot yet: load it (single flight – concurrent requests wait for the same load; after a failure they
    get the same error without retrying for RETRY_AFTER_S)."""
    global _failed_at, _last_error
    with _load_lock:
        if _cache is not None:
            return _cache
        if _last_error is not None and time.monotonic() - _failed_at < RETRY_AFTER_S:
            raise _last_error
        try:
            fresh = _load()
        except NoDataError:
            raise
        except Exception as exc:
            with _cache_lock:
                _failed_at, _last_error = time.monotonic(), exc
            raise
        _swap(fresh)
        with _cache_lock:
            _failed_at, _last_error = float("-inf"), None
        return fresh


# ---------------------------------------------------------------- data access (viewer areas)

SCOPED_MAX = 16  # scoped snapshots kept (one per distinct set of areas)
_scoped: OrderedDict[tuple, tuple[Store, Store]] = OrderedDict()
_scoped_lock = threading.Lock()


AREA_LEVELS = ("circle", "ba", "district", "block", "gp")


def ba_ids(g: pd.DataFrame) -> pd.Series:
    """Business area id of every GP: "<circle id>~<BA slug>" (e.g. "rajasthan~jaipur") from the master data's BA column
    – the same BA the Escalation Matrix carries; None for a GP without a BA (it then matches no BA area)."""
    if "ba" not in g.columns:
        return pd.Series(None, index=g.index, dtype=object)
    text_ = g["ba"].map(lambda v: " ".join(str(v).split()) if isinstance(v, str) and v.strip() and v.strip() != "0" else None)
    return (g["circle_id"] + "~" + text_.map(lambda v: slug(v) if v else "")).where(text_.notna(), None)


def area_mask(g: pd.DataFrame, areas) -> tuple[np.ndarray, set[str]]:
    """The GPs of a user's areas (level, id) – circle / BA / district / block ids as in User Management, gp = GP code –
    and the circles given in full. An area is the union of everything chosen, except that a more specific area chosen
    INSIDE another one narrows it: Rajasthan + one Rajasthan block = that block only; Rajasthan + a block of Assam =
    all of Rajasthan and that Assam block; a BA / district + a block or GPs inside it = those only; a block + GPs of
    that block = those GPs. BA and district are both inside a circle but not inside each other – chosen together they
    add up. Ids not in the data match nothing (never widened). Used for the dashboard data (scoped_store) and the AMC
    Conversion e-mail (mail.audience)."""
    ids = {lvl: {i for l, i in areas if l == lvl} for lvl in AREA_LEVELS}
    gp_in = g.index.isin(list(ids["gp"]))
    blk_in = g["block_id"].isin(ids["block"]).to_numpy()
    dist_in = g["district_id"].isin(ids["district"]).to_numpy()
    circ_in = g["circle_id"].isin(ids["circle"]).to_numpy()
    ba = ba_ids(g) if ids["ba"] else None
    ba_in = ba.isin(ids["ba"]).to_numpy() if ba is not None else np.zeros(len(g), dtype=bool)
    # parents holding a chosen, more specific area are narrowed to it
    narrowed_blocks = set(g.loc[gp_in, "block_id"])
    narrowed_districts = set(g.loc[gp_in | blk_in, "district_id"])
    narrowed_bas = set(ba[gp_in | blk_in].dropna()) if ba is not None else set()
    narrowed_circles = set(g.loc[gp_in | blk_in | dist_in | ba_in, "circle_id"])
    mask = (
        gp_in
        | (blk_in & ~g["block_id"].isin(narrowed_blocks).to_numpy())
        | (dist_in & ~g["district_id"].isin(narrowed_districts).to_numpy())
        | (ba_in & ~ba.isin(narrowed_bas).to_numpy() if ba is not None else ba_in)
        | (circ_in & ~g["circle_id"].isin(narrowed_circles).to_numpy())
    )
    full = {c for c in ids["circle"] if c not in narrowed_circles}
    return mask, full


def scoped_store(base: Store, areas: tuple[tuple[str, str], ...]) -> Store | None:
    """The part of `base` a viewer may see: the GPs of their areas (level, id) – circle / district / block ids as in
    User Management – with every GP-wise frame cut to those GPs. All figures are then computed by the same code as
    for the whole dataset, so totals are exactly the sum of the viewer's GPs. Areas not in the data are ignored
    (never widened); None when no area matches. Cached per snapshot + areas (dropped with a new snapshot)."""
    key = (base.dataset_id, areas)
    with _scoped_lock:
        hit = _scoped.get(key)
        if hit is not None and hit[0] is base:
            _scoped.move_to_end(key)
            return hit[1]
    g = base.gps
    mask, full_ids = area_mask(g, areas)
    if not mask.any():
        return None
    idx = g.index[mask]
    sub = g[mask]
    # circles given in full (not narrowed to blocks / GPs): their state-level reference rows stay
    full = frozenset(str(c).upper() for c in g.loc[g["circle_id"].isin(full_ids), "circle"].unique())
    # State-level reference rows: kept for circles given in full; rows that are not about a circle (e.g. the
    # "W-35 END DATE" row of the O&M sheet) stay.
    all_circles = {str(c).upper() for c in g["circle"].unique()}
    rep = base.reported
    if not rep.empty:
        st = rep["state"].astype(str).str.upper()
        rep = rep[st.isin(full) | ~st.isin(all_circles)]
    # Master Block rows: every block of a full circle, else the blocks that have GPs in the viewer's areas.
    mb = base.master_blocks
    if not mb.empty:
        st = mb["state"].astype(str).str.upper()
        pairs = set(zip(sub["circle"].astype(str).str.upper(), sub["block_code"].astype(str)))
        mb = mb[st.isin(full) | pd.Series([(s, str(b)) in pairs for s, b in zip(st, mb["block_code"])], index=mb.index)]
    plan = base.amc_plan
    scoped = Store(
        dataset_id=base.dataset_id,
        file_name=base.file_name,
        imported_at=base.imported_at,
        data_as_of=base.data_as_of,
        gps=sub,
        daily=base.daily.loc[idx],
        weekly=base.weekly.loc[idx],
        monthly=base.monthly.loc[idx],
        monthly_amc=base.monthly_amc.loc[idx],
        weeks=base.weeks,
        reported=rep,
        master_blocks=mb,
        amc_plan=plan[plan.index.isin(idx)] if not plan.empty else plan,
        history_days=base.history_days,
        history_weeks=base.history_weeks,
        history_months=base.history_months,
        history_stamp=base.history_stamp,
        scope_key=areas,
        full_circles=full,
    )
    with _scoped_lock:
        _scoped[key] = (base, scoped)
        _scoped.move_to_end(key)
        while len(_scoped) > SCOPED_MAX:
            _scoped.popitem(last=False)
    return scoped


def _wide(frame: pd.DataFrame, index: pd.Index, as_date: bool = False) -> pd.DataFrame:
    wide = frame.reindex(index)
    if as_date:
        wide.columns = [dt.date.fromisoformat(c) for c in wide.columns]
    return wide.sort_index(axis=1).astype(float)


def _availability(conn, dataset_id: int) -> dict[str, pd.DataFrame]:
    """{kind: gp × period} from the packs; datasets imported before packs existed are read from the long
    table once and packed for the next load."""
    rows = conn.execute(
        select(GpAvailabilityPack.kind, GpAvailabilityPack.gp_codes, GpAvailabilityPack.periods, GpAvailabilityPack.values).where(
            GpAvailabilityPack.dataset_id == dataset_id
        )
    ).all()
    if rows:
        frames = {r.kind: unpack(r.gp_codes, r.periods, r.values) for r in rows}
        return {k: frames.get(k, pd.DataFrame(dtype=float)) for k in KINDS}
    long = conn.execute(text("SELECT gp_code, kind, period, value FROM gp_availability WHERE dataset_id = :d"), {"d": dataset_id}).all()
    frames = wide_frames(long)
    try:
        with engine.begin() as w:
            w.execute(insert(GpAvailabilityPack), [pack(dataset_id, k, f) for k, f in frames.items()])
    except Exception:  # e.g. a parallel load packed it first – the frames are still valid
        log.warning("Could not store availability packs for dataset %s", dataset_id, exc_info=True)
    return frames


def _load() -> Store:
    with SessionLocal() as db:
        ds = db.scalars(select(Dataset).where(Dataset.is_active.is_(True)).order_by(Dataset.id.desc())).first()
        if ds is None or ds.data_as_of is None:
            raise NoDataError("No dataset has been imported yet")
        weeks = [
            Week(w.code, w.number, w.start_date, w.end_date)
            for w in db.scalars(select(DatasetWeek).where(DatasetWeek.dataset_id == ds.id).order_by(DatasetWeek.start_date, DatasetWeek.number))
        ]
        reported = pd.DataFrame(
            [(r.state, r.metric, r.value_num, r.value_text) for r in db.scalars(select(ReportedNumber).where(ReportedNumber.dataset_id == ds.id))],
            columns=["state", "metric", "value_num", "value_text"],
        )
        mblocks = pd.DataFrame(
            [(m.block_code, m.state, m.block_name, m.total_gp_count, m.existing_gps, m.new_gps, m.block_status) for m in db.scalars(select(MasterBlock).where(MasterBlock.dataset_id == ds.id))],
            columns=["block_code", "state", "block_name", "total_gp_count", "existing_gps", "new_gps", "block_status"],
        )
        meta = (ds.id, ds.file_name, ds.finished_at, ds.data_as_of)

    with engine.connect() as conn:
        gps = pd.read_sql(text("SELECT * FROM gps WHERE dataset_id = :d"), conn, params={"d": meta[0]})
        avail = _availability(conn, meta[0])
        amc_plan = pd.read_sql(
            text("SELECT gp_code, category, planned_date, ach_date, current_status, letter_status, letter_date, approval_status, plan_week FROM gp_amc_plan WHERE dataset_id = :d"),
            conn,
            params={"d": meta[0]},
        )

    gps = gps.drop(columns=["dataset_id"]).set_index("gp_code").sort_index()
    for c in ("hoto_date", "amc_date", "lms_amc_date", "letter_date"):
        gps[c] = pd.to_datetime(gps[c], errors="coerce").dt.date.where(gps[c].notna(), None)
    gps["hoto_np"] = pd.to_datetime(gps["hoto_date"], errors="coerce").to_numpy(dtype="datetime64[D]")
    gps["amc_np"] = pd.to_datetime(gps["amc_date"], errors="coerce").to_numpy(dtype="datetime64[D]")
    gps["circle_id"] = gps["circle"].map(circle_id)
    gps["district_id"] = gps["circle_id"] + "~" + gps["district"].map(slug)
    gps["block_id"] = gps["circle"].map(circle_code).str.lower() + "-" + gps["block_code"].astype(str)
    gps["lifecycle"] = gps["np_status"].map(lifecycle_of)
    gps["np_status"] = gps["np_status"].where(gps["np_status"].notna(), None)
    gps["revised"] = gps["np_status"].isna()

    idx = gps.index
    daily = _wide(avail["D"], idx, as_date=True)
    # Days the active file no longer carries (e.g. 1–15 Sep in a file whose daily columns start on 16 Sep) are
    # taken from the history of earlier uploads, so "previous month to date" can still be calculated.
    history_days: list[dt.date] = []
    if len(daily.columns):
        with SessionLocal() as db:
            hist = history_frame(db, min(daily.columns))
        if not hist.empty:
            hist = hist.reindex(idx).astype(float)
            history_days = list(hist.columns)
            daily = pd.concat([hist, daily], axis=1).sort_index(axis=1)
    weekly, monthly, monthly_amc = _wide(avail["W"], idx), _wide(avail["M"], idx), _wide(avail["MA"], idx)
    stamp = _history_stamp()  # before reading the history: a change during the load triggers one more reload
    weeks, weekly, monthly, monthly_amc, history_weeks, history_months = _with_period_history(weeks, weekly, monthly, monthly_amc, idx, meta[3])
    store = Store(
        dataset_id=meta[0],
        file_name=meta[1],
        imported_at=meta[2],
        data_as_of=meta[3],
        gps=gps,
        daily=daily,
        history_days=history_days,
        history_weeks=history_weeks,
        history_months=history_months,
        history_stamp=stamp,
        weekly=weekly,
        monthly=monthly,
        monthly_amc=monthly_amc,
        weeks=weeks,
        reported=reported,
        master_blocks=mblocks,
        amc_plan=_amc_plan(amc_plan, idx, weeks, meta[3]),
    )
    # AMC Conversion month close: freeze the months that are over (+ grace days) before the snapshot is served
    from .amc_plan import close_months

    close_months(store)
    return store


def _with_period_history(weeks: list[Week], weekly: pd.DataFrame, monthly: pd.DataFrame, monthly_amc: pd.DataFrame, idx: pd.Index, as_of: dt.date):
    """Weeks before the file's first week and months the file does not carry, from earlier uploads (period_history).
    The file's own periods always win; a history week never overlaps the file's week calendar."""
    from ..ingestion.history import earlier_periods

    h_weeks: list[str] = []
    h_months: list[str] = []
    try:
        with SessionLocal() as db:
            first = min((w.start for w in weeks), default=None)
            add_w = earlier_periods(db, "W", set(weekly.columns) | {w.code for w in weeks}, before=first, upto=as_of)
            add_m = {k: earlier_periods(db, k, set(f.columns), upto=as_of) for k, f in (("M", monthly), ("MA", monthly_amc))}
    except Exception:  # the history is an addition – the active file is always served
        log.warning("Period history not available", exc_info=True)
        return weeks, weekly, monthly, monthly_amc, h_weeks, h_months
    extra: dict[str, pd.Series] = {}
    for code, number, start, end, values, _src in add_w:
        if start is None or end is None or number is None:
            continue
        weeks = [*weeks, Week(code, int(number), start, end)]
        extra[code] = values.reindex(idx).astype(float)
        h_weeks.append(code)
    if extra:
        weeks = sorted(weeks, key=lambda w: (w.start, w.number))
        weekly = pd.concat([pd.DataFrame(extra, index=idx), weekly], axis=1)
        weekly = weekly[[w.code for w in weeks if w.code in weekly.columns]]
    frames = {"M": monthly, "MA": monthly_amc}
    for kind, rows in add_m.items():
        cols = {period: values.reindex(idx).astype(float) for period, _n, _s, _e, values, _src in rows}
        if cols:
            frames[kind] = pd.concat([frames[kind], pd.DataFrame(cols, index=idx)], axis=1).sort_index(axis=1)
            h_months += [p for p in cols if p not in h_months]
    return weeks, weekly, frames["M"], frames["MA"], h_weeks, sorted(h_months)


PLAN_DATE_SLACK_BEFORE = 92  # days before the file's first week a Planned / Ach Date may still be (earlier plans)
PLAN_DATE_SLACK_AFTER = 366  # days after the data date a Planned Date may be (plans of the coming year)


def plan_date_range(weeks: list[Week], data_as_of: dt.date) -> tuple[dt.date, dt.date]:
    """Dates a GP-wise plan date can be valid in: from 3 months before the file's first week to one year after the data
    date. Anything else is a typing error (11-01-2026 for 01-11-2026) and is not counted as a target / ready GP."""
    first = weeks[0].start if weeks else data_as_of
    return first - dt.timedelta(days=PLAN_DATE_SLACK_BEFORE), data_as_of + dt.timedelta(days=PLAN_DATE_SLACK_AFTER)


def _amc_plan(df: pd.DataFrame, index: pd.Index, weeks: list[Week] | None = None, data_as_of: dt.date | None = None) -> pd.DataFrame:
    """Plan rows of GPs in the GP list, dates as datetime.date (None when blank). A Planned Date / Ach Date outside
    plan_date_range is set to None (never counted) and kept in planned_date_invalid / ach_date_invalid for the warnings."""
    df = df.set_index("gp_code")
    df = df[df.index.isin(index)]
    for c in ("planned_date", "ach_date", "letter_date"):
        df[c] = pd.to_datetime(df[c], errors="coerce").dt.date.where(df[c].notna(), None)
    if data_as_of is not None:
        lo, hi = plan_date_range(weeks or [], data_as_of)
        for c in ("planned_date", "ach_date"):
            bad = [isinstance(v, dt.date) and not (lo <= v <= hi) for v in df[c]]
            df[f"{c}_invalid"] = [v if b else None for v, b in zip(df[c], bad)]
            df[c] = [None if b else v for v, b in zip(df[c], bad)]
    return df
