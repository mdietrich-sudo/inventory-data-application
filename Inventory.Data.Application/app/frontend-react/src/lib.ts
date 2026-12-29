import type { Exception } from "./types";

export function countBy<T>(rows: T[], key: ((r: T) => string) | keyof T): Record<string, number> {
  const m: Record<string, number> = {};
  rows.forEach((r) => {
    const k = typeof key === "function" ? (key as (r: T) => string)(r) : String(r[key as keyof T]);
    m[k] = (m[k] || 0) + 1;
  });
  return m;
}

// Inventory movement category for an exception — the ledger l1/l2 action captured at validation
// time. PO-table-only errors (e.g. missing price) have no ledger movement → "Non-Movement Errors".
export function movementOf(e: Exception): string {
  return (e.snapshot && e.snapshot.movement) || "Non-Movement Errors";
}

export const statusClass = (s: string) => "st-" + s.replace(/[^A-Za-z]/g, "");

// Human-readable name for an error_type code, from the bootstrap errorTypes (falls back to the code).
export function labelFor(errorTypes: { type: string; label?: string }[], type: string): string {
  const m = errorTypes.find((t) => t.type === type);
  return (m && m.label) || type;
}

// Turn a raw snake_case snapshot/field key into a friendly display label
// ("order_type" → "Order Type"). Domain acronyms are cased explicitly; every
// other word is Title Cased.
const KEY_ACRONYMS: Record<string, string> = {
  po: "PO", sku: "SKU", uom: "UoM", ims: "IMS", id: "ID", utc: "UTC", pct: "%",
};
// Whole keys whose display name isn't just their words Title Cased.
const KEY_LABELS: Record<string, string> = { wonder_sku: "WSKU", wsku_quantity_change: "WSKU Quantity" };

export function humanizeKey(k: string): string {
  if (KEY_LABELS[k]) return KEY_LABELS[k];
  return k
    .split("_")
    .map((w) => KEY_ACRONYMS[w] ?? w.charAt(0).toUpperCase() + w.slice(1))
    .join(" ");
}

export function fmtNum(v: any): string {
  if (v == null) return "—";
  const n = Number(v);
  if (isNaN(n)) return String(v);
  return n.toLocaleString("en-US", { maximumFractionDigits: 2 });
}

export function metrics(exc: Exception[], runDate: string) {
  const open = exc.filter((e) => e.isOpen);
  const newToday = exc.filter((e) => (e.detectedOn || e.created) === runDate);
  const autoClosedToday = exc.filter((e) => e.autoClosed && e.resolved === runDate);
  const resolvedAll = exc.filter((e) => e.turnaround != null);
  const avgTat = resolvedAll.length ? resolvedAll.reduce((s, e) => s + (e.turnaround || 0), 0) / resolvedAll.length : 0;
  const withinAll = exc.filter((e) => (!e.isOpen ? e.withinSla : e.age <= e.slaTarget));
  const pctSla = exc.length ? Math.round((100 * withinAll.length) / exc.length) : 0;
  const breaching = open.filter((e) => !e.withinSla).length;
  return { open: open.length, newToday: newToday.length, autoClosedToday: autoClosedToday.length, avgTat, pctSla, withinCount: withinAll.length, total: exc.length, breaching };
}

export const SEVRANK: Record<string, number> = { Urgent: 0, High: 1, Medium: 2, Low: 3 };
export const SYS_PAL = ["#12934A", "#2563EB", "#F59E0B", "#DC2626", "#7C3AED", "#0891B2", "#DB2777", "#65A30D", "#78350F", "#475569"];

// ---- Stale-data check -------------------------------------------------------------------------
// The nightly run fires at 00:15 Pacific and covers the PRIOR Pacific day, so on Pacific day D the
// newest runDate should be D-1 once the run has had time to finish (~15 min; allow until 01:00).
// The page auto-refreshes itself when it can, so falling behind that means it couldn't (most often
// an Okta session that lapsed overnight) — App shows a banner with a reload button.
const RUN_DONE_HOUR_PT = 1;

const addDays = (iso: string, n: number) => {
  const d = new Date(iso + "T12:00:00Z");
  d.setUTCDate(d.getUTCDate() + n);
  return d.toISOString().slice(0, 10);
};

export function expectedRunDate(now: Date = new Date()): string {
  const p = Object.fromEntries(new Intl.DateTimeFormat("en-CA", {
    timeZone: "America/Los_Angeles", year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", hourCycle: "h23",
  }).formatToParts(now).map((x) => [x.type, x.value]));
  const todayPt = `${p.year}-${p.month}-${p.day}`;
  return addDays(todayPt, Number(p.hour) >= RUN_DONE_HOUR_PT ? -1 : -2);
}

// The day the run happened (runDate is the data day it covers, the day before): "Dec 28".
export const runDayLabel = (runDate: string) =>
  new Date(addDays(runDate, 1) + "T12:00:00Z").toLocaleDateString("en-US", { month: "short", day: "numeric", timeZone: "UTC" });

const SNAP_HIDE = new Set(["tolerance_pct", "uom_match", "status", "ordered_uom", "received_uom", "breached_at", "first_receipt", "last_receipt", "consumable_uom", "wsku_uom", "resolution"]);
// We identify items by WSKU now, not Consumable SKU. The consumable SKU stays in the snapshot (the
// auto-close rechecks key on it) but is hidden — except on the rules where the consumable SKU IS the
// thing to fix (the ERP cost ITEMID / the catalog's product SKU), and on older snapshots captured
// before the WSKU was added (so they still show some SKU).
const CONSUMABLE_SKU_KEYED = new Set(["WASTE_SKU_NO_COST", "CONSUMABLE_ZERO_COST", "PO_MISSING_UOM_CONVERSION"]);

// The snapshot fields the drawer shows for an exception, in snapshot order (also the export's columns).
export function visibleSnapKeys(exc: Exception): string[] {
  const snap = exc.snapshot || {};
  const hideConsumable = "wonder_sku" in snap && !CONSUMABLE_SKU_KEYED.has(exc.errorType);
  return Object.keys(snap).filter((k) => !SNAP_HIDE.has(k) && !(k === "consumable_sku" && hideConsumable));
}
