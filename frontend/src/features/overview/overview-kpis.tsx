"use client";

import { Activity, AlertOctagon, Boxes, CircleCheckBig, Gauge, Globe2, ShieldCheck, TrendingDown, Users, Wrench } from "lucide-react";
import { StatCard } from "@/components/kpi/stat-card";
import { useFilters } from "@/hooks/use-filters";
import type { KpiListKind, OverviewResponse } from "@/lib/api";
import { KPI_LIST_PATH, KPI_LISTS, kpiListHref, stateDetailHref, type KpiListGroup } from "@/lib/kpi-lists";
import { THRESHOLDS } from "@/lib/metrics/definitions";
import { formatCount, formatDate } from "@/lib/utils/format";

type Detail = NonNullable<OverviewResponse["summary"]>;
type States = NonNullable<OverviewResponse["stateDetails"]>;

const C = {
  blue: "var(--series-1)",
  orange: "var(--series-2)",
  aqua: "var(--series-3)",
  yellow: "var(--series-4)",
  green: "var(--series-6)",
  violet: "var(--series-7)",
  good: "var(--good)",
  critical: "var(--critical)",
  serious: "var(--serious)",
  brand: "var(--primary)",
};

/** Circle Overview headline KPIs in three rows (Scope & Handover, GPs & AMC, Uptime). Cards with a link open the list behind the number. */
export function OverviewKpis({ s, states, asOf, loading }: { s?: Detail; states?: States; asOf?: string; loading: boolean }) {
  const L = loading || !s;
  const { hrefTo } = useFilters();
  // The cards count all states, so the list opens for all states too (same week as this page).
  const listBase = hrefTo(KPI_LIST_PATH, { circle: undefined, district: undefined, block: undefined, gp: undefined });
  const listHref = (kind: KpiListKind) => kpiListHref(listBase, kind);
  // HOTO cards open done and pending side by side (tabs); Back returns to this summary.
  const hotoHref = (group: KpiListGroup) => stateDetailHref(listBase, group);
  // AMC GPs card opens the AMC GP details page (all AMC GPs, AMC at HOTO, incremental) with its KPI strip.
  const amcHref = stateDetailHref(listBase, "amcGps", "amc-gps");
  const mtd = asOf ? `Month-to-date up to ${formatDate(asOf)}` : "Month-to-date";
  const byState = (pick: (d: States[number]) => number | null) => (states ?? []).map((d) => `${d.name} ${formatCount(pick(d))}`).join(" · ");

  return (
    <div className="space-y-6">
      <KpiRow title="Scope & Handover">
        <StatCard
          compact
          dense
          loading={L}
          className="md:col-span-3"
          icon={Globe2}
          tone={C.brand}
          label="Total States / Circles"
          info="Circles present in the master data (GP Wise Data sheet)."
          value={formatCount(s?.states)}
          caption={(states ?? []).map((d) => d.name).join(" · ")}
        />
        <StatCard
          compact
          dense
          loading={L}
          className="md:col-span-3"
          icon={Boxes}
          tone={C.violet}
          label="Total Blocks"
          info="Distinct block codes across all three states."
          value={formatCount(s?.blocks)}
          caption={<span className="block truncate" title={byState((d) => d.blocks)}>{byState((d) => d.blocks)}</span>}
          href={listHref("all-blocks")}
          linkLabel={KPI_LISTS["all-blocks"].linkLabel}
        />
        <StatCard
          compact
          dense
          loading={L}
          className="md:col-span-3"
          icon={CircleCheckBig}
          tone={C.green}
          label="HOTO Done Blocks"
          info="Blocks with at least one GP whose HOTO date is on or before the reporting week end."
          value={formatCount(s?.hotoDoneBlocks)}
          unit={`of ${formatCount(s?.blocks)}`}
          caption={s ? `${formatCount(s.hotoPendingBlocks)} blocks pending` : undefined}
          href={hotoHref("hotoBlocks")}
          linkLabel="View done & pending"
        />
        <StatCard
          compact
          dense
          loading={L}
          className="md:col-span-3"
          icon={ShieldCheck}
          tone={C.aqua}
          label="HOTO Done GPs"
          info="GPs with a HOTO date on or before the reporting week end. Pending = revised existing GPs without HOTO."
          value={formatCount(s?.hotoDoneGps)}
          unit={`of ${formatCount(s?.revisedExisting)}`}
          caption={s ? `${formatCount(s.hotoPendingGps)} GPs pending` : undefined}
          href={hotoHref("hotoGps")}
          linkLabel="View done & pending"
        />
      </KpiRow>

      <KpiRow title="GPs & AMC">
        <StatCard
          compact
          dense
          loading={L}
          className="col-span-2 md:col-span-6"
          layout="split"
          icon={Users}
          tone={C.blue}
          label="Total GPs"
          info={
            <>
              <b>Total GPs</b> = existing GPs + new GPs (Master Block sheet).
              <br />
              <b>Revised existing</b> = existing GPs minus those converted to Nagar Palika, permanently closed or deducted during portal entry ({formatCount(s?.convertedOrClosed)} GPs).
            </>
          }
          value={formatCount(s?.totalGps ?? s?.existingGps)}
          unit="GPs"
          caption={`Existing ${formatCount(s?.existingGps)} + New ${formatCount(s?.newGps)}`}
          total={s?.totalGps}
          bar={[
            { label: "Existing GPs", value: s?.existingGps ?? 0, color: C.blue },
            { label: "New GPs", value: s?.newGps ?? 0, color: C.aqua },
          ]}
          breakdown={[
            { label: "Existing GPs", value: s?.existingGps ?? null, color: C.blue, showShare: true },
            { label: "New GPs", value: s?.newGps ?? null, color: C.aqua, showShare: true },
            { label: "Revised existing GPs", value: s?.revisedExisting ?? null, color: C.violet },
          ]}
        />
        <StatCard
          compact
          dense
          loading={L}
          className="col-span-2 md:col-span-6"
          layout="split"
          icon={Wrench}
          tone={C.orange}
          label="AMC GPs"
          info={
            <>
              GPs whose AMC date is on or before the week end. <b>AMC</b> = original AMC list, <b>Incremental</b> = added via incremental letter.
              <br />
              <b>Non-AMC</b> = revised existing GPs not yet under AMC.
            </>
          }
          value={formatCount(s?.amcGps)}
          unit="GPs"
          caption={s?.amcPct != null ? `${s.amcPct.toFixed(1)}% of revised existing GPs` : undefined}
          total={s?.revisedExisting}
          bar={[
            { label: "AMC", value: s?.amcOriginalGps ?? 0, color: C.orange },
            { label: "Incremental", value: s?.incrementalGps ?? 0, color: C.yellow },
            { label: "Non-AMC", value: s?.nonAmcGps ?? 0, color: "var(--na)" },
          ]}
          breakdown={[
            { label: "AMC (original)", value: s?.amcOriginalGps ?? null, color: C.orange, showShare: true },
            { label: "Incremental", value: s?.incrementalGps ?? null, color: C.yellow, showShare: true },
            { label: "Non-AMC", value: s?.nonAmcGps ?? null, color: "var(--na)", showShare: true },
          ]}
          href={amcHref}
          linkLabel="View AMC GP details"
        />
      </KpiRow>

      <KpiRow title="Uptime (MTD)">
        <StatCard
          compact
          dense
          loading={L}
          className="md:col-span-3"
          icon={Activity}
          tone={C.good}
          label={`GPs Above ${THRESHOLDS.healthy}% (MTD)`}
          info={`AMC GPs with month-to-date availability above ${THRESHOLDS.healthy}% (exactly ${THRESHOLDS.healthy}% counts in the 95–${THRESHOLDS.healthy}% band, as in the workbook). MTD = mean of daily values from the 1st of the month (or the GP's AMC date) — same formula as the workbook.`}
          value={formatCount(s?.gpsAbove98)}
          unit="GPs"
          caption={mtd}
          href={listHref("gps-above-98")}
          linkLabel={KPI_LISTS["gps-above-98"].linkLabel}
        />
        <StatCard
          compact
          dense
          loading={L}
          className="md:col-span-3"
          icon={AlertOctagon}
          tone={C.critical}
          label="GPs at 0% (MTD)"
          info="AMC GPs with exactly 0% month-to-date availability. GPs that did not report (NA) are counted separately, never as 0%."
          value={formatCount(s?.gpsAtZero)}
          unit="GPs"
          caption={s ? `${mtd} · ${formatCount(s.naGps)} not reported (NA)` : mtd}
          href={listHref("gps-at-zero")}
          linkLabel={KPI_LISTS["gps-at-zero"].linkLabel}
        />
        <StatCard
          compact
          dense
          loading={L}
          className="md:col-span-3"
          icon={TrendingDown}
          tone={C.serious}
          label={`GPs Below ${THRESHOLDS.penalty}% (MTD)`}
          info={`AMC GPs with month-to-date availability below ${THRESHOLDS.penalty}% (0% included; NA not counted). The MTD value is rounded to 2 decimals first, as in the O&M sheet's "GP Uptime Performance (AMC GPs)" table (all bands below ${THRESHOLDS.penalty}% added up).`}
          value={formatCount(s?.gpsBelowPenalty)}
          unit="GPs"
          caption={s ? [s.reportingGps ? `${((s.gpsBelowPenalty / s.reportingGps) * 100).toFixed(1)}% of ${formatCount(s.reportingGps)} reporting GPs` : null, byState((d) => d.gpsBelowPenalty)].filter(Boolean).join(" · ") : mtd}
          href={listHref("gps-below-90")}
          linkLabel={KPI_LISTS["gps-below-90"].linkLabel}
        />
        <StatCard
          compact
          dense
          loading={L}
          className="md:col-span-3"
          icon={Gauge}
          tone={C.serious}
          label={`Penalty-Prone Blocks <${THRESHOLDS.penalty}%`}
          info={`Blocks whose average AMC GP month-to-date availability is below ${THRESHOLDS.penalty}% (workbook definition "Penalty Prone Blocks <${THRESHOLDS.penalty}%").`}
          value={formatCount(s?.penaltyBlocks)}
          unit="Blocks"
          caption={
            <>
              {byState((d) => d.penaltyBlocks)}
              {s?.penaltyBlockGps != null && (
                // light and small: the GPs below the threshold inside these blocks
                <span className="mt-0.5 block text-[0.6875rem] font-normal text-subtle-foreground" title={`AMC GPs with month-to-date availability below ${THRESHOLDS.penalty}% inside these blocks`}>
                  {formatCount(s.penaltyBlockGps)} GPs &lt;{THRESHOLDS.penalty}% in these blocks
                </span>
              )}
            </>
          }
          href={listHref("penalty-blocks")}
          linkLabel={KPI_LISTS["penalty-blocks"].linkLabel}
        />
      </KpiRow>
    </div>
  );
}

function KpiRow({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <section aria-label={title} className="space-y-3">
      <h2 className="flex items-center gap-2.5 text-[0.8125rem] font-extrabold uppercase tracking-[0.08em] text-subheading">
        <span className="brand-gradient h-4 w-1 rounded-full" aria-hidden />
        {title}
        <span className="h-px flex-1 bg-border" aria-hidden />
      </h2>
      <div className="grid grid-cols-2 gap-3 sm:gap-4 md:grid-cols-6 xl:grid-cols-12">{children}</div>
    </section>
  );
}
