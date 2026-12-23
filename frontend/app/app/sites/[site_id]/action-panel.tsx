"use client";

import { Fragment, useCallback, useEffect, useMemo, useRef, useState, type FormEvent, type ReactNode } from "react";
import { useConfirm } from "@/components/confirm";
import { Modal } from "@/components/modal";
import { ItemsTable, StoredItemsTable } from "@/components/items-table";
import { hasRecipe, RecipeView } from "@/components/recipe-view";
import { useSession } from "@/components/session";
import {
  ActionStatusBadge,
  isLookup,
  JobLink,
  JsonDetails,
  KindBadge,
  LiveIndicator,
  RunOnBadge,
  toItemRows,
} from "@/components/sites";
import {
  Alert,
  Badge,
  Button,
  Card,
  CardHeader,
  Checkbox,
  CodeBlock,
  CopyButton,
  EmptyState,
  ErrorState,
  Field,
  Input,
  LoadingState,
  Select,
  Stat,
  StatusBadge,
  Table,
  Td,
  Textarea,
  Th,
} from "@/components/ui";
import {
  api,
  ApiError,
  dryRunPreview,
  errorMessage,
  hasFriendlyV2Message,
  itemPreview,
  RUNNER_REASONS,
  sitesApi,
  TERMINAL_STATUSES,
  type Action,
  type ActionContract,
  type ActionVersion,
  type Capture,
  type DryRun,
  type DryRunPreview,
  type ItemSort,
  type Job,
  type ReadResult,
  type RunOn,
  type Site,
  type WriteSummary,
  writeSummaryText,
} from "@/lib/api";
import { formatDate, jobErrorText, timeAgo } from "@/lib/format";
import { useAsync, type AsyncState } from "@/lib/hooks";
import { isTerminal, useLiveJob } from "@/lib/live-job";

export type RunMode = "learn" | "repair";

interface RunState {
  jobId: string;
  version: number;
  mode: RunMode;
}

// The running learn/repair job survives a reload of the page (per tab).
function runKey(tenant: string, siteId: string, name: string) {
  return `s0_action_run:${tenant}:${siteId}:${name}`;
}
function loadRun(key: string): RunState | null {
  try {
    const raw = window.sessionStorage.getItem(key);
    if (!raw) return null;
    const v = JSON.parse(raw) as Partial<RunState>;
    return typeof v.jobId === "string" && typeof v.version === "number" && (v.mode === "learn" || v.mode === "repair")
      ? (v as RunState)
      : null;
  } catch {
    return null;
  }
}
function saveRun(key: string, run: RunState | null) {
  try {
    if (run) window.sessionStorage.setItem(key, JSON.stringify(run));
    else window.sessionStorage.removeItem(key);
  } catch {
    // storage unavailable — progress is still shown until the page is left
  }
}

function jobItems(job: Job): Array<Record<string, unknown>> | null {
  const r = job.result as { items?: unknown; preview?: { items?: unknown } } | null;
  if (r && Array.isArray(r.items)) return r.items as Array<Record<string, unknown>>;
  if (r?.preview && Array.isArray(r.preview.items)) return r.preview.items as Array<Record<string, unknown>>;
  return null;
}

// ---------------------------------------------------------------------------
// Live learn / repair progress
// ---------------------------------------------------------------------------

// ---------------------------------------------------------------------------
// Refresh now: run the locked version against the live site, with live progress
// ---------------------------------------------------------------------------

function RefreshProgress({ jobId, onFinished, onDismiss }: { jobId: string; onFinished: (job: Job) => void; onDismiss: () => void }) {
  const { job, error, logs, mode } = useLiveJob(jobId);
  const done = useRef(false);
  const onFinishedRef = useRef(onFinished);
  useEffect(() => {
    onFinishedRef.current = onFinished;
  });
  useEffect(() => {
    if (job && isTerminal(job) && !done.current) {
      done.current = true;
      onFinishedRef.current(job);
    }
  }, [job]);

  const p = job?.progress ?? {};
  const finished = job && isTerminal(job);
  const stored = (job?.result as { stored?: { created: number; updated: number; unchanged: number } } | null)?.stored;
  const err = job ? jobErrorText(job.error) : null;
  return (
    <Card>
      <CardHeader
        title={
          <span className="flex flex-wrap items-center gap-2">
            Refresh {job && <StatusBadge status={job.status} />}
          </span>
        }
        description={
          <span className="flex flex-wrap items-center gap-x-3 gap-y-1">
            <LiveIndicator mode={mode} />
            <JobLink id={jobId}>Job details</JobLink>
          </span>
        }
        actions={
          finished ? (
            <Button size="sm" onClick={onDismiss}>
              Dismiss
            </Button>
          ) : undefined
        }
      />
      <div className="space-y-3 px-4 py-4 sm:px-5">
        {error && !job ? <ErrorState error={error} /> : null}
        {!finished && (
          <div className="h-1.5 overflow-hidden rounded-full bg-surface-2" aria-hidden>
            <div className="h-full w-1/3 animate-pulse rounded-full bg-accent" />
          </div>
        )}
        <p className="text-sm">
          {job?.status === "succeeded" && stored
            ? `Done: ${stored.created} new, ${stored.updated} updated, ${stored.unchanged} unchanged.`
            : (p.message ?? (job?.status === "queued" ? "Waiting for a worker…" : "Scraping the live site with the locked version…"))}
        </p>
        {finished && job.status !== "succeeded" && err && <Alert>{err}</Alert>}
        {!finished && logs.length > 0 && (
          <div className="rounded-md border border-border bg-surface-2 px-3 py-2 font-mono text-xs leading-relaxed" role="log" aria-live="polite">
            {logs.slice(-5).map((l) => (
              <div key={l.id} className={l.level === "error" ? "text-danger" : ""}>
                <span className="text-subtle">{new Date(l.at).toLocaleTimeString()}</span> {l.message}
              </div>
            ))}
          </div>
        )}
      </div>
    </Card>
  );
}

function JobProgress({
  run,
  onSucceeded,
  onDismiss,
  onRetry,
  canAdmin,
}: {
  run: RunState;
  onSucceeded: (job: Job) => void;
  onDismiss: () => void;
  onRetry: () => void;
  canAdmin: boolean;
}) {
  const { job, error, logs, mode } = useLiveJob(run.jobId);
  const done = useRef(false);
  const onSucceededRef = useRef(onSucceeded);
  useEffect(() => {
    onSucceededRef.current = onSucceeded;
  });

  useEffect(() => {
    if (job?.status === "succeeded" && !done.current) {
      done.current = true;
      onSucceededRef.current(job);
    }
  }, [job]);

  const verb = run.mode === "repair" ? "Repairing" : "Learning";
  const p = job?.progress ?? {};
  const err = job ? jobErrorText(job.error) : null;
  const failed = job && isTerminal(job) && job.status !== "succeeded";

  return (
    <Card>
      <CardHeader
        title={
          <span className="flex flex-wrap items-center gap-2">
            {verb} version {run.version}
            {job && <StatusBadge status={job.status} />}
          </span>
        }
        description={
          <span className="flex flex-wrap items-center gap-x-3 gap-y-1">
            <LiveIndicator mode={mode} />
            <JobLink id={run.jobId}>Job details</JobLink>
          </span>
        }
      />
      <div className="space-y-3 px-4 py-4 sm:px-5">
        {error && !job ? <ErrorState error={error} /> : null}
        {error && job ? <Alert tone="warning">Lost contact with the server; retrying…</Alert> : null}
        {!failed && (
          <>
            <div className="h-1.5 overflow-hidden rounded-full bg-surface-2" aria-hidden>
              <div className="h-full w-1/3 animate-pulse rounded-full bg-accent" />
            </div>
            <p className="text-sm">
              {p.message ??
                (job?.status === "queued"
                  ? "Waiting for a worker…"
                  : job?.status === "succeeded"
                    ? "Finished. Loading the preview…"
                    : "Rendering the site, finding structured data or its JSON API, and learning a recipe…")}
            </p>
            <div className="grid grid-cols-3 gap-3">
              <Stat label="Pages" value={p.pages ?? 0} />
              <Stat label="Items" value={p.items ?? 0} />
              <Stat label="AI calls" value={p.llm_calls ?? 0} />
            </div>
            {logs.length > 0 && (
              <div className="rounded-md border border-border bg-surface-2 px-3 py-2 font-mono text-xs leading-relaxed" role="log" aria-live="polite">
                {logs.slice(-5).map((l) => (
                  <div key={l.id} className={l.level === "error" ? "text-danger" : ""}>
                    <span className="text-subtle">{new Date(l.at).toLocaleTimeString()}</span> {l.message}
                  </div>
                ))}
              </div>
            )}
          </>
        )}
        {failed && (
          <>
            <Alert>
              <p className="font-medium">
                {run.mode === "repair" ? "Repair" : "Learning"} {job.status === "cancelled" ? "was cancelled" : "failed"}
              </p>
              {err && <p className="mt-0.5">{err}</p>}
            </Alert>
            <div className="flex flex-wrap gap-2">
              {canAdmin && (
                <Button variant="primary" size="sm" onClick={onRetry}>
                  Try again
                </Button>
              )}
              <Button size="sm" onClick={onDismiss}>
                Dismiss
              </Button>
            </div>
          </>
        )}
      </div>
    </Card>
  );
}

// ---------------------------------------------------------------------------
// Draft review after learning
// ---------------------------------------------------------------------------

function DraftReview({
  versionNo,
  versions,
  fallbackItems,
  entity,
  canAdmin,
  onLock,
  onKeep,
}: {
  versionNo: number;
  versions: AsyncState<ActionVersion[]>;
  fallbackItems: Array<Record<string, unknown>> | null;
  entity: string | null;
  canAdmin: boolean;
  onLock: (v: number) => void;
  onKeep: () => void;
}) {
  const v = versions.data?.find((x) => x.version === versionNo);
  const pv = itemPreview(v?.preview ?? null);
  const items = pv?.items ?? fallbackItems;
  const count = pv?.count ?? items?.length ?? 0;
  const loading = !v && versions.loading;
  const isDraft = !v || v.status === "draft";

  return (
    <Card className="ring-2 ring-accent/30">
      <CardHeader
        title={
          <span className="flex flex-wrap items-center gap-2">
            Version {versionNo} preview
            {v && <ActionStatusBadge status={v.status} />}
          </span>
        }
        description={
          loading
            ? "Loading the preview…"
            : `${count} item${count === 1 ? "" : "s"} found${
                pv?.checked_at ? ` · checked ${timeAgo(pv.checked_at)}` : ""
              }${items && count > items.length ? ` · showing the first ${items.length}` : ""}`
        }
        actions={
          <>
            <Button size="sm" onClick={onKeep}>
              {isDraft ? "Keep as draft" : "Close"}
            </Button>
            {canAdmin && isDraft && (
              <Button size="sm" variant="primary" onClick={() => onLock(versionNo)} disabled={count === 0}>
                Lock this version
              </Button>
            )}
          </>
        }
      />
      {loading ? (
        <LoadingState label="Loading preview…" />
      ) : !items || items.length === 0 ? (
        <EmptyState
          title="No items found"
          description="This version extracted nothing, so it can't be locked. Check the seed URLs and learn again, or open the job to see what happened."
        />
      ) : (
        <ItemsTable rows={toItemRows(items)} entity={entity ?? undefined} />
      )}
      {isDraft && count > 0 && (
        <p className="border-t border-border px-4 py-2.5 text-xs text-muted sm:px-5">
          A draft serves nobody. Lock it to make it the version callers use; drafts you keep stay listed under Versions.
        </p>
      )}
    </Card>
  );
}

// ---------------------------------------------------------------------------
// Local writes: write summary, dry-run preview and the Dry run form (spec/local-runner.md P5.7, P5.13)
// ---------------------------------------------------------------------------

/** A write action that runs on a person's local runner (Phase 5: LinkedIn company-page posts). */
function isLocalWrite(action: Action): boolean {
  return action.kind === "write" && action.run_on === "local";
}

/** A list of short lines, or "nothing". */
function SummaryItems({ items }: { items: string[] }) {
  if (items.length === 0) return <span className="text-subtle">nothing</span>;
  if (items.length === 1) return <span className="break-words">{items[0]}</span>;
  return (
    <ul className="list-disc space-y-0.5 pl-4">
      {items.map((t, i) => (
        <li key={i} className="break-words">
          {t}
        </li>
      ))}
    </ul>
  );
}

/** What a write version commits, types, attaches and verifies, and what a dry run of it does (P5.13). */
function WriteSummaryView({ summary, plan }: { summary: WriteSummary | null | undefined; plan?: unknown }) {
  if (!summary) {
    return <p className="text-xs text-subtle">This server did not send a summary of the version&apos;s steps.</p>;
  }
  const t = writeSummaryText(summary, plan);
  const rows: { label: string; body: ReactNode }[] = [
    { label: "Commits", body: <SummaryItems items={t.commit ? [t.commit] : []} /> },
    { label: "Types", body: <SummaryItems items={t.types} /> },
    { label: "Attaches", body: <SummaryItems items={t.attach} /> },
    {
      label: "Verifies",
      body: t.verify ? (
        <>
          <span className="break-words">{t.verify.text}</span>
          {t.verify.steps.length > 0 && (
            <details className="mt-0.5">
              <summary className="cursor-pointer text-xs text-subtle">
                {t.verify.steps.length} step{t.verify.steps.length === 1 ? "" : "s"} after the click
              </summary>
              <ol className="mt-1 list-decimal space-y-0.5 pl-5 text-xs text-muted">
                {t.verify.steps.map((x, i) => (
                  <li key={i} className="break-words">
                    {x}
                  </li>
                ))}
              </ol>
            </details>
          )}
        </>
      ) : (
        <span className="text-subtle">does not re-read the page after the click</span>
      ),
    },
    {
      label: "A dry run",
      body: t.dryRun ? (
        <ul className="list-disc space-y-0.5 pl-4">
          <li className="break-words">
            shows: {t.dryRun.show.length > 0 ? t.dryRun.show.join(", ") : <span className="text-subtle">nothing</span>}
          </li>
          <li className="break-words">
            then discards:{" "}
            {t.dryRun.discard.length === 0 ? (
              <span className="text-subtle">nothing (leaves the page as it is)</span>
            ) : t.dryRun.discard.length === 1 ? (
              t.dryRun.discard[0]
            ) : (
              <ol className="mt-0.5 list-decimal space-y-0.5 pl-5 text-xs text-muted">
                {t.dryRun.discard.map((x, i) => (
                  <li key={i}>{x}</li>
                ))}
              </ol>
            )}
          </li>
        </ul>
      ) : (
        <span className="text-subtle">this plan has no dry-run block</span>
      ),
    },
  ];
  return (
    <dl className="space-y-1.5 text-sm">
      {rows.map((r) => (
        <div key={r.label} className="grid gap-x-3 sm:grid-cols-[6rem_1fr]">
          <dt className="text-xs font-medium text-subtle sm:pt-0.5">{r.label}</dt>
          <dd className="min-w-0 text-fg">{r.body}</dd>
        </div>
      ))}
    </dl>
  );
}

/** A value `dry_run.show` read, as plain text: strings as-is, lists joined, objects as "key: value" pairs. */
function shownText(v: unknown, depth = 0): string {
  if (v === null || v === undefined || v === "") return "—";
  if (typeof v === "string") return v;
  if (typeof v === "number" || typeof v === "boolean") return String(v);
  if (depth > 2) return "…";
  if (Array.isArray(v)) return v.length === 0 ? "—" : v.map((x) => shownText(x, depth + 1)).join(", ");
  if (typeof v === "object") {
    const entries = Object.entries(v as Record<string, unknown>);
    return entries.length === 0 ? "—" : entries.map(([k, x]) => `${k}: ${shownText(x, depth + 1)}`).join("; ");
  }
  return String(v);
}

/** The values `dry_run.show` read at the commit step: identity, text, scheduled line… */
function ShownValues({ shown }: { shown: Record<string, unknown> | null | undefined }) {
  const entries = Object.entries(shown ?? {});
  if (entries.length === 0) return <p className="text-xs text-subtle">Nothing was read at the commit step.</p>;
  return (
    <dl className="space-y-1 text-sm">
      {entries.map(([k, v]) => (
        <div key={k} className="grid gap-x-3 sm:grid-cols-[8rem_1fr]">
          <dt className="font-mono text-xs text-subtle sm:pt-0.5">{k}</dt>
          <dd className="min-w-0 whitespace-pre-wrap break-words">{shownText(v)}</dd>
        </div>
      ))}
    </dl>
  );
}

/** The version's last dry run (P5.7 preview), or the warning that it was never dry-run. */
function DryRunPreviewView({ preview }: { preview: DryRunPreview | null }) {
  if (!preview) {
    return <Alert tone="warning">This version was never dry-run: run one first.</Alert>;
  }
  const reason = preview.error?.code ? RUNNER_REASONS[preview.error.code] : undefined;
  return (
    <div className="space-y-2">
      <p className="flex flex-wrap items-center gap-2 text-sm">
        <Badge tone={preview.ok ? "success" : "danger"}>{preview.ok ? "dry run ok" : "dry run failed"}</Badge>
        <span className="text-muted">
          <time dateTime={preview.at} title={formatDate(preview.at)}>
            {timeAgo(preview.at)}
          </time>
          {preview.by ? ` by ${preview.by}` : ""}
        </span>
        {preview.job_id && <JobLink id={preview.job_id}>Its job</JobLink>}
      </p>
      {preview.error && (
        <Alert>
          <p>
            <span className="font-mono text-xs font-semibold">{preview.error.code}</span>
            {preview.error.step ? <span className="text-xs"> at step {preview.error.step}</span> : null}
          </p>
          <p className="mt-0.5">{preview.error.message}</p>
          {reason && reason !== preview.error.message && <p className="mt-0.5">{reason}</p>}
        </Alert>
      )}
      {(preview.would_commit || preview.stopped_at) && (
        <p className="text-sm">
          <span className="text-xs font-medium text-subtle">Would commit: </span>
          {preview.would_commit ?? "—"}
          {preview.stopped_at && <span className="text-xs text-subtle"> (stopped at {preview.stopped_at})</span>}
        </p>
      )}
      {preview.shown && Object.keys(preview.shown).length > 0 && <ShownValues shown={preview.shown} />}
    </div>
  );
}

/** One field of a write action's input, from `input_schema.properties.input`. */
interface WriteField {
  name: string;
  kind: "text" | "textarea" | "datetime" | "number" | "integer" | "boolean" | "enum";
  required: boolean;
  hint?: string;
  choices?: string[];
}

function asRecord(v: unknown): Record<string, unknown> | null {
  return v && typeof v === "object" && !Array.isArray(v) ? (v as Record<string, unknown>) : null;
}

function writeFields(schema: Action["input_schema"]): WriteField[] {
  const input = asRecord(asRecord(schema?.properties)?.input);
  const props = asRecord(input?.properties);
  if (!props) return [];
  const required = Array.isArray(input?.required) ? (input.required as unknown[]) : [];
  return Object.entries(props).map(([name, raw]) => {
    const p = asRecord(raw) ?? {};
    const t = Array.isArray(p.type) ? p.type.find((x) => x !== "null") : p.type;
    const enums = Array.isArray(p.enum) ? p.enum.filter((x): x is string => typeof x === "string") : [];
    let kind: WriteField["kind"] = "text";
    if (enums.length > 0) kind = "enum";
    else if (t === "boolean") kind = "boolean";
    else if (t === "integer") kind = "integer";
    else if (t === "number") kind = "number";
    else if (p.format === "date-time" || name === "scheduled_at" || name.endsWith("_at")) kind = "datetime";
    else if (name === "text" || name === "body" || name === "message") kind = "textarea";
    const desc = typeof p.description === "string" && p.description ? p.description : undefined;
    return {
      name,
      kind,
      required: required.includes(name),
      hint:
        desc ??
        (kind === "datetime"
          ? "In your time zone, sent with its offset. At least 60 minutes and at most 90 days ahead, on a quarter hour."
          : undefined),
      choices: enums.length > 0 ? enums : undefined,
    };
  });
}

type WriteValues = Record<string, string | boolean>;

/** A `datetime-local` value ("2027-01-05T10:00") as ISO 8601 with the browser's offset ("…T10:00:00+05:30"). */
function withBrowserOffset(local: string): string | null {
  const m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/.exec(local);
  if (!m) return null;
  const d = new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]), Number(m[4]), Number(m[5]), 0, 0);
  if (Number.isNaN(d.getTime())) return null;
  const off = -d.getTimezoneOffset();
  const sign = off >= 0 ? "+" : "-";
  const abs = Math.abs(off);
  const hh = String(Math.floor(abs / 60)).padStart(2, "0");
  const mm = String(abs % 60).padStart(2, "0");
  return `${m[1]}-${m[2]}-${m[3]}T${m[4]}:${m[5]}:00${sign}${hh}:${mm}`;
}

function writeInput(fields: WriteField[], values: WriteValues): { input?: Record<string, unknown>; error?: string; field?: string } {
  const input: Record<string, unknown> = {};
  for (const f of fields) {
    const v = values[f.name];
    if (f.kind === "boolean") {
      if (v === true) input[f.name] = true;
      continue;
    }
    const raw = typeof v === "string" ? v : "";
    const text = f.kind === "textarea" ? raw : raw.trim();
    if (!text.trim()) {
      if (f.required) return { error: `${f.name} is required.`, field: f.name };
      continue;
    }
    if (f.kind === "number" || f.kind === "integer") {
      const n = Number(text);
      if (!Number.isFinite(n) || (f.kind === "integer" && !Number.isInteger(n))) {
        return { error: `${f.name} must be ${f.kind === "integer" ? "a whole number" : "a number"}.`, field: f.name };
      }
      input[f.name] = n;
    } else if (f.kind === "datetime") {
      const iso = withBrowserOffset(text);
      if (!iso) return { error: `${f.name} must be a date and time.`, field: f.name };
      input[f.name] = iso;
    } else {
      input[f.name] = text;
    }
  }
  return { input };
}

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

type DryRunState =
  | { phase: "idle" }
  | { phase: "running"; jobId?: string }
  | { phase: "done"; dryRun: DryRun; jobId: string }
  | {
      phase: "error";
      code: string;
      message: string;
      reason?: string;
      jobId?: string;
      capture?: Capture | null;
    };

/** The screenshot and quoted page text of a dry run or a failed one (P5.9), read from the job's evidence. */
function DryRunEvidence({ jobId }: { jobId: string }) {
  const ev = useAsync(() => api.jobEvidence(jobId), `dry-run-evidence|${jobId}`);
  if (ev.loading && !ev.data) return <LoadingState label="Loading the snapshot…" />;
  if (ev.error || !ev.data) {
    const gone = ev.error instanceof ApiError && ev.error.status === 404;
    return <p className="text-xs text-subtle">{gone ? "No snapshot was kept for this run." : `Couldn't load the snapshot: ${errorMessage(ev.error)}`}</p>;
  }
  const e = ev.data;
  return (
    <div className="space-y-2">
      {e.screenshot && (
        // eslint-disable-next-line @next/next/no-img-element -- a same-origin, authenticated JPEG; next/image cannot proxy it
        <img
          src={api.jobEvidenceScreenshotUrl(jobId, e.screenshot.url)}
          alt={`Screenshot of the runner's tab at step ${e.step ?? "?"}`}
          width={e.screenshot.width ?? undefined}
          height={e.screenshot.height ?? undefined}
          className="h-auto max-h-96 w-full rounded-md border border-border object-contain object-top"
        />
      )}
      {e.page_text && (
        <blockquote className="max-h-48 overflow-auto whitespace-pre-wrap break-words border-l-2 border-border-strong pl-3 text-xs text-muted">
          {e.page_text}
        </blockquote>
      )}
    </div>
  );
}

function DryRunModal({
  site,
  action,
  version,
  onClose,
  onFinished,
}: {
  site: Site;
  action: Action;
  version: number;
  onClose: () => void;
  /** The version's dry-run preview changed: reload the versions. */
  onFinished: () => void;
}) {
  const fields = useMemo(() => writeFields(action.input_schema), [action.input_schema]);
  const [values, setValues] = useState<WriteValues>({});
  const [fieldError, setFieldError] = useState<{ field: string; message: string } | null>(null);
  const [state, setState] = useState<DryRunState>({ phase: "idle" });
  const alive = useRef(true);
  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
    };
  }, []);

  const running = state.phase === "running";

  async function follow(jobId: string) {
    setState({ phase: "running", jobId });
    const until = Date.now() + 5 * 60 * 1000;
    while (alive.current && Date.now() < until) {
      await sleep(2000);
      if (!alive.current) return;
      const job = await api.job(jobId);
      if (!alive.current) return;
      if (!TERMINAL_STATUSES.includes(job.status)) continue;
      onFinished();
      const result = asRecord(job.result);
      if (job.status === "succeeded" && asRecord(result?.data)?.dry_run === true) {
        return setState({ phase: "done", dryRun: result!.data as DryRun, jobId });
      }
      return setState({
        phase: "error",
        code: job.error_code || job.status,
        message: jobErrorText(job.error) ?? `The job ${job.status}.`,
        jobId,
        capture: (asRecord(result?.capture) as Capture | null) ?? null,
      });
    }
    if (alive.current) {
      setState({ phase: "error", code: "still_running", message: "The dry run is still running. Follow it on its job page.", jobId });
    }
  }

  async function submit(e: FormEvent) {
    e.preventDefault();
    if (running) return;
    const built = writeInput(fields, values);
    if (!built.input) return setFieldError({ field: built.field ?? "", message: built.error ?? "Check the input." });
    setFieldError(null);
    setState({ phase: "running" });
    try {
      // On your own runner (no run_as). The dashboard's proxy cuts a request at 30 s, so the server answers
      // within 25 s; a slower run comes back as 202 and the job is followed.
      const res = await sitesApi.dryRun(site.site_id, action.name, version, { input: built.input, timeout_s: 25 });
      if (!alive.current) return;
      if ("dry_run" in res) {
        onFinished();
        return setState({ phase: "done", dryRun: res.dry_run, jobId: res.job_id });
      }
      await follow(res.job_id);
    } catch (err) {
      if (!alive.current) return;
      if (err instanceof ApiError) {
        if (err.details.job_id) onFinished();
        setState({
          phase: "error",
          code: err.code,
          message: err.message,
          reason: err.details.reason,
          jobId: err.details.job_id,
          capture: err.extra.capture,
        });
      } else {
        setState({ phase: "error", code: "error", message: errorMessage(err) });
      }
    }
  }

  const errorFor = (name: string) => (fieldError?.field === name ? fieldError.message : null);
  const setValue = (name: string, v: string | boolean) => setValues((prev) => ({ ...prev, [name]: v }));
  const reasonKey = state.phase === "error" ? (state.reason ?? (hasFriendlyV2Message(state.code) ? undefined : state.code)) : undefined;
  const reasonText = reasonKey ? RUNNER_REASONS[reasonKey] : undefined;

  return (
    <Modal
      open
      onClose={() => !running && onClose()}
      title={`Dry run version ${version}`}
      description="Runs the plan on your own runner up to its commit step, with every rule of a real run, then stops: it never clicks the commit step. Nothing is posted or deleted."
      size="lg"
      footer={
        <>
          <Button onClick={onClose} disabled={running}>
            Close
          </Button>
          <Button type="submit" form="dry-run-form" variant="primary" loading={running}>
            {running ? "Running on your runner…" : state.phase === "idle" ? "Start dry run" : "Run again"}
          </Button>
        </>
      }
    >
      <div className="space-y-4">
        <form id="dry-run-form" onSubmit={submit} className="space-y-3" noValidate>
          {fields.length === 0 ? (
            <p className="text-sm text-muted">This action takes no input.</p>
          ) : (
            fields.map((f) =>
              f.kind === "boolean" ? (
                <Checkbox
                  key={f.name}
                  label={f.name}
                  hint={f.hint}
                  checked={values[f.name] === true}
                  onChange={(v) => setValue(f.name, v)}
                  disabled={running}
                />
              ) : (
                <Field key={f.name} label={<span className="font-mono">{f.name}</span>} optional={!f.required} hint={f.hint} error={errorFor(f.name)}>
                  {(id, hint) =>
                    f.kind === "textarea" ? (
                      <Textarea
                        id={id}
                        aria-describedby={hint}
                        aria-invalid={!!errorFor(f.name) || undefined}
                        value={typeof values[f.name] === "string" ? (values[f.name] as string) : ""}
                        onChange={(e) => setValue(f.name, e.target.value)}
                        disabled={running}
                        maxLength={3000}
                      />
                    ) : f.kind === "enum" ? (
                      <Select
                        id={id}
                        aria-describedby={hint}
                        value={typeof values[f.name] === "string" ? (values[f.name] as string) : ""}
                        onChange={(e) => setValue(f.name, e.target.value)}
                        disabled={running}
                      >
                        <option value="">{f.required ? "Choose…" : "(none)"}</option>
                        {f.choices?.map((c) => (
                          <option key={c} value={c}>
                            {c}
                          </option>
                        ))}
                      </Select>
                    ) : (
                      <Input
                        id={id}
                        type={f.kind === "datetime" ? "datetime-local" : f.kind === "text" ? "text" : "number"}
                        step={f.kind === "datetime" ? 900 : f.kind === "integer" ? 1 : f.kind === "number" ? "any" : undefined}
                        aria-describedby={hint}
                        aria-invalid={!!errorFor(f.name) || undefined}
                        value={typeof values[f.name] === "string" ? (values[f.name] as string) : ""}
                        onChange={(e) => setValue(f.name, e.target.value)}
                        disabled={running}
                      />
                    )
                  }
                </Field>
              ),
            )
          )}
        </form>

        {state.phase === "running" && (
          <LoadingState
            label={state.jobId ? "Still running on your runner… this takes longer than usual." : "Waiting for your runner to reach the commit step…"}
          />
        )}

        {state.phase === "done" && (
          <div className="space-y-3">
            <Alert tone="success">
              {state.dryRun.stopped_at
                ? `Stopped at the commit step ${state.dryRun.stopped_at}: nothing was clicked.`
                : "The commit step was skipped by its condition (for example the post is already gone): nothing would be clicked."}{" "}
              {state.dryRun.discarded ? "The composer was discarded." : ""}{" "}
              <JobLink id={state.jobId}>View the job</JobLink>
            </Alert>
            <p className="text-sm">
              <span className="text-xs font-medium text-subtle">Would commit: </span>
              {state.dryRun.would_commit ?? "—"}
            </p>
            <div>
              <p className="mb-1 text-xs font-medium text-subtle">What the page showed at the commit step</p>
              <ShownValues shown={state.dryRun.shown} />
            </div>
            <DryRunEvidence jobId={state.jobId} />
          </div>
        )}

        {state.phase === "error" && (
          <div className="space-y-3">
            <Alert>
              <p>
                <span className="font-mono text-xs font-semibold">{state.code}</span>
                {state.reason && (
                  <>
                    {" · "}
                    <span className="font-mono text-xs font-semibold">{state.reason}</span>
                  </>
                )}
              </p>
              <p className="mt-1">{state.message}</p>
              {reasonText && reasonText !== state.message && <p className="mt-1">{reasonText}</p>}
              {state.capture?.step && <p className="mt-1 text-xs">Failed at step {state.capture.step}.</p>}
              {state.jobId && (
                <p className="mt-1">
                  <JobLink id={state.jobId}>View the job and its evidence</JobLink>
                </p>
              )}
            </Alert>
            {state.jobId && state.capture && <DryRunEvidence jobId={state.jobId} />}
          </div>
        )}
      </div>
    </Modal>
  );
}

// ---------------------------------------------------------------------------
// Versions
// ---------------------------------------------------------------------------

function VersionsCard({
  action,
  versions,
  canMutate,
  canLock,
  canLearn,
  onLearn,
  onLock,
  onDryRun,
  busy,
}: {
  action: Action;
  versions: AsyncState<ActionVersion[]>;
  canMutate: boolean;
  /** Admins lock drafts of every action, writes included. */
  canLock: boolean;
  canLearn: boolean;
  onLearn: () => void;
  onLock: (v: number) => void;
  /** A local write: tenant admins dry-run any version on their own runner (P5.7); undefined hides the button. */
  onDryRun?: (v: number) => void;
  busy: boolean;
}) {
  const [open, setOpen] = useState<number | null>(null);
  const list = [...(versions.data ?? [])].sort((a, b) => b.version - a.version);
  const localWrite = isLocalWrite(action);

  return (
    <Card>
      <CardHeader
        title="Versions"
        description="Only the locked version serves callers. Locking a draft retires the previously locked one."
      />
      {versions.data === undefined ? (
        versions.error ? (
          <ErrorState error={versions.error} onRetry={versions.reload} />
        ) : (
          <LoadingState />
        )
      ) : list.length === 0 ? (
        <EmptyState
          title="No versions yet"
          description={
            canLearn
              ? "Learn the action from the live site to create a first draft, then check its items and lock it."
              : "Nothing has been learned for this action yet."
          }
          action={
            canLearn && canMutate ? (
              <Button variant="primary" onClick={onLearn} loading={busy}>
                Learn from the site
              </Button>
            ) : undefined
          }
        />
      ) : (
        <Table>
          <thead>
            <tr>
              <Th>Version</Th>
              <Th>Status</Th>
              <Th className="hidden sm:table-cell">Created</Th>
              <Th className="hidden md:table-cell">Locked</Th>
              <Th>{localWrite ? "Dry run" : "Items"}</Th>
              <Th className="w-0">
                <span className="sr-only">Actions</span>
              </Th>
            </tr>
          </thead>
          <tbody>
            {list.map((v) => {
              const expanded = open === v.version;
              return (
                <Fragment key={v.version}>
                  <tr className="hover:bg-surface-2/60">
                    <Td className="font-mono font-medium">
                      v{v.version}
                      {action.locked_version === v.version && <span className="sr-only"> (in use)</span>}
                    </Td>
                    <Td>
                      <ActionStatusBadge status={v.status} />
                    </Td>
                    <Td className="hidden whitespace-nowrap text-muted sm:table-cell">
                      <time dateTime={v.created_at} title={formatDate(v.created_at)}>
                        {timeAgo(v.created_at)}
                      </time>
                    </Td>
                    <Td className="hidden text-muted md:table-cell">
                      {v.locked_at ? (
                        <>
                          <time dateTime={v.locked_at} className="whitespace-nowrap" title={formatDate(v.locked_at)}>
                            {formatDate(v.locked_at)}
                          </time>
                          {v.locked_by && <span className="block text-xs text-subtle">by {v.locked_by}</span>}
                        </>
                      ) : (
                        "—"
                      )}
                    </Td>
                    <Td className="tabular-nums">
                      {localWrite ? (
                        (() => {
                          const d = dryRunPreview(v.preview);
                          return d ? (
                            <Badge tone={d.ok ? "success" : "danger"}>{d.ok ? "dry run ok" : "dry run failed"}</Badge>
                          ) : (
                            <span className="text-xs text-subtle">never dry-run</span>
                          );
                        })()
                      ) : (
                        (itemPreview(v.preview)?.count ?? "—")
                      )}
                    </Td>
                    <Td>
                      <div className="flex justify-end gap-1.5">
                        {((itemPreview(v.preview)?.items.length ?? 0) > 0 || hasRecipe(v.implementation_snapshot) || localWrite) && (
                          <Button size="sm" variant="ghost" onClick={() => setOpen(expanded ? null : v.version)} aria-expanded={expanded}>
                            {expanded ? "Hide" : localWrite ? "Steps & dry run" : "Recipe & preview"}
                          </Button>
                        )}
                        {onDryRun && localWrite && v.status !== "retired" && (
                          <Button size="sm" onClick={() => onDryRun(v.version)}>
                            Dry run
                          </Button>
                        )}
                        {canLock && v.status === "draft" && (
                          <Button size="sm" onClick={() => onLock(v.version)}>
                            Lock
                          </Button>
                        )}
                      </div>
                    </Td>
                  </tr>
                  {expanded && (
                    <tr>
                      <td colSpan={6} className="border-b border-border bg-surface-2/50 p-0">
                        {localWrite && (
                          <div className="grid gap-4 px-4 py-3 sm:px-5 lg:grid-cols-2">
                            <div>
                              <p className="mb-1.5 text-xs font-semibold uppercase tracking-wide text-subtle">What it does</p>
                              <WriteSummaryView summary={v.write_summary} plan={v.implementation_snapshot} />
                            </div>
                            <div>
                              <p className="mb-1.5 text-xs font-semibold uppercase tracking-wide text-subtle">Last dry run</p>
                              <DryRunPreviewView preview={dryRunPreview(v.preview)} />
                            </div>
                          </div>
                        )}
                        <RecipeView snapshot={v.implementation_snapshot} />
                        {itemPreview(v.preview) && (
                          <ItemsTable rows={toItemRows(itemPreview(v.preview)!.items)} entity={action.entity ?? undefined} />
                        )}
                      </td>
                    </tr>
                  )}
                </Fragment>
              );
            })}
          </tbody>
        </Table>
      )}
    </Card>
  );
}

// ---------------------------------------------------------------------------
// Contract + Try it
// ---------------------------------------------------------------------------

function TryIt({ action }: { action: Action }) {
  const events = action.entity === "event";
  const [filter, setFilter] = useState("");
  const [includeOnline, setIncludeOnline] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<ReadResult | null>(null);

  async function run() {
    setBusy(true);
    setError(null);
    try {
      const options = events
        ? { include_online: includeOnline, ...(filter.trim() ? { event_filter: filter.trim() } : {}) }
        : undefined;
      setResult(await sitesApi.read(action.site_id, action.name, options ? { options } : {}));
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="space-y-3 border-t border-border px-4 py-4 sm:px-5">
      <div>
        <h3 className="text-sm font-semibold">Try it</h3>
        <p className="text-sm text-muted">
          Calls the read endpoint as your tenant with the default options. Stored items come back at once unless they
          are older than 48 hours; then it waits up to 60 s for a refresh.
        </p>
      </div>
      {events && (
        <div className="grid gap-3 sm:grid-cols-[1fr_auto] sm:items-end">
          <Field label="Event filter" optional hint="AI relevance filter, e.g. in-person civic volunteering">
            {(id, describedBy) => (
              <Input
                id={id}
                aria-describedby={describedBy}
                value={filter}
                onChange={(e) => setFilter(e.target.value)}
                placeholder="in-person civic volunteering"
              />
            )}
          </Field>
          <div className="pb-2 sm:pb-6">
            <Checkbox label="Include online events" checked={includeOnline} onChange={setIncludeOnline} />
          </div>
        </div>
      )}
      <Button variant="primary" onClick={run} loading={busy}>
        {busy ? "Reading…" : "Run read"}
      </Button>
      {error && <Alert>{error}</Alert>}
      {result && (
        <div className="space-y-3">
          <div className="flex flex-wrap items-center gap-2 text-sm">
            <Badge tone={result.complete ? "success" : "warning"}>
              {result.complete ? "complete" : "incomplete: refresh still running"}
            </Badge>
            <Badge tone={result.health === "ok" ? "success" : "danger"}>health: {result.health}</Badge>
            <Badge>v{result.version}</Badge>
            <span className="text-muted">
              {result.items.length} item{result.items.length === 1 ? "" : "s"}
              {result.scraped_at ? ` · scraped ${timeAgo(result.scraped_at)}` : " · never scraped"}
            </span>
            {result.refresh_job_id && <JobLink id={result.refresh_job_id}>Refresh job</JobLink>}
          </div>
          {result.health === "broken" && (
            <Alert tone="warning">These are stored items: refreshes of this action are failing.</Alert>
          )}
          {result.ai_error && (
            <Alert tone="warning">
              <span className="font-medium">AI filter unavailable:</span> {result.ai_error}. Nothing was filtered out
              and categories are empty.
            </Alert>
          )}
          <div className="overflow-hidden rounded-md border border-border">
            {result.items.length === 0 ? (
              <EmptyState
                title="No items returned"
                description={
                  result.complete
                    ? "Nothing upcoming matched these options."
                    : "A refresh is still running. Run it again in a minute."
                }
              />
            ) : (
              <ItemsTable
                rows={result.items.map((it) => ({
                  key: it.id,
                  data: it.data,
                  meta: <time dateTime={it.updated_at}>{timeAgo(it.updated_at)}</time>,
                }))}
                entity={action.entity ?? undefined}
                metaHeader="Updated"
              />
            )}
          </div>
        </div>
      )}
    </div>
  );
}

function ContractCard({ action, contract }: { action: Action; contract: AsyncState<ActionContract> }) {
  const notAvailable = contract.error instanceof ApiError && contract.error.code === "action_not_available";
  const c = notAvailable ? undefined : contract.data;
  const lookup = isLookup(action);

  return (
    <Card>
      <CardHeader
        title="Contract"
        description="What callers use: the locked version of this action, its schemas and a ready-to-run curl."
      />
      {notAvailable || (contract.data === undefined && !contract.loading && !contract.error) ? (
        <EmptyState
          title="No locked version yet"
          description="Learn the action, check the preview and lock a version. The contract and curl appear here."
        />
      ) : c === undefined ? (
        contract.error ? (
          <ErrorState error={contract.error} onRetry={contract.reload} />
        ) : (
          <LoadingState label="Loading contract…" />
        )
      ) : (
        <>
          <div className="space-y-4 px-4 py-4 sm:px-5">
            <dl className="grid grid-cols-2 gap-x-6 gap-y-3 text-sm sm:grid-cols-4">
              <div className="min-w-0">
                <dt className="text-xs text-subtle">Site id</dt>
                <dd className="break-all font-mono">{c.site_id}</dd>
              </div>
              <div className="min-w-0">
                <dt className="text-xs text-subtle">Action</dt>
                <dd className="break-all font-mono">{c.action}</dd>
              </div>
              <div>
                <dt className="text-xs text-subtle">Kind</dt>
                <dd>
                  <KindBadge kind={c.kind} />
                </dd>
              </div>
              <div>
                <dt className="text-xs text-subtle">Version</dt>
                <dd className="font-mono">v{c.version}</dd>
              </div>
            </dl>
            <div>
              <p className="mb-1 text-xs text-subtle">Endpoint</p>
              <div className="flex flex-wrap items-center gap-2">
                <code className="min-w-0 flex-1 break-all rounded-md border border-border bg-surface-2 px-3 py-2 font-mono text-xs">
                  {c.endpoint}
                </code>
                <CopyButton value={c.endpoint} />
              </div>
            </div>
            <div className="grid gap-3 lg:grid-cols-2">
              <JsonDetails label="Input schema" value={c.input_schema} />
              <JsonDetails label="Output schema" value={c.output_schema} />
            </div>
            <div>
              <p className="mb-1 text-xs text-subtle">Test it with curl (replace the API key placeholder with one of your keys)</p>
              <CodeBlock code={c.curl} label="curl command" />
            </div>
          </div>
          {action.kind === "read" && !lookup && <TryIt action={action} />}
          {action.kind === "read" && lookup && (
            <p className="border-t border-border px-4 py-3 text-sm text-muted sm:px-5">
              This is a lookup: it needs an input (and usually site credentials), so run it with the curl above.
            </p>
          )}
        </>
      )}
    </Card>
  );
}

// ---------------------------------------------------------------------------
// The panel
// ---------------------------------------------------------------------------

const ITEMS_PAGE = 50;

/** Everything stored for this site + action: one shared store, updated by every run that sees an item. */
function ActionItemsCard({ site, action }: { site: Site; action: Action }) {
  const [sort, setSort] = useState<ItemSort>("last_seen");
  const [page, setPage] = useState({ sort: "last_seen" as ItemSort, offset: 0 });
  const offset = page.sort === sort ? page.offset : 0;
  const items = useAsync(
    () => sitesApi.items(site.site_id, action.name, { sort, limit: ITEMS_PAGE, offset }),
    `action-items|${site.site_id}|${action.name}|${sort}|${offset}`,
  );
  const total = items.data?.total ?? 0;
  const to = Math.min(offset + ITEMS_PAGE, total);
  return (
    <Card>
      <CardHeader
        title="Items"
        description="Everything stored for this action, whichever run scraped it (any workspace, Jobs or a read). Last seen moves on every run; last changed only when the content changed."
        actions={
          <div className="flex items-center gap-2">
            <label htmlFor="action-items-sort" className="text-xs text-subtle">
              Sort
            </label>
            <Select id="action-items-sort" className="h-8 w-36" value={sort} onChange={(e) => setSort(e.target.value as ItemSort)}>
              <option value="last_seen">Last seen</option>
              <option value="updated">Last changed</option>
              <option value="first_seen">First seen</option>
            </Select>
            <Button size="sm" onClick={items.reload} disabled={items.loading}>
              Refresh
            </Button>
          </div>
        }
      />
      {items.loading && !items.data ? (
        <LoadingState />
      ) : items.error ? (
        <ErrorState error={items.error} onRetry={items.reload} />
      ) : !items.data || items.data.items.length === 0 ? (
        <EmptyState title="Nothing stored yet" description="Items appear after the first read or run of this site." />
      ) : (
        <>
          <StoredItemsTable items={items.data.items} entity={action.entity ?? undefined} showSite={false} />
          <nav aria-label="Items pages" className="flex items-center justify-between gap-3 px-4 py-3 text-sm sm:px-5">
            <p className="text-muted tabular-nums">
              {offset + 1}–{to} of {total}
            </p>
            <div className="flex gap-2">
              <Button size="sm" disabled={offset === 0 || items.loading} onClick={() => setPage({ sort, offset: Math.max(0, offset - ITEMS_PAGE) })}>
                Previous
              </Button>
              <Button size="sm" disabled={to >= total || items.loading} onClick={() => setPage({ sort, offset: offset + ITEMS_PAGE })}>
                Next
              </Button>
            </div>
          </nav>
        </>
      )}
    </Card>
  );
}

type PanelTab = "versions" | "items";

function PanelTabs({ tab, onChange }: { tab: PanelTab; onChange: (t: PanelTab) => void }) {
  const tabs: { id: PanelTab; label: string }[] = [
    { id: "versions", label: "Versions & contract" },
    { id: "items", label: "Items" },
  ];
  return (
    <div role="tablist" aria-label="Action sections" className="flex gap-1 border-b border-border">
      {tabs.map((t) => (
        <button
          key={t.id}
          type="button"
          role="tab"
          id={`action-tab-${t.id}`}
          aria-selected={tab === t.id}
          aria-controls={`action-tabpanel-${t.id}`}
          onClick={() => onChange(t.id)}
          className={
            "-mb-px border-b-2 px-3 py-2 text-sm font-medium " +
            (tab === t.id ? "border-accent text-fg" : "border-transparent text-muted hover:text-fg")
          }
        >
          {t.label}
        </button>
      ))}
    </div>
  );
}

/** Tenant admins: where this action's browser work runs (PATCH …/actions/{name}). A 422 shows inline. */
function RunOnControl({ site, action, onChanged }: { site: Site; action: Action; onChanged: () => void }) {
  const [value, setValue] = useState<RunOn>(action.run_on ?? "cloud");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    setValue(action.run_on ?? "cloud");
  }, [action.run_on]);

  async function change(next: RunOn) {
    const prev = value;
    if (next === prev) return;
    setValue(next);
    setSaving(true);
    setError(null);
    try {
      const updated = await sitesApi.patchAction(site.site_id, action.name, { run_on: next });
      setValue(updated?.run_on ?? next);
      onChanged();
    } catch (err) {
      setValue(prev);
      setError(errorMessage(err));
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="space-y-1.5">
      <Field
        label="Runs on"
        hint={
          value === "local"
            ? "Runs on a person's local runner (the caller's run_as), in their own Chrome profile, with no AI."
            : "Runs in the cloud."
        }
      >
        {(id, hint) => (
          <Select
            id={id}
            aria-describedby={hint}
            className="sm:max-w-56"
            value={value}
            disabled={saving}
            onChange={(e) => void change(e.target.value as RunOn)}
          >
            <option value="cloud">cloud</option>
            <option value="local">local</option>
          </Select>
        )}
      </Field>
      {error && <Alert>{error}</Alert>}
    </div>
  );
}

export function ActionPanel({
  site,
  action,
  onChanged,
  autoRun,
  onAutoRunConsumed,
}: {
  site: Site;
  action: Action;
  /** Reload the site (action status / locked version changed). */
  onChanged: () => void;
  /** Start learning or repairing as soon as the panel opens. */
  autoRun: RunMode | null;
  onAutoRunConsumed: () => void;
}) {
  const { canAdmin, tenant } = useSession();
  const confirm = useConfirm();
  const storageKey = runKey(tenant?.id ?? "", site.site_id, action.name);
  const [run, setRunState] = useState<RunState | null>(() => (typeof window === "undefined" ? null : loadRun(storageKey)));
  const [review, setReview] = useState<{ version: number; items: Array<Record<string, unknown>> | null } | null>(null);
  const [starting, setStarting] = useState(false);
  const [startError, setStartError] = useState<string | null>(null);
  const [tab, setTab] = useState<PanelTab>("versions");
  const [refreshJob, setRefreshJob] = useState<string | null>(null);
  const [refreshNote, setRefreshNote] = useState<string | null>(null);
  const [refreshing, setRefreshing] = useState(false);
  const [itemsKey, setItemsKey] = useState(0);
  const [dryRunVersion, setDryRunVersion] = useState<number | null>(null);

  const write = action.kind === "write";
  const localWrite = isLocalWrite(action);
  const learned = action.implementation === "learned";
  const broken = action.status === "broken";
  const canMutate = canAdmin && !write;
  const canLearn = learned && !write;
  const hasItems = !write && !isLookup(action);          // list reads store items; lookups and writes don't
  const canRefresh = canAdmin && hasItems && action.locked_version !== null;

  async function refreshNow() {
    setRefreshing(true);
    setStartError(null);
    setRefreshNote(null);
    try {
      const res = await sitesApi.refresh(site.site_id, action.name);
      if (res.visible) setRefreshJob(res.job_id);
      else setRefreshNote("Joined a refresh another workspace already started. Its results land in this action's items.");
    } catch (err) {
      setStartError(errorMessage(err));
    } finally {
      setRefreshing(false);
    }
  }

  const setRun = useCallback(
    (r: RunState | null) => {
      saveRun(storageKey, r);
      setRunState(r);
    },
    [storageKey],
  );

  const versions = useAsync(() => sitesApi.versions(site.site_id, action.name), `versions|${site.site_id}|${action.name}`);
  const contract = useAsync(
    () => sitesApi.contract(site.site_id, action.name),
    `contract|${site.site_id}|${action.name}|${action.locked_version ?? "none"}|${action.run_on ?? "cloud"}`,
  );

  const reloadVersions = versions.reload;
  const start = useCallback(
    async (mode: RunMode) => {
      setStarting(true);
      setStartError(null);
      setReview(null);
      try {
        const res =
          mode === "repair"
            ? await sitesApi.repair(site.site_id, action.name)
            : await sitesApi.learn(site.site_id, action.name);
        setRun({ jobId: res.job_id, version: res.version, mode });
        reloadVersions();
      } catch (err) {
        setStartError(errorMessage(err));
      } finally {
        setStarting(false);
      }
    },
    [site.site_id, action.name, setRun, reloadVersions],
  );

  // Auto-start (from "Add action → learn now" or the broken banner's Repair).
  const autoStarted = useRef(false);
  useEffect(() => {
    if (!autoRun) {
      autoStarted.current = false;
      return;
    }
    if (autoStarted.current) return;
    autoStarted.current = true;
    onAutoRunConsumed();
    if (canMutate && !run) void start(autoRun);
  }, [autoRun, canMutate, run, start, onAutoRunConsumed]);

  function onJobSucceeded(job: Job) {
    if (!run) return;
    setReview({ version: run.version, items: jobItems(job) });
    setRun(null);
    versions.reload();
    onChanged();
  }

  async function lock(v: number) {
    const current = action.locked_version;
    const out: { contract?: ActionContract } = {};
    const ver = versions.data?.find((x) => x.version === v);
    const linkedin = site.site_id === "linkedin-com";
    const ok = await confirm({
      title: `Lock version ${v}?`,
      message: (
        <>
          <span className="block">
            Callers of <span className="font-mono text-fg">{site.site_id}</span> ·{" "}
            <span className="font-mono text-fg">{action.name}</span> will be served by version {v} from now on. Every
            tenant shares this site, so this affects all of them.
          </span>
          {current !== null && current !== v && (
            <span className="mt-2 block">Version {current}, the one in use now, becomes retired.</span>
          )}
          {localWrite && (
            <span className="mt-2 block font-medium text-fg">
              {linkedin ? (
                <>
                  This version writes on LinkedIn <strong>as a company page</strong>, from the runner of the person each
                  call names (<code className="font-mono">run_as</code>), on the page each call names (
                  <code className="font-mono">page</code>); that person must administer it.
                </>
              ) : (
                <>
                  This version writes on {site.name || site.site_id} from the runner of the person each call names (
                  <code className="font-mono">run_as</code>), in that person&apos;s own signed-in Chrome profile.
                </>
              )}
            </span>
          )}
          {localWrite && (
            <div className="mt-2 rounded-md border border-border bg-surface-2 px-3 py-2">
              <WriteSummaryView summary={ver?.write_summary} plan={ver?.implementation_snapshot} />
            </div>
          )}
          {localWrite && (
            <div className="mt-2">
              <p className="mb-1 text-xs font-semibold uppercase tracking-wide text-subtle">Last dry run</p>
              <DryRunPreviewView preview={dryRunPreview(ver?.preview ?? null)} />
            </div>
          )}
          {write && (
            <span className="mt-2 block font-medium text-fg">
              This is a write action: every call from now on submits real data on the live site with version {v}.
              Check its steps under “{localWrite ? "Steps & dry run" : "Recipe & preview"}” before you lock it.
            </span>
          )}
        </>
      ),
      confirmLabel: "Lock version",
      danger: write,
      action: async () => {
        out.contract = await sitesApi.lock(site.site_id, action.name, v);
      },
    });
    if (!ok) return;
    setReview(null);
    if (out.contract) contract.setData(out.contract);
    versions.reload();
    onChanged();
  }

  return (
    <div className="space-y-6">
      <Card>
        <CardHeader
          title={
            <span className="flex flex-wrap items-center gap-2">
              <span className="font-mono">{action.name}</span>
              <KindBadge kind={action.kind} />
              <Badge>{action.implementation}</Badge>
              <RunOnBadge runOn={action.run_on} />
              <ActionStatusBadge status={action.status} />
            </span>
          }
          description={action.entity ? `Entity: ${action.entity}` : undefined}
          actions={
            (canMutate && !run) || canRefresh ? (
              <>
                {canRefresh && (
                  <Button variant="primary" onClick={refreshNow} loading={refreshing} disabled={refreshing || !!refreshJob}>
                    Refresh now
                  </Button>
                )}
                {canMutate && !run && canLearn && (
                  <Button onClick={() => start("learn")} loading={starting} disabled={starting}>
                    {(versions.data?.length ?? 0) > 0 ? "Learn again" : "Learn"}
                  </Button>
                )}
                {canMutate && !run && broken && (
                  <Button variant="danger" onClick={() => start("repair")} loading={starting} disabled={starting}>
                    Repair
                  </Button>
                )}
              </>
            ) : undefined
          }
        />
        <div className="space-y-4 px-4 py-4 sm:px-5">
          {broken && (
            <Alert>
              <p className="font-medium">Broken</p>
              <p className="mt-0.5">
                The last {action.consecutive_failures} run{action.consecutive_failures === 1 ? "" : "s"} failed.
                {action.locked_version !== null &&
                  ` Callers still get the stored items from version ${action.locked_version}, with health "broken".`}{" "}
                {canMutate
                  ? learned
                    ? "Repair re-learns it from the live site and creates a new draft; lock it to take effect."
                    : "This is a code action: once the connector is fixed, run Repair and lock the new draft."
                  : "A tenant admin can repair it."}
              </p>
            </Alert>
          )}
          {write && !localWrite && (
            <Alert tone="accent">
              Write actions submit real data on the live site, so they can&apos;t be learned or tried from here. Check a
              draft&apos;s steps under “Recipe & preview”, then lock it: callers run the locked version with the
              contract below.
            </Alert>
          )}
          {localWrite && (
            <Alert tone="accent">
              This write runs on the runner of the person each call names, in their own signed-in Chrome. It can&apos;t
              be learned here.{" "}
              {canAdmin
                ? "Use Dry run on a version to run it on your own runner up to the commit step (nothing is clicked), check what it shows, then lock it."
                : "A tenant admin dry-runs a version on their own runner before locking it."}
            </Alert>
          )}
          {startError && <Alert>{startError}</Alert>}
          {refreshNote && <Alert tone="accent">{refreshNote}</Alert>}
          {canAdmin && !write && (action.implementation === "plan" || action.implementation === "render") && (
            <RunOnControl site={site} action={action} onChanged={onChanged} />
          )}
          <dl className="grid grid-cols-2 gap-x-6 gap-y-3 text-sm md:grid-cols-4">
            <div>
              <dt className="text-xs text-subtle">Locked version</dt>
              <dd className="font-mono">{action.locked_version !== null ? `v${action.locked_version}` : "none"}</dd>
            </div>
            <div>
              <dt className="text-xs text-subtle">Last success</dt>
              <dd title={formatDate(action.last_success_at)}>{timeAgo(action.last_success_at)}</dd>
            </div>
            <div>
              <dt className="text-xs text-subtle">Last failure</dt>
              <dd title={formatDate(action.last_failure_at)}>{timeAgo(action.last_failure_at)}</dd>
            </div>
            <div>
              <dt className="text-xs text-subtle">Consecutive failures</dt>
              <dd className={action.consecutive_failures > 0 ? "font-medium text-danger tabular-nums" : "tabular-nums"}>
                {action.consecutive_failures}
              </dd>
            </div>
          </dl>
          {action.seed_urls?.length > 0 && (
            <div>
              <p className="text-xs text-subtle">Seed URLs</p>
              <ul className="mt-0.5 space-y-0.5 text-sm">
                {action.seed_urls.map((u) => (
                  <li key={u} className="break-all">
                    <a href={u} target="_blank" rel="noopener noreferrer" className="text-accent hover:underline">
                      {u}
                    </a>
                  </li>
                ))}
              </ul>
            </div>
          )}
        </div>
      </Card>

      {refreshJob && (
        <RefreshProgress
          key={refreshJob}
          jobId={refreshJob}
          onFinished={() => {
            setItemsKey((k) => k + 1);
            onChanged();
          }}
          onDismiss={() => setRefreshJob(null)}
        />
      )}

      {run && (
        <JobProgress
          key={run.jobId}
          run={run}
          canAdmin={canMutate}
          onSucceeded={onJobSucceeded}
          onDismiss={() => {
            setRun(null);
            versions.reload();
          }}
          onRetry={() => {
            const mode = run.mode;
            setRun(null);
            void start(mode);
          }}
        />
      )}

      {review && (
        <DraftReview
          versionNo={review.version}
          versions={versions}
          fallbackItems={review.items}
          entity={action.entity}
          canAdmin={canMutate}
          onLock={lock}
          onKeep={() => setReview(null)}
        />
      )}

      {hasItems && <PanelTabs tab={tab} onChange={setTab} />}

      {(!hasItems || tab === "versions") && (
        <div role={hasItems ? "tabpanel" : undefined} id="action-tabpanel-versions" aria-labelledby={hasItems ? "action-tab-versions" : undefined} className="space-y-6">
          <VersionsCard
            action={action}
            versions={versions}
            canMutate={canMutate}
            canLock={canAdmin}
            canLearn={canLearn && !run}
            onLearn={() => start("learn")}
            onLock={lock}
            onDryRun={canAdmin && localWrite ? setDryRunVersion : undefined}
            busy={starting}
          />

          <ContractCard action={action} contract={contract} />
        </div>
      )}

      {hasItems && tab === "items" && (
        <div role="tabpanel" id="action-tabpanel-items" aria-labelledby="action-tab-items">
          <ActionItemsCard key={itemsKey} site={site} action={action} />
        </div>
      )}

      {dryRunVersion !== null && (
        <DryRunModal
          key={dryRunVersion}
          site={site}
          action={action}
          version={dryRunVersion}
          onClose={() => setDryRunVersion(null)}
          onFinished={versions.reload}
        />
      )}
    </div>
  );
}
