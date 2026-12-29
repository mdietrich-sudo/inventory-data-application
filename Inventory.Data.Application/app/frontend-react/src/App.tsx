import { useEffect, useState, useCallback, useRef } from "react";
import type { Bootstrap, Drill, Exception } from "./types";
import { getBootstrap, getRunInfo, getMe, apiPost, AccessDeniedError } from "./api";
import type { Me, RunResult } from "./api";
import { metrics, expectedRunDate, runDayLabel } from "./lib";
import { Dashboard } from "./Dashboard";
import { Workbench } from "./Workbench";
import { Closed } from "./Closed";
import { Drawer } from "./Drawer";
import { Sla } from "./Sla";
import { Admin } from "./Admin";

type View = "dashboard" | "workbench" | "closed" | "sla" | "admin";
const VIEWS: View[] = ["dashboard", "workbench", "closed", "sla", "admin"];

// Validation is a single blocking POST /api/run (no server-side progress stream), so we surface
// staged status text that advances on a timer — enough to show the run is live and touching Jira.
const RUN_STEPS = [
  "Scanning inventory data…",
  "Applying validation rules…",
  "Creating & updating Jira tickets…",
  "Auto-closing resolved exceptions…",
];
type RunStatus =
  | { phase: "running"; step: number }
  | { phase: "done"; result: RunResult }
  | { phase: "error"; message: string }
  | null;
// Views are hash-routed (#workbench, #sla, …) so they're deep-linkable / bookmarkable and each
// view can be loaded directly (incl. for headless UI verification). Unknown/empty hash → dashboard.
const viewFromHash = (): View => {
  const h = (typeof location !== "undefined" ? location.hash : "").replace(/^#\/?/, "");
  return (VIEWS as string[]).includes(h) ? (h as View) : "dashboard";
};

export function App() {
  const [data, setData] = useState<Bootstrap | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [view, setViewState] = useState<View>(viewFromHash);
  const setView = useCallback((v: View) => {
    setViewState(v);
    if (location.hash !== "#" + v) location.hash = v;   // reflect in the URL (fires hashchange → no-op re-set)
  }, []);
  const [drill, setDrill] = useState<Drill>(null);
  const [openPk, setOpenPk] = useState<number | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  // Signed-in user + RBAC role from /api/me (VIEWER_EMAILS, ADMIN_EMAILS, Okta groups; admin in local dev).
  const [me, setMe] = useState<Me | null>(null);
  const [meChecked, setMeChecked] = useState(false);
  const [accessDenied, setAccessDenied] = useState(false);
  useEffect(() => {
    getMe().then(setMe).catch((e) => {
      if (e instanceof AccessDeniedError) setAccessDenied(true);
      /* other failures: top bar just stays blank */
    }).finally(() => setMeChecked(true));
  }, []);
  const isAdmin = Boolean(me?.isAdmin || me?.roles?.includes("admin"));
  useEffect(() => {
    if (meChecked && view === "admin" && !isAdmin) setView("dashboard");
  }, [meChecked, view, isAdmin, setView]);

  const load = useCallback(async () => {
    try { setData(await getBootstrap()); } catch (e) { setErr(String(e)); }
  }, []);
  useEffect(() => {
    if (!meChecked || accessDenied) return;
    load();
  }, [load, meChecked, accessDenied]);

  // Daily-batch auto-refresh. The nightly run (the scheduler Function App → /api/run) rolls the
  // data forward; poll the cheap run date and, when it advances past what we're showing, swap the
  // new data in quietly. No banner and no click: view, filters, sort, selection and an open
  // exception (with any half-typed note) all survive, exactly as they do after an in-app action.
  // Also check when the tab regains focus, so someone returning in the morning sees fresh data
  // right away instead of up to one poll interval later.
  const runDateRef = useRef<string | null>(null);   // latest runDate we're displaying (avoids stale closure)
  useEffect(() => { runDateRef.current = data?.meta.runDate ?? null; }, [data]);
  useEffect(() => {
    const POLL_MS = 10 * 60 * 1000;
    let checking = false;
    const check = async () => {
      if (checking || document.visibilityState === "hidden") return;
      checking = true;
      try {
        const { runDate } = await getRunInfo();
        const cur = runDateRef.current;
        // A failed background fetch keeps the current screen (load() would replace it with an error).
        if (cur && runDate > cur) setData(await getBootstrap());
      } catch { /* transient error: try again next tick */ }
      finally { checking = false; }
    };
    const onVisible = () => { if (document.visibilityState === "visible") check(); };
    const id = setInterval(check, POLL_MS);
    document.addEventListener("visibilitychange", onVisible);
    window.addEventListener("focus", onVisible);
    return () => {
      clearInterval(id);
      document.removeEventListener("visibilitychange", onVisible);
      window.removeEventListener("focus", onVisible);
    };
  }, []);

  // Out-of-date banner: the auto-refresh above normally keeps the page current, so this only shows
  // when it couldn't (e.g. the Okta session lapsed overnight and the background check was bounced
  // to sign-in, or the nightly run itself didn't land). Re-evaluated each minute since "expected"
  // moves with the clock.
  const [expected, setExpected] = useState(() => expectedRunDate());
  useEffect(() => {
    const tick = () => setExpected(expectedRunDate());
    const id = setInterval(tick, 60 * 1000);
    document.addEventListener("visibilitychange", tick);
    return () => { clearInterval(id); document.removeEventListener("visibilitychange", tick); };
  }, []);

  // Keep the active view in sync with the URL hash (back/forward, manual edits, direct links).
  useEffect(() => {
    const onHash = () => setViewState(viewFromHash());
    window.addEventListener("hashchange", onHash);
    return () => window.removeEventListener("hashchange", onHash);
  }, []);

  // Sidebar navigation: always land on the tab itself, closing any open exception page.
  const goTo = (v: View) => { setOpenPk(null); setView(v); };
  const drillTo = (label: string, test: (e: Exception) => boolean) => { setDrill({ label, test }); setView("workbench"); };
  const ownerQueue = (name: string) => drillTo("Primary owner: " + name, (e) => e.primaryOwner === name);
  const openExc = (pk: number) => { setView("workbench"); setOpenPk(pk); };

  const runAction = async (label: string, path: string) => {
    setBusy(label);
    try { const r = await apiPost(path); await load(); return r; } finally { setBusy(null); }
  };

  // Run validation with a visible progress overlay: advance the step ticker on a timer while the
  // blocking POST is in flight, then show a completion summary (new / auto-closed ticket counts).
  const [runStatus, setRunStatus] = useState<RunStatus>(null);
  const runValidation = async () => {
    if (busy) return;
    setBusy("run");
    setRunStatus({ phase: "running", step: 0 });
    const stepper = setInterval(() => {
      setRunStatus((s) => s && s.phase === "running"
        ? { phase: "running", step: Math.min(s.step + 1, RUN_STEPS.length - 1) } : s);
    }, 1400);
    try {
      const started = await apiPost("/run");
      if (started && typeof started.ran === "string") {
        clearInterval(stepper);
        await load();
        setRunStatus({ phase: "done", result: started as RunResult });
        return;
      }
      // Async 202 Accepted: poll /api/runinfo until the background run finishes.
      let info = await getRunInfo();
      const deadline = Date.now() + 25 * 60 * 1000;
      while (info.running && Date.now() < deadline) {
        await new Promise((res) => setTimeout(res, 2500));
        info = await getRunInfo();
      }
      clearInterval(stepper);
      if (info.lastError) {
        setRunStatus({ phase: "error", message: info.lastError });
      } else if (info.lastResult) {
        await load();
        setRunStatus({ phase: "done", result: info.lastResult });
      } else {
        await load();
        setRunStatus({ phase: "error", message: "Validation run is still in progress; check back shortly." });
      }
    } catch (e) {
      clearInterval(stepper);
      setRunStatus({ phase: "error", message: String(e) });
    } finally {
      setBusy(null);
    }
  };

  // Esc leaves a text field, or closes the exception detail page. (No other keyboard shortcuts.)
  useEffect(() => {
    const h = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      const t = e.target as HTMLElement;
      if (t && t.matches && t.matches("input,select,textarea")) { (t as HTMLInputElement).blur(); return; }
      setOpenPk(null);
    };
    document.addEventListener("keydown", h);
    return () => document.removeEventListener("keydown", h);
  }, []);

  if (accessDenied) return <div style={{ padding: 24 }}>Access denied. Your account is not in an Inventory Data App viewer or admin role.</div>;
  if (err) return <div style={{ padding: 24, color: "var(--crit)" }}>Failed to load: {err}<br />Is the backend running on :8000?</div>;
  if (!data) return <div style={{ padding: 24, color: "var(--text-faint)" }}>Loading console…</div>;

  const m = metrics(data.exceptions, data.meta.runDate);
  // Badge = tickets closed since the latest validation run: what that run auto-closed (stamped with
  // its run date) plus anything resolved by hand afterwards, in the app or in Jira. The page itself
  // still lists every closed ticket.
  const closedLastRun = data.exceptions.filter((e) => !e.isOpen && !!e.resolved && e.resolved >= data.meta.runDate).length;
  const openException = openPk != null ? data.exceptions.find((e) => e.pk === openPk) || null : null;

  return (
    <div className="app">
      <div className="brand">
        <img className="logo" src="/apple-touch-icon.png" alt="Wonder" />
        <div><div className="name">Wonder DQ Console</div><div className="sub">Inventory Data-Quality</div></div>
      </div>

      <header className="topbar">
        {data.meta.runDate < expected && (
          <span className="stale-banner" role="status">
            Showing data from: <b>{runDayLabel(data.meta.runDate)}</b>
            <button type="button" onClick={() => location.reload()}>Reload</button>
          </span>
        )}
        <span className="spacer" />
      </header>

      <nav className="sidebar" aria-label="Primary">
        <div className="nav-section">Workspace</div>
        <NavItem active={view === "dashboard"} onClick={() => goTo("dashboard")} icon="▦" label="Reporting Dashboard" />
        <NavItem active={view === "workbench"} onClick={() => goTo("workbench")} icon="▤" label="Exception Workbench" badge={m.open} />
        <NavItem active={view === "closed"} onClick={() => goTo("closed")} icon="✓" label="Closed / Resolved" badge={closedLastRun} />
        <NavItem active={view === "sla"} onClick={() => goTo("sla")} icon="◷" label="Turnaround / SLA" />
        <div className="grow" />
        <div className="legend">
          Severity
          <div className="lg"><span className="sev-dot Urgent" /> Urgent · same day</div>
          <div className="lg"><span className="sev-dot High" /> High · 1d SLA</div>
          <div className="lg"><span className="sev-dot Medium" /> Medium · 2d SLA</div>
          <div className="lg"><span className="sev-dot Low" /> Low · 5d SLA</div>
        </div>
        {/* Admin sits apart from the day-to-day views, just above the signed-in user (bottom-left). */}
        <div className="nav-foot">
          {isAdmin && <NavItem active={view === "admin"} onClick={() => goTo("admin")} icon="⚙" label="Rule & Routing Admin" />}
          {me && (
            <div className="user" title={me.email ?? undefined}>
              <span className="avatar">{initials(me.name)}</span>
              <span className="who">
                <span className="name">{me.name}</span>
                {me.email && <span className="email">{me.email}</span>}
              </span>
              {me.authMode === "easyauth" && <a className="signout" href="/.auth/logout?post_logout_redirect_uri=/">Sign out</a>}
            </div>
          )}
        </div>
      </nav>

      <main className="main">
        {view === "dashboard" && <Dashboard data={data} drillTo={drillTo as any} />}
        {view === "workbench" && <Workbench data={data} drill={drill} clearDrill={() => setDrill(null)} onOpen={(e) => setOpenPk(e.pk)} refresh={load} />}
        {view === "closed" && <Closed data={data} onOpen={(e) => setOpenPk(e.pk)} />}
        {view === "sla" && <Sla data={data} drillTo={drillTo} ownerQueue={ownerQueue} openExc={openExc} />}
        {view === "admin" && isAdmin && <Admin data={data} refresh={load} busy={busy} onRun={runValidation} onSync={() => runAction("sync", "/sync")} />}
      </main>


      {openException && <Drawer data={data} exc={openException} onClose={() => setOpenPk(null)} refresh={load} />}
      {runStatus && (
        <div className="run-overlay" role="dialog" aria-modal="true" aria-label="Validation run">
          <div className="run-card">
            {runStatus.phase === "running" && (
              <>
                <h3><span className="spinner" /> Running validation…</h3>
                <p className="sub">Scanning inventory and updating Jira tickets — this can take a moment. You can keep this open.</p>
                <ul className="run-steps">
                  {RUN_STEPS.map((label, i) => {
                    const state = i < runStatus.step ? "done" : i === runStatus.step ? "active" : "";
                    return (
                      <li key={i} className={state}>
                        <span className="step-ico">
                          {state === "done" ? <span className="check">✓</span>
                            : state === "active" ? <span className="spinner sm" />
                            : <span className="pending" />}
                        </span>
                        {label}
                      </li>
                    );
                  })}
                </ul>
              </>
            )}
            {runStatus.phase === "done" && (
              <>
                <h3><span className="ok-check">✓</span> Validation complete</h3>
                <p className="sub">Run for <b>{runStatus.result.ran}</b></p>
                <div className="run-summary">
                  <div className="stat"><div className="n">{runStatus.result.new}</div><div className="l">New tickets</div></div>
                  <div className="stat"><div className="n">{runStatus.result.autoClosed}</div><div className="l">Auto-closed</div></div>
                  <div className="stat"><div className="n">{runStatus.result.seen}</div><div className="l">Open exceptions</div></div>
                  <div className="stat"><div className="n">{runStatus.result.scanned}</div><div className="l">Rows scanned</div></div>
                </div>
                <div className="actions"><button className="btn primary sm" onClick={() => setRunStatus(null)}>Done</button></div>
              </>
            )}
            {runStatus.phase === "error" && (
              <>
                <h3><span className="err-mark">⚠</span> Validation failed</h3>
                <div className="err">{runStatus.message}</div>
                <div className="actions"><button className="btn sm" onClick={() => setRunStatus(null)}>Close</button></div>
              </>
            )}
          </div>
        </div>
      )}
    </div>
  );
}

function NavItem({ active, onClick, icon, label, badge }: { active: boolean; onClick: () => void; icon: string; label: string; badge?: number }) {
  return <button className={"nav-item" + (active ? " active" : "")} onClick={onClick}><span className="nico">{icon}</span> {label}{badge != null && <span className="badge">{badge}</span>}</button>;
}

function initials(name: string): string {
  const parts = name.replace(/@.*/, "").split(/[\s._-]+/).filter(Boolean);
  return ((parts[0]?.[0] ?? "") + (parts.length > 1 ? parts[parts.length - 1][0] : "")).toUpperCase() || "?";
}
