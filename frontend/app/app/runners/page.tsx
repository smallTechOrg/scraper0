"use client";

import Link from "next/link";
import { useEffect, useMemo, useRef, useState, type FormEvent, type ReactNode } from "react";
import { useConfirm } from "@/components/confirm";
import { Modal } from "@/components/modal";
import { useSession } from "@/components/session";
import {
  Alert,
  Badge,
  Button,
  Card,
  CardHeader,
  Checkbox,
  CodeBlock,
  CopyField,
  DataView,
  EmptyState,
  Field,
  Input,
  LoadingState,
  PageHeader,
  Select,
  Spinner,
  Switch,
  Table,
  Td,
  Th,
} from "@/components/ui";
import {
  api,
  ApiError,
  clockTime,
  COOLDOWN_KINDS,
  errorMessage,
  hasFriendlyV2Message,
  RUNNER_REASONS,
  runnersApi,
  sitesApi,
  TERMINAL_STATUSES,
  type Action,
  type CapturedWire,
  type JsonSchema,
  type RenderWire,
  type Runner,
  type RunnerPacing,
  type RunnerPairing,
  type RunSafety,
  type RunUsage,
  type SiteSummary,
} from "@/lib/api";
import { formatDate, jobErrorText, timeAgo } from "@/lib/format";
import { useAsync } from "@/lib/hooks";

const LIST_REFRESH_MS = 5000;
const PAIRING_REFRESH_MS = 2000;
const TEST_ACTION = "render_page";

function ComingSoon() {
  return <Badge tone="neutral">Coming soon</Badge>;
}

function Cmd({ children }: { children: string }) {
  return <code className="rounded bg-surface-2 px-1 py-0.5 font-mono text-xs">{children}</code>;
}

// ---------------------------------------------------------------------------
// Runner list
// ---------------------------------------------------------------------------

function RunnerStatusBadge({ runner }: { runner: Runner }) {
  switch (runner.status) {
    case "online":
      return (
        <Badge tone="success">
          <span className="size-1.5 rounded-full bg-current" aria-hidden />
          online
        </Badge>
      );
    case "offline":
      return <Badge tone="neutral">offline</Badge>;
    case "pending":
      return <Badge tone="warning">waiting for pairing</Badge>;
    case "expired":
      return <Badge tone="danger">pairing code expired</Badge>;
    default:
      return <Badge tone="neutral">{String(runner.status)}</Badge>;
  }
}

/** Page loads today and an active cool-down of this person on one site (P3.12). */
function PacingLine({ pacing }: { pacing: RunnerPacing }) {
  const cd = pacing.cooldown;
  const active = cd && new Date(cd.until).getTime() > Date.now();
  return (
    <span className="mt-1 block">
      <span className="text-muted">
        {pacing.page_loads_today.toLocaleString()} / {pacing.page_loads_cap.toLocaleString()} page loads today
      </span>
      {active && cd && (
        <span className="block font-medium text-danger" title={formatDate(cd.until)}>
          paused until {clockTime(cd.until)} ({COOLDOWN_KINDS[cd.kind] ?? cd.kind})
        </span>
      )}
    </span>
  );
}

/**
 * One badge per site in the runner's `sessions`: signed in (green) or signed out (red), checked_at as tooltip;
 * beside it the person's page loads today and any cool-down (`pacing`).
 */
function SessionBadges({ runner }: { runner: Runner }) {
  const sessions = runner.sessions ?? {};
  const pacing = runner.pacing ?? {};
  const siteIds = Array.from(new Set([...Object.keys(sessions), ...Object.keys(pacing)])).sort((a, b) =>
    a.localeCompare(b),
  );
  if (siteIds.length === 0) return <span className="text-xs text-subtle">none yet</span>;
  return (
    <ul className="flex flex-col gap-1.5">
      {siteIds.map((siteId) => {
        const sess = sessions[siteId];
        const ok = sess?.state === "ok";
        const checked = sess?.checked_at ? `Checked ${timeAgo(sess.checked_at)} (${formatDate(sess.checked_at)})` : "Not checked yet";
        return (
          <li key={siteId} className="text-xs">
            <span title={checked} className="inline-flex">
              {sess ? (
                <Badge tone={ok ? "success" : "danger"} className="font-mono">
                  {siteId}: {ok ? "signed in" : "signed out"}
                </Badge>
              ) : (
                <Badge tone="neutral" className="font-mono">
                  {siteId}
                </Badge>
              )}
            </span>
            {pacing[siteId] && <PacingLine pacing={pacing[siteId]} />}
            {sess && !ok && runner.mine && (
              <span className="mt-1 block text-subtle" title={`In a terminal: uv run scraper0 agent login ${siteId}`}>
                Sign in again from the runner app
              </span>
            )}
          </li>
        );
      })}
    </ul>
  );
}

function RunnerTable({
  list,
  canRevoke,
  onRevoke,
}: {
  list: Runner[];
  canRevoke: (r: Runner) => boolean;
  onRevoke: (r: Runner) => void;
}) {
  return (
    <Table>
      <thead>
        <tr>
          <Th>Name</Th>
          <Th>Account</Th>
          <Th>Status</Th>
          <Th>Last seen</Th>
          <Th>Agent</Th>
          <Th>Site sign-ins</Th>
          <Th>
            <span className="sr-only">Actions</span>
          </Th>
        </tr>
      </thead>
      <tbody>
        {list.map((r) => (
          <tr key={r.id} className="hover:bg-surface-2/60">
            <Td className="font-medium">
              {r.name}
              {r.mine && (
                <Badge tone="accent" className="ml-2">
                  you
                </Badge>
              )}
              {r.platform && <span className="block text-xs font-normal text-subtle">{r.platform}</span>}
            </Td>
            <Td className="text-muted">{r.account.email}</Td>
            <Td>
              <span className="inline-flex flex-wrap items-center gap-1.5">
                <RunnerStatusBadge runner={r} />
                {r.busy && (
                  <Badge tone="accent">
                    <span className="size-1.5 animate-pulse rounded-full bg-current" aria-hidden />
                    busy
                  </Badge>
                )}
              </span>
            </Td>
            <Td className="whitespace-nowrap text-muted">{r.last_seen_at ? timeAgo(r.last_seen_at) : "Never"}</Td>
            <Td className="whitespace-nowrap font-mono text-xs text-muted">{r.agent_version || "—"}</Td>
            <Td className="max-w-72">
              <SessionBadges runner={r} />
            </Td>
            <Td className="text-right">
              {canRevoke(r) && (
                <Button size="sm" variant="ghost" className="hover:text-danger" onClick={() => onRevoke(r)}>
                  Revoke
                </Button>
              )}
            </Td>
          </tr>
        ))}
      </tbody>
    </Table>
  );
}

// ---------------------------------------------------------------------------
// Add local runner
// ---------------------------------------------------------------------------

function countdown(ms: number): string {
  const s = Math.max(0, Math.ceil(ms / 1000));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

function AddRunnerModal({
  runners,
  onClose,
  onChanged,
}: {
  /** The page's runner list, polled every 2 s while this modal is open. */
  runners: Runner[];
  onClose: () => void;
  onChanged: () => void;
}) {
  const [name, setName] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [pairing, setPairing] = useState<RunnerPairing | null>(null);
  const [now, setNow] = useState(() => Date.now());
  const [origin, setOrigin] = useState("");
  /** The polled list has shown this runner since the code was issued (so its absence later means revoked). */
  const [seen, setSeen] = useState(false);

  useEffect(() => {
    setOrigin(window.location.origin);
  }, []);

  const pairingId = pairing?.runner.id;
  const listed = pairingId ? runners.find((r) => r.id === pairingId) : undefined;
  useEffect(() => {
    if (listed) setSeen(true);
  }, [listed]);

  useEffect(() => {
    if (!pairing) return;
    const t = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(t);
  }, [pairing]);

  async function create() {
    setBusy(true);
    setError(null);
    try {
      const created = await runnersApi.create(name.trim() || undefined);
      setNow(Date.now());
      // A new code is a new runner row: forget that the previous one was listed.
      setSeen(false);
      setPairing(created);
      onChanged();
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  function submit(e: FormEvent) {
    e.preventDefault();
    void create();
  }

  if (!pairing) {
    return (
      <Modal
        open
        onClose={() => !busy && onClose()}
        title="Add local runner"
        description="A runner is a program on your own machine. It opens pages in its own Chrome profile when this workspace asks it to."
        footer={
          <>
            <Button onClick={onClose} disabled={busy}>
              Cancel
            </Button>
            <Button type="submit" form="runner-form" variant="primary" loading={busy}>
              Get pairing code
            </Button>
          </>
        }
      >
        <form id="runner-form" onSubmit={submit} className="space-y-4">
          <Field label="Name" optional hint="A label shown until the machine pairs, e.g. Asha's MacBook. Once paired, the runner takes the machine's host name, or the --name you give the pair command.">
            {(id, hint) => (
              <Input
                id={id}
                data-autofocus
                aria-describedby={hint}
                maxLength={100}
                value={name}
                onChange={(e) => setName(e.target.value)}
              />
            )}
          </Field>
          <Alert tone="warning">
            Pairing a runner lets this workspace read pages as you, from your machine. What the runner returns is
            visible to the workspace&apos;s members. Your cookies and passwords never leave your machine.
          </Alert>
          <p className="text-sm text-muted">
            Your workspace can also schedule and delete posts on LinkedIn company pages you administer, through this
            runner.
          </p>
          {error && <Alert>{error}</Alert>}
        </form>
      </Modal>
    );
  }

  const live = listed ?? (seen ? null : pairing.runner);
  const remaining = new Date(pairing.expires_at).getTime() - now;
  const paired = !!live && (live.status === "online" || live.status === "offline");
  // Only the server's status says a code has expired; the local clock just drives the countdown.
  const expired = !!live && live.status === "expired";
  const pairCommand = `uv run scraper0 agent pair ${pairing.pairing_code}${origin ? ` --server ${origin}` : ""}`;

  let state: ReactNode;
  if (!live) {
    state = <Alert>This runner was revoked. Close this window and add it again.</Alert>;
  } else if (live.status === "online") {
    state = (
      <Alert tone="success">
        <strong className="font-semibold">Online.</strong> {live.name} is running and ready for jobs.
      </Alert>
    );
  } else if (paired) {
    state = (
      <Alert tone="accent">
        <strong className="font-semibold">Paired.</strong> The runner app shows as online within a few seconds. From a
        terminal, start it with <Cmd>uv run scraper0 agent run</Cmd>.
      </Alert>
    );
  } else if (expired) {
    state = (
      <Alert tone="warning">
        This pairing code has expired.{" "}
        <button type="button" className="underline" onClick={() => void create()} disabled={busy}>
          Get a new code
        </button>
      </Alert>
    );
  } else {
    state = (
      <div role="status" className="flex items-center gap-2 rounded-md bg-surface-2 px-3 py-2 text-sm text-muted">
        <Spinner className="size-4" />
        <span>Waiting for pairing…</span>
        <span className="ml-auto tabular-nums">
          {remaining > 0 ? `Code expires in ${countdown(remaining)}` : "Checking the code…"}
        </span>
      </div>
    );
  }

  return (
    <Modal
      open
      onClose={onClose}
      title="Pair your runner"
      description={
        paired
          ? "This machine is paired. Keep the runner running to take jobs."
          : "Do this on the computer that should do the browsing."
      }
      size="lg"
      footer={
        <Button variant="primary" onClick={onClose}>
          {paired ? "Done" : "Close"}
        </Button>
      }
    >
      <div className="space-y-4">
        {!paired && (
          <div className="space-y-1.5">
            <p className="text-sm font-medium">Pairing code</p>
            <CopyField value={pairing.pairing_code} label="Pairing code" />
            <p className="text-xs text-subtle">Works once, for 10 minutes. It is not shown again after you close this window.</p>
          </div>
        )}
        {!paired && (
          <div className="space-y-2">
            <p className="text-sm font-medium">Install the runner app and paste the code into it</p>
            <RunnerDownloads />
            <p className="text-xs text-subtle">
              It needs Google Chrome. Windows and macOS warn the first time you open it. On Windows choose More info, then
              Run anyway. On a Mac choose Open Anyway in System Settings, Privacy &amp; Security.
            </p>
          </div>
        )}
        <details className="text-sm">
          <summary className="cursor-pointer text-muted">Use a terminal instead</summary>
          <div className="mt-2 space-y-2">
            {/* Once paired the code is spent, so the pair command (which contains it) goes too. */}
            {!paired && <CodeBlock label="Pair command" code={pairCommand} />}
            <CodeBlock label="Run command" code="uv run scraper0 agent run" />
            <p className="text-xs text-subtle">
              Run {paired ? "it" : "both"} from the root of an up-to-date checkout of scraper0 (
              <Cmd>git pull && uv sync</Cmd>).
            </p>
          </div>
        </details>
        {state}
        {error && <Alert>{error}</Alert>}
      </div>
    </Modal>
  );
}

// The latest release's files (desktop/release_files.py names them; docs/runner-app.md).
const DOWNLOADS = "https://github.com/smallTechOrg/scraper0/releases/latest/download";
const RUNNER_APPS = [
  { label: "Windows", file: "scraper0-runner-windows.exe" },
  { label: "Mac (Apple silicon)", file: "scraper0-runner-mac-apple-silicon.dmg" },
  { label: "Mac (Intel)", file: "scraper0-runner-mac-intel.dmg" },
];

function RunnerDownloads() {
  return (
    <ul className="flex flex-wrap gap-2">
      {RUNNER_APPS.map((a) => (
        <li key={a.file}>
          <a
            href={`${DOWNLOADS}/${a.file}`}
            className="inline-flex rounded-md border border-border px-3 py-1.5 text-sm font-medium hover:bg-surface-2"
          >
            {a.label}
          </a>
        </li>
      ))}
    </ul>
  );
}

// ---------------------------------------------------------------------------
// Test your runner
// ---------------------------------------------------------------------------

interface LocalAction {
  key: string;
  site_id: string;
  site_name: string;
  base_url: string;
  action: string;
}

/** Locked local lookups only: a write is dry-run from its site page (A93), never run from here. */
function localActions(sites: SiteSummary[]): LocalAction[] {
  return sites.flatMap((s) =>
    s.actions
      .filter((a) => a.run_on === "local" && a.status === "locked" && a.kind !== "write" && a.mode !== "write")
      .map((a) => ({
        key: `${s.site_id}/${a.name}`,
        site_id: s.site_id,
        site_name: s.name || s.site_id,
        base_url: s.base_url,
        action: a.name,
      })),
  );
}

function isRenderWire(v: unknown): v is RenderWire {
  const o = v as Partial<RenderWire> | null;
  return !!o && typeof o === "object" && typeof o.html === "string" && typeof o.final_url === "string";
}

/** The address as typed (trimmed) when it parses as an http(s) URL, else null. `new URL()` is only a pre-check: its
 * rewritten form is never sent, because it can hide a mistake the server must see (e.g. a doubled paste
 * `https://a.comhttps://a.com` becomes `https://a.comhttps//a.com`, which the server's doubled-address check
 * would no longer recognise). */
function httpUrl(raw: string): string | null {
  const v = raw.trim();
  try {
    const u = new URL(v);
    return u.protocol === "http:" || u.protocol === "https:" ? v : null;
  } catch {
    return null;
  }
}

/** One input field of a plan action, from `input_schema.properties.input.properties`. */
interface PlanField {
  name: string;
  type: "string" | "number" | "boolean";
  integer: boolean;
  required: boolean;
  label: string;
  hint?: string;
  example?: string;
}

function asObject(v: unknown): Record<string, unknown> | null {
  return v && typeof v === "object" && !Array.isArray(v) ? (v as Record<string, unknown>) : null;
}

function planFields(schema: JsonSchema | null): PlanField[] {
  const input = asObject(asObject(schema?.properties)?.input);
  const props = asObject(input?.properties);
  if (!props) return [];
  const required = Array.isArray(input?.required) ? (input.required as unknown[]).filter((x) => typeof x === "string") : [];
  return Object.entries(props).map(([name, raw]) => {
    const p = asObject(raw) ?? {};
    const t = Array.isArray(p.type) ? p.type.find((x) => x !== "null") : p.type;
    const type = t === "number" || t === "integer" ? "number" : t === "boolean" ? "boolean" : "string";
    const examples = Array.isArray(p.examples) ? p.examples : [];
    const ex = p.example ?? examples[0];
    return {
      name,
      type,
      integer: t === "integer",
      required: required.includes(name),
      label: typeof p.title === "string" && p.title ? p.title : name,
      hint: typeof p.description === "string" && p.description ? p.description : undefined,
      example: ex === undefined || ex === null ? undefined : String(ex),
    };
  });
}

type PlanValues = Record<string, string | boolean>;

/** Build the lookup's `input` from the form; an error names the first bad field. */
function planInput(fields: PlanField[], values: PlanValues): { input?: Record<string, unknown>; error?: string; field?: string } {
  const input: Record<string, unknown> = {};
  for (const f of fields) {
    const v = values[f.name];
    if (f.type === "boolean") {
      input[f.name] = v === true;
      continue;
    }
    const text = typeof v === "string" ? v.trim() : "";
    if (!text) {
      if (f.required) return { error: `${f.label} is required.`, field: f.name };
      continue;
    }
    if (f.type === "number") {
      const n = Number(text);
      if (!Number.isFinite(n) || (f.integer && !Number.isInteger(n))) {
        return { error: `${f.label} must be ${f.integer ? "a whole number" : "a number"}.`, field: f.name };
      }
      input[f.name] = n;
    } else {
      input[f.name] = text;
    }
  }
  return { input };
}

function pageTitle(html: string): string {
  try {
    return new DOMParser().parseFromString(html, "text/html").title.trim();
  } catch {
    return "";
  }
}

function byteSize(text: string): string {
  const n = new Blob([text]).size;
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(2)} MB`;
}

interface TestFailure {
  code: string;
  message: string;
  /** The runner's own error code, when the server answered action_failed. */
  reason?: string;
  /** `message` is already the friendly wording for `code`, so the reason text is not repeated. */
  friendly?: boolean;
  jobId?: string;
  /** The site of the action that ran (for the sign-in hint). */
  siteId?: string;
  /** runner_rate_limited: seconds until the runner may read this site again. */
  retryAfter?: string;
  /** runner_rate_limited: which limit refused the call (interval, daily, cooldown, page_loads). */
  limit?: string;
  /** A safety stop (P3.5): what the runner saw and the cool-down it set. */
  safety?: RunSafety;
  /** The output read before the run stopped. */
  partial?: unknown;
  usage?: RunUsage;
}

type TestState =
  | { phase: "idle" }
  | { phase: "running"; jobId?: string }
  | { phase: "done"; kind: "render"; output: RenderWire; jobId?: string; runAs?: string }
  | {
      phase: "done";
      kind: "plan";
      output: unknown;
      calls: CapturedWire[];
      usage?: RunUsage;
      jobId?: string;
      runAs?: string;
    }
  | { phase: "error"; failure: TestFailure };

function toFailure(err: unknown, siteId?: string): TestFailure {
  if (err instanceof ApiError) {
    return {
      code: err.code,
      message: err.message,
      reason: err.details.reason,
      friendly: hasFriendlyV2Message(err.code),
      jobId: err.details.job_id,
      siteId,
      retryAfter: err.details.retry_after_s,
      limit: err.details.limit,
      safety: err.extra.safety,
      partial: err.extra.partial?.output,
      usage: err.extra.usage,
    };
  }
  return { code: "error", message: errorMessage(err), siteId };
}

/** The calls a local plan kept: `plan_run.calls` of a stored job. */
function keptCalls(v: unknown): CapturedWire[] {
  return Array.isArray(v) ? (v.filter((c) => asObject(c)) as CapturedWire[]) : [];
}

function asUsage(v: unknown): RunUsage | undefined {
  const o = asObject(v);
  return o ? (o as RunUsage) : undefined;
}

/** "1 page load · 4 scrolls · 2 "see more" clicks": only the counters the run reported. */
function UsageLine({ usage }: { usage?: RunUsage }) {
  if (!usage) return null;
  const parts: string[] = [];
  const add = (n: unknown, one: string, many: string) => {
    if (typeof n === "number" && Number.isFinite(n)) parts.push(`${n.toLocaleString()} ${n === 1 ? one : many}`);
  };
  add(usage.page_loads, "page load", "page loads");
  add(usage.scrolls, "scroll", "scrolls");
  add(usage.expands, "\"see more\" click", "\"see more\" clicks");
  add(usage.menus, "menu", "menus");
  if (parts.length === 0) return null;
  return (
    <p className="text-xs text-muted">
      <span className="font-medium text-fg">Used:</span> {parts.join(" · ")}
    </p>
  );
}

interface PostRow {
  author: string;
  text: string;
  link: string | null;
  /** A scheduled post (P5.1 list_scheduled_posts): when it goes out. */
  when: string | null;
}

/**
 * The `posts` of a feed plan's output (search_posts, recent_activity; P3.2 post fields) or of a company page's
 * scheduled posts (list_scheduled_posts; P5.1 ScheduledPost), or null when none.
 */
function postRows(output: unknown): PostRow[] | null {
  const posts = asObject(output)?.posts;
  if (!Array.isArray(posts) || posts.length === 0) return null;
  return posts.map((p) => {
    const o = asObject(p) ?? {};
    const name = typeof o.author_name === "string" ? o.author_name : typeof o.author === "string" ? o.author : "";
    const text = typeof o.text === "string" ? o.text : "";
    const url = typeof o.url === "string" && o.url ? o.url : typeof o.edit_url === "string" && o.edit_url ? o.edit_url : "";
    const when =
      typeof o.scheduled_at === "string" && o.scheduled_at
        ? o.scheduled_at
        : typeof o.scheduled_text === "string" && o.scheduled_text
          ? o.scheduled_text
          : null;
    return { author: name, text, link: url ? httpUrl(url) : null, when };
  });
}

/** "Tue, 5 Jan 2027, 10:00" in the viewer's zone for an ISO time; any other text as it is. */
function whenText(v: string): string {
  if (!/^\d{4}-\d{2}-\d{2}T/.test(v)) return v;
  const d = new Date(v);
  return Number.isNaN(d.getTime())
    ? v
    : d.toLocaleString([], { weekday: "short", day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit" });
}

function PostsList({ output }: { output: unknown }) {
  const rows = useMemo(() => postRows(output), [output]);
  if (!rows) return null;
  return (
    <div>
      <p className="mb-1 text-sm font-medium">
        {rows.length} {rows.length === 1 ? "post" : "posts"}
      </p>
      <ul className="divide-y divide-border rounded-md border border-border">
        {rows.map((r, i) => (
          <li key={i} className="px-3 py-2 text-xs">
            <span className="font-medium">{r.author || "Unknown author"}</span>
            {r.when && <span className="ml-2 text-subtle">scheduled for {whenText(r.when)}</span>}
            <span className="mt-0.5 block text-muted">
              {r.text.length > 120 ? `${r.text.slice(0, 120)}…` : r.text || "(no text)"}
            </span>
            {r.link && (
              <a className="mt-0.5 block break-all underline" href={r.link} target="_blank" rel="noreferrer noopener">
                {r.link}
              </a>
            )}
          </li>
        ))}
      </ul>
    </div>
  );
}

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

function RenderOutput({ output, jobId, runAs }: { output: RenderWire; jobId?: string; runAs?: string }) {
  const calls = Array.isArray(output.requests) ? output.requests : [];
  const title = useMemo(() => pageTitle(output.html), [output.html]);
  const size = useMemo(() => byteSize(output.html), [output.html]);
  return (
    <div className="space-y-4">
      <Alert tone="success">
        Rendered on {runAs ? `${runAs}'s runner` : "your runner"}.
        {jobId && (
          <>
            {" "}
            <Link className="underline" href={`/app/jobs/${encodeURIComponent(jobId)}`}>
              View the job
            </Link>
          </>
        )}
      </Alert>
      <dl className="grid gap-x-6 gap-y-3 text-sm sm:grid-cols-2">
        <div className="min-w-0 sm:col-span-2">
          <dt className="text-xs font-medium uppercase tracking-wide text-subtle">Final URL</dt>
          <dd className="mt-0.5 break-all font-mono text-xs">{output.final_url || "—"}</dd>
        </div>
        <div className="min-w-0">
          <dt className="text-xs font-medium uppercase tracking-wide text-subtle">Page title</dt>
          <dd className="mt-0.5 break-words">{title || <span className="text-subtle">(no title)</span>}</dd>
        </div>
        <div>
          <dt className="text-xs font-medium uppercase tracking-wide text-subtle">HTML size</dt>
          <dd className="mt-0.5 tabular-nums">
            {size} <span className="text-subtle">({output.html.length.toLocaleString()} characters)</span>
          </dd>
        </div>
      </dl>
      <div>
        <p className="text-sm font-medium">
          {calls.length} captured {calls.length === 1 ? "call" : "calls"}
          {output.dropped_responses > 0 && (
            <span className="ml-2 text-xs font-normal text-subtle">
              {output.dropped_responses} response {output.dropped_responses === 1 ? "body" : "bodies"} left out for size
            </span>
          )}
        </p>
        {calls.length === 0 ? (
          <p className="mt-1 text-sm text-muted">The page made no xhr or fetch requests.</p>
        ) : (
          <CallsTable calls={calls} />
        )}
      </div>
      <div>
        <p className="mb-1 text-sm font-medium">
          HTML{" "}
          <span className="text-xs font-normal text-subtle">
            {output.html.length > 2000 ? "first 2,000 characters" : "all of it"}
          </span>
        </p>
        <pre className="max-h-72 overflow-auto whitespace-pre-wrap break-all rounded-md border border-border bg-surface-2 p-3 font-mono text-xs leading-relaxed">
          {output.html.slice(0, 2000) || "(empty)"}
        </pre>
      </div>
    </div>
  );
}

function CallsTable({ calls }: { calls: CapturedWire[] }) {
  return (
    <Table className="mt-2 rounded-md border border-border">
      <thead>
        <tr>
          <Th>Method</Th>
          <Th>URL</Th>
          <Th>Status</Th>
        </tr>
      </thead>
      <tbody>
        {calls.map((c, i) => (
          <tr key={i}>
            <Td className="whitespace-nowrap font-mono text-xs">{c.method}</Td>
            <Td className="break-all font-mono text-xs">{c.url}</Td>
            <Td className="whitespace-nowrap font-mono text-xs tabular-nums">{c.status}</Td>
          </tr>
        ))}
      </tbody>
    </Table>
  );
}

function PlanOutput({
  output,
  calls,
  usage,
  jobId,
  runAs,
}: {
  output: unknown;
  calls: CapturedWire[];
  usage?: RunUsage;
  jobId?: string;
  runAs?: string;
}) {
  const text = useMemo(() => {
    try {
      return JSON.stringify(output, null, 2) ?? "null";
    } catch {
      return String(output);
    }
  }, [output]);
  return (
    <div className="space-y-4">
      <Alert tone="success">
        Read on {runAs ? `${runAs}'s runner` : "your runner"}, with no AI.
        {jobId && (
          <>
            {" "}
            <Link className="underline" href={`/app/jobs/${encodeURIComponent(jobId)}`}>
              View the job
            </Link>
          </>
        )}
      </Alert>
      <UsageLine usage={usage} />
      <PostsList output={output} />
      <div>
        <p className="mb-1 text-sm font-medium">Output</p>
        <pre className="max-h-96 overflow-auto whitespace-pre-wrap break-words rounded-md border border-border bg-surface-2 p-3 font-mono text-xs leading-relaxed">
          {text}
        </pre>
      </div>
      {calls.length > 0 && (
        <div>
          <p className="text-sm font-medium">
            {calls.length} kept {calls.length === 1 ? "call" : "calls"}
          </p>
          <CallsTable calls={calls} />
        </div>
      )}
    </div>
  );
}

function TestFailureView({ failure }: { failure: TestFailure }) {
  // The runner's own code when the server gave one; otherwise the failure code itself (a failure found by
  // polling the job carries only job.error_code), unless its message already is the friendly wording.
  const reasonKey = failure.reason ?? (failure.friendly ? undefined : failure.code);
  const reasonText = reasonKey ? RUNNER_REASONS[reasonKey] : undefined;
  const reason = reasonText && reasonText !== failure.message ? reasonText : undefined;
  return (
    <Alert>
      <p>
        <span className="font-mono text-xs font-semibold">{failure.code}</span>
        {failure.reason && (
          <>
            {" · "}
            <span className="font-mono text-xs font-semibold">{failure.reason}</span>
          </>
        )}
      </p>
      <p className="mt-1">{failure.message}</p>
      {reason && <p className="mt-1">{reason}</p>}
      {failure.code === "runner_not_found" && <p className="mt-1">Use “Add local runner” above to pair this machine.</p>}
      {(failure.reason ?? failure.code) === "not_page_admin" && (
        <p className="mt-1">
          Check the page name or id, and that the LinkedIn account signed in on your runner is an admin of that page with
          the right to create posts.
        </p>
      )}
      {failure.code === "runner_needs_login" && (
        <p className="mt-1">
          Choose Sign in in the runner app, then try again. From a terminal: stop the runner and run{" "}
          <Cmd>{`uv run scraper0 agent login ${failure.siteId ?? "<site_id>"}`}</Cmd>.
        </p>
      )}
      {failure.code === "runner_session_missing" && (
        <p className="mt-1">
          Choose Sign in in the runner app, then try again. From a terminal: stop the runner and run{" "}
          <Cmd>{`uv run scraper0 agent login ${failure.siteId ?? "<site_id>"}`}</Cmd>.
        </p>
      )}
      {failure.code === "runner_rate_limited" && failure.limit !== "page_loads" && failure.limit !== "writes" && (
        <p className="mt-1 font-medium">
          {failure.retryAfter ? `Try again in ${failure.retryAfter} s.` : "Try again later."}
        </p>
      )}
      {failure.safety?.cooldown_until && (
        <p className="mt-1 font-medium">
          Reads of this site {new Date(failure.safety.cooldown_until).getTime() > Date.now() ? "are" : "were"} paused
          until {clockTime(failure.safety.cooldown_until)} (
          {COOLDOWN_KINDS[failure.safety.kind] ?? failure.safety.kind}).
        </p>
      )}
      {failure.safety?.url && (
        <p className="mt-1 break-all text-xs">
          Stopped at <span className="font-mono">{failure.safety.url}</span>
        </p>
      )}
      {failure.usage && (
        <div className="mt-1">
          <UsageLine usage={failure.usage} />
        </div>
      )}
      {failure.partial !== undefined && failure.partial !== null && (
        <div className="mt-2 space-y-2">
          <p className="text-xs font-medium">Read before it stopped:</p>
          <PostsList output={failure.partial} />
          {!postRows(failure.partial) && (
            <pre className="max-h-64 overflow-auto whitespace-pre-wrap break-words rounded-md border border-border bg-surface-2 p-2 font-mono text-xs">
              {JSON.stringify(failure.partial, null, 2)}
            </pre>
          )}
        </div>
      )}
      {failure.jobId && (
        <p className="mt-1">
          <Link className="underline" href={`/app/jobs/${encodeURIComponent(failure.jobId)}`}>
            View the job
          </Link>
        </p>
      )}
    </Alert>
  );
}

function SetupTestAction({
  another,
  disabled = false,
  onReady,
}: {
  another: boolean;
  /** A test render is running: setting up another action would reset its result. */
  disabled?: boolean;
  onReady: (key: string) => void;
}) {
  const [baseUrl, setBaseUrl] = useState("https://example.com");
  const [busy, setBusy] = useState(false);
  const [step, setStep] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  async function submit(e: FormEvent) {
    e.preventDefault();
    if (disabled) return;
    const url = httpUrl(baseUrl);
    if (!url) return setError("Enter a full address starting with http:// or https://.");
    setBusy(true);
    setError(null);
    try {
      setStep("Onboarding the site…");
      const { site } = await sitesApi.onboard(url);
      setStep(`Creating ${TEST_ACTION}…`);
      try {
        await sitesApi.createAction(site.site_id, { name: TEST_ACTION, implementation: "render" });
      } catch (err) {
        // An action of that name on this site is reused.
        if (!(err instanceof ApiError && err.code === "action_exists")) throw err;
      }
      const action = await sitesApi.action(site.site_id, TEST_ACTION);
      if (action.implementation !== "render") {
        throw new Error(
          `${site.site_id} already has an action named ${TEST_ACTION} that is not a render action. Use another site.`,
        );
      }
      if (action.status !== "locked") {
        setStep("Locking version 1…");
        await sitesApi.lock(site.site_id, TEST_ACTION, 1);
      }
      onReady(`${site.site_id}/${TEST_ACTION}`);
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(false);
      setStep(null);
    }
  }

  return (
    <form onSubmit={submit} className="space-y-3">
      <div>
        <p className="text-sm font-medium">{another ? "Set up a test action for another site" : "Set up a test action"}</p>
        <p className="mt-0.5 text-sm text-muted">
          Onboards the site, adds a <Cmd>{TEST_ACTION}</Cmd> action that renders one of its pages on a local runner, and
          locks it. An existing site or action is reused.
        </p>
      </div>
      <div className="flex flex-wrap items-end gap-2">
        <Field label="Site base URL" className="min-w-0 flex-1 basis-64">
          {(id) => (
            <Input id={id} type="url" inputMode="url" value={baseUrl} onChange={(e) => setBaseUrl(e.target.value)} disabled={busy || disabled} />
          )}
        </Field>
        <Button type="submit" variant={another ? "secondary" : "primary"} loading={busy} disabled={disabled}>
          Set up a test action
        </Button>
      </div>
      {step && (
        <p role="status" className="text-xs text-muted">
          {step}
        </p>
      )}
      {error && <Alert>{error}</Alert>}
    </form>
  );
}

function TestRunnerCard({ canAdmin }: { canAdmin: boolean }) {
  const sites = useAsync(() => sitesApi.list(), "runner-test-sites");
  const actions = useMemo(() => localActions(sites.data ?? []), [sites.data]);
  const [selected, setSelected] = useState("");
  const [url, setUrl] = useState("");
  const [values, setValues] = useState<PlanValues>({});
  const [state, setState] = useState<TestState>({ phase: "idle" });
  const [fieldError, setFieldError] = useState<{ field: string; message: string } | null>(null);
  const alive = useRef(true);

  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
    };
  }, []);

  const current = actions.find((a) => a.key === selected) ?? actions[0] ?? null;
  const currentKey = current?.key ?? "";
  const currentBase = current?.base_url ?? "";

  // The summary list has no implementation or input schema: load the chosen action itself.
  const detail = useAsync<Action | null>(
    () => (current ? sitesApi.action(current.site_id, current.action) : Promise.resolve(null)),
    `runner-test-action|${currentKey}`,
  );
  const action = detail.data && current && detail.data.name === current.action && detail.data.site_id === current.site_id
    ? detail.data
    : null;
  const isRender = action?.implementation === "render";
  const fields = useMemo(() => (action && !isRender ? planFields(action.input_schema) : []), [action, isRender]);

  // Reset the form whenever the chosen action changes: the URL gets the site's base URL.
  useEffect(() => {
    setUrl(currentBase);
    setValues({});
    setFieldError(null);
    setState({ phase: "idle" });
  }, [currentKey, currentBase]);

  function done(output: unknown, calls: unknown, jobId?: string, runAs?: string, usage?: unknown) {
    if (isRender) {
      if (!isRenderWire(output)) throw new Error("The runner's result was not a rendered page.");
      return setState({ phase: "done", kind: "render", output, jobId, runAs });
    }
    setState({ phase: "done", kind: "plan", output, calls: keptCalls(calls), usage: asUsage(usage), jobId, runAs });
  }

  async function run(e: FormEvent) {
    e.preventDefault();
    if (!current || !action) return;
    let input: Record<string, unknown>;
    if (isRender) {
      const target = httpUrl(url);
      if (!target) return setFieldError({ field: "url", message: "Enter a full address starting with http:// or https://." });
      input = { url: target };
    } else {
      const built = planInput(fields, values);
      if (!built.input) return setFieldError({ field: built.field ?? "", message: built.error ?? "Check the input." });
      input = built.input;
    }
    setFieldError(null);
    setState({ phase: "running" });
    try {
      // No run_as: the server uses the signed-in person's runner. The dashboard's proxy cuts a request at 30 s,
      // so ask the server to answer within 25 s: a slower run comes back as 202 and is followed below.
      const res = await sitesApi.lookup(current.site_id, current.action, { input, timeout_s: 25 });
      if (!alive.current) return;
      if ("output" in res) return done(res.output, res.calls, res.job_id, res.run_as, res.usage);
      // 202: the runner is still working. Follow the job until it ends.
      const jobId = res.job_id;
      setState({ phase: "running", jobId });
      const until = Date.now() + 5 * 60 * 1000;
      while (alive.current && Date.now() < until) {
        await sleep(2000);
        if (!alive.current) return;
        const job = await api.job(jobId);
        if (!alive.current) return;
        if (!TERMINAL_STATUSES.includes(job.status)) continue;
        if (job.status === "succeeded") {
          const result = job.result as { data?: unknown; plan_run?: { calls?: unknown }; usage?: unknown } | null;
          return done(result?.data, result?.plan_run?.calls, jobId, undefined, result?.usage);
        }
        // A failed local job keeps what it read so far, its usage and any safety stop (P3.7).
        const failed = asObject(job.result);
        const safety = asObject(failed?.safety) as RunSafety | null;
        return setState({
          phase: "error",
          failure: {
            code: job.error_code || job.status,
            message: jobErrorText(job.error) ?? `The job ${job.status}.`,
            jobId,
            siteId: current.site_id,
            safety: safety && typeof safety.kind === "string" ? safety : undefined,
            partial: asObject(failed?.partial)?.output,
            usage: asUsage(failed?.usage),
          },
        });
      }
      if (alive.current) {
        setState({
          phase: "error",
          failure: { code: "still_running", message: "The job is still running. Follow it on the Jobs page.", jobId },
        });
      }
    } catch (err) {
      if (alive.current) setState({ phase: "error", failure: toFailure(err, current.site_id) });
    }
  }

  /** A test action was set up: select it as soon as the reloaded site list contains it. */
  function onReady(key: string) {
    setSelected(key);
    sites.reload();
  }

  const running = state.phase === "running";
  const errorFor = (name: string) => (fieldError?.field === name ? fieldError.message : null);

  let inputs: ReactNode;
  if (!current) {
    inputs = null;
  } else if (detail.error && !action) {
    inputs = (
      <Alert>
        Couldn&apos;t load the action: {errorMessage(detail.error)}{" "}
        <button type="button" className="underline" onClick={detail.reload}>
          Retry
        </button>
      </Alert>
    );
  } else if (!action) {
    inputs = <LoadingState label="Loading the action…" />;
  } else if (isRender) {
    inputs = (
      <Field label="URL" hint="A page on this site." error={errorFor("url")}>
        {(id, hint) => (
          <Input
            id={id}
            type="url"
            inputMode="url"
            aria-describedby={hint}
            value={url}
            onChange={(e) => setUrl(e.target.value)}
            disabled={running}
          />
        )}
      </Field>
    );
  } else if (fields.length === 0) {
    inputs = <p className="text-sm text-muted">This action takes no input.</p>;
  } else {
    inputs = (
      <div className="grid gap-3 sm:grid-cols-2">
        {fields.map((f) =>
          f.type === "boolean" ? (
            <div key={f.name} className="self-end pb-2">
              <Checkbox
                label={f.label}
                hint={f.hint}
                checked={values[f.name] === true}
                onChange={(v) => setValues((prev) => ({ ...prev, [f.name]: v }))}
                disabled={running}
              />
            </div>
          ) : (
            <Field
              key={f.name}
              label={f.label}
              optional={!f.required}
              hint={f.hint ?? (f.example ? `For example ${f.example}` : undefined)}
              error={errorFor(f.name)}
            >
              {(id, hint) => (
                <Input
                  id={id}
                  type={f.type === "number" ? "number" : "text"}
                  inputMode={f.type === "number" ? "decimal" : undefined}
                  step={f.type === "number" ? (f.integer ? 1 : "any") : undefined}
                  aria-describedby={hint}
                  aria-invalid={!!errorFor(f.name) || undefined}
                  placeholder={f.example}
                  value={typeof values[f.name] === "string" ? (values[f.name] as string) : ""}
                  onChange={(e) => setValues((prev) => ({ ...prev, [f.name]: e.target.value }))}
                  disabled={running}
                />
              )}
            </Field>
          ),
        )}
      </div>
    );
  }

  return (
    <Card>
      <CardHeader
        title="Test your runner"
        description="Run a locked local lookup in your runner's Chrome, a page render or a plan such as a LinkedIn profile read or a company page's scheduled posts, and see what came back. No AI is used. Writes are dry-run from their site page."
      />
      <DataView state={sites} isEmpty={() => false}>
        {() => (
          <div className="space-y-5 px-4 py-4 sm:px-5">
            {actions.length === 0 ? (
              <>
                <EmptyState
                  title="No local action yet"
                  description={
                    canAdmin
                      ? "A test needs a locked local action: a render action, or a plan such as LinkedIn's read_profile locked on its site page. Set up a render action below; example.com is a safe choice."
                      : "A test needs a locked local action. Ask a workspace admin to set one up on this page or lock one on its site page."
                  }
                />
                {canAdmin && <SetupTestAction another={false} onReady={onReady} />}
              </>
            ) : (
              <>
                <form onSubmit={run} className="space-y-3" noValidate>
                  <Field label="Local action">
                    {(id) => (
                      <Select
                        id={id}
                        className="sm:max-w-md"
                        value={current?.key ?? ""}
                        onChange={(e) => setSelected(e.target.value)}
                        disabled={running}
                      >
                        {actions.map((a) => (
                          <option key={a.key} value={a.key}>
                            {a.site_name} · {a.action}
                          </option>
                        ))}
                      </Select>
                    )}
                  </Field>
                  {inputs}
                  <Button type="submit" variant="primary" loading={running} disabled={!current || !action}>
                    {isRender || !action ? "Render on my runner" : "Run on my runner"}
                  </Button>
                </form>
                {state.phase === "running" && (
                  <LoadingState
                    label={
                      state.jobId
                        ? "Still running on your runner… this takes longer than usual."
                        : isRender
                          ? "Waiting for your runner to render the page…"
                          : "Waiting for your runner to run the plan…"
                    }
                  />
                )}
                {state.phase === "error" && <TestFailureView failure={state.failure} />}
                {state.phase === "done" && state.kind === "render" && (
                  <RenderOutput output={state.output} jobId={state.jobId} runAs={state.runAs} />
                )}
                {state.phase === "done" && state.kind === "plan" && (
                  <PlanOutput
                    output={state.output}
                    calls={state.calls}
                    usage={state.usage}
                    jobId={state.jobId}
                    runAs={state.runAs}
                  />
                )}
                {canAdmin && (
                  <div className="border-t border-border pt-4">
                    <SetupTestAction another disabled={running} onReady={onReady} />
                  </div>
                )}
              </>
            )}
          </div>
        )}
      </DataView>
    </Card>
  );
}

// ---------------------------------------------------------------------------
// Page
// ---------------------------------------------------------------------------

export default function RunnersPage() {
  const { canAdmin, zer0Role } = useSession();
  const confirm = useConfirm();
  const runners = useAsync(() => runnersApi.list(), "runners");
  const [adding, setAdding] = useState(false);
  const [refreshError, setRefreshError] = useState<string | null>(null);

  const readOnly = zer0Role === "viewer";
  const loaded = runners.data !== undefined;
  const { setData } = runners;

  // Auto-refresh: every 5 s, every 2 s while the pairing modal is open. A failed refresh keeps the last list
  // and says so; it never blanks the table.
  useEffect(() => {
    if (!loaded) return;
    let active = true;
    let inFlight = false;
    const t = setInterval(
      async () => {
        if (inFlight || document.hidden) return;
        inFlight = true;
        try {
          const list = await runnersApi.list();
          if (active) {
            setData(list);
            setRefreshError(null);
          }
        } catch (err) {
          if (active) setRefreshError(errorMessage(err));
        } finally {
          inFlight = false;
        }
      },
      adding ? PAIRING_REFRESH_MS : LIST_REFRESH_MS,
    );
    return () => {
      active = false;
      clearInterval(t);
    };
  }, [loaded, adding, setData]);

  const list = runners.data ?? [];
  const hasPaired = list.some((r) => r.mine && (r.status === "online" || r.status === "offline"));
  const canAdd = loaded && !readOnly && !hasPaired;
  const canRevoke = (r: Runner) => canAdmin || (r.mine && !readOnly);

  async function revoke(r: Runner) {
    const ok = await confirm({
      title: `Revoke “${r.name}”?`,
      message:
        r.status === "pending" || r.status === "expired"
          ? "Its pairing code stops working. This can't be undone."
          : `The runner on ${r.mine ? "your" : `${r.account.email}'s`} machine is refused on its next call, and a job it is running fails. To use that machine again, pair it again. This can't be undone.`,
      confirmLabel: "Revoke runner",
      action: () => runnersApi.revoke(r.id),
    });
    if (ok) runners.reload();
  }

  const addButton = canAdd && (
    <Button variant="primary" onClick={() => setAdding(true)}>
      Add local runner
    </Button>
  );

  return (
    <>
      <PageHeader
        title="Local runners"
        description="Some sites only work from a person's own machine and browser. A local runner on your machine takes those jobs from this workspace, runs them in its own Chrome profile and sends back the result."
        actions={
          <>
            <div className="rounded-md border border-dashed border-border px-2.5 py-1.5">
              <div className="flex items-center gap-2">
                <Switch checked={false} onChange={() => {}} label="Queue while offline (coming soon)" disabled />
                <span className="text-sm text-muted">Queue while offline</span>
                <ComingSoon />
              </div>
              <p className="mt-0.5 text-xs text-subtle">Scheduled refreshes will be able to wait for a runner</p>
            </div>
            {addButton}
          </>
        }
      />

      <div className="space-y-6">
        <Card>
          <CardHeader
            title="Runners in this workspace"
            description="One per person. Status refreshes every 5 seconds."
          />
          {refreshError && loaded && (
            <div className="px-4 pt-3">
              <Alert tone="warning">Couldn&apos;t refresh the list: {refreshError} Showing the last known status.</Alert>
            </div>
          )}
          <DataView
            state={runners}
            empty={
              <EmptyState
                title="No local runners"
                description={
                  readOnly
                    ? "Nobody in this workspace has paired a machine yet. Your access is read-only, so you can't add one."
                    : "Pair your machine to run browser jobs from it. It takes two commands."
                }
                action={
                  canAdd && (
                    <Button size="sm" variant="primary" onClick={() => setAdding(true)}>
                      Add local runner
                    </Button>
                  )
                }
              />
            }
          >
            {(data) => <RunnerTable list={data} canRevoke={canRevoke} onRevoke={revoke} />}
          </DataView>
        </Card>

        <TestRunnerCard canAdmin={canAdmin} />

        <Card className="opacity-75">
          <CardHeader title="Failures and repair" actions={<ComingSoon />} />
          <div className="space-y-3 px-4 py-4 sm:px-5">
            <p className="text-sm text-muted">Failed runs with the step, the reason and a screenshot, and one-click repair.</p>
            <Button size="sm" disabled title="Coming soon">
              Repair
            </Button>
          </div>
        </Card>
      </div>

      {adding && (
        <AddRunnerModal
          runners={list}
          onClose={() => {
            setAdding(false);
            runners.reload();
          }}
          onChanged={runners.reload}
        />
      )}
    </>
  );
}
