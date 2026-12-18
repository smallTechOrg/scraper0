"use client";

import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { Suspense, useMemo } from "react";
import { bucketDays, EventsCreatedChart, IMPLEMENTATION_COLOR } from "@/components/monitoring-chart";
import {
  Badge,
  Card,
  CardHeader,
  Checkbox,
  DataView,
  EmptyState,
  Input,
  PageHeader,
  Select,
  Stat,
  Table,
  Td,
  Th,
} from "@/components/ui";
import {
  monitoringApi,
  sitesApi,
  type Monitoring,
  type MonitoringAction,
  type MonitoringSite,
  type MonitoringTrigger,
  type MonitoringVersion,
} from "@/lib/api";
import { formatDate, timeAgo } from "@/lib/format";
import { useAsync } from "@/lib/hooks";

const CUSTOM = "custom";
const WINDOWS = [
  { days: 7, label: "Last 7 days" },
  { days: 30, label: "Last 30 days" },
  { days: 90, label: "Last 90 days" },
  { days: 365, label: "Last year" },
  { days: 0, label: "All history" },
];
const LABEL_ORDER = ["hard-coded", "recipe", "action plan", "removed"];
/** Versions of actions that no longer exist: counted in the totals and tables, left out of the chart. */
const CHART_HIDDEN = "removed";

function istDay(offsetDays = 0): string {
  return new Date(Date.now() - offsetDays * 86400000).toLocaleDateString("en-CA", { timeZone: "Asia/Kolkata" });
}

const BY_TEXT: Record<string, string> = {
  read: "a read",
  refresh_now: "Refresh now",
  schedule: "a schedule",
  learn: "learn",
  repair: "repair",
  lookup: "a lookup",
  write: "a write",
};

function triggerText(t: MonitoringTrigger): string {
  if (!t.by && !t.via) return "before this was recorded";
  const what = BY_TEXT[t.by ?? ""] ?? t.by ?? "?";
  const via =
    t.via === "api_key" ? `API key “${t.key ?? "?"}”${t.key_prefix ? ` (${t.key_prefix}…)` : ""}` : t.via === "scheduler" ? "scheduler" : "dashboard";
  return `${what} · ${via}`;
}

function n(v: number) {
  return v.toLocaleString();
}

function ImplementationBadge({ label }: { label: string }) {
  return (
    <Badge tone={label === "recipe" ? "accent" : label === "action plan" ? "success" : "neutral"}>
      <span className="size-2 rounded-sm" style={{ background: IMPLEMENTATION_COLOR[label] }} aria-hidden />
      {label}
    </Badge>
  );
}

function VersionRow({ action, v, locked }: { action: MonitoringAction; v: MonitoringVersion; locked: boolean }) {
  const r = v.refresh;
  const other = (["learn", "lookup", "write"] as const).filter((k) => v.other[k].runs > 0);
  return (
    <tr>
      <Td className="whitespace-nowrap">
        <div className="font-medium">{action.action}</div>
        <div className="text-xs text-muted">
          {v.version === null ? "no version" : `v${v.version}`}
          {locked ? " · live" : ""} · {v.status}
        </div>
      </Td>
      <Td>
        <ImplementationBadge label={v.label} />
      </Td>
      <Td className="tabular-nums">
        {n(r.runs)}
        <div className="text-xs text-muted">
          {r.failed ? <span className="text-danger">{n(r.failed)} failed</span> : r.runs ? "none failed" : ""}
          {r.in_progress ? ` · ${r.in_progress} running` : ""}
        </div>
      </Td>
      <Td className="tabular-nums">
        <span className="font-semibold">{n(r.events_created)}</span>
        <div className="text-xs text-muted">
          {n(r.events_updated)} updated · {n(r.events_unchanged)} unchanged
        </div>
      </Td>
      <Td className="tabular-nums">
        {r.avg_events_read ?? "—"}
        <div className="text-xs text-muted">{r.avg_seconds !== null ? `${r.avg_seconds}s per run` : ""}</div>
      </Td>
      <Td className="whitespace-nowrap text-xs text-muted">
        {r.last_run ? (
          <>
            <span title={formatDate(r.last_run)}>{timeAgo(r.last_run)}</span>
            <div title={formatDate(r.first_run)}>first {timeAgo(r.first_run)}</div>
          </>
        ) : (
          "no runs"
        )}
        {r.last_error && (
          <div className="mt-1 max-w-64 whitespace-normal text-danger" title={formatDate(r.last_error_at)}>
            {r.last_error}
          </div>
        )}
      </Td>
      <Td className="text-xs text-muted">
        {other.length > 0 && (
          <div className="mb-1">
            {other.map((k) => `${v.other[k].runs} ${k}${v.other[k].failed ? ` (${v.other[k].failed} failed)` : ""}`).join(" · ")}
          </div>
        )}
        {v.triggers.slice(0, 4).map((t, i) => (
          <div key={i}>
            {n(t.runs)}× {triggerText(t)} <span className="text-subtle">· {t.tenant}</span>
          </div>
        ))}
        {v.triggers.length > 4 && <div className="text-subtle">+{v.triggers.length - 4} more</div>}
      </Td>
    </tr>
  );
}

function SiteSection({ site }: { site: MonitoringSite }) {
  const totals = LABEL_ORDER.filter((l) => site.events_created_by_implementation[l] !== undefined);
  return (
    <Card>
      <CardHeader
        title={
          <Link href={`/app/sites/${encodeURIComponent(site.site_id)}`} className="hover:underline">
            {site.name}
          </Link>
        }
        description={
          <span className="flex flex-wrap items-center gap-x-3 gap-y-1">
            <Badge className="font-mono">{site.site_id}</Badge>
            {totals.map((l) => (
              <span key={l} className="inline-flex items-center gap-1.5 text-xs">
                <span className="size-2 rounded-sm" style={{ background: IMPLEMENTATION_COLOR[l] }} aria-hidden />
                {l}: <span className="font-semibold tabular-nums text-fg">{n(site.events_created_by_implementation[l])}</span> events created
              </span>
            ))}
          </span>
        }
      />
      <Table>
        <thead>
          <tr>
            <Th>Action · version</Th>
            <Th>Implementation</Th>
            <Th>Refresh runs</Th>
            <Th>Events created</Th>
            <Th>Events read / run</Th>
            <Th>Last run</Th>
            <Th>Other runs · started by</Th>
          </tr>
        </thead>
        <tbody>
          {site.actions.flatMap((a) =>
            a.versions.map((v) => <VersionRow key={`${a.action}-${v.version}`} action={a} v={v} locked={v.version === a.locked_version} />),
          )}
        </tbody>
      </Table>
    </Card>
  );
}

function Overview({ data }: { data: Monitoring }) {
  const totals: Record<string, number> = {};
  let runs = 0;
  let failed = 0;
  const labelOf = new Map<string, string>();
  for (const s of data.sites) {
    for (const [l, c] of Object.entries(s.events_created_by_implementation)) totals[l] = (totals[l] ?? 0) + c;
    for (const a of s.actions)
      for (const v of a.versions) {
        runs += v.refresh.runs;
        failed += v.refresh.failed;
        labelOf.set(`${s.site_id}|${a.action}|${v.version}`, v.label);
      }
  }
  const labels = LABEL_ORDER.filter((l) => totals[l] !== undefined);
  const chartLabels = labels.filter((l) => l !== CHART_HIDDEN);
  const bars = useMemo(() => {
    const shown = data.daily.filter((d) => (labelOf.get(`${d.site_id}|${d.action}|${d.version}`) ?? CHART_HIDDEN) !== CHART_HIDDEN);
    if (shown.length === 0) return [];
    const dates = shown.map((d) => d.date).sort();
    const day = (iso: string | null) => (iso ? new Date(iso).toLocaleDateString("en-CA", { timeZone: "Asia/Kolkata" }) : null);
    // the axis covers the chosen window (a custom range, or the last N days), not only the days that had runs
    const first = data.from ?? day(data.since) ?? dates[0];
    const last = data.to ?? istDay();
    return bucketDays(shown, (d) => labelOf.get(`${d.site_id}|${d.action}|${d.version}`) ?? CHART_HIDDEN, first < dates[0] ? first : dates[0], last > dates[dates.length - 1] ? last : dates[dates.length - 1]);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [data]);

  return (
    <div className="space-y-4">
      <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
        <Stat label="Refresh runs" value={n(runs)} hint={failed ? `${n(failed)} failed` : "none failed"} />
        {labels.length === 0 && <Stat label="Events created" value="0" />}
        {labels.slice(0, 3).map((l) => (
          <Stat key={l} label={`Created by ${l}`} value={n(totals[l])} hint="new events in scraper0's store" />
        ))}
      </div>
      {bars.length > 0 && chartLabels.length > 0 && (
        <Card>
          <CardHeader title="Events created per day" description="New events scraper0 stored, by the kind of implementation that found them (days in IST)." />
          <div className="px-4 pb-4 sm:px-5">
            <EventsCreatedChart bars={bars} labels={chartLabels} />
          </div>
        </Card>
      )}
    </div>
  );
}

function SitePicker({
  options,
  selected,
  onChange,
}: {
  options: Array<{ id: string; name: string }>;
  selected: string[];
  onChange: (next: string[]) => void;
}) {
  const summary =
    selected.length === 0
      ? "All sites"
      : selected.length === 1
        ? (options.find((o) => o.id === selected[0])?.name ?? selected[0])
        : `${selected.length} sites`;
  return (
    <details className="group relative">
      <summary className="flex h-9 w-64 cursor-pointer list-none items-center justify-between rounded-md border border-border-strong bg-surface px-3 text-sm">
        <span className="truncate">{summary}</span>
        <span aria-hidden className="text-subtle">
          ▾
        </span>
      </summary>
      <div className="absolute z-20 mt-1 max-h-80 w-72 space-y-2 overflow-y-auto rounded-md border border-border bg-surface p-3 shadow-lg">
        <button type="button" className="text-xs text-accent hover:underline" onClick={() => onChange([])}>
          All sites
        </button>
        {options.map((o) => (
          <Checkbox
            key={o.id}
            label={o.name}
            checked={selected.includes(o.id)}
            onChange={(on) => onChange(on ? [...selected, o.id] : selected.filter((x) => x !== o.id))}
          />
        ))}
      </div>
    </details>
  );
}

function MonitoringView() {
  const router = useRouter();
  const params = useSearchParams();
  const selected = (params.get("site") ?? "").split(",").filter(Boolean);
  const from = params.get("from") ?? "";
  const to = params.get("to") ?? "";
  const custom = Boolean(from || to);
  const days = Number(params.get("days") ?? "30");
  const sites = useAsync(() => sitesApi.list(), "sites");
  const monitoring = useAsync(
    () => monitoringApi.get({ sites: selected, days, from, to }),
    `${selected.join(",")}|${days}|${from}|${to}`,
  );

  function go(next: { site?: string[]; days?: number; from?: string; to?: string }) {
    const q = new URLSearchParams();
    const s = next.site ?? selected;
    const f = next.from ?? from;
    const e = next.to ?? to;
    const d = next.days ?? days;
    if (s.length) q.set("site", s.join(","));
    if (f || e) {
      if (f) q.set("from", f);
      if (e) q.set("to", e);
    } else if (d !== 30) q.set("days", String(d));
    router.replace(`/app/monitoring${q.size ? `?${q}` : ""}`);
  }

  function pickWindow(value: string) {
    if (value === CUSTOM) go({ from: istDay(30), to: istDay() });
    else go({ days: Number(value), from: "", to: "" });
  }

  return (
    <>
      <PageHeader
        title="Monitoring"
        description="What scraper0 did on each website, by version: runs, failures and how many events each version created (hard-coded vs recipe), and what started the runs. The same for everyone, across every tenant."
      />
      <div className="mb-4 flex flex-wrap items-end gap-3">
        <div>
          <span className="mb-1 block text-xs font-medium text-subtle">Sites</span>
          <SitePicker
            options={(sites.data ?? []).map((s) => ({ id: s.site_id, name: s.name || s.site_id }))}
            selected={selected}
            onChange={(next) => go({ site: next })}
          />
        </div>
        <div>
          <label htmlFor="days-filter" className="mb-1 block text-xs font-medium text-subtle">
            Window
          </label>
          <Select id="days-filter" value={custom ? CUSTOM : String(days)} onChange={(e) => pickWindow(e.target.value)} className="h-9 w-44">
            {WINDOWS.map((w) => (
              <option key={w.days} value={w.days}>
                {w.label}
              </option>
            ))}
            <option value={CUSTOM}>Custom range</option>
          </Select>
        </div>
        {custom && (
          <>
            <div>
              <label htmlFor="from-filter" className="mb-1 block text-xs font-medium text-subtle">
                From
              </label>
              <Input id="from-filter" type="date" value={from} max={to || undefined} onChange={(e) => go({ from: e.target.value })} className="h-9 w-40" />
            </div>
            <div>
              <label htmlFor="to-filter" className="mb-1 block text-xs font-medium text-subtle">
                To
              </label>
              <Input id="to-filter" type="date" value={to} min={from || undefined} onChange={(e) => go({ to: e.target.value })} className="h-9 w-40" />
            </div>
          </>
        )}
      </div>
      <DataView
        state={monitoring}
        isEmpty={(d) => d.sites.length === 0}
        empty={
          <Card>
            <EmptyState title="Nothing to show" description="Nothing ran in this window. Try a longer window or other sites." />
          </Card>
        }
      >
        {(data) => (
          <div className="space-y-4">
            {data.truncated && (
              <p className="rounded-md border border-border bg-warning-soft px-3 py-2 text-sm text-warning-soft-fg">
                This window has more runs than can be counted at once; the oldest are left out. Pick a shorter window or one site.
              </p>
            )}
            <Overview data={data} />
            {data.sites.map((s) => (
              <SiteSection key={s.site_id} site={s} />
            ))}
            <p className="text-xs text-muted">
              “Created” counts events that were new to scraper0&apos;s shared store, not what an app downstream imported. “Started by”
              is recorded for runs from the release that added this page onwards; earlier runs show “before this was recorded”. Times
              are shown in your time zone; days in the chart are IST.
            </p>
          </div>
        )}
      </DataView>
    </>
  );
}

export default function MonitoringPage() {
  return (
    <Suspense fallback={null}>
      <MonitoringView />
    </Suspense>
  );
}
