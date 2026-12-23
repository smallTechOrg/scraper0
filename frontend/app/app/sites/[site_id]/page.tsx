"use client";

import Link from "next/link";
import { useParams, usePathname, useRouter, useSearchParams } from "next/navigation";
import { Suspense, useCallback, useEffect, useState, type FormEvent } from "react";
import { useSession } from "@/components/session";
import { ActionStatusBadge, KindBadge, RunOnBadge } from "@/components/sites";
import {
  Alert,
  Badge,
  Button,
  ButtonLink,
  Card,
  CardHeader,
  EmptyState,
  ErrorState,
  Field,
  Input,
  LoadingState,
  PageHeader,
  Select,
  Table,
  Td,
  Th,
  cx,
} from "@/components/ui";
import { ApiError, errorMessage, sitesApi, type Action, type RunOn, type Site, type SitePacing } from "@/lib/api";
import { formatDate, timeAgo } from "@/lib/format";
import { useAsync } from "@/lib/hooks";
import { ActionPanel, type RunMode } from "./action-panel";
import { AddActionModal } from "./add-action-modal";

function ActionsTable({
  actions,
  selected,
  onSelect,
}: {
  actions: Action[];
  selected: string | null;
  onSelect: (name: string) => void;
}) {
  return (
    <Table>
      <thead>
        <tr>
          <Th>Action</Th>
          <Th>Kind</Th>
          <Th className="hidden sm:table-cell">Implementation</Th>
          <Th>Status</Th>
          <Th className="hidden md:table-cell">Locked</Th>
          <Th className="hidden lg:table-cell">Last success</Th>
          <Th className="hidden lg:table-cell">Last failure</Th>
          <Th className="hidden md:table-cell">Failures</Th>
        </tr>
      </thead>
      <tbody>
        {actions.map((a) => {
          const active = a.name === selected;
          return (
            <tr key={a.name} className={cx(active ? "bg-accent-soft/40" : "hover:bg-surface-2/60")}>
              <Td>
                <button
                  type="button"
                  onClick={() => onSelect(a.name)}
                  aria-current={active ? "true" : undefined}
                  className="text-left font-mono font-medium hover:text-accent hover:underline"
                >
                  {a.name}
                </button>
                <RunOnBadge runOn={a.run_on} className="ml-1.5 align-middle" />
                {a.entity && <p className="text-xs text-subtle">{a.entity}</p>}
              </Td>
              <Td>
                <KindBadge kind={a.kind} />
              </Td>
              <Td className="hidden text-muted sm:table-cell">{a.implementation}</Td>
              <Td>
                <ActionStatusBadge status={a.status} />
              </Td>
              <Td className="hidden font-mono md:table-cell">{a.locked_version !== null ? `v${a.locked_version}` : "—"}</Td>
              <Td className="hidden whitespace-nowrap text-muted lg:table-cell" >
                <span title={formatDate(a.last_success_at)}>{timeAgo(a.last_success_at)}</span>
              </Td>
              <Td className="hidden whitespace-nowrap text-muted lg:table-cell">
                <span title={formatDate(a.last_failure_at)}>{timeAgo(a.last_failure_at)}</span>
              </Td>
              <Td className={cx("hidden tabular-nums md:table-cell", a.consecutive_failures > 0 && "font-medium text-danger")}>
                {a.consecutive_failures}
              </Td>
            </tr>
          );
        })}
      </tbody>
    </Table>
  );
}

// ---------------------------------------------------------------------------
// Local runs: the default run_on of new actions, and local-runner pacing (spec/local-runner.md P2.3, P2.5, P3.6)
// ---------------------------------------------------------------------------

/** "" → null (back to the built-in value); a value equal to the built-in limit is sent as null too. */
function pacingValue(raw: string, limit: number): { value: number | null; error?: string } {
  const v = raw.trim();
  if (!v) return { value: null };
  if (!/^\d+$/.test(v)) return { value: null, error: "Enter a whole number." };
  const n = Number(v);
  return { value: n === limit ? null : n };
}

function RunOnSettings({ site, canAdmin, onSaved }: { site: Site; canAdmin: boolean; onSaved: (s: Site) => void }) {
  const current: RunOn = site.run_on ?? "cloud";
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function change(value: RunOn) {
    if (value === current) return;
    setSaving(true);
    setError(null);
    try {
      onSaved(await sitesApi.patchSite(site.site_id, { run_on: value }));
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setSaving(false);
    }
  }

  if (!canAdmin) {
    return (
      <div>
        <p className="text-sm font-medium">Runs on</p>
        <p className="mt-0.5 text-sm text-muted">
          New actions on this site run on {current === "local" ? "a person's local runner" : "the cloud"} by default.
        </p>
      </div>
    );
  }
  return (
    <div className="space-y-1.5">
      <Field
        label="Runs on"
        hint="The default for actions added to this site from now on. Existing actions keep their own setting."
      >
        {(id, hint) => (
          <Select
            id={id}
            aria-describedby={hint}
            className="sm:max-w-56"
            value={current}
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

function PacingSettings({
  site,
  pacing,
  canAdmin,
  onSaved,
}: {
  site: Site;
  pacing: SitePacing;
  canAdmin: boolean;
  onSaved: (s: Site) => void;
}) {
  const [interval, setIntervalValue] = useState(String(pacing.min_interval_s));
  const [cap, setCap] = useState(String(pacing.daily_cap));
  const [loads, setLoads] = useState(pacing.daily_page_loads == null ? "" : String(pacing.daily_page_loads));
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [fieldErrors, setFieldErrors] = useState<{ interval?: string; cap?: string; loads?: string }>({});
  const [saved, setSaved] = useState(false);

  // A saved (or reloaded) site resets the form to its effective values.
  useEffect(() => {
    setIntervalValue(String(pacing.min_interval_s));
    setCap(String(pacing.daily_cap));
    setLoads(pacing.daily_page_loads == null ? "" : String(pacing.daily_page_loads));
  }, [pacing.min_interval_s, pacing.daily_cap, pacing.daily_page_loads]);

  const limits = pacing.limits;
  // Page loads per day (Phase 3): shown only when the server reports the built-in limit.
  const loadsLimit = limits.daily_page_loads;

  if (!canAdmin) {
    return (
      <div>
        <p className="text-sm font-medium">Local runner pacing</p>
        <p className="mt-0.5 text-sm text-muted">
          At least {pacing.min_interval_s} s between reads and at most {pacing.daily_cap} reads per person per day
          (built-in: {limits.min_interval_s} s and {limits.daily_cap} per day).
          {pacing.daily_page_loads != null && loadsLimit != null && (
            <>
              {" "}
              At most {pacing.daily_page_loads} page loads per person per day (built-in: {loadsLimit}).
            </>
          )}
        </p>
      </div>
    );
  }

  async function submit(e: FormEvent) {
    e.preventDefault();
    const i = pacingValue(interval, limits.min_interval_s);
    const c = pacingValue(cap, limits.daily_cap);
    const l = loadsLimit != null ? pacingValue(loads, loadsLimit) : null;
    let loadsError = l?.error;
    if (!loadsError && l && l.value !== null && (l.value < 1 || l.value > (loadsLimit ?? 0))) {
      loadsError = `Enter a number from 1 to ${loadsLimit}.`;
    }
    const errs = { interval: i.error, cap: c.error, loads: loadsError };
    setFieldErrors(errs);
    setSaved(false);
    if (errs.interval || errs.cap || errs.loads) return;
    setSaving(true);
    setError(null);
    try {
      const body: { min_interval_s: number | null; daily_cap: number | null; daily_page_loads?: number | null } = {
        min_interval_s: i.value,
        daily_cap: c.value,
      };
      if (l) body.daily_page_loads = l.value;
      onSaved(await sitesApi.patchSite(site.site_id, { pacing: body }));
      setSaved(true);
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setSaving(false);
    }
  }

  return (
    <form onSubmit={submit} className="space-y-3" noValidate>
      <div>
        <p className="text-sm font-medium">Local runner pacing</p>
        <p className="mt-0.5 text-sm text-muted">
          Limits on how often one person&apos;s runner reads this site, so their account is not overused. You can only
          make the built-in limits stricter; leave a field empty to go back to the built-in value.
        </p>
      </div>
      <div className="grid gap-3 sm:grid-cols-2">
        <Field
          label="Minimum seconds between reads"
          hint={`Built-in: ${limits.min_interval_s} s. Up to 3600 s.`}
          error={fieldErrors.interval}
        >
          {(id, hint) => (
            <Input
              id={id}
              type="number"
              inputMode="numeric"
              min={limits.min_interval_s}
              max={3600}
              step={1}
              aria-describedby={hint}
              aria-invalid={!!fieldErrors.interval || undefined}
              value={interval}
              onChange={(e) => setIntervalValue(e.target.value)}
              disabled={saving}
            />
          )}
        </Field>
        <Field
          label="Reads per person per day"
          hint={`Built-in: ${limits.daily_cap}. At least 1. A day is the calendar day in India.`}
          error={fieldErrors.cap}
        >
          {(id, hint) => (
            <Input
              id={id}
              type="number"
              inputMode="numeric"
              min={1}
              max={limits.daily_cap}
              step={1}
              aria-describedby={hint}
              aria-invalid={!!fieldErrors.cap || undefined}
              value={cap}
              onChange={(e) => setCap(e.target.value)}
              disabled={saving}
            />
          )}
        </Field>
        {loadsLimit != null && (
          <Field
            label="Page loads per person per day"
            hint={`Built-in: ${loadsLimit}. From 1 to ${loadsLimit}. Each page the runner opens counts; scrolls do not.`}
            error={fieldErrors.loads}
          >
            {(id, hint) => (
              <Input
                id={id}
                type="number"
                inputMode="numeric"
                min={1}
                max={loadsLimit}
                step={1}
                aria-describedby={hint}
                aria-invalid={!!fieldErrors.loads || undefined}
                value={loads}
                onChange={(e) => setLoads(e.target.value)}
                disabled={saving}
              />
            )}
          </Field>
        )}
      </div>
      <div className="flex flex-wrap items-center gap-3">
        <Button type="submit" loading={saving}>
          Save pacing
        </Button>
        {saved && !error && (
          <span role="status" className="text-xs text-muted">
            Saved.
          </span>
        )}
      </div>
      {error && <Alert>{error}</Alert>}
    </form>
  );
}

function LocalRunsCard({ site, canAdmin, onSaved }: { site: Site; canAdmin: boolean; onSaved: (s: Site) => void }) {
  return (
    <Card>
      <CardHeader
        title={
          <span className="flex flex-wrap items-center gap-2">
            Local runs <RunOnBadge runOn={site.run_on} />
            {site.has_sign_in && <Badge tone="warning">needs sign-in</Badge>}
          </span>
        }
        description={
          site.has_sign_in
            ? "This site needs a person's sign-in: its plans read it on that person's local runner, in their own Chrome profile."
            : "Where this site's browser work runs, and how often a person's local runner may read it."
        }
      />
      <div className="space-y-5 px-4 py-4 sm:px-5">
        <RunOnSettings site={site} canAdmin={canAdmin} onSaved={onSaved} />
        {site.pacing ? (
          <div className="border-t border-border pt-4">
            <PacingSettings site={site} pacing={site.pacing} canAdmin={canAdmin} onSaved={onSaved} />
          </div>
        ) : null}
      </div>
    </Card>
  );
}

function SiteView({ siteId }: { siteId: string }) {
  const router = useRouter();
  const pathname = usePathname();
  const params = useSearchParams();
  const { canAdmin, tenant } = useSession();
  const site = useAsync(() => sitesApi.get(siteId), `site|${siteId}`);

  const [addOpen, setAddOpen] = useState(() => params.get("add") === "1" && canAdmin);
  const [showExisting, setShowExisting] = useState(() => params.get("existing") === "1");
  const [autoRun, setAutoRun] = useState<{ name: string; mode: RunMode } | null>(null);

  const s = site.data;
  const requested = params.get("action");
  const selected = s ? (s.actions.find((a) => a.name === requested) ?? s.actions[0] ?? null) : null;

  const select = useCallback(
    (name: string, scroll = true) => {
      router.replace(`${pathname}?action=${encodeURIComponent(name)}`, { scroll: false });
      if (scroll) {
        requestAnimationFrame(() =>
          document.getElementById("action-panel")?.scrollIntoView({ behavior: "smooth", block: "start" }),
        );
      }
    },
    [router, pathname],
  );

  const consumeAutoRun = useCallback(() => setAutoRun(null), []);

  if (!s) {
    const notOnboarded = site.error instanceof ApiError && site.error.code === "site_not_onboarded";
    return (
      <>
        <PageHeader title={siteId} back={{ href: "/app/sites", label: "Sites" }} />
        <Card>
          {notOnboarded ? (
            <EmptyState
              title="Site not onboarded"
              description={`No site with id "${siteId}" exists yet. Onboard it from the Sites page.`}
              action={
                <Link href="/app/sites" className="text-sm font-medium text-accent hover:underline">
                  Go to Sites
                </Link>
              }
            />
          ) : site.error ? (
            <ErrorState error={site.error} onRetry={site.reload} />
          ) : (
            <LoadingState label="Loading site…" />
          )}
        </Card>
      </>
    );
  }

  const broken = s.actions.filter((a) => a.status === "broken");
  const mine = !!s.created_by_tenant && !!tenant && [tenant.id, tenant.slug].includes(s.created_by_tenant);
  const createdBy = s.created_by_tenant ? (mine ? "your tenant" : s.created_by_tenant) : "the platform";

  function onCreated(a: Action, learnNow: boolean) {
    setAddOpen(false);
    site.setData((prev) => {
      const base = (prev ?? s) as Site;
      return { ...base, actions: [...base.actions.filter((x) => x.name !== a.name), a] };
    });
    site.reload();
    if (learnNow && a.implementation === "learned") setAutoRun({ name: a.name, mode: "learn" });
    select(a.name);
  }

  return (
    <>
      <PageHeader
        back={{ href: "/app/sites", label: "Sites" }}
        title={s.name || s.site_id}
        description={
          <span className="flex flex-wrap items-center gap-x-3 gap-y-1">
            <a href={s.base_url} target="_blank" rel="noopener noreferrer" className="break-all text-accent hover:underline">
              {s.base_url}
            </a>
            <Badge className="font-mono">{s.site_id}</Badge>
            <span className="text-xs">
              Onboarded by {createdBy} · <span title={formatDate(s.created_at)}>{timeAgo(s.created_at)}</span>
            </span>
          </span>
        }
        actions={
          <div className="flex items-center gap-2">
            <ButtonLink href={`/app/monitoring?site=${encodeURIComponent(s.site_id)}`}>Monitoring</ButtonLink>
            {canAdmin && (
              <Button variant="primary" onClick={() => setAddOpen(true)}>
                Add action
              </Button>
            )}
          </div>
        }
      />

      <div className="space-y-6">
        {showExisting && (
          <Alert tone="accent" className="flex flex-wrap items-start justify-between gap-2">
            <span>
              {mine
                ? "You already onboarded this site. Its actions are below."
                : "Already onboarded by another tenant — reuse its actions or add your own."}
            </span>
            <button type="button" className="text-xs underline" onClick={() => setShowExisting(false)}>
              Dismiss
            </button>
          </Alert>
        )}

        {broken.map((a) => (
          <div
            key={a.name}
            role="alert"
            className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-danger/40 bg-danger-soft px-4 py-3 text-danger-soft-fg"
          >
            <div className="min-w-0 text-sm">
              <p className="font-semibold">
                Broken: <span className="font-mono">{a.name}</span>
              </p>
              <p>
                {a.consecutive_failures} consecutive failed run{a.consecutive_failures === 1 ? "" : "s"}
                {a.last_failure_at ? `, last ${timeAgo(a.last_failure_at)}` : ""}. Callers get stored items only until
                it is repaired and a new version is locked.
              </p>
            </div>
            {canAdmin && a.kind !== "write" ? (
              <Button
                variant="danger"
                onClick={() => {
                  setAutoRun({ name: a.name, mode: "repair" });
                  select(a.name);
                }}
              >
                Repair
              </Button>
            ) : (
              <Button onClick={() => select(a.name)}>View</Button>
            )}
          </div>
        ))}

        <Card>
          <CardHeader
            title="Actions"
            description="What scraper0 can do on this site. Reads are learned (or code); writes are code connectors."
          />
          {site.error ? (
            <div className="px-4 pt-3">
              <Alert>
                Couldn&apos;t refresh the site.{" "}
                <button className="underline" onClick={site.reload}>
                  Retry
                </button>
              </Alert>
            </div>
          ) : null}
          {s.actions.length === 0 ? (
            <EmptyState
              title="No actions yet"
              description={
                canAdmin
                  ? "Add a read action such as fetch_events. scraper0 learns it from the site and shows you the items."
                  : "A tenant admin can add an action, such as fetching the site's events."
              }
              action={
                canAdmin ? (
                  <Button variant="primary" onClick={() => setAddOpen(true)}>
                    Add action
                  </Button>
                ) : undefined
              }
            />
          ) : (
            <ActionsTable actions={s.actions} selected={selected?.name ?? null} onSelect={select} />
          )}
        </Card>

        <LocalRunsCard
          site={s}
          canAdmin={canAdmin}
          onSaved={(updated) => {
            site.setData((prev) => ({ ...(prev ?? s), ...updated, actions: updated.actions ?? (prev ?? s).actions }));
            site.reload();
          }}
        />

        {selected && (
          <section id="action-panel" aria-label={`Action ${selected.name}`} className="scroll-mt-20">
            <ActionPanel
              key={selected.name}
              site={s}
              action={selected}
              onChanged={site.reload}
              autoRun={autoRun?.name === selected.name ? autoRun.mode : null}
              onAutoRunConsumed={consumeAutoRun}
            />
          </section>
        )}
      </div>

      {addOpen && <AddActionModal site={s} open onClose={() => setAddOpen(false)} onCreated={onCreated} />}
    </>
  );
}

export default function SitePage() {
  const { site_id } = useParams<{ site_id: string }>();
  return (
    <Suspense fallback={<LoadingState />}>
      <SiteView siteId={decodeURIComponent(site_id)} />
    </Suspense>
  );
}
