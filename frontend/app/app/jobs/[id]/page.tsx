"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { useEffect, useRef, useState } from "react";
import { useConfirm } from "@/components/confirm";
import { ItemsTable } from "@/components/items-table";
import { describeJob } from "@/components/jobs";
import {
  Alert,
  Badge,
  Button,
  Card,
  CardHeader,
  EmptyState,
  ErrorState,
  LoadingState,
  PageHeader,
  Spinner,
  Stat,
  StatusBadge,
} from "@/components/ui";
import {
  api,
  ApiError,
  RUNNER_REASONS,
  type AiResultInfo,
  type Capture,
  type ConnectorResult,
  type CrawlResult,
  type Job,
  type RefreshResult,
  type WriteJobState,
} from "@/lib/api";
import { cellText, duration, formatDate, jobErrorText, usd } from "@/lib/format";
import { useAsync } from "@/lib/hooks";
import { isTerminal, useLiveJob, type LiveMode } from "@/lib/live-job";
import { PlanRuns, type RunStats } from "@/components/recipe-view";

function LiveIndicator({ mode }: { mode: LiveMode }) {
  const label = {
    connecting: "Connecting…",
    live: "Live",
    polling: "Updating every few seconds",
    done: "Finished",
  }[mode];
  return (
    <span className="inline-flex items-center gap-1.5 text-xs text-muted" aria-live="polite">
      {mode === "live" && <span className="size-2 animate-pulse rounded-full bg-success" aria-hidden />}
      {(mode === "connecting" || mode === "polling") && <Spinner className="size-3" />}
      {label}
    </span>
  );
}

function asCrawlResult(job: Job): CrawlResult | null {
  if (job.kind === "connector") return null;
  const r = job.result as Partial<CrawlResult> | null;
  if (!r || typeof r !== "object" || !Array.isArray(r.items)) return null;
  return { ...r, items: r.items, stats: r.stats ?? {} };
}

function planRuns(job: Job): RunStats[] {
  const r = job.result as { plan_runs?: RunStats[]; implementation_snapshot?: { check_run?: RunStats[] } } | null;
  return r?.plan_runs ?? r?.implementation_snapshot?.check_run ?? [];
}

function refreshResult(job: Job): RefreshResult | null {
  if (job.kind !== "site_refresh" || !job.result || typeof job.result !== "object") return null;
  const r = job.result as Partial<RefreshResult>;
  return r.site_id && r.stored ? (r as RefreshResult) : null;
}

function connectorResult(job: Job): ConnectorResult | null {
  if (job.kind !== "connector" || !job.result || typeof job.result !== "object") return null;
  const r = job.result as Partial<ConnectorResult>;
  // Tolerate a bare payload (older shape) by treating the whole result as data.
  return "data" in r ? (r as ConnectorResult) : { data: r };
}

/** Connector payloads that contain a list of events or items get a table too. */
function connectorRows(payload: unknown): Array<Record<string, unknown>> | null {
  if (!payload || typeof payload !== "object") return null;
  const r = payload as Record<string, unknown>;
  for (const k of ["events", "items"]) {
    if (Array.isArray(r[k]) && (r[k] as unknown[]).every((x) => x && typeof x === "object")) {
      return r[k] as Array<Record<string, unknown>>;
    }
  }
  return null;
}

function AiErrors({ errors }: { errors?: string[] }) {
  if (!errors?.length) return null;
  const unique = [...new Set(errors)];
  return (
    <Alert tone="warning">
      <p className="font-medium">AI was unavailable for part of this job</p>
      <ul className="mt-1 list-disc space-y-0.5 pl-5">
        {unique.slice(0, 5).map((e) => (
          <li key={e}>{e}</li>
        ))}
        {unique.length > 5 && <li>…and {unique.length - 5} more</li>}
      </ul>
      <p className="mt-1 text-xs">
        Check the AI page: a provider must be configured and the monthly budget not reached.{" "}
        <Link href="/app/ai" className="underline">
          Open AI settings
        </Link>
      </p>
    </Alert>
  );
}

function inputEntity(job: Job): string | undefined {
  const i = job.input as { entity?: unknown } | null;
  if (!i) return job.kind === "connector" ? "event" : undefined;
  if (typeof i.entity === "string") return i.entity;
  if (i.entity && typeof i.entity === "object") return (i.entity as { name?: string }).name;
  return job.kind === "ingest" ? "event" : undefined;
}

function Logs({ lines }: { lines: { id: number; at: string; level?: string; message: string }[] }) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const el = ref.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [lines.length]);
  if (lines.length === 0) return <p className="px-4 py-6 text-center text-sm text-subtle">No log lines yet.</p>;
  return (
    <div ref={ref} className="max-h-72 overflow-y-auto px-4 py-3 font-mono text-xs leading-relaxed" role="log" aria-live="polite">
      {lines.map((l) => (
        <div key={l.id} className={l.level === "error" ? "text-danger" : l.level === "warning" ? "text-warning-soft-fg" : ""}>
          <span className="text-subtle">{new Date(l.at).toLocaleTimeString()}</span> {l.message}
        </div>
      ))}
    </div>
  );
}

/** P5.9: the evidence summary of a local write or dry run, from the job result. */
function jobCapture(job: Job): Capture | null {
  const c = (job.result as { capture?: unknown } | null)?.capture;
  return c && typeof c === "object" && !Array.isArray(c) ? (c as Capture) : null;
}

/** P5.6: the write block of a local write job's result. */
function jobWrite(job: Job): WriteJobState | null {
  if (job.kind !== "site_write") return null;
  const w = (job.result as { write?: unknown } | null)?.write;
  return w && typeof w === "object" && !Array.isArray(w) ? (w as WriteJobState) : null;
}

/** A dry-run job: `local.write.dry_run` in its input, or a capture taken at a dry run's stop. */
function isDryRun(job: Job, capture: Capture | null): boolean {
  const local = (job.input as { local?: { write?: { dry_run?: unknown } } } | null)?.local;
  if (local?.write?.dry_run === true) return true;
  const data = (job.result as { data?: { dry_run?: unknown } } | null)?.data;
  return data?.dry_run === true || capture?.code === "dry_run";
}

function bytes(n: number | null | undefined): string | null {
  if (typeof n !== "number" || !Number.isFinite(n)) return null;
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(2)} MB`;
}

const WRITE_TONE: Record<string, "success" | "danger" | "warning" | "accent"> = {
  succeeded: "success",
  failed: "danger",
  outcome_unknown: "warning",
  running: "accent",
};

function WriteCard({ write }: { write: WriteJobState }) {
  const committed = write.committed;
  return (
    <Card>
      <CardHeader
        title="Write"
        description="A local write: the runner clicks the commit step only after the server confirmed it."
      />
      <dl className="grid grid-cols-2 gap-x-6 gap-y-3 px-4 py-4 text-sm sm:grid-cols-4 sm:px-5">
        <div>
          <dt className="text-xs text-subtle">Write status</dt>
          <dd className="mt-0.5">
            <Badge tone={WRITE_TONE[write.status] ?? "accent"}>{write.status}</Badge>
          </dd>
        </div>
        <div>
          <dt className="text-xs text-subtle">The commit click happened</dt>
          <dd className="mt-0.5 font-medium">
            {committed === true ? "yes" : committed === false ? "no" : write.submit_started ? "unknown (it may have)" : "no"}
          </dd>
        </div>
        <div>
          <dt className="text-xs text-subtle">Server confirmed the commit</dt>
          <dd className="mt-0.5">{write.submit_started ? "yes" : "no"}</dd>
        </div>
        <div>
          <dt className="text-xs text-subtle">Verified afterwards</dt>
          <dd className="mt-0.5">{write.verified === true ? "yes" : write.verified === false ? "no" : "—"}</dd>
        </div>
      </dl>
      {write.status === "outcome_unknown" && (
        <div className="px-4 pb-4 sm:px-5">
          <Alert tone="warning">
            It may have been scheduled: check the page&apos;s scheduled posts before trying again. A replay with the same
            Idempotency-Key answers this outcome again; <code className="font-mono">force: true</code> runs it again.
          </Alert>
        </div>
      )}
    </Card>
  );
}

/** P5.9 / P5.13: the failure evidence (or the dry-run snapshot) of a local write job. */
function EvidenceCard({ jobId, capture, dryRun }: { jobId: string; capture: Capture; dryRun: boolean }) {
  const ev = useAsync(() => api.jobEvidence(jobId), `job-evidence|${jobId}|${capture.event_id}`);
  const expired = ev.error instanceof ApiError && ev.error.status === 404;
  const e = ev.data;
  const reason = (e?.code ?? capture.code) ? RUNNER_REASONS[(e?.code ?? capture.code) as string] : undefined;
  const sizes = [bytes(capture.screenshot_bytes) && `screenshot ${bytes(capture.screenshot_bytes)}`, bytes(capture.dom_bytes) && `DOM ${bytes(capture.dom_bytes)}`]
    .filter(Boolean)
    .join(" · ");
  return (
    <Card>
      <CardHeader
        title={dryRun ? "Dry-run snapshot" : "Failure evidence"}
        description={`What the runner's tab showed ${dryRun ? "at the commit step" : "when the run failed"}. Kept 14 days.${sizes ? ` ${sizes}.` : ""}`}
      />
      {ev.loading && !e ? (
        <LoadingState label="Loading the evidence…" />
      ) : expired ? (
        <EmptyState title="Evidence expired" description="Evidence is kept for 14 days; this job's is gone." />
      ) : ev.error || !e ? (
        <ErrorState error={ev.error} onRetry={ev.reload} />
      ) : (
        <div className="space-y-4 px-4 py-4 sm:px-5">
          <dl className="grid grid-cols-1 gap-x-6 gap-y-3 text-sm sm:grid-cols-3">
            <div>
              <dt className="text-xs text-subtle">Step</dt>
              <dd className="break-all font-mono text-xs">{e.step ?? capture.step ?? "—"}</dd>
            </div>
            <div>
              <dt className="text-xs text-subtle">Code</dt>
              <dd className="break-all font-mono text-xs">{e.code ?? capture.code ?? "—"}</dd>
            </div>
            <div>
              <dt className="text-xs text-subtle">Captured</dt>
              <dd>{formatDate(e.captured_at)}</dd>
            </div>
            {(e.message || reason) && (
              <div className="sm:col-span-3">
                <dt className="text-xs text-subtle">Message</dt>
                <dd className="break-words">{e.message ?? reason}</dd>
                {e.message && reason && reason !== e.message && <dd className="mt-0.5 text-xs text-muted">{reason}</dd>}
              </div>
            )}
            {(e.url || e.title) && (
              <div className="min-w-0 sm:col-span-3">
                <dt className="text-xs text-subtle">Page</dt>
                {e.title && <dd className="break-words">{e.title}</dd>}
                {e.url && <dd className="break-all font-mono text-xs text-muted">{e.url}</dd>}
              </div>
            )}
          </dl>
          {e.page_text ? (
            <div>
              <p className="mb-1 text-xs text-subtle">Page text</p>
              <blockquote className="max-h-64 overflow-auto whitespace-pre-wrap break-words border-l-2 border-border-strong pl-3 text-sm text-muted">
                {e.page_text}
              </blockquote>
            </div>
          ) : null}
          {e.screenshot ? (
            <figure>
              {/* eslint-disable-next-line @next/next/no-img-element -- a same-origin, authenticated JPEG; next/image cannot proxy it */}
              <img
                src={api.jobEvidenceScreenshotUrl(jobId, e.screenshot.url)}
                alt={`Screenshot of the runner's tab at step ${e.step ?? "?"}`}
                width={e.screenshot.width ?? undefined}
                height={e.screenshot.height ?? undefined}
                className="h-auto w-full rounded-md border border-border"
              />
              <figcaption className="mt-1 text-xs text-subtle">
                The visible part of the window
                {e.screenshot.width && e.screenshot.height ? `, ${e.screenshot.width}×${e.screenshot.height}` : ""}
                {bytes(e.screenshot.bytes) ? `, ${bytes(e.screenshot.bytes)}` : ""}.
              </figcaption>
            </figure>
          ) : (
            <p className="text-xs text-subtle">
              {e.screenshot_omitted === "too_large"
                ? "No screenshot was kept: it was over 400 KB even at low quality."
                : "No screenshot was kept (none could be taken in time)."}
            </p>
          )}
          {e.dom_excerpt ? (
            <details className="group rounded-md border border-border">
              <summary className="flex cursor-pointer select-none items-center justify-between gap-2 px-3 py-2 text-sm font-medium hover:bg-surface-2">
                DOM excerpt{e.dom_truncated ? " (cut)" : ""}
                <span className="text-xs font-normal text-subtle group-open:hidden">Show</span>
                <span className="hidden text-xs font-normal text-subtle group-open:inline">Hide</span>
              </summary>
              {/* Shown as text, never rendered as HTML. */}
              <pre className="max-h-96 overflow-auto whitespace-pre-wrap break-all border-t border-border bg-surface-2 px-3 py-2 font-mono text-xs leading-relaxed">
                {e.dom_excerpt}
              </pre>
            </details>
          ) : null}
        </div>
      )}
    </Card>
  );
}

export default function JobDetailPage() {
  const { id } = useParams<{ id: string }>();
  const { job, setJob, error, logs, mode } = useLiveJob(id);
  const confirm = useConfirm();
  const [showInput, setShowInput] = useState(false);

  if (!job) {
    return (
      <>
        <PageHeader title="Job" back={{ href: "/app/jobs", label: "Jobs" }} />
        <Card>{error ? <ErrorState error={error} /> : <LoadingState label="Loading job…" />}</Card>
      </>
    );
  }

  const crawl = asCrawlResult(job);
  const refresh = refreshResult(job);
  const conn = connectorResult(job);
  const connRows = conn ? connectorRows(conn.data) : null;
  const ai = crawl?.ai ?? conn?.ai ?? (job.result as { ai?: AiResultInfo } | null)?.ai;
  const stored = crawl?.stored ?? conn?.stored;
  const p = job.progress ?? {};
  const err = jobErrorText(job.error);
  const active = !isTerminal(job);
  const entity = crawl?.entity ?? inputEntity(job);
  const capture = jobCapture(job);
  const write = jobWrite(job);
  const dryRun = isDryRun(job, capture);

  async function onCancel() {
    await confirm({
      title: "Cancel this job?",
      message: "Running jobs stop at the next page. Items already extracted are kept.",
      confirmLabel: "Cancel job",
      action: async () => {
        const j = await api.cancelJob(job!.id);
        setJob(j);
      },
    });
  }

  return (
    <>
      <PageHeader
        back={{ href: "/app/jobs", label: "Jobs" }}
        title={
          <span className="flex flex-wrap items-center gap-3">
            <span className="break-all">{describeJob(job)}</span>
            <StatusBadge status={job.status} />
          </span>
        }
        description={
          <span className="flex flex-wrap items-center gap-x-3 gap-y-1">
            <Badge>{job.kind}</Badge>
            <span className="font-mono text-xs">{job.id}</span>
            {job.site_id && (
              <Link
                href={`/app/sites/${encodeURIComponent(job.site_id)}${job.action ? `?action=${encodeURIComponent(job.action)}` : ""}`}
                className="text-xs text-accent hover:underline"
              >
                {job.site_id}
                {job.action ? ` · ${job.action}` : ""}
              </Link>
            )}
            {job.source_id && (
              <Link href="/app/sources" className="text-xs text-accent hover:underline">
                from a scheduled source
              </Link>
            )}
            <LiveIndicator mode={mode} />
          </span>
        }
        actions={
          active && (
            <Button variant="danger" onClick={onCancel}>
              Cancel job
            </Button>
          )
        }
      />

      {error && <Alert tone="warning" className="mb-4">Lost contact with the server; retrying…</Alert>}

      <div className="space-y-6">
        {/* Progress */}
        <div className="grid grid-cols-2 gap-3 md:grid-cols-4">
          <Stat label="Pages" value={p.pages ?? 0} />
          <Stat label="Items" value={p.items ?? crawl?.items.length ?? 0} />
          <Stat label="AI calls" value={p.llm_calls ?? 0} />
          <Stat label="Layouts learned" value={p.recipes_learned ?? 0} hint="while learning" />
        </div>

        <AiErrors errors={ai?.errors} />

        {planRuns(job).length > 0 && (
          <Card>
            <CardHeader title="Recipe run" description="The path each recipe took: entry, fallbacks, retries, failed checks and AI per step." />
            <div className="px-4 py-4 sm:px-5">
              <PlanRuns runs={planRuns(job)} title="" />
            </div>
          </Card>
        )}

        <Card>
          <CardHeader title="Progress" />
          <div className="space-y-3 px-4 py-4 sm:px-5">
            {active && (
              <div className="h-1.5 overflow-hidden rounded-full bg-surface-2" aria-hidden>
                <div className="h-full w-1/3 animate-pulse rounded-full bg-accent" />
              </div>
            )}
            <p className="text-sm">
              {p.message ??
                (job.status === "queued"
                  ? "Waiting for a worker…"
                  : job.status === "succeeded"
                    ? "Finished."
                    : job.status === "cancelled"
                      ? "Cancelled."
                      : job.status === "failed"
                        ? "Failed."
                        : "Working…")}
            </p>
            <dl className="grid grid-cols-1 gap-x-6 gap-y-1 text-xs text-muted sm:grid-cols-3">
              <div>
                <dt className="inline text-subtle">Created </dt>
                <dd className="inline">{formatDate(job.created_at)}</dd>
              </div>
              <div>
                <dt className="inline text-subtle">Started </dt>
                <dd className="inline">{formatDate(job.started_at)}</dd>
              </div>
              <div>
                <dt className="inline text-subtle">Duration </dt>
                <dd className="inline">{duration(job.started_at, job.finished_at)}</dd>
              </div>
            </dl>
            {err && <Alert>{err}</Alert>}
          </div>
        </Card>

        {write && !dryRun && <WriteCard write={write} />}
        {capture && <EvidenceCard jobId={job.id} capture={capture} dryRun={dryRun} />}

        {/* Result */}
        {crawl && (
          <>
            {(stored || ai || Object.keys(crawl.stats).length > 0) && (
              <Card>
                <CardHeader title="Stats" />
                <dl className="grid grid-cols-2 gap-x-6 gap-y-3 px-4 py-4 text-sm sm:grid-cols-4 sm:px-5">
                  {stored &&
                    (["created", "updated", "unchanged"] as const).map((k) => (
                      <div key={k}>
                        <dt className="text-xs text-subtle">Stored · {k}</dt>
                        <dd className="font-medium tabular-nums">{stored[k] ?? 0}</dd>
                      </div>
                    ))}
                  {ai && (
                    <>
                      <div>
                        <dt className="text-xs text-subtle">AI calls</dt>
                        <dd className="font-medium tabular-nums">{ai.calls ?? 0}</dd>
                      </div>
                      <div>
                        <dt className="text-xs text-subtle">AI cost</dt>
                        <dd className="font-medium tabular-nums">{usd(ai.cost_usd ?? 0)}</dd>
                      </div>
                    </>
                  )}
                  {crawl.needs_review !== undefined && (
                    <div>
                      <dt className="text-xs text-subtle">Needs review</dt>
                      <dd className="font-medium tabular-nums">{crawl.needs_review}</dd>
                    </div>
                  )}
                  {Object.entries(crawl.stats).map(([k, v]) => (
                    <div key={k}>
                      <dt className="text-xs text-subtle">{k.replace(/_/g, " ")}</dt>
                      <dd className="break-words font-medium tabular-nums">{cellText(v)}</dd>
                    </div>
                  ))}
                </dl>
              </Card>
            )}
            {crawl.report && crawl.report.length > 0 && (
              <Card>
                <CardHeader title="Inputs" description="What was read from each file, text or URL." />
                <ul className="divide-y divide-border">
                  {crawl.report.map((r, i) => (
                    <li key={i} className="flex flex-wrap items-center justify-between gap-2 px-4 py-2.5 text-sm sm:px-5">
                      <span className="min-w-0 break-all">{r.input}</span>
                      {r.error ? (
                        <Badge tone="danger">{r.error}</Badge>
                      ) : (
                        <Badge tone={r.events > 0 ? "success" : "neutral"}>
                          {r.events} item{r.events === 1 ? "" : "s"}
                        </Badge>
                      )}
                    </li>
                  ))}
                </ul>
              </Card>
            )}
            <Card>
              <CardHeader
                title={`Items (${crawl.items.length})`}
                description={entity ? `Entity: ${entity}` : undefined}
                actions={
                  crawl.items.length > 0 && (
                    <Link href={`/app/items${entity ? `?entity=${encodeURIComponent(entity)}` : ""}`} className="text-sm font-medium text-accent hover:underline">
                      Browse stored items
                    </Link>
                  )
                }
              />
              {crawl.items.length === 0 ? (
                <EmptyState title="No items extracted" description="Check the log below or try different URLs or options." />
              ) : (
                <ItemsTable
                  entity={entity}
                  rows={crawl.items.map((d, i) => ({ key: String(d.link ?? d.url ?? i) + ":" + i, data: d }))}
                />
              )}
            </Card>
          </>
        )}

        {conn && (
          <Card>
            <CardHeader
              title="Connector result"
              description={
                stored || ai
                  ? [
                      stored && `Stored: ${stored.created} new, ${stored.updated} updated, ${stored.unchanged} unchanged`,
                      ai && `AI: ${ai.calls ?? 0} calls, ${usd(ai.cost_usd ?? 0)}`,
                    ]
                      .filter(Boolean)
                      .join(" · ")
                  : undefined
              }
            />
            {connRows && connRows.length > 0 && (
              <ItemsTable rows={connRows.map((d, i) => ({ key: String(i), data: d }))} />
            )}
            <pre className="max-h-96 overflow-auto border-t border-border bg-surface-2 px-4 py-3 font-mono text-xs leading-relaxed">
              {JSON.stringify(conn.data, null, 2)}
            </pre>
          </Card>
        )}

        {refresh && (
          <Card>
            <CardHeader
              title="Refresh"
              description={`Version ${refresh.version} · ${refresh.count} item(s) scraped`}
              actions={
                <Link
                  href={`/app/sites/${encodeURIComponent(refresh.site_id)}?action=${encodeURIComponent(refresh.action)}`}
                  className="text-sm font-medium text-accent hover:underline"
                >
                  Open site items
                </Link>
              }
            />
            <dl className="grid grid-cols-3 gap-x-6 gap-y-3 px-4 py-4 text-sm sm:px-5">
              {(["created", "updated", "unchanged"] as const).map((k) => (
                <div key={k}>
                  <dt className="text-xs text-subtle">Stored · {k}</dt>
                  <dd className="font-medium tabular-nums">{refresh.stored[k] ?? 0}</dd>
                </div>
              ))}
            </dl>
          </Card>
        )}

        {!crawl && job.kind !== "connector" && job.status === "succeeded" && job.result != null && (
          <Card>
            <CardHeader title="Result" />
            <pre className="max-h-96 overflow-auto px-4 py-3 font-mono text-xs">{JSON.stringify(job.result, null, 2)}</pre>
          </Card>
        )}

        <Card>
          <CardHeader title="Log" description={mode === "live" ? "Streaming" : undefined} />
          <Logs lines={logs} />
        </Card>

        <Card>
          <CardHeader
            title="Input"
            actions={
              <Button size="sm" variant="ghost" onClick={() => setShowInput((s) => !s)} aria-expanded={showInput}>
                {showInput ? "Hide" : "Show"}
              </Button>
            }
          />
          {showInput && (
            <pre className="max-h-96 overflow-auto px-4 py-3 font-mono text-xs">{JSON.stringify(job.input, null, 2)}</pre>
          )}
        </Card>
      </div>
    </>
  );
}
