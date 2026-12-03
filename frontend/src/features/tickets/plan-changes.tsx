"use client";

import { Loader2 } from "lucide-react";
import { useState } from "react";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogTitle } from "@/components/ui/overlays";
import { useApiQuery } from "@/hooks/use-api-query";
import { ticketApi, type TicketPlanChange, type TicketPlanMonth } from "@/lib/api";
import { cn } from "@/lib/utils/cn";

const KIND: Record<TicketPlanChange["kind"], { label: string; tone: string }> = {
  NEW: { label: "New", tone: "bg-good-soft text-good-text" },
  DATE: { label: "Date changed", tone: "bg-warning-soft text-warning-text" },
  REMOVED: { label: "Removed", tone: "bg-critical-soft text-critical-text" },
};
/** the date is the same, only the week in the Excel is another one */
const onlyWeek = (i: TicketPlanChange) => i.kind === "DATE" && i.oldDate === i.newDate;
const weekOf = (w?: string | null) => (w ? w.replace("W-", "Week ") : "—");
const day = (iso: string | null) => (iso ? new Date(`${iso}T00:00:00Z`).toLocaleDateString("en-IN", { day: "2-digit", month: "short", timeZone: "UTC" }) : "—");

/**
 * Admin Tickets: one line per month whose whole-month tickets differ from the latest master data (new GPs, changed dates,
 * removed GPs). Shown only when there is something to approve; nothing changes before the approval.
 */
export function PlanChangesBar({ tick, onChanged }: { tick: number; onChanged: (n: { ok: boolean; text: string }) => void }) {
  const q = useApiQuery(`ticket-plan-changes:${tick}`, () => ticketApi.getPlanChanges());
  const [open, setOpen] = useState<string | null>(null);
  const months = q.data?.months ?? [];
  if (!months.length) return null;
  const m = months.find((x) => x.month === open);
  return (
    <>
      {months.map((x) => {
        const n = (f: (i: TicketPlanChange) => boolean) => x.items.filter(f).length;
        const parts = (
          [
            [n((i) => i.kind === "NEW"), "new"],
            [n((i) => i.kind === "DATE" && !onlyWeek(i)), "date changed"],
            [n(onlyWeek), "week changed"],
            [n((i) => i.kind === "REMOVED"), "removed"],
          ] as const
        )
          .filter(([k]) => k)
          .map(([k, l]) => `${k} ${l}`);
        return (
          <div key={x.month} role="status" className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-warning/50 bg-warning-soft px-4 py-2 text-sm text-warning-text">
            <span>
              <b>
                {x.label}: {x.items.length} plan change{x.items.length === 1 ? "" : "s"}
              </b>{" "}
              in the latest Excel – {parts.join(" · ")}
            </span>
            <Button size="sm" variant="outline" onClick={() => setOpen(x.month)}>
              Review changes
            </Button>
          </div>
        );
      })}
      {m && (
        <ReviewDialog
          key={m.month}
          m={m}
          onClose={() => setOpen(null)}
          onDone={(text, ok) => {
            setOpen(null);
            onChanged({ ok, text });
          }}
        />
      )}
    </>
  );
}

function ReviewDialog({ m, onClose, onDone }: { m: TicketPlanMonth; onClose: () => void; onDone: (text: string, ok: boolean) => void }) {
  const [sel, setSel] = useState<Set<string>>(() => new Set(m.items.map((i) => i.id)));
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const all = sel.size === m.items.length;
  const approve = async () => {
    setBusy(true);
    setErr(null);
    try {
      const r = await ticketApi.applyPlanChanges(m.month, [...sel]);
      onDone(`${r.applied} plan change${r.applied === 1 ? "" : "s"} of ${m.label} approved.${r.skipped ? ` ${r.skipped} were no longer true and were left as they are.` : ""}`, true);
    } catch (e) {
      setErr(e instanceof Error ? e.message : "The changes could not be approved");
      setBusy(false);
    }
  };
  return (
    <Dialog open onOpenChange={(o) => !o && !busy && onClose()}>
      <DialogContent className="top-[5vh] max-h-[90dvh] max-w-6xl overflow-hidden p-0">
        <div className="border-b border-border px-5 py-3">
          <DialogTitle className="text-lg font-bold">Plan changes – {m.label}</DialogTitle>
          <DialogDescription className="text-[0.8125rem] text-muted-foreground">
            Nothing changes before you approve. A GP on which work has started never leaves its ticket. Every approval is recorded.
          </DialogDescription>
        </div>
        <div className="max-h-[62dvh] overflow-auto">
          <table className="w-full min-w-[66rem] text-[0.8125rem]">
            <thead className="sticky top-0 bg-muted text-left text-[0.6875rem] uppercase tracking-wide text-muted-foreground">
              <tr>
                <th className="px-3 py-2">
                  <input type="checkbox" aria-label="Select all" className="size-4 accent-[var(--primary)]" checked={all} onChange={() => setSel(all ? new Set() : new Set(m.items.map((i) => i.id)))} />
                </th>
                {["GP", "Area Manager / FE", "Change", "Old date", "New date", "Old week", "New week", "Work", "When approved"].map((h) => (
                  <th key={h} className="px-3 py-2 font-semibold">
                    {h}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {m.items.map((i) => (
                <tr key={i.id} className="border-t border-border align-top">
                  <td className="px-3 py-2">
                    <input
                      type="checkbox"
                      aria-label={`GP ${i.gpCode}`}
                      className="size-4 accent-[var(--primary)]"
                      checked={sel.has(i.id)}
                      onChange={() => {
                        const next = new Set(sel);
                        if (!next.delete(i.id)) next.add(i.id);
                        setSel(next);
                      }}
                    />
                  </td>
                  <td className="px-3 py-2">
                    <b>{i.gpCode}</b> <span className="text-muted-foreground">{i.gpName}</span>
                  </td>
                  <td className="px-3 py-2">
                    {i.am}
                    <span className="block text-[0.75rem] text-muted-foreground">{i.fe ?? "no FE in the matrix"}</span>
                  </td>
                  <td className="px-3 py-2">
                    <span className={cn("inline-block whitespace-nowrap rounded px-1.5 py-0.5 text-[0.6875rem] font-semibold", KIND[i.kind].tone)}>{onlyWeek(i) ? "Week changed" : KIND[i.kind].label}</span>
                  </td>
                  <td className="whitespace-nowrap px-3 py-2 tabular">{day(i.oldDate)}</td>
                  <td className={cn("whitespace-nowrap px-3 py-2 tabular", i.newDate !== i.oldDate && "font-semibold")}>{day(i.newDate)}</td>
                  <td className="whitespace-nowrap px-3 py-2">{weekOf(i.week)}</td>
                  <td className={cn("whitespace-nowrap px-3 py-2", i.newWeek !== i.week && "font-semibold")}>{weekOf(i.newWeek)}</td>
                  <td className="whitespace-nowrap px-3 py-2">{i.kind === "NEW" ? "—" : i.started ? "Started" : "Not started"}</td>
                  <td className="px-3 py-2">{i.note}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        {err && (
          <p role="alert" className="border-t border-border bg-critical-soft px-5 py-2 text-sm text-critical-text">
            {err}
          </p>
        )}
        <div className="flex items-center justify-between gap-2 border-t border-border px-5 py-3">
          <span className="text-[0.8125rem] text-muted-foreground">
            {sel.size} of {m.items.length} selected
          </span>
          <span className="flex gap-2">
            <Button variant="outline" onClick={onClose} disabled={busy}>
              Cancel
            </Button>
            <Button variant="primary" onClick={approve} disabled={busy || !sel.size}>
              {busy && <Loader2 className="animate-spin" />} Approve selected
            </Button>
          </span>
        </div>
      </DialogContent>
    </Dialog>
  );
}
