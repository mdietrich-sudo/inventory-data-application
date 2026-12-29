import { useState, useMemo, useRef, useEffect } from "react";
import type { Bootstrap, Drill, Exception } from "./types";
import { SEVRANK, statusClass, labelFor, humanizeKey, visibleSnapKeys, fmtNum } from "./lib";
import { apiPost } from "./api";
import { downloadXlsx, type Cell, type Sheet } from "./xlsx";

const COLS: { key: keyof Exception | "currentHolder"; label: string; cls?: string; num?: boolean }[] = [
  { key: "id", label: "Error ID", cls: "mono" },
  { key: "jiraStatus", label: "Status" },
  { key: "age", label: "Age (d)", cls: "num", num: true },
  { key: "runDate", label: "Run Date", cls: "mono" },
  { key: "errorType", label: "Error Type" },
  { key: "severity", label: "Severity" },
  { key: "facility", label: "Facility", cls: "mono" },
  { key: "system", label: "System" },
  { key: "entityKey", label: "Entity Key", cls: "mono" },
  { key: "team", label: "Routed Team" },
  { key: "primaryOwner", label: "Primary Owner" },
  { key: "currentHolder", label: "Assignee" },
  { key: "recurrence", label: "Recurrence", cls: "num", num: true },
];

export const sevPill = (s: string) => <span className={"pill sev sev-" + s}><span className={"sev-dot " + s} />{s}</span>;
export const statusPill = (s: string) => <span className={"status " + statusClass(s)}>{s}</span>;

// Excel export of selected exceptions: one sheet per error type, one row per exception — the
// identifying columns below, then every snapshot field the drawer shows (the drawer's key/value
// table, transposed). Numbers stay numeric; a NULL in the source data stays a visible "NULL".
const EXPORT_COLS: { label: string; get: (e: Exception) => Cell }[] = [
  { label: "Error ID", get: (e) => e.id },
  { label: "Date Detected", get: (e) => e.detectedOn || e.created },
  { label: "Age (d)", get: (e) => e.age },
  { label: "Facility", get: (e) => e.facility },
  { label: "System", get: (e) => e.system },
];
const UNIT_OF: Record<string, string> = { ordered_qty: "ordered_uom", received_qty: "received_uom", waste_qty: "consumable_uom", wsku_quantity_change: "wsku_uom" };

function exportCell(k: string, v: any, snap: Record<string, any>): Cell {
  if (v === null) return null;
  if (v === undefined) return undefined;
  if (typeof v === "number") return UNIT_OF[k] && snap[UNIT_OF[k]] ? `${fmtNum(v)} ${snap[UNIT_OF[k]]}` : v;   // same text as the drawer
  if (typeof v === "boolean") return v ? "Yes" : "No";
  if (typeof v === "object") return JSON.stringify(v);
  return String(v);
}

export function exportExceptions(list: Exception[], errorTypes: Bootstrap["errorTypes"], today: string) {
  const byType = new Map<string, Exception[]>();
  for (const e of list) byType.set(e.errorType, [...(byType.get(e.errorType) || []), e]);
  const fixed = new Set(EXPORT_COLS.map((c) => c.label.toLowerCase()));
  const sheets: Sheet[] = [...byType].map(([type, items]) => {
    const keys: string[] = [];
    for (const e of items) for (const k of visibleSnapKeys(e)) if (!keys.includes(k) && !fixed.has(humanizeKey(k).toLowerCase())) keys.push(k);
    return {
      name: labelFor(errorTypes, type),
      header: [...EXPORT_COLS.map((c) => c.label), ...keys.map(humanizeKey)],
      rows: items.map((e) => [...EXPORT_COLS.map((c) => c.get(e)), ...keys.map((k) => exportCell(k, (e.snapshot || {})[k], e.snapshot || {}))]),
    };
  });
  const title = sheets.length === 1 ? sheets[0].name : "Exceptions";
  downloadXlsx(`${title.replace(/[\\/:*?"<>|]/g, " ")} - ${today}.xlsx`, sheets);
}

const uniq = (exc: Exception[], key: keyof Exception) =>
  Array.from(new Set(exc.map((e) => e[key]).filter(Boolean) as string[])).sort();

export function Workbench({ data, drill, clearDrill, onOpen, refresh }: {
  data: Bootstrap; drill: Drill; clearDrill: () => void; onOpen: (e: Exception) => void; refresh: () => Promise<void>;
}) {
  const exc = data.exceptions;
  const [f, setF] = useState({ q: "", facility: "", system: "", errortypes: [] as string[], severity: "", status: "", team: "", owner: "" });
  const [sortKey, setSortKey] = useState<string>("severity");
  const [sortDir, setSortDir] = useState(1);
  const [sel, setSel] = useState<Set<number>>(new Set());

  const set = (k: string, v: string) => setF((p) => ({ ...p, [k]: v }));
  const setErrorTypes = (v: string[]) => setF((p) => ({ ...p, errortypes: v }));
  const clearFilters = () => { setF({ q: "", facility: "", system: "", errortypes: [], severity: "", status: "", team: "", owner: "" }); clearDrill(); };

  const rows = useMemo(() => {
    const out = exc.filter((e) => {
      // Open-only by default so triage stays clean — closed/auto-closed tickets live on the Closed
      // screen. A dashboard/SLA drill filters against all exceptions so those drilldowns still work.
      if (!drill && !e.isOpen) return false;
      if (drill && !drill.test(e)) return false;
      if (f.facility && e.facility !== f.facility) return false;
      if (f.system && e.system !== f.system) return false;
      if (f.errortypes.length && !f.errortypes.includes(e.errorType)) return false;
      if (f.severity && e.severity !== f.severity) return false;
      if (f.status && e.jiraStatus !== f.status) return false;
      if (f.team && e.team !== f.team) return false;
      if (f.owner && e.primaryOwner !== f.owner) return false;
      if (f.q) {
        const hay = (e.id + " " + e.entityKey + " " + e.jira + " " + e.errorType + " " + labelFor(data.errorTypes, e.errorType) + " " + e.primaryOwner + " " + e.currentHolder + " " + e.facility).toLowerCase();
        if (!hay.includes(f.q.toLowerCase())) return false;
      }
      return true;
    });
    out.sort((a, b) => {
      let va: any, vb: any;
      if (sortKey === "severity") { va = SEVRANK[a.severity]; vb = SEVRANK[b.severity]; }
      else { va = (a as any)[sortKey]; vb = (b as any)[sortKey]; }
      if (va < vb) return -1 * sortDir;
      if (va > vb) return 1 * sortDir;
      return b.age - a.age;
    });
    return out;
  }, [exc, drill, f, sortKey, sortDir]);

  // Denominator = the workbench's scope (open exceptions, plus any closed ones a drill pulls in),
  // not every exception ever raised — so unfiltered reads "11 of 11", not "11 of 24".
  const scopeCount = useMemo(() => exc.filter((e) => e.isOpen || (drill && drill.test(e))).length, [exc, drill]);

  const sort = (k: string) => { if (sortKey === k) setSortDir((d) => -d); else { setSortKey(k); setSortDir(1); } };
  const toggle = (pk: number) => setSel((p) => { const n = new Set(p); n.has(pk) ? n.delete(pk) : n.add(pk); return n; });
  const allChecked = rows.length > 0 && rows.every((r) => sel.has(r.pk));
  const toggleAll = () => setSel(allChecked ? new Set() : new Set(rows.map((r) => r.pk)));
  const selected = exc.filter((e) => sel.has(e.pk));
  // Export in the order the grid shows them; anything selected but now filtered out goes last.
  const exportSelected = () => {
    const order = new Map(rows.map((r, i) => [r.pk, i]));
    const list = [...selected].sort((a, b) => (order.get(a.pk) ?? 1e9) - (order.get(b.pk) ?? 1e9));
    exportExceptions(list, data.errorTypes, data.meta.today);
  };

  const bulkReassign = async () => {
    if (!selected.length) return;
    const who = prompt(`Reassign ${selected.length} exception(s) to (assignee name):`, "Sarah Chen");
    if (!who) return;
    await Promise.all(selected.map((e) => apiPost(`/exceptions/${e.pk}/assign`, { assignee: who })));
    setSel(new Set()); await refresh();
  };
  const bulkComment = async () => {
    if (!selected.length) return;
    const c = prompt(`Add a comment to ${selected.length} ticket(s) (posts to Jira):`, "Investigating batch root cause.");
    if (!c) return;
    await Promise.all(selected.map((e) => apiPost(`/exceptions/${e.pk}/comment`, { text: c })));
    setSel(new Set()); await refresh();
  };
  const bulkResolve = async () => { if (!selected.length) return; await Promise.all(selected.map((e) => apiPost(`/exceptions/${e.pk}/resolve`))); setSel(new Set()); await refresh(); };

  return (
    <section className="view active">
      <div className="page-head">
        <h1>Exception Workbench</h1>
        <p>Triage flagged validation errors from the latest runs. Filter, sort, multi-select for bulk actions, and click any row for the full snapshot, rule, ownership, and JIRA timeline.</p>
      </div>

      <div className="toolbar">
        <label className="flt">Search <input type="search" placeholder="Error ID, SKU, PO, JIRA…" value={f.q} onChange={(e) => set("q", e.target.value)} /></label>
        <span className="vline" />
        <label className="flt">Facility <Select v={f.facility} set={(v) => set("facility", v)} opts={uniq(exc, "facility")} all="All facilities" /></label>
        <label className="flt">System <Select v={f.system} set={(v) => set("system", v)} opts={uniq(exc, "system")} all="All systems" /></label>
        <div className="flt">Error type <MultiSelect sel={f.errortypes} setSel={setErrorTypes} opts={[...data.errorTypes].sort((a, b) => a.label.localeCompare(b.label)).map((t) => t.type)} all="All error types" labelFn={(o) => labelFor(data.errorTypes, o)} /></div>
        <label className="flt">Severity <Select v={f.severity} set={(v) => set("severity", v)} opts={["Urgent", "High", "Medium", "Low"]} all="All severities" /></label>
        <label className="flt">Status <Select v={f.status} set={(v) => set("status", v)} opts={uniq(exc, "jiraStatus")} all="All statuses" /></label>
        <label className="flt">Team <Select v={f.team} set={(v) => set("team", v)} opts={Object.keys(data.teams)} all="All teams" /></label>
        <label className="flt" title="Everything this person is accountable for — handed-off tickets included.">Primary owner <Select v={f.owner} set={(v) => set("owner", v)} opts={uniq(exc, "primaryOwner")} all="All owners" /></label>
        <span className="vline" />
        <button className="btn ghost sm" onClick={clearFilters}>Clear filters</button>
        <span className="spacer" />
        <span className="result-meta" dangerouslySetInnerHTML={{ __html: `Showing <b>${rows.length}</b> of <b>${scopeCount}</b> exceptions` }} />
      </div>

      {drill && (
        <div className="drillbar show">
          <span className="drill-from">Drilled from dashboard:</span>
          <span className="fchip">{drill.label}<button className="fchip-x" title="Clear" onClick={clearDrill}>✕</button></span>
        </div>
      )}

      {sel.size > 0 && (
        <div className="bulkbar" style={{ display: "flex" }}>
          <span className="count">{sel.size} selected</span>
          <button className="btn sm" onClick={bulkReassign}>Reassign…</button>
          <button className="btn sm" onClick={bulkComment}>Bulk comment…</button>
          <button className="btn sm" onClick={bulkResolve}>Mark resolved</button>
          <button className="btn sm" onClick={exportSelected} title="Download the selected exceptions as an Excel file, one sheet per error type">Export to Excel</button>
          <span className="spacer" />
          <button className="btn ghost sm" onClick={() => setSel(new Set())}>Clear selection</button>
        </div>
      )}

      <div className="grid-wrap">
        <table className="grid">
          <thead><tr>
            <th className="nosort checkcol"><input type="checkbox" aria-label="Select all" checked={allChecked} onChange={toggleAll} /></th>
            {COLS.map((c) => (
              <th key={c.key as string} className={c.num ? "num" : ""} onClick={() => sort(c.key as string)}>
                {c.label}{sortKey === c.key && <span className="arr">{sortDir > 0 ? "▲" : "▼"}</span>}
              </th>
            ))}
          </tr></thead>
          <tbody>
            {rows.map((e) => {
              const handed = e.currentHolder && e.currentHolder !== e.primaryOwner;
              return (
                <tr key={e.pk} className={"row" + (sel.has(e.pk) ? " selected" : "")} tabIndex={0} onClick={() => onOpen(e)}>
                  <td className="checkcol" onClick={(ev) => ev.stopPropagation()}>
                    <input type="checkbox" aria-label={"Select " + e.id} checked={sel.has(e.pk)} onChange={() => toggle(e.pk)} />
                  </td>
                  {COLS.map((c) => {
                    if (c.key === "severity") return <td key="severity">{sevPill(e.severity)}</td>;
                    if (c.key === "jiraStatus") return <td key="jiraStatus">{statusPill(e.jiraStatus)}</td>;
                    if (c.key === "currentHolder") return (
                      <td key="currentHolder">{handed ? <>{e.currentHolder}<span className="subtag" title={"Held " + e.heldDays + "d"}>↳ held {e.heldDays}d</span></> : ""}</td>
                    );
                    if (c.key === "errorType") return <td key="errorType">{labelFor(data.errorTypes, e.errorType)}</td>;
                    return <td key={c.key as string} className={c.cls || ""}>{String((e as any)[c.key])}</td>;
                  })}
                </tr>
              );
            })}
          </tbody>
        </table>
        {rows.length === 0 && <div className="empty">No exceptions match the current filters.</div>}
      </div>
    </section>
  );
}

export function Select({ v, set, opts, all, labelFn }: { v: string; set: (v: string) => void; opts: string[]; all: string; labelFn?: (o: string) => string }) {
  return (
    <select value={v} onChange={(e) => set(e.target.value)}>
      <option value="">{all}</option>
      {opts.map((o) => <option key={o} value={o}>{labelFn ? labelFn(o) : o}</option>)}
    </select>
  );
}

// Checkbox dropdown for filters that accept several values at once (e.g. Error type). Closes on
// outside-click / Esc; the trigger shows the single label, "N selected", or the "all" placeholder.
function MultiSelect({ sel, setSel, opts, all, labelFn }: {
  sel: string[]; setSel: (v: string[]) => void; opts: string[]; all: string; labelFn?: (o: string) => string;
}) {
  const [open, setOpen] = useState(false);
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!open) return;
    const onDown = (e: MouseEvent) => { if (ref.current && !ref.current.contains(e.target as Node)) setOpen(false); };
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") setOpen(false); };
    document.addEventListener("mousedown", onDown);
    document.addEventListener("keydown", onKey);
    return () => { document.removeEventListener("mousedown", onDown); document.removeEventListener("keydown", onKey); };
  }, [open]);
  const toggle = (o: string) => setSel(sel.includes(o) ? sel.filter((x) => x !== o) : [...sel, o]);
  const label = sel.length === 0 ? all : sel.length === 1 ? (labelFn ? labelFn(sel[0]) : sel[0]) : `${sel.length} selected`;
  return (
    <div className={"multiselect" + (open ? " open" : "")} ref={ref}>
      <button type="button" className={"ms-btn" + (sel.length ? " active" : "")} onClick={() => setOpen((o) => !o)}
        aria-haspopup="listbox" aria-expanded={open}>
        <span className="ms-label">{label}</span><span className="ms-caret">▾</span>
      </button>
      {open && (
        <div className="ms-pop" role="listbox" aria-multiselectable="true">
          {sel.length > 0 && <button type="button" className="ms-clear" onClick={() => setSel([])}>Clear selection ({sel.length})</button>}
          {opts.map((o) => (
            <label key={o} className="ms-opt">
              <input type="checkbox" checked={sel.includes(o)} onChange={() => toggle(o)} />
              <span>{labelFn ? labelFn(o) : o}</span>
            </label>
          ))}
        </div>
      )}
    </div>
  );
}
