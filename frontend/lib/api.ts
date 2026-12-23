/**
 * Typed client for the scraper0 HTTP API (spec/api.md v1, spec/api-v2.md v2).
 *
 * The browser calls same-origin /v1/* which Next.js rewrites to the API, so the
 * s0_session cookie is first-party. Every request sends credentials, the CSRF
 * header and the selected tenant.
 */

// ---------------------------------------------------------------------------
// Types mirroring spec/api.md
// ---------------------------------------------------------------------------

export type ISODate = string;

export interface User {
  id: string;
  email: string;
  name: string;
  is_platform_admin: boolean;
}

export type TenantRole = "admin" | "member";

export interface TenantMembership {
  id: string;
  slug: string;
  name: string;
  role: TenantRole;
}

export type Zer0Role = "viewer" | "editor" | "admin";

export interface Me {
  user: User;
  tenants: TenantMembership[];
  /** This session's scraper0 role in Zer0. A viewer's session is read-only. */
  zer0_role: Zer0Role | null;
}

export type TenantStatus = "active" | "suspended" | string;

export interface Tenant {
  id: string;
  slug: string;
  name: string;
  status: TenantStatus;
  monthly_ai_budget_usd: number | null;
  ai_spend_this_month_usd: number;
  /** Shared-provider spend; the monthly budget caps this. BYO spend is uncapped. */
  ai_shared_spend_this_month_usd?: number;
}

export interface Member {
  user_id: string;
  email: string;
  name: string;
  role: TenantRole;
}

export interface ApiKey {
  id: string;
  name: string;
  prefix: string;
  created_at: ISODate;
  last_used_at: ISODate | null;
  revoked_at: ISODate | null;
}

export interface CreatedApiKey {
  id: string;
  name: string;
  prefix: string;
  key: string;
}

/** Every LLM call goes through router0. Older kinds may still be listed (disabled, never used). */
export type ProviderKind = "router0" | (string & {});

export interface ProviderPublic {
  id: string;
  name: string;
  kind: ProviderKind;
  model: string;
  vision_model: string | null;
  base_url: string | null;
  enabled: boolean;
  is_default: boolean;
  price_in_per_mtok: number | null;
  price_out_per_mtok: number | null;
  key_hint: string | null;
  scope: "shared" | "tenant";
}

export interface ProviderCreate {
  name: string;
  model: string;
  vision_model?: string;
  api_key: string;
  price_in_per_mtok?: number;
  price_out_per_mtok?: number;
}

export type ProviderPatch = Partial<ProviderCreate> & {
  enabled?: boolean;
  is_default?: boolean;
};

export interface ProvidersOverview {
  shared: ProviderPublic[];
  own: ProviderPublic[];
  active: ProviderPublic | null;
}

export interface ProviderTestResult {
  ok: boolean;
  latency_ms: number | null;
  error?: string;
}

export interface UsageDay {
  day: string;
  usd: number;
  calls: number;
}

export interface UsagePurpose {
  purpose: string;
  usd: number;
  calls: number;
}

export interface TenantUsage {
  total_usd: number;
  by_day: UsageDay[];
  by_purpose: UsagePurpose[];
  budget_usd: number | null;
}

export type FieldType = "text" | "datetime" | "url" | "image" | "number" | "bool" | "enum" | "address";
export const FIELD_TYPES: FieldType[] = ["text", "datetime", "url", "image", "number", "bool", "enum", "address"];

export interface EntityField {
  name: string;
  type: FieldType;
  required?: boolean;
  description?: string;
  choices?: string[];
  weight?: number;
}

export interface EntitySpec {
  name: string;
  description: string;
  fields: EntityField[];
  version: number;
  builtin: boolean;
}

/** `actions` is not typed in the spec; we accept plain names or {name, description}. */
export type ConnectorAction = string | { name: string; description?: string };

export interface Connector {
  name: string;
  source: string;
  description: string;
  actions: ConnectorAction[];
  needs_browser: boolean;
}

export function actionName(a: ConnectorAction): string {
  return typeof a === "string" ? a : a.name;
}

/**
 * Every scrape runs through an onboarded site + locked action: site_learn (learn / repair), site_refresh
 * (a read past its freshness, "Refresh now", a schedule), site_write, site_lookup (a lookup that runs as a job,
 * e.g. on a local runner). "connector" runs a code connector for a
 * v2 lookup or the legacy /api/v1/scrape. "crawl" and "ingest" only appear in old history.
 */
export type JobKind =
  | "site_refresh"
  | "site_learn"
  | "site_write"
  | "site_lookup"
  | "connector"
  | "crawl"
  | "ingest";
export const JOB_KINDS: JobKind[] = ["site_refresh", "site_learn", "site_write", "site_lookup", "connector"];
export type JobStatus = "queued" | "running" | "succeeded" | "failed" | "cancelled";
export const JOB_STATUSES: JobStatus[] = ["queued", "running", "succeeded", "failed", "cancelled"];
export const TERMINAL_STATUSES: JobStatus[] = ["succeeded", "failed", "cancelled"];

export interface JobProgress {
  message?: string | null;
  pages?: number;
  items?: number;
  llm_calls?: number;
  recipes_learned?: number;
  [k: string]: unknown;
}

export interface StoredCounts {
  created: number;
  updated: number;
  unchanged: number;
}

export interface AiResultInfo {
  calls?: number;
  cost_usd?: number;
  errors?: string[];
}

export interface IngestReportEntry {
  input: string;
  events: number;
  error: string | null;
}

/** result of a site_refresh job. */
export interface RefreshResult {
  site_id: string;
  action: string;
  version: number;
  count: number;
  stored: StoredCounts;
  ai?: AiResultInfo;
}

/** result for old crawl / ingest jobs (history only). */
export interface CrawlResult {
  entity?: string;
  items: Array<Record<string, unknown>>;
  stats: Record<string, unknown>;
  stored?: StoredCounts;
  ai?: AiResultInfo;
  /** ingest only */
  report?: IngestReportEntry[];
  /** ingest only */
  needs_review?: number;
}

/** result for connector jobs. */
export interface ConnectorResult {
  data: unknown;
  stored?: StoredCounts;
  ai?: AiResultInfo;
}

export interface Job {
  id: string;
  kind: JobKind;
  status: JobStatus;
  input: unknown;
  result: CrawlResult | ConnectorResult | RefreshResult | Record<string, unknown> | null;
  error: string | { code?: string; message?: string } | null;
  /** Machine-readable failure reason of a local-runner job (spec/local-runner.md); null for other jobs. */
  error_code?: string | null;
  progress: JobProgress | null;
  source_id: string | null;
  /** The site + action a site_* (or lookup connector) job ran for. */
  site_id?: string | null;
  action?: string | null;
  /** Items the run got (refresh: items read; learn: preview count); null for jobs without items. */
  items?: number | null;
  /** Refreshes: what the run did to the shared store. */
  stored?: { created: number; updated: number; unchanged: number } | null;
  created_at: ISODate;
  started_at: ISODate | null;
  finished_at: ISODate | null;
}

/** Not spelled out in the spec: assumed to be Job without input/result. */
export type JobSummary = Omit<Job, "input" | "result"> & Partial<Pick<Job, "input">>;

/** A schedule on an onboarded site action: the scheduler refreshes it every interval_minutes. */
export interface Source {
  id: string;
  name: string;
  site_id: string;
  action: string;
  interval_minutes: number;
  enabled: boolean;
  next_run_at: ISODate | null;
  /** id is null when the schedule joined another workspace's refresh (status only). */
  last_job: (Omit<JobSummary, "id"> & { id: string | null }) | null;
}

export interface SourceCreate {
  name: string;
  site_id: string;
  action: string;
  interval_minutes: number;
  enabled?: boolean;
}

/**
 * One stored item. Items belong to a site + action and are shared by every tenant; every refresh of that
 * action updates them.
 */
export interface Item {
  id: string;
  entity: string;
  item_key: string;
  data: Record<string, unknown>;
  site_id: string;
  action: string;
  /** The last job that saw it. */
  job_id: string | null;
  first_seen_at: ISODate;
  /** Any run that saw it, changed or not. */
  last_seen_at: ISODate;
  /** Its content last changed. */
  updated_at: ISODate;
  changed_at: ISODate;
}

export type ItemSort = "last_seen" | "updated" | "first_seen";

export interface ItemQuery {
  entity?: string;
  q?: string;
  site?: string;
  action?: string;
  sort?: ItemSort;
  limit?: number;
  offset?: number;
}

export interface ItemSiteCount {
  site_id: string;
  items: number;
}

export interface AdminTenant extends Tenant {
  members: number;
  created_at: ISODate;
}

export interface AccessRequest {
  id: string;
  name: string;
  email: string;
  organisation: string | null;
  use_case: string | null;
  status: "pending" | "approved" | "rejected" | string;
  created_at: ISODate;
}

export interface AdminUsage {
  total_usd: number;
  by_tenant: Array<{ tenant_id: string; slug: string; usd: number; calls: number }>;
  by_day: UsageDay[];
}

// ---------------------------------------------------------------------------
// v2: sites and actions (spec/api-v2.md)
// ---------------------------------------------------------------------------

export type ActionKind = "read" | "write";
export type ActionImplementation = "learned" | "code" | "render" | "plan";
/** Where an action's browser work happens: Cloud Run (default) or a person's paired local runner. */
export type RunOn = "cloud" | "local";
export type ActionStatus = "draft" | "locked" | "broken";
export type VersionStatus = "draft" | "locked" | "retired" | "broken";

/** JSON Schema objects; rendered as JSON, never interpreted beyond a peek at `properties`. */
export type JsonSchema = Record<string, unknown>;

export interface ActionSummary {
  name: string;
  kind: ActionKind;
  /** list (stored items) | lookup (input → output) | write */
  mode?: "list" | "lookup" | "write";
  status: ActionStatus;
  run_on?: RunOn;
}

// ---------------------------------------------------------------------------
// Monitoring (GET /v2/monitoring): what ran on each site, by version. Platform-wide.
// ---------------------------------------------------------------------------

export interface MonitoringTrigger {
  /** What was asked: read, refresh_now, learn, repair, lookup, write, schedule. null = before this was recorded. */
  by: string | null;
  /** Through what: api_key, dashboard, scheduler. */
  via: string | null;
  key: string | null;
  key_prefix: string | null;
  tenant: string;
  runs: number;
}

export interface MonitoringVersion {
  version: number | null;
  implementation: string | null;
  /** hard-coded | recipe | action plan | removed */
  label: string;
  status: string;
  locked_by: string | null;
  locked_at: ISODate | null;
  refresh: {
    runs: number;
    succeeded: number;
    failed: number;
    cancelled: number;
    in_progress: number;
    events_created: number;
    events_updated: number;
    events_unchanged: number;
    avg_events_read: number | null;
    last_events_read: number | null;
    avg_seconds: number | null;
    first_run: ISODate | null;
    last_run: ISODate | null;
    last_error: string | null;
    last_error_at: ISODate | null;
  };
  other: Record<"learn" | "lookup" | "write", { runs: number; failed: number }>;
  triggers: MonitoringTrigger[];
}

export interface MonitoringAction {
  action: string;
  kind: string | null;
  mode: string | null;
  status: string;
  locked_version: number | null;
  versions: MonitoringVersion[];
}

export interface MonitoringSite {
  site_id: string;
  name: string;
  base_url: string | null;
  events_created_by_implementation: Record<string, number>;
  actions: MonitoringAction[];
}

export interface MonitoringDay {
  site_id: string;
  action: string;
  version: number | null;
  /** IST calendar day, YYYY-MM-DD. */
  date: string;
  created: number;
  runs: number;
  failed: number;
}

export interface Monitoring {
  window_days: number | null;
  site_ids: string[];
  since: ISODate | null;
  until: ISODate | null;
  /** The custom range, as YYYY-MM-DD IST days; null when the window is "last N days". */
  from: string | null;
  to: string | null;
  generated_at: ISODate;
  truncated: boolean;
  sites: MonitoringSite[];
  daily: MonitoringDay[];
}

// ---------------------------------------------------------------------------
// Analytics (GET /v2/analytics): what was done, the exact errors, the attributes missing. Platform-wide.
// ---------------------------------------------------------------------------

export interface AnalyticsVersion {
  version: number;
  /** e.g. "v2 recipe" */
  label: string;
  implementation: string;
  status: string;
}

export interface AnalyticsAction {
  action: string;
  entity: string;
  /** read | write */
  kind: string;
  /** list | lookup | write */
  mode: string;
  /** "Events · read": named from the action's entity and kind. */
  label: string;
  locked_version: number | null;
  versions: AnalyticsVersion[];
}

export interface AnalyticsSite {
  site_id: string;
  name: string;
  actions: AnalyticsAction[];
}

export interface AnalyticsCard {
  label: string;
  entity: string;
  kind: string;
  mode: string;
  done: number;
  updated: number;
  /** writes whose outcome is unknown (the submit started and the run did not finish cleanly) */
  unknown: number;
  runs: number;
  failed: number;
}

export interface AnalyticsDay {
  /** IST day, YYYY-MM-DD */
  date: string;
  site_id: string;
  action: string;
  version: number | null;
  /** The card this belongs to, or "Learning and repair". */
  label: string;
  done: number;
  failed: number;
  /** attribute -> items stored without it */
  missing: Record<string, number>;
  /** attribute -> items dropped for lacking it (required attributes) */
  dropped: Record<string, number>;
}

export interface AnalyticsError {
  /** The exact text of the latest run that failed this way. */
  message: string;
  site_id: string;
  action: string;
  version: number | null;
  version_label: string;
  label: string;
  count: number;
  first_at: ISODate;
  last_at: ISODate;
  /** seen within the last 24 hours */
  recent: boolean;
  latest_job_id: string;
  outcome_unknown: boolean;
}

export interface AnalyticsAttributes {
  site_id: string;
  action: string;
  version: number | null;
  version_label: string;
  label: string;
  entity: string;
  /** reporting refresh runs in the window; the numbers below are from the latest of them */
  runs: number;
  last_at: ISODate;
  checked: number;
  missing: Record<string, number>;
  dropped: Record<string, number>;
}

export interface Analytics {
  window_days: number | null;
  since: ISODate | null;
  until: ISODate | null;
  generated_at: ISODate;
  truncated: boolean;
  filters: { action: string | null; site_ids: string[]; version: number | null };
  catalog: AnalyticsSite[];
  cards: AnalyticsCard[];
  run_time: { p50: number | null; p95: number | null; runs: number };
  daily: AnalyticsDay[];
  errors: AnalyticsError[];
  attributes: AnalyticsAttributes[];
  /** how many refresh runs reported attributes (older runs did not) */
  attribute_runs: { reporting: number; refresh_runs: number };
}

export interface SiteSummary {
  site_id: string;
  base_url: string;
  name: string;
  /** The default `run_on` of actions created later on this site (Phase 2); existing actions keep theirs. */
  run_on?: RunOn;
  actions: ActionSummary[];
}

/** Local-runner pacing of a site (per person and site): effective values and the built-in limits. */
export interface SitePacingValues {
  /** Minimum seconds between two local jobs of one person on this site. */
  min_interval_s: number;
  /** Local jobs per person per day (Asia/Kolkata) on this site. */
  daily_cap: number;
  /** Page loads (top-level navigations) per person per day on this site. Phase 3; absent on older servers. */
  daily_page_loads?: number;
}

export interface SitePacing extends SitePacingValues {
  /** The built-in values: an admin may only make them stricter (a larger interval, a smaller cap). */
  limits: SitePacingValues;
}

/** PATCH /v2/sites/{site_id}: `null` returns a pacing field to its built-in value. */
export interface SitePatch {
  run_on?: RunOn;
  pacing?: { min_interval_s?: number | null; daily_cap?: number | null; daily_page_loads?: number | null };
}

export interface Action {
  site_id: string;
  name: string;
  kind: ActionKind;
  /** Code actions such as lookups and writes may have no entity. */
  entity: string | null;
  implementation: ActionImplementation;
  run_on?: RunOn;
  seed_urls: string[];
  status: ActionStatus;
  locked_version: number | null;
  input_schema: JsonSchema | null;
  output_schema: JsonSchema | null;
  last_success_at: ISODate | null;
  last_failure_at: ISODate | null;
  consecutive_failures: number;
}

export interface Site extends Omit<SiteSummary, "actions"> {
  created_at: ISODate;
  created_by_tenant: string | null;
  actions: Action[];
  /** A plan of this site signs in (only a person's local runner can read it). Phase 2. */
  has_sign_in?: boolean;
  /** Local-runner pacing. Phase 2. */
  pacing?: SitePacing;
}

export interface VersionPreview {
  /** First 20 items. Either bare entity data or stored items ({id, updated_at, data}). */
  items: Array<Record<string, unknown>>;
  count: number;
  checked_at: ISODate | null;
}

export interface ActionVersion {
  version: number;
  status: VersionStatus;
  created_at: ISODate;
  locked_at: ISODate | null;
  locked_by: string | null;
  /** A read's item preview; a local write's last dry run (P5.7) as `{dry_run: …}`. */
  preview: VersionPreview | WritePreview | null;
  implementation_snapshot: Record<string, unknown> | null;
  /** A write plan: what it commits, types, attaches and verifies (P5.13). Absent for reads and older servers. */
  write_summary?: WriteSummary | null;
}

/** The item preview of a read version, or null for a write version's dry-run preview. */
export function itemPreview(p: ActionVersion["preview"]): VersionPreview | null {
  return p && typeof p === "object" && Array.isArray((p as VersionPreview).items) ? (p as VersionPreview) : null;
}

/** The last dry run of a local write version (P5.7 `action_versions.preview.dry_run`), or null. */
export function dryRunPreview(p: ActionVersion["preview"]): DryRunPreview | null {
  const d = p && typeof p === "object" ? (p as WritePreview).dry_run : undefined;
  return d && typeof d === "object" ? d : null;
}

// ---------------------------------------------------------------------------
// Local writes: dry runs, write summaries and failure evidence (spec/local-runner.md P5.5 to P5.9, P5.13)
// ---------------------------------------------------------------------------

/** `write_summary.commit`: the commit step (P5.13). `target` is the server's words for its first alternative. */
export interface WriteSummaryCommit {
  step: string | null;
  /** describe() of the commit step, e.g. `clicks button "Schedule"`. */
  describe: string | null;
  /** The target in words: `button "Delete"`, `css input[aria-label='Date']`… */
  target: string | null;
}

/** `write_summary.types[]`: one `type` step: where it types, which inputs feed it, and its raw value template. */
export interface WriteSummaryType {
  step: string | null;
  target: string | null;
  /** Input names the value uses (`text` for `{input.text}`); empty when the value comes from vars. */
  inputs: string[];
  value: string | null;
}

/** `write_summary.attach[]`: one `upload` step. */
export interface WriteSummaryAttach {
  step: string | null;
  /** "image" today; null when the step names no kind. */
  kind: string | null;
  inputs: string[];
  max_mb: number | null;
}

/** `write_summary.verify`: the verify step and describe() of each of its steps. */
export interface WriteSummaryVerify {
  step: string | null;
  steps: string[];
}

/** `write_summary.dry_run`: the fields a dry run reads at the commit step and describe() of each discard step. */
export interface WriteSummaryDryRun {
  show: string[];
  discard: string[];
}

/** `write_summary(plan)` = {commit, types, attach, verify, dry_run} (P5.3, P5.13). */
export interface WriteSummary {
  commit: WriteSummaryCommit | null;
  types: WriteSummaryType[];
  attach: WriteSummaryAttach[];
  verify: WriteSummaryVerify | null;
  dry_run: WriteSummaryDryRun | null;
}

/** A write summary in words, for the lock dialog. Every string is plain text; nothing is raw JSON. */
export interface WriteSummaryText {
  commit: string | null;
  types: string[];
  attach: string[];
  /** "then re-reads the page to confirm it" plus each verify step in words; null when there is no verify step. */
  verify: { text: string; steps: string[] } | null;
  dryRun: { show: string[]; discard: string[] } | null;
}

/** Cut `s` to at most `max` characters at a word or selector boundary, never mid-token, with an ellipsis. */
export function clipText(s: string, max = 60): string {
  const t = s.replace(/\s+/g, " ").trim();
  if (t.length <= max) return t;
  const head = t.slice(0, max);
  let cut = -1;
  for (let i = head.length - 1; i >= Math.floor(max / 2); i--) {
    if (" ]),/".includes(head[i])) {
      cut = head[i] === " " ? i : i + 1;
      break;
    }
  }
  return `${(cut > 0 ? head.slice(0, cut) : head).trimEnd()}…`;
}

const ROLE_WORDS: Record<string, string> = {
  textbox: "text box",
  input: "field",
  textarea: "text box",
  a: "link",
  combobox: "field",
  listitem: "list item",
  alertdialog: "dialog",
};

function roleWords(role: string): string {
  return ROLE_WORDS[role] ?? role;
}

/** Split a selector into its compound parts at top-level descendant/child combinators (outside [], (), quotes). */
function cssCompounds(sel: string): string[] {
  const out: string[] = [];
  let cur = "";
  let depth = 0;
  let quote = "";
  for (const ch of sel) {
    if (quote) {
      if (ch === quote) quote = "";
    } else if (ch === "'" || ch === '"') quote = ch;
    else if (ch === "[" || ch === "(") depth++;
    else if (ch === "]" || ch === ")") depth = Math.max(0, depth - 1);
    else if (depth === 0 && (ch === " " || ch === ">" || ch === "~" || ch === "+")) {
      if (cur.trim()) out.push(cur.trim());
      cur = "";
      continue;
    }
    cur += ch;
  }
  if (cur.trim()) out.push(cur.trim());
  return out;
}

/** What one compound selector names: its role or tag, aria-label, test ids and :has-text, ignoring :has(...) parts. */
function compoundParts(compound: string) {
  const text = compound.match(/:has-text\(\s*(['"])(.*?)\1\s*\)/i)?.[2];
  let base = compound.replace(/:has-text\((?:[^()]|\([^()]*\))*\)/gi, "");
  while (/:(?:has|not|is|where)\(/i.test(base)) {
    const next = base.replace(/:(?:has|not|is|where)\((?:[^()]|\([^()]*\))*\)/gi, "");
    if (next === base) break;
    base = next;
  }
  return {
    label: base.match(/\[aria-label[*^$~|]?=\s*(['"])(.*?)\1/i)?.[2],
    role: base.match(/\[role=\s*(['"])(.*?)\1\]/i)?.[2],
    tag: base.match(/^([a-z][a-z0-9-]*)/i)?.[1]?.toLowerCase(),
    testIds: [...base.matchAll(/\[data-testid[*^$~|]?=\s*(['"])(.*?)\1\]/gi)].map((m) => m[2]),
    text,
  };
}

/** A CSS selector in words when it names a role or label (`text box "Text editor"`), else the selector clipped. */
function cssWords(css: string, max: number): string {
  const first = css.split(",")[0].trim();
  const parts = cssCompounds(first);
  const last = compoundParts(parts[parts.length - 1] ?? first);
  const kind = last.role ?? last.tag;
  const noun = kind ? roleWords(kind) : "element";
  const name = last.label ?? (last.testIds.length > 0 ? last.testIds.join(" ") : undefined);
  let words: string | null = null;
  if (name) words = `${noun} "${clipText(name, 40)}"`;
  else if (last.text) words = `${noun} showing "${clipText(last.text, 40)}"`;
  else if (kind) words = `the ${noun}`;
  if (parts.length > 1) {
    const outer = parts.slice(0, -1).map(compoundParts).reverse().find((x) => x.label || x.role);
    if (outer) {
      const where = outer.label ? `"${clipText(outer.label, 40)}"` : `the ${roleWords(outer.role as string)}`;
      words = `${words ?? "an element"} in ${where}`;
    }
  }
  return words ?? `the element at ${clipText(first, max)}`;
}

/** One target alternative (an object like `{role, name}` or `{css}`) in words. */
function altWords(alt: Record<string, unknown>, max: number): string | null {
  if (typeof alt.role === "string") {
    return typeof alt.name === "string" && alt.name ? `${roleWords(alt.role)} "${clipText(alt.name, 40)}"` : roleWords(alt.role);
  }
  for (const k of ["label", "text", "placeholder"] as const) {
    if (typeof alt[k] === "string") return `${k === "label" ? "field labelled" : k === "text" ? "element showing" : "field with placeholder"} "${clipText(alt[k] as string, 40)}"`;
  }
  if (typeof alt.test_id === "string") return `element "${clipText(alt.test_id, 40)}"`;
  if (typeof alt.css === "string") return cssWords(alt.css, max);
  return null;
}

/**
 * A step target in short words. Accepts the server's string (`button "Delete"`, `css …`, `label …`) or, defensively,
 * a target object or list of alternatives, preferring a role/name alternative and using CSS last.
 */
export function targetWords(target: unknown, max = 60): string | null {
  if (target === null || target === undefined || target === "") return null;
  if (typeof target === "string") {
    const t = target.trim();
    const m = t.match(/^(css|label|text|placeholder|test_id)\s+([\s\S]+)$/);
    if (m) return altWords({ [m[1]]: m[2] }, max);
    return clipText(t, max);
  }
  const alts: unknown[] = Array.isArray(target)
    ? target
    : typeof target === "object" && Array.isArray((target as { any?: unknown }).any)
      ? ((target as { any: unknown[] }).any)
      : [target];
  const objs = alts.filter((a): a is Record<string, unknown> => !!a && typeof a === "object" && !Array.isArray(a));
  const ranked = [
    ...objs.filter((a) => typeof a.role === "string"),
    ...objs.filter((a) => typeof a.role !== "string" && typeof a.css !== "string"),
    ...objs.filter((a) => typeof a.role !== "string" && typeof a.css === "string"),
  ];
  for (const a of ranked) {
    const w = altWords(a, max);
    if (w) return w;
  }
  return null;
}

/** Text that is (or contains) raw JSON or a truncated selector dump, which a person should not have to read. */
function looksRaw(s: string): boolean {
  return /[[{]\s*"|"\s*:\s*"|\{"/.test(s);
}

/** A placeholder template (`{input.text}`, `\n\n{input.link}`, `{vars.when.date}`) in words. */
function valueWords(value: string | null, plan?: unknown): string {
  if (!value) return "a value";
  const refs = [...value.matchAll(/\{([a-z_]+(?:\.[a-z0-9_]+)+)\}/gi)].map((m) => m[1]);
  if (refs.length === 0) return `"${clipText(value, 30)}"`;
  const words = refs.map((r) => {
    const [root, ...rest] = r.split(".");
    if (root === "input") return `input.${rest.join(".")}`;
    if (root === "vars") {
      const [varId, ...leaf] = rest;
      const what = leaf.length > 0 ? `the ${leaf.join(" ")}` : `the value of ${varId}`;
      const from = varSource(plan, varId);
      return from ? `${what} worked out from ${from}` : `${what} it works out (${rest.join(".")})`;
    }
    return r;
  });
  return words.join(" and ");
}

/** Which inputs a plan step with this id reads from (`{input.scheduled_at}` → "input.scheduled_at"), if known. */
function varSource(plan: unknown, varId: string): string | null {
  const steps = plan && typeof plan === "object" ? (plan as { steps?: unknown }).steps : undefined;
  if (!Array.isArray(steps)) return null;
  const st = steps.find((x) => x && typeof x === "object" && (x as { id?: unknown }).id === varId) as
    | { from?: unknown }
    | undefined;
  if (!st || typeof st.from !== "string") return null;
  const ins = [...st.from.matchAll(/\{input\.([a-z0-9_]+)\}/gi)].map((m) => `input.${m[1]}`);
  return ins.length > 0 ? ins.join(" and ") : null;
}

const VERBS: Record<string, string> = {
  click: "clicks",
  wait_for: "waits for",
  goto: "opens",
  extract: "reads the page",
  press: "presses a key",
  type: "types",
  fill: "fills",
  upload: "uploads",
  scroll: "scrolls",
  hover: "hovers over",
  select: "selects",
  pick: "picks",
};

/** One describe() line (`discard: click [{"role": "button", "name": "Discard"…`) in words: `clicks button "Discard"`. */
export function stepLineWords(line: string): string {
  const m = line.match(/^([\w-]+):\s*([\w-]+)\s*([\s\S]*)$/);
  if (!m) return clipText(line.replace(/\s*·\s*COMMIT$/, ""), 80);
  const [, id, verb, rawRest] = m;
  const rest = rawRest.replace(/\s*·\s*COMMIT$/, "").trim();
  let what = "";
  if (rest) {
    if (looksRaw(rest)) {
      const role = rest.match(/"role"\s*:\s*"([^"]+)"\s*,\s*"name"\s*:\s*"([^"]*)"/);
      const css = rest.match(/"css"\s*:\s*"((?:[^"\\]|\\.)*)"/);
      const bareRole = rest.match(/"role"\s*:\s*"([^"]+)"/);
      what = role
        ? (targetWords({ role: role[1], name: role[2] }) ?? "")
        : css
          ? cssWords(css[1].replace(/\\"/g, '"'), 50)
          : bareRole
            ? (targetWords({ role: bareRole[1] }) ?? "")
            : "";
    } else if (verb === "goto") {
      what = clipText(rest.replace(/^\{site\.base_url\}/, "").replace(/\{vars\.(?:[\w]+\.)*([\w]+)\}/g, "{$1}"), 70);
    } else if (verb === "pick") {
      const pm = rest.match(/^from\s+(?:vars\.)?(\S+)\s+where\s+(.*?)\s*(\((?:required|must be absent)\))?$/);
      if (pm) {
        const gone = pm[3] === "(must be absent)";
        return `checks the re-read list ${gone ? "no longer has" : "has"} the post, by ${pm[2]} (${id})`;
      }
      what = clipText(rest, 70);
    } else {
      what = clipText(rest, 70);
    }
  }
  const words = VERBS[verb] ?? verb;
  return `${words}${what ? ` ${what}` : ""} (${id})`;
}

/** A write summary in words for the lock dialog (P5.13). `plan` (the version's snapshot) names where vars come from. */
export function writeSummaryText(s: WriteSummary, plan?: unknown): WriteSummaryText {
  let commit: string | null = null;
  if (s.commit) {
    const d = typeof s.commit.describe === "string" ? s.commit.describe.trim() : "";
    if (d && !looksRaw(d)) commit = d;
    else {
      const verb = d.match(/^[\w-]+:\s*([\w-]+)/)?.[1];
      const t = targetWords(s.commit.target);
      commit = t ? `${VERBS[verb ?? "click"] ?? "clicks"} ${t}` : d ? stepLineWords(d) : null;
    }
  }
  const types = (s.types ?? []).map((t) => {
    const into = targetWords(t.target) ?? "a field";
    const what = t.inputs && t.inputs.length > 0 ? t.inputs.map((i) => `input.${i}`).join(" and ") : valueWords(t.value, plan);
    return `types ${what} into ${into}`;
  });
  const attach = (s.attach ?? []).map((a) => {
    const kind = a.kind ? `an ${a.kind}`.replace(/^an ([^aeiou])/i, "a $1") : "a file";
    const from = a.inputs && a.inputs.length > 0 ? ` from ${a.inputs.map((i) => `input.${i}`).join(" and ")}` : "";
    const cap = typeof a.max_mb === "number" ? ` (up to ${a.max_mb} MB)` : "";
    return `attaches ${kind}${from}${cap}`;
  });
  const verify = s.verify ? { text: "then re-reads the page to confirm it", steps: (s.verify.steps ?? []).map(stepLineWords) } : null;
  const dryRun = s.dry_run ? { show: s.dry_run.show ?? [], discard: (s.dry_run.discard ?? []).map(stepLineWords) } : null;
  return { commit, types, attach, verify, dryRun };
}

/** P5.9: the summary of a job's evidence, in the job result and in every local error body. */
export interface Capture {
  event_id: string;
  step: string | null;
  code: string | null;
  has_screenshot: boolean;
  screenshot_bytes?: number;
  dom_bytes?: number;
  text_chars?: number;
}

/** GET /v1/jobs/{id}/evidence (P5.9). */
export interface JobEvidence {
  step: string | null;
  code: string | null;
  message: string | null;
  url: string | null;
  title: string | null;
  page_text: string | null;
  dom_excerpt: string | null;
  dom_truncated: boolean;
  screenshot: { mime: string | null; width: number | null; height: number | null; bytes: number | null; url: string } | null;
  /** Why there is no screenshot, e.g. "too_large" (over 400 KB even at JPEG quality 35). */
  screenshot_omitted?: string | null;
  captured_at: ISODate | null;
}

/** A dry run's result (P5.7): the job's `result.data`. */
export interface DryRun {
  dry_run: true;
  /** The commit step it stopped at, or null when the commit step was skipped by its `when`. */
  stopped_at: string | null;
  /** describe() of the commit step: what a real run would click. */
  would_commit: string | null;
  /** What `dry_run.show` read at the commit step (identity, text, scheduled line…). */
  shown: Record<string, unknown>;
  discarded: boolean;
  output_so_far: Record<string, unknown>;
}

/** The version's last dry run, kept in `action_versions.preview.dry_run` (P5.7). */
export interface DryRunPreview {
  ok: boolean;
  job_id: string;
  at: ISODate;
  by: string;
  input: Record<string, unknown>;
  stopped_at: string | null;
  would_commit: string | null;
  shown: Record<string, unknown> | null;
  discarded: boolean;
  error: { code: string; message: string; step: string | null } | null;
  capture: Capture | null;
}

export interface WritePreview {
  dry_run?: DryRunPreview;
}

export interface DryRunRequest {
  input: Record<string, unknown>;
  /** Dashboard: omitted (your own runner). An API key must name it. */
  run_as?: string;
  /** 0–300, default 25: a slower run answers 202 with the job id. */
  timeout_s?: number;
}

export type DryRunResult =
  | { job_id: string; version: number; run_as: string; status: "succeeded"; dry_run: DryRun; usage?: RunUsage }
  | { job_id: string };

/** The `write` block of a local write job's result (P5.6). */
export interface WriteJobState {
  status: "running" | "succeeded" | "outcome_unknown" | "failed" | (string & {});
  submit_started: boolean;
  committed: boolean | null;
  verified: boolean | null;
}

export interface ActionContract {
  site_id: string;
  action: string;
  kind: ActionKind;
  run_on?: RunOn;
  version: number;
  input_schema: JsonSchema | null;
  output_schema: JsonSchema | null;
  endpoint: string;
  curl: string;
}

export interface ActionCreate {
  name: string;
  /** Optional for `implementation: "render"` (always a read lookup of entity "page"). */
  kind?: ActionKind;
  entity?: string;
  seed_urls?: string[];
  /** "render" creates a local render action (run_on "local"); omitted → a learned action. */
  implementation?: ActionImplementation;
}

export interface RefreshStarted {
  job_id: string;
  joined: boolean;
  visible: boolean;
}

export interface LearnStarted {
  job_id: string;
  version: number;
}

export interface ReadOptions {
  event_filter?: string;
  category_filter?: string;
  categories?: string[];
  include_online?: boolean;
  /** YYYY-MM-DD; default today (Asia/Kolkata). */
  from?: string;
}

export interface ReadRequest {
  options?: ReadOptions;
  freshness_hours?: number;
  timeout_s?: number;
}

export interface ReadItem {
  id: string;
  updated_at: ISODate;
  data: Record<string, unknown>;
}

export interface ReadResult {
  site_id: string;
  action: string;
  version: number;
  items: ReadItem[];
  complete: boolean;
  scraped_at: ISODate | null;
  refresh_job_id: string | null;
  health: "ok" | "broken";
  /** Set when the AI filter could not run (nothing was filtered out). */
  ai_error?: string | null;
}

export interface LookupRequest {
  input: Record<string, unknown>;
  auth?: Record<string, unknown>;
  timeout_s?: number;
  /**
   * Local actions only: the sign-in email of the person whose runner runs the job. Dashboard calls may omit
   * it (the server defaults to the signed-in person); ignored on cloud actions.
   */
  run_as?: string;
}

/**
 * 200 → output (local actions also name the job and the account; a local plan may add the calls it kept);
 * 202 (timed out) → only job_id.
 */
export type LookupResult =
  | {
      site_id: string;
      action: string;
      version: number;
      output: unknown;
      job_id?: string;
      run_as?: string;
      calls?: CapturedWire[];
      /** A local plan's usage counters (Phase 3). */
      usage?: RunUsage;
    }
  | { job_id: string };

/** What a local plan run used (spec/local-runner.md P3.6): page loads are top-level navigations. */
export interface RunUsage {
  page_loads?: number;
  scrolls?: number;
  expands?: number;
  menus?: number;
}

/** A safety stop of a local run (P3.5): what the runner saw and until when this person's reads are paused. */
export interface RunSafety {
  kind: "session_missing" | "logout" | "checkpoint" | "captcha" | "rate_limited" | (string & {});
  url?: string | null;
  cooldown_until?: ISODate | null;
  retry_after_s?: number | null;
}

// ---------------------------------------------------------------------------
// Local runners (spec/local-runner.md)
// ---------------------------------------------------------------------------

/** Derived on the server. Revoked runners are never listed. */
export type RunnerStatus = "pending" | "expired" | "online" | "offline";

export interface RunnerAccount {
  user_id: string;
  email: string;
  name: string;
}

export interface Runner {
  id: string;
  name: string;
  /** The person who paired it: the `run_as` account. */
  account: RunnerAccount;
  /** Belongs to the signed-in person. */
  mine: boolean;
  status: RunnerStatus;
  /** It has a job in status running. */
  busy: boolean;
  platform: string;
  agent_version: string;
  token_prefix: string | null;
  created_at: ISODate;
  paired_at: ISODate | null;
  last_seen_at: ISODate | null;
  /** Per-site sign-in state of the runner's Chrome profile, keyed by site id ({} until a site is checked). */
  sessions: Record<string, RunnerSession>;
  /** Per-site page loads today and any active cool-down of this runner's person (Phase 3; A73). */
  pacing?: Record<string, RunnerPacing>;
}

export interface RunnerPacing {
  page_loads_today: number;
  page_loads_cap: number;
  cooldown: { kind: string; until: ISODate } | null;
}

export interface RunnerSession {
  state: "ok" | "logged_out";
  checked_at: ISODate;
}

/** The pairing code is shown once; `uv run scraper0 agent pair <code>` trades it for the runner token. */
export interface RunnerPairing {
  runner: Runner;
  pairing_code: string;
  expires_at: ISODate;
}

/** One xhr/fetch a locally rendered page made. Credential headers never leave the runner. */
export interface CapturedWire {
  method: string;
  url: string;
  headers: Record<string, string>;
  body: string | null;
  status: number;
  content_type: string;
  response: string | null;
  secret_headers: string[];
  response_headers: Record<string, string>;
}

/** Output of a render action: the page as the runner's Chrome rendered it. */
export interface RenderWire {
  html: string;
  final_url: string;
  requests: CapturedWire[];
  opened: unknown[];
  dropped_responses: number;
}

export interface WriteRequest {
  input: Record<string, unknown>;
  auth?: Record<string, unknown>;
  force?: boolean;
  timeout_s?: number;
  /** A local write: the person whose runner writes (P5.5). */
  run_as?: string;
}

export type WriteResult =
  | {
      status: "succeeded";
      output: unknown;
      idempotency_key: string;
      job_id: string;
      replayed: boolean;
      run_as?: string;
      usage?: RunUsage;
    }
  | { status: "running"; idempotency_key: string; job_id: string; replayed?: boolean };

// ---------------------------------------------------------------------------
// Errors
// ---------------------------------------------------------------------------

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  /**
   * Other scalar fields of the error body as strings, e.g. `reason` (a runner error code), `job_id`,
   * `retry_after_s`, `limit` and `cooldown_kind` (runner_rate_limited).
   */
  readonly details: Record<string, string>;
  /** Object fields of a local-run error body (Phase 3): the safety stop, the partial output and usage. */
  readonly extra: ApiErrorExtra;

  constructor(
    status: number,
    code: string,
    message: string,
    details: Record<string, string> = {},
    extra: ApiErrorExtra = {},
  ) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.details = details;
    this.extra = extra;
  }
}

export interface ApiErrorExtra {
  safety?: RunSafety;
  partial?: { output?: unknown } | null;
  usage?: RunUsage;
  /** A local write or dry run that failed: the evidence summary (P5.9), or null when none was captured. */
  capture?: Capture | null;
}

export function errorMessage(err: unknown): string {
  if (err instanceof ApiError) return err.message;
  if (err instanceof Error) return err.message;
  return "Something went wrong.";
}

const STATUS_TEXT: Record<number, string> = {
  400: "The request was invalid.",
  401: "You need to sign in.",
  403: "You don't have permission to do that.",
  404: "Not found.",
  409: "That conflicts with something that already exists.",
  413: "The upload is too large.",
  422: "Some fields are invalid.",
  429: "Too many requests. Try again later.",
  502: "The upstream service failed.",
};


/** Friendly wording for the v2 error codes (spec/api-v2.md). */
const V2_MESSAGES: Record<string, (serverMessage: string, details: Record<string, string>) => string> = {
  site_not_onboarded: () => "This site hasn't been onboarded yet. Onboard it from the Sites page first.",
  action_not_available: () =>
    "This action has no locked version yet. Learn it, check the preview and lock a version first.",
  action_exists: () => "This site already has an action with that name. Use the existing one or pick another name.",
  invalid_input: (m) => `Some of the input is invalid${m ? `: ${m}` : "."}`,
  action_failed: (m) => `The action failed on the site${m ? `: ${m}` : "."}`,
  // A local write (P5.6) or a cloud write: a click may have happened. For a LinkedIn page post, look at its
  // scheduled posts first.
  outcome_unknown: (m) =>
    `The outcome is unknown: it may have been submitted or scheduled. Check the site (for a LinkedIn page, its scheduled posts) before trying again${
      m ? ` (${m})` : ""
    }.`,
  forbidden: () => "Only tenant admins can do that.",
  // Local runner failures (spec/local-runner.md "Failure reasons").
  runner_not_found: () => "That person has no paired local runner in this workspace. Add one on the Local runners page.",
  runner_offline: () => "The local runner is offline. Start it with `uv run scraper0 agent run`.",
  runner_busy: () => "The local runner is busy with another job. Try again in a moment.",
  runner_lost: () => "The local runner stopped responding while it ran the job. Check that it is still running.",
  // The server's message names the site and the `agent login` command; keep it when there is one.
  runner_needs_login: (m) =>
    m ||
    "The site is signed out in the runner's Chrome profile. Sign in in the runner's window, or stop the runner and run uv run scraper0 agent login <site_id>.",
  runner_rate_limited: (m, d) => {
    const n = d.retry_after_s;
    const wait = n ? `try again in ${waitText(Number(n))}` : "try again later";
    if (d.limit === "cooldown") {
      const why = d.cooldown_kind ? ` after a ${COOLDOWN_KINDS[d.cooldown_kind] ?? d.cooldown_kind}` : "";
      return `This person's reads of this site are paused${why}, so the account is not flagged: ${wait}.`;
    }
    // The server's message names the numbers ("… allows 2000 page loads per person a day: 1999 are used …").
    if (d.limit === "page_loads") return `${m || "Today's page loads on this site are used up."} Try again tomorrow (India time).`;
    // P5.8: the daily write cap (10 a day per person on LinkedIn).
    // The server's message names the cap ("linkedin-com allows 10 writes per person a day: try again after …").
    if (d.limit === "writes") return m || `This person has used today's writes on this site: ${wait} (after midnight India time).`;
    return d.limit === "daily"
      ? `This runner has reached today's limit of reads on this site: ${wait}.`
      : `This runner is paced on this site so the account is not overused: ${wait}.`;
  },
  // Safety stops (P3.5): the server's message says what the runner saw and until when reads are paused.
  site_rate_limited: (m) =>
    m || "LinkedIn answered with a rate limit, so the runner stopped at once. This person's reads are paused for a while.",
  site_captcha: (m) =>
    m || "The site showed a captcha: open the runner's window and solve it. This person's reads are paused for a while.",
  site_checkpoint: (m, d) =>
    m ||
    `LinkedIn showed a security check: open the runner's window and resolve it; reads are paused${
      d.cooldown_until ? ` until ${clockTime(d.cooldown_until)}` : " for a while"
    }.`,
  runner_session_missing: (m) =>
    m ||
    "The runner's Chrome profile has no sign-in for this site, so nothing was opened. Stop the runner and run uv run scraper0 agent login <site_id>.",
  runner_outdated: (m) =>
    m || "This runner's scraper0 is too old for this action. The runner app updates by itself: leave it open. From a checkout: update it and restart uv run scraper0 agent run.",
};

/** The cool-down kinds of P3.6, in words. */
export const COOLDOWN_KINDS: Record<string, string> = {
  rate_limited: "rate limit",
  captcha: "captcha",
  checkpoint: "security check",
  logout: "sign-out",
  error_streak: "run of errors",
};

/** "14:05" in the viewer's time zone (the server's messages use India time). */
export function clockTime(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

function waitText(s: number): string {
  if (!Number.isFinite(s) || s <= 0) return "a moment";
  if (s < 120) return `${Math.ceil(s)} s`;
  if (s < 7200) return `${Math.ceil(s / 60)} min`;
  return `${Math.round(s / 3600)} h`;
}

/** True when a v2 error with this code already carries friendly wording (so callers don't repeat the reason). */
export function hasFriendlyV2Message(code: string): boolean {
  return Object.prototype.hasOwnProperty.call(V2_MESSAGES, code);
}

/** Friendly wording for the /v1/runners dashboard endpoints. */
const RUNNER_MESSAGES: Record<string, string> = {
  runner_exists: "You already have a paired runner in this workspace. Revoke it first to pair another machine.",
  read_only: "Your access is read-only, so you can't change local runners.",
  forbidden: "Only the runner's owner or a workspace admin can do that.",
  not_found: "That runner no longer exists.",
};

function friendlyRunner(err: unknown): never {
  if (err instanceof ApiError && RUNNER_MESSAGES[err.code]) {
    throw new ApiError(err.status, err.code, RUNNER_MESSAGES[err.code], err.details);
  }
  throw err;
}

/** What a runner-side failure code means, for the reason shown next to a failed local job. */
export const RUNNER_REASONS: Record<string, string> = {
  runner_not_found: "No paired runner for that person in this workspace.",
  runner_offline: "The runner is offline.",
  runner_busy: "The runner is busy with another job.",
  runner_lost: "The runner stopped responding while it ran the job.",
  runner_needs_login: "The site is signed out in the runner's Chrome profile.",
  runner_session_missing: "The runner's Chrome profile has no sign-in for this site, so nothing was opened.",
  runner_outdated: "The runner's scraper0 is too old for this action. Update it and restart the runner.",
  site_rate_limited: "The site answered with a rate limit, so the runner stopped at once and reads are paused.",
  site_captcha: "The site showed a captcha, so the runner stopped at once and reads are paused.",
  site_checkpoint: "The site showed a security check, so the runner stopped at once and reads are paused.",
  site_http_error: "The site answered with an HTTP error, so the runner stopped.",
  page_budget: "The run reached its page-load budget and stopped.",
  url_blocked: "The runner refused the address: it is not a public one (its network guard).",
  off_site_redirect: "The page redirected to another site, so nothing was returned.",
  render_failed: "The page could not be loaded in the runner's Chrome.",
  job_timeout: "The job took too long on the runner.",
  browser_unavailable: "Chrome could not start on the runner, or its profile is in use by another process.",
  result_too_large: "The page was too large to send back.",
  payload_too_large: "The runner's result was too large for the server to accept.",
  invalid_render_options: "The action's saved render settings are not valid. Create and lock a new version of the action.",
  plan_failed: "A step of the plan failed on the page in the runner's Chrome.",
  invalid_plan: "The runner refused the plan, its input or the site's address.",
  plan_not_local: "This version of the plan cannot run on a local runner.",
  signed_in_site: "This site needs a sign-in, so a render action cannot run on it; use one of its plan actions.",
  unsupported_job: "The runner's agent is too old for this kind of job. Update it.",
  invalid_result: "The runner sent a result the server could not accept.",
  cancelled: "The job was cancelled.",
  // Phase 5: LinkedIn company-page writes and lookups.
  not_page_admin:
    "This LinkedIn account does not administer that page with the right to create posts, or LinkedIn has no such page. Nothing was done.",
  identity_mismatch:
    "The post composer did not show the company page as the author, so nothing was typed or posted.",
  commit_unconfirmed: "The server did not confirm the commit step, so nothing was clicked. It is safe to try again.",
  verify_failed:
    "The runner clicked, but could not find the result afterwards. It may have been scheduled: check the page's scheduled posts before trying again.",
  outcome_unknown:
    "It may have been scheduled: check the page's scheduled posts before trying again.",
  dry_run: "A dry run stops at the commit step and never clicks it.",
};

/** Rethrow an ApiError with a friendly v2 message; the code and status are kept. */
function friendlyV2(err: unknown): never {
  if (err instanceof ApiError) {
    const fn = V2_MESSAGES[err.code];
    const generic = STATUS_TEXT[err.status] === err.message;
    if (fn) {
      throw new ApiError(err.status, err.code, fn(generic ? "" : err.message, err.details), err.details, err.extra);
    }
  }
  throw err;
}

async function toApiError(res: Response): Promise<ApiError> {
  let code = `http_${res.status}`;
  let message = STATUS_TEXT[res.status] ?? `Request failed (${res.status}).`;
  const details: Record<string, string> = {};
  const extra: ApiErrorExtra = {};
  try {
    const body: unknown = await res.json();
    const e = (body as { error?: { code?: unknown; message?: unknown } } | null)?.error;
    if (e && typeof e === "object") {
      if (typeof e.code === "string") code = e.code;
      if (typeof e.message === "string" && e.message) message = e.message;
      for (const [k, v] of Object.entries(e)) {
        if (k === "code" || k === "message") continue;
        if (typeof v === "string") details[k] = v;
        else if (typeof v === "number" && Number.isFinite(v)) details[k] = String(v);
        else if (k === "safety" && v && typeof v === "object") extra.safety = v as RunSafety;
        else if (k === "partial" && (v === null || typeof v === "object")) extra.partial = v as ApiErrorExtra["partial"];
        else if (k === "usage" && v && typeof v === "object") extra.usage = v as RunUsage;
        else if (k === "capture" && (v === null || typeof v === "object")) extra.capture = v as Capture | null;
      }
      // The safety block's cool-down and wait, flattened so messages and hints can use them.
      const sf = extra.safety;
      if (sf && typeof sf.cooldown_until === "string" && !details.cooldown_until) details.cooldown_until = sf.cooldown_until;
      if (sf && typeof sf.retry_after_s === "number" && !details.retry_after_s) {
        details.retry_after_s = String(Math.ceil(sf.retry_after_s));
      }
    }
  } catch {
    // non-JSON body (e.g. proxy error page) — keep defaults
  }
  if (res.status === 502 && code === "http_502") message = "The API is unreachable right now.";
  if ((res.status === 429 || res.status === 503) && !details.retry_after_s) {
    const after = Number(res.headers.get("Retry-After"));
    if (Number.isFinite(after) && after > 0) details.retry_after_s = String(Math.ceil(after));
  }
  return new ApiError(res.status, code, message, details, extra);
}

// ---------------------------------------------------------------------------
// Tenant selection (persisted in localStorage)
// ---------------------------------------------------------------------------

const TENANT_KEY = "s0_tenant";

export function getStoredTenant(): string | null {
  if (typeof window === "undefined") return null;
  try {
    return window.localStorage.getItem(TENANT_KEY);
  } catch {
    return null;
  }
}

export function setStoredTenant(id: string | null): void {
  if (typeof window === "undefined") return;
  try {
    if (id) window.localStorage.setItem(TENANT_KEY, id);
    else window.localStorage.removeItem(TENANT_KEY);
  } catch {
    // storage unavailable — selection lasts for this page only
  }
  currentTenant = id;
}

let currentTenant: string | null = null;

function tenantHeader(): string | null {
  return currentTenant ?? getStoredTenant();
}

// ---------------------------------------------------------------------------
// Core request
// ---------------------------------------------------------------------------

type Query = Record<string, string | number | boolean | null | undefined>;

export function withQuery(path: string, query?: Query): string {
  if (!query) return path;
  const qs = new URLSearchParams();
  for (const [k, v] of Object.entries(query)) {
    if (v === undefined || v === null || v === "") continue;
    qs.set(k, String(v));
  }
  const s = qs.toString();
  return s ? `${path}?${s}` : path;
}

interface RequestOptions {
  method?: "GET" | "POST" | "PUT" | "PATCH" | "DELETE";
  body?: unknown;
  query?: Query;
  /** Skip the X-Tenant header (auth and public endpoints). */
  noTenant?: boolean;
  signal?: AbortSignal;
  /** Extra request headers (e.g. Idempotency-Key). */
  headers?: Record<string, string>;
}

export async function request<T>(path: string, opts: RequestOptions = {}): Promise<T> {
  const method = opts.method ?? "GET";
  const headers: Record<string, string> = {
    Accept: "application/json",
    "X-Requested-With": "scraper0",
    ...opts.headers,
  };
  const tenant = opts.noTenant ? null : tenantHeader();
  if (tenant) headers["X-Tenant"] = tenant;

  let body: BodyInit | undefined;
  if (opts.body instanceof FormData) {
    body = opts.body; // browser sets the multipart boundary
  } else if (opts.body !== undefined) {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(opts.body);
  }

  let res: Response;
  try {
    res = await fetch(withQuery(path, opts.query), {
      method,
      headers,
      body,
      credentials: "include",
      cache: "no-store",
      signal: opts.signal,
    });
  } catch (err) {
    if (err instanceof DOMException && err.name === "AbortError") throw err;
    throw new ApiError(0, "network_error", "Could not reach the server. Check your connection.");
  }

  if (!res.ok) throw await toApiError(res);
  if (res.status === 204) return undefined as T;
  const text = await res.text();
  if (!text) return undefined as T;
  try {
    return JSON.parse(text) as T;
  } catch {
    throw new ApiError(res.status, "invalid_response", "The server sent an unreadable response.");
  }
}

type Envelope<T> = { data: T };

async function data<T>(path: string, opts?: RequestOptions): Promise<T> {
  const res = await request<Envelope<T>>(path, opts);
  return res?.data as T;
}

const enc = encodeURIComponent;

// ---------------------------------------------------------------------------
// Endpoints
// ---------------------------------------------------------------------------

export const api = {
  // Public
  health: () => request<{ status: string; message: string; db: string; version: string }>("/api/health", { noTenant: true }),
  meta: () =>
    data<{ version: string; entities: string[]; connectors: Connector[] }>("/v1/meta", { noTenant: true }),
  requestAccess: (body: { name: string; email: string; organisation?: string; use_case?: string }) =>
    data<{ id: string; status: "pending" }>("/v1/access-requests", { method: "POST", body, noTenant: true }),

  // Auth: "Sign in with Google" via Zer0 is a browser redirect to /auth/zer0/start (see app/login).
  authConfig: () => data<{ google_sign_in: boolean }>("/v1/auth/config", { noTenant: true }),
  logout: () => request<void>("/v1/auth/logout", { method: "POST", noTenant: true }),
  me: (signal?: AbortSignal) => data<Me>("/v1/auth/me", { noTenant: true, signal }),

  // Tenant
  tenant: () => data<Tenant>("/v1/tenant"),
  members: () => data<Member[]>("/v1/members"),
  addMember: (email: string, role: TenantRole) =>
    data<Member>("/v1/members", { method: "POST", body: { email, role } }),
  removeMember: (userId: string) => request<void>(`/v1/members/${enc(userId)}`, { method: "DELETE" }),

  apiKeys: () => data<ApiKey[]>("/v1/api-keys"),
  createApiKey: (name: string) => data<CreatedApiKey>("/v1/api-keys", { method: "POST", body: { name } }),
  revokeApiKey: (id: string) => request<void>(`/v1/api-keys/${enc(id)}`, { method: "DELETE" }),

  providers: () => data<ProvidersOverview>("/v1/ai/providers"),
  createProvider: (body: ProviderCreate) => data<ProviderPublic>("/v1/ai/providers", { method: "POST", body }),
  updateProvider: (id: string, body: ProviderPatch) =>
    data<ProviderPublic>(`/v1/ai/providers/${enc(id)}`, { method: "PATCH", body }),
  deleteProvider: (id: string) => request<void>(`/v1/ai/providers/${enc(id)}`, { method: "DELETE" }),
  testProvider: (id: string) => data<ProviderTestResult>(`/v1/ai/providers/${enc(id)}/test`, { method: "POST" }),
  usage: (days = 30) => data<TenantUsage>("/v1/ai/usage", { query: { days } }),

  entities: () => data<EntitySpec[]>("/v1/entities"),
  saveEntity: (name: string, body: { description: string; fields: EntityField[] }) =>
    data<EntitySpec>(`/v1/entities/${enc(name)}`, { method: "PUT", body }),
  deleteEntity: (name: string) => request<void>(`/v1/entities/${enc(name)}`, { method: "DELETE" }),



  // Jobs (history; every scrape runs through a site action)
  jobs: (query?: { status?: string; kind?: string; limit?: number; before?: string }) =>
    data<JobSummary[]>("/v1/jobs", { query }),
  job: (id: string, signal?: AbortSignal) => data<Job>(`/v1/jobs/${enc(id)}`, { signal }),
  cancelJob: (id: string) => data<Job>(`/v1/jobs/${enc(id)}/cancel`, { method: "POST" }),
  /**
   * EventSource cannot send headers, so the selected tenant also travels as a
   * `tenant` query parameter (the API should accept it on this endpoint).
   */
  jobEventsUrl: (id: string) => withQuery(`/v1/jobs/${enc(id)}/events`, { tenant: tenantHeader() }),
  /** A local write's or dry run's failure evidence (P5.9); 404 not_found once it is older than 14 days. */
  jobEvidence: (id: string, signal?: AbortSignal) => data<JobEvidence>(`/v1/jobs/${enc(id)}/evidence`, { signal }),
  /**
   * The evidence screenshot for an <img src>. An image request cannot send X-Tenant, so the selected tenant
   * travels as a `tenant` query parameter (accepted on GETs, as for the event stream).
   */
  jobEvidenceScreenshotUrl: (id: string, path?: string) =>
    withQuery(path && path.startsWith("/v1/") ? path : `/v1/jobs/${enc(id)}/evidence/screenshot`, { tenant: tenantHeader() }),

  // Sources
  sources: () => data<Source[]>("/v1/sources"),
  createSource: (body: SourceCreate) => data<Source>("/v1/sources", { method: "POST", body }),
  updateSource: (id: string, body: Partial<SourceCreate>) =>
    data<Source>(`/v1/sources/${enc(id)}`, { method: "PATCH", body }),
  deleteSource: (id: string) => request<void>(`/v1/sources/${enc(id)}`, { method: "DELETE" }),
  runSource: (id: string) => data<Job | { id: null; kind: string; status: JobStatus }>(`/v1/sources/${enc(id)}/run`, { method: "POST" }),

  // Items
  items: async (query: ItemQuery) => {
    const res = await request<{ data: Item[]; total: number }>("/v1/items", { query: { ...query } });
    return { items: res.data ?? [], total: res.total ?? 0 };
  },
  itemSites: () => data<ItemSiteCount[]>("/v1/items/sites"),

  // Platform admin
  admin: {
    tenants: () => data<AdminTenant[]>("/v1/admin/tenants", { noTenant: true }),
    createTenant: (body: { slug: string; name: string; monthly_ai_budget_usd?: number; admin_email?: string }) =>
      data<{ tenant: AdminTenant; admin: Member | null }>("/v1/admin/tenants", {
        method: "POST",
        body,
        noTenant: true,
      }),
    updateTenant: (id: string, body: { name?: string; status?: string; monthly_ai_budget_usd?: number | null }) =>
      data<AdminTenant>(`/v1/admin/tenants/${enc(id)}`, { method: "PATCH", body, noTenant: true }),
    accessRequests: (status = "pending") =>
      data<AccessRequest[]>("/v1/admin/access-requests", { query: { status }, noTenant: true }),
    approveAccessRequest: (id: string, body: { slug: string; name?: string; monthly_ai_budget_usd?: number }) =>
      data<{ tenant: AdminTenant; admin: Member | null }>(`/v1/admin/access-requests/${enc(id)}/approve`, {
        method: "POST",
        body,
        noTenant: true,
      }),
    addTenantMember: (id: string, email: string, role: TenantRole = "admin") =>
      data<Member>(`/v1/admin/tenants/${enc(id)}/members`, {
        method: "POST",
        body: { email, role },
        noTenant: true,
      }),
    rejectAccessRequest: (id: string) =>
      request<unknown>(`/v1/admin/access-requests/${enc(id)}/reject`, { method: "POST", noTenant: true }),
    providers: () => data<ProviderPublic[]>("/v1/admin/ai/providers", { noTenant: true }),
    createProvider: (body: ProviderCreate) =>
      data<ProviderPublic>("/v1/admin/ai/providers", { method: "POST", body, noTenant: true }),
    updateProvider: (id: string, body: ProviderPatch) =>
      data<ProviderPublic>(`/v1/admin/ai/providers/${enc(id)}`, { method: "PATCH", body, noTenant: true }),
    deleteProvider: (id: string) =>
      request<void>(`/v1/admin/ai/providers/${enc(id)}`, { method: "DELETE", noTenant: true }),
    testProvider: (id: string) =>
      data<ProviderTestResult>(`/v1/admin/ai/providers/${enc(id)}/test`, { method: "POST", noTenant: true }),
    usage: (days = 30) => data<AdminUsage>("/v1/admin/usage", { query: { days }, noTenant: true }),
  },
};

// v2 responses keep their codes; messages are made friendly (see V2_MESSAGES).
const v2 = <T>(path: string, opts?: RequestOptions) => data<T>(path, opts).catch(friendlyV2);
const actionPath = (siteId: string, name: string) => `/v2/sites/${enc(siteId)}/actions/${enc(name)}`;

export const monitoringApi = {
  /**
   * Several sites (none = all) and either the last `days` (0 = all history) or a `from`..`to` range of IST days.
   * Platform-wide: every signed-in person sees the same numbers.
   */
  get: (query: { sites: string[]; days: number; from?: string; to?: string }) =>
    v2<Monitoring>("/v2/monitoring", {
      query: {
        site_id: query.sites.length ? query.sites.join(",") : undefined,
        days: query.days,
        from: query.from || undefined,
        to: query.to || undefined,
      },
      noTenant: true,
    }),
};

export const analyticsApi = {
  /**
   * `action` is an action name or "learn". `version` only with one site and one action. Either the last `days`
   * (0 = all history) or a `from`..`to` range of IST days. Platform-wide: everyone sees the same numbers.
   */
  get: (query: { action?: string; sites: string[]; version?: number; days: number; from?: string; to?: string }) =>
    v2<Analytics>("/v2/analytics", {
      query: {
        action: query.action || undefined,
        site_id: query.sites.length ? query.sites.join(",") : undefined,
        version: query.version,
        days: query.days,
        from: query.from || undefined,
        to: query.to || undefined,
      },
      noTenant: true,
    }),
};

export const sitesApi = {
  list: (q?: string) => v2<SiteSummary[]>("/v2/sites", { query: { q } }),
  /** `existing: true` means another tenant (or the platform) onboarded it already. */
  onboard: async (base_url: string) => {
    const res = await request<{ data: Site; existing?: boolean }>("/v2/sites", {
      method: "POST",
      body: { base_url },
    }).catch(friendlyV2);
    return { site: res.data, existing: !!res.existing };
  },
  get: (siteId: string) => v2<Site>(`/v2/sites/${enc(siteId)}`),
  /** Tenant admins: the default run_on of new actions and the local-runner pacing. */
  patchSite: (siteId: string, body: SitePatch) =>
    v2<Site>(`/v2/sites/${enc(siteId)}`, { method: "PATCH", body }),

  createAction: (siteId: string, body: ActionCreate) =>
    v2<Action>(`/v2/sites/${enc(siteId)}/actions`, { method: "POST", body }),
  action: (siteId: string, name: string) => v2<Action>(actionPath(siteId, name)),
  /** Tenant admins: where this action's browser work runs. */
  patchAction: (siteId: string, name: string, body: { run_on: RunOn }) =>
    v2<Action>(actionPath(siteId, name), { method: "PATCH", body }),
  learn: (siteId: string, name: string) => v2<LearnStarted>(`${actionPath(siteId, name)}/learn`, { method: "POST" }),
  repair: (siteId: string, name: string) => v2<LearnStarted>(`${actionPath(siteId, name)}/repair`, { method: "POST" }),
  /** Refresh the locked version now (joins a running refresh). `visible`: the job is in your workspace. */
  refresh: (siteId: string, name: string) =>
    v2<RefreshStarted>(`${actionPath(siteId, name)}/refresh`, { method: "POST" }),
  versions: (siteId: string, name: string) => v2<ActionVersion[]>(`${actionPath(siteId, name)}/versions`),
  lock: (siteId: string, name: string, version: number) =>
    v2<ActionContract>(`${actionPath(siteId, name)}/versions/${enc(String(version))}/lock`, { method: "POST" }),
  contract: (siteId: string, name: string) => v2<ActionContract>(`${actionPath(siteId, name)}/contract`),

  /** Everything stored for this site + action, whichever run (any tenant, v1 or v2) scraped it. */
  items: async (siteId: string, name: string, query: Omit<ItemQuery, "entity" | "site" | "action"> = {}) => {
    const res = await request<{ data: Item[]; total: number }>(`${actionPath(siteId, name)}/items`, { query: { ...query } })
      .catch(friendlyV2);
    return { items: res.data ?? [], total: res.total ?? 0 };
  },

  read: (siteId: string, name: string, body: ReadRequest = {}) =>
    v2<ReadResult>(`${actionPath(siteId, name)}/read`, { method: "POST", body }),
  lookup: (siteId: string, name: string, body: LookupRequest) =>
    v2<LookupResult>(`${actionPath(siteId, name)}/read`, { method: "POST", body }),
  /** Not used by the dashboard (writes run from callers; the dashboard dry-runs them); here for completeness. */
  write: (siteId: string, name: string, body: WriteRequest, idempotencyKey?: string) =>
    v2<WriteResult>(`${actionPath(siteId, name)}/write`, { method: "POST", body, headers: idempotencyKey ? { "Idempotency-Key": idempotencyKey } : undefined }),
  /**
   * P5.7: run a version of a local write up to its commit step on your own runner, never clicking it.
   * 200 → the dry run; 202 → `{job_id}` (follow GET /v1/jobs/{id}). Tenant admins only.
   */
  dryRun: (siteId: string, name: string, version: number, body: DryRunRequest) =>
    v2<DryRunResult>(`${actionPath(siteId, name)}/versions/${enc(String(version))}/dry-run`, { method: "POST", body }),
};

/** Local runners of this workspace (spec/local-runner.md "Dashboard API"). */
export const runnersApi = {
  /** Every unrevoked runner of the workspace; any member. */
  list: (signal?: AbortSignal) => data<Runner[]>("/v1/runners", { signal }).catch(friendlyRunner),
  /** The signed-in person's own runner; a pending or expired one is reused with a new code. */
  create: (name?: string) =>
    data<RunnerPairing>("/v1/runners", { method: "POST", body: name ? { name } : {} }).catch(friendlyRunner),
  revoke: (id: string) => request<void>(`/v1/runners/${enc(id)}`, { method: "DELETE" }).catch(friendlyRunner),
};
