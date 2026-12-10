// Shape of GET /api/bootstrap (mirrors the backend contract.build_bootstrap).
export interface Exception {
  pk: number;
  id: string;
  runDate: string;
  errorType: string;
  severity: "Urgent" | "High" | "Medium" | "Low";
  table: string;
  facility: string;
  system: string;
  entityKey: string;
  team: string;
  assignee: string;
  primaryOwner: string;
  currentHolder: string;
  heldSince: string;
  heldDays: number;
  jira: string;
  jiraStatus: string;
  created: string;
  detectedOn?: string;
  lastReceipt?: string | null;
  resolved: string | null;
  recurrence: number;
  snapshot: Record<string, any>;
  rule: string;
  timeline: { status: string; at: string; by: string }[];
  autoCloseNote?: string | null;   // the comment the run posted to Jira when it auto-closed the ticket
  notes: { by: string; at: string; text: string }[];
  age: number;
  turnaround: number | null;
  slaTarget: number;
  withinSla: boolean;
  isOpen: boolean;
  autoClosed: boolean;
  subAssign?: { toTeam: string; toPerson: string; at: string; byPerson: string; slaRemainingDays: number; note: string };
}

export interface Bootstrap {
  meta: { today: string; runDate: string; jiraProject: string; jiraBaseUrl: string | null };
  settings: { closedRetentionDays: number; closedPastWindow: number; xferNoPickDays: number; xferNotReceivedDays: number };
  facilities: { id: string; type: string }[];
  systems: string[];
  sourceTables: string[];
  movementTypes: string[];
  errorTypes: { type: string; label: string; rule: string; ruleType: string; owner: string; desc: string; plain: string }[];
  teams: Record<string, string[]>;
  slaTargets: Record<string, number>;
  rules: { id: string; name: string; type: string; errorType: string; target: string; severity: string; expression: string; enabled: boolean; wired?: boolean }[];
  routing: { errorType: string; team: string; assignee: string; project: string; component: string }[];
  thresholds: { errorType: string; errorLabel: string; facilityType: string; high: number; urgent: number }[];
  wasteActionCombos: { l1Action: string; l2Action: string; enabled: boolean }[];
  exceptions: Exception[];
  trend: { date: string; count: number; autoClosed: number }[];
  recurring: { fingerprint: string; errorType: string; facility: string; count30d: number; team: string; lastSeen: string; trend: string }[];
  wasteMonitoring?: boolean;   // false while the WASTE-DAILY rule is disabled (nothing is queried)
  wasteByLocation?: { facility: string; day: string; dollars: number; skus: number }[];
}

export type Drill = { label: string; test: (e: Exception) => boolean } | null;
