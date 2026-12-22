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
  errorMessage,
  hasFriendlyV2Message,
  RUNNER_REASONS,
  runnersApi,
  sitesApi,
  TERMINAL_STATUSES,
  type RenderWire,
  type Runner,
  type RunnerPairing,
  type SiteSummary,
} from "@/lib/api";
import { jobErrorText, timeAgo } from "@/lib/format";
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
          <Th>
            <span className="inline-flex items-center gap-2">
              Site sign-ins <ComingSoon />
            </span>
          </Th>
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
            <Td className="max-w-56 text-xs text-subtle">
              Sign-in status per site (LinkedIn, X) will show here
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
        <strong className="font-semibold">Paired.</strong> Now start it with <Cmd>uv run scraper0 agent run</Cmd>; it shows
        as online within a few seconds.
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
          : "Run these two commands on the machine that should do the browsing."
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
        {/* Once paired the code is spent, so the pair command (which contains it) goes too. */}
        {!paired && (
          <div className="space-y-1.5">
            <p className="text-sm font-medium">1. Pair this machine</p>
            <CodeBlock label="Pair command" code={pairCommand} />
          </div>
        )}
        <div className="space-y-1.5">
          <p className="text-sm font-medium">{paired ? "Start the runner" : "2. Start the runner"}</p>
          <CodeBlock label="Run command" code="uv run scraper0 agent run" />
          <p className="text-xs text-subtle">
            Run {paired ? "it" : "both"} from the root of a checkout of scraper0. A Chrome window opens on a profile used only by
            the runner.
          </p>
        </div>
        {state}
        {error && <Alert>{error}</Alert>}
      </div>
    </Modal>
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

function localActions(sites: SiteSummary[]): LocalAction[] {
  return sites.flatMap((s) =>
    s.actions
      .filter((a) => a.run_on === "local" && a.status === "locked")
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

function httpUrl(raw: string): string | null {
  try {
    const u = new URL(raw.trim());
    return u.protocol === "http:" || u.protocol === "https:" ? u.toString() : null;
  } catch {
    return null;
  }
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
}

type TestState =
  | { phase: "idle" }
  | { phase: "running"; jobId?: string }
  | { phase: "done"; output: RenderWire; jobId?: string; runAs?: string }
  | { phase: "error"; failure: TestFailure };

function toFailure(err: unknown): TestFailure {
  if (err instanceof ApiError) {
    return {
      code: err.code,
      message: err.message,
      reason: err.details.reason,
      friendly: hasFriendlyV2Message(err.code),
      jobId: err.details.job_id,
    };
  }
  return { code: "error", message: errorMessage(err) };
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
  const [state, setState] = useState<TestState>({ phase: "idle" });
  const [urlError, setUrlError] = useState<string | null>(null);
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

  // Pre-fill the URL with the site's base URL whenever the chosen action changes.
  useEffect(() => {
    setUrl(currentBase);
    setUrlError(null);
    setState({ phase: "idle" });
  }, [currentKey, currentBase]);


  async function run(e: FormEvent) {
    e.preventDefault();
    if (!current) return;
    const target = httpUrl(url);
    if (!target) return setUrlError("Enter a full address starting with http:// or https://.");
    setUrlError(null);
    setState({ phase: "running" });
    try {
      // No run_as: the server uses the signed-in person's runner. The dashboard's proxy cuts a request at 30 s,
      // so ask the server to answer within 25 s: a slower render comes back as 202 and is followed below.
      const res = await sitesApi.lookup(current.site_id, current.action, { input: { url: target }, timeout_s: 25 });
      if (!alive.current) return;
      if ("output" in res) {
        if (!isRenderWire(res.output)) throw new Error("The runner's result was not a rendered page.");
        return setState({ phase: "done", output: res.output, jobId: res.job_id, runAs: res.run_as });
      }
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
          const out = (job.result as { data?: unknown } | null)?.data;
          if (!isRenderWire(out)) throw new Error("The runner's result was not a rendered page.");
          return setState({ phase: "done", output: out, jobId });
        }
        return setState({
          phase: "error",
          failure: {
            code: job.error_code || job.status,
            message: jobErrorText(job.error) ?? `The job ${job.status}.`,
            jobId,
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
      if (alive.current) setState({ phase: "error", failure: toFailure(err) });
    }
  }

  /** A test action was set up: select it as soon as the reloaded site list contains it. */
  function onReady(key: string) {
    setSelected(key);
    sites.reload();
  }

  const running = state.phase === "running";

  return (
    <Card>
      <CardHeader
        title="Test your runner"
        description="Render one page of a site in your runner's Chrome and see what came back. No AI is used."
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
                      ? "A test needs a locked render action. Set one up below; example.com is a safe choice."
                      : "A test needs a locked render action. Ask a workspace admin to set one up on this page."
                  }
                />
                {canAdmin && <SetupTestAction another={false} onReady={onReady} />}
              </>
            ) : (
              <>
                <form onSubmit={run} className="space-y-3">
                  <div className="grid gap-3 sm:grid-cols-2">
                    <Field label="Local action">
                      {(id) => (
                        <Select id={id} value={current?.key ?? ""} onChange={(e) => setSelected(e.target.value)} disabled={running}>
                          {actions.map((a) => (
                            <option key={a.key} value={a.key}>
                              {a.site_name} · {a.action}
                            </option>
                          ))}
                        </Select>
                      )}
                    </Field>
                    <Field label="URL" hint="A page on this site." error={urlError}>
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
                  </div>
                  <Button type="submit" variant="primary" loading={running} disabled={!current}>
                    Render on my runner
                  </Button>
                </form>
                {state.phase === "running" && (
                  <LoadingState
                    label={
                      state.jobId
                        ? "Still rendering on your runner… this page takes longer than usual."
                        : "Waiting for your runner to render the page…"
                    }
                  />
                )}
                {state.phase === "error" && <TestFailureView failure={state.failure} />}
                {state.phase === "done" && <RenderOutput output={state.output} jobId={state.jobId} runAs={state.runAs} />}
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
