"use client";

import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { Suspense, useMemo } from "react";
import { colorMap, daysBetween, StackedBars, stackByDay } from "@/components/stacked-bars";
import { Badge, Card, CardHeader, Checkbox, DataView, EmptyState, Input, PageHeader, Select, Stat } from "@/components/ui";
import {
  analyticsApi,
  type Analytics,
  type AnalyticsAction,
  type AnalyticsAttributes,
  type AnalyticsCard,
  type AnalyticsError,
  type AnalyticsSite,
} from "@/lib/api";
import { formatDate, timeAgo } from "@/lib/format";
import { useAsync } from "@/lib/hooks";

const CUSTOM = "custom";
const LEARN = "learn";
const LEARN_LABEL = "Learning and repair";
const WINDOWS = [
  { days: 7, label: "Last 7 days" },
  { days: 30, label: "Last 30 days" },
  { days: 90, label: "Last 90 days" },
  { days: 365, label: "Last year" },
  { days: 0, label: "All history" },
];

function istDay(offsetDays = 0): string {
  return new Date(Date.now() - offsetDays * 86400000).toLocaleDateString("en-CA", { timeZone: "Asia/Kolkata" });
}

const n = (v: number) => Math.round(v).toLocaleString();

function cardHint(c: AnalyticsCard): { text: string; warn: boolean } {
  if (c.mode === "list") return { text: `new in the store · ${n(c.updated)} updated`, warn: false };
  if (c.mode === "lookup") return { text: "successful lookups", warn: false };
  return { text: `went through · ${n(c.unknown)} outcome unknown`, warn: c.unknown > 0 };
}

/** Every action across all sites, once: its card name plus its code name. */
function actionOptions(catalog: AnalyticsSite[]): Array<{ value: string; label: string }> {
  const seen = new Map<string, AnalyticsAction>();
  for (const s of catalog) for (const a of s.actions) if (!seen.has(a.action)) seen.set(a.action, a);
  return [...seen.values()]
    .sort((a, b) => a.label.localeCompare(b.label))
    .map((a) => ({ value: a.action, label: `${a.label}  (${a.action})` }))
    .concat([{ value: LEARN, label: LEARN_LABEL }]);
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
      ? `All sites (${options.length})`
      : selected.length === 1
        ? (options.find((o) => o.id === selected[0])?.name ?? selected[0])
        : `${selected.length} sites`;
  return (
    <details className="relative">
      <summary className="flex h-9 w-64 cursor-pointer list-none items-center justify-between rounded-md border border-border-strong bg-surface px-3 text-sm">
        <span className="truncate">{summary}</span>
        <span aria-hidden className="text-subtle">
          ▾
        </span>
      </summary>
      <div className="absolute z-20 mt-1 max-h-80 w-72 space-y-2 overflow-y-auto rounded-md border border-border bg-surface p-3 shadow-lg">
        <button type="button" className="text-xs text-accent hover:underline" onClick={() => onChange([])}>
          Clear: all sites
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

function ErrorRow({ e }: { e: AnalyticsError }) {
  return (
    <div className="border-t border-border px-4 py-3.5 sm:px-5">
      <div className="flex flex-wrap items-start justify-between gap-x-4 gap-y-2">
        <div className="min-w-0 flex-1 basis-[28rem]">
          <div className="max-h-56 overflow-auto whitespace-pre-wrap break-words rounded-md border border-danger/30 bg-danger-soft px-2.5 py-2 font-mono text-[13px] leading-relaxed text-danger-soft-fg">
            {e.message}
          </div>
          <div className="mt-2 flex flex-wrap gap-x-3.5 gap-y-1 text-xs text-muted">
            <span>
              <Link href={`/app/sites/${encodeURIComponent(e.site_id)}`} className="font-semibold text-fg hover:underline">
                {e.site_id}
              </Link>{" "}
              · {e.action}
            </span>
            <span>{e.version_label}</span>
            <span title={formatDate(e.first_at)}>first in window {timeAgo(e.first_at)}</span>
            <span title={formatDate(e.last_at)}>last seen {timeAgo(e.last_at)}</span>
            <Link href={`/app/jobs/${encodeURIComponent(e.latest_job_id)}`} className="font-mono text-accent hover:underline">
              latest run {e.latest_job_id.slice(0, 8)}
            </Link>
          </div>
        </div>
        <div className="flex items-center gap-2.5">
          {e.outcome_unknown && <Badge tone="warning">outcome unknown</Badge>}
          <Badge tone={e.recent ? "danger" : "neutral"}>{e.recent ? "Still happening" : `Not seen since ${formatDate(e.last_at, false)}`}</Badge>
          <span className="text-xl font-bold tabular-nums">× {n(e.count)}</span>
        </div>
      </div>
    </div>
  );
}

function AttributeGroup({ g }: { g: AnalyticsAttributes }) {
  const noun = `${g.entity}s`;
  const names = [...new Set([...Object.keys(g.missing), ...Object.keys(g.dropped)])].sort(
    (a, b) => (g.dropped[b] ?? 0) + (g.missing[b] ?? 0) - ((g.dropped[a] ?? 0) + (g.missing[a] ?? 0)),
  );
  return (
    <div className="border-t border-border px-4 py-3.5 sm:px-5">
      <div className="flex flex-wrap items-baseline gap-x-3.5 gap-y-1">
        <Link href={`/app/sites/${encodeURIComponent(g.site_id)}`} className="font-semibold hover:underline">
          {g.site_id}
        </Link>
        <span className="text-xs text-muted">
          {g.action} · {g.version_label} · {n(g.checked)} {noun} stored in the latest run ({timeAgo(g.last_at)}, {n(g.runs)} run{g.runs === 1 ? "" : "s"} reported)
        </span>
      </div>
      <div className="mt-2.5 space-y-2">
        {names.map((name) => {
          const dropped = g.dropped[name] ?? 0;
          const missing = g.missing[name] ?? 0;
          const pct = dropped ? (100 * dropped) / (g.checked + dropped) : g.checked ? (100 * missing) / g.checked : 0;
          return (
            <div key={name} className="grid grid-cols-[minmax(110px,150px)_minmax(0,1fr)_minmax(170px,auto)_minmax(150px,auto)] items-center gap-3 text-sm">
              <span className="font-mono">{name}</span>
              <span className="block h-2 rounded bg-surface-2">
                <span className={`block h-2 rounded ${dropped ? "bg-danger" : "bg-[#fbbf24]"}`} style={{ width: `${Math.max(2, Math.round(pct))}%` }} />
              </span>
              <span className="tabular-nums text-muted">{dropped ? `${n(dropped)} ${noun} dropped` : `${n(missing)} of ${n(g.checked)} ${noun}`}</span>
              <span className={`text-xs font-semibold ${dropped ? "text-danger" : "text-warning-soft-fg"}`}>
                {dropped ? "required: item dropped" : "optional: stored without it"}
              </span>
            </div>
          );
        })}
      </div>
    </div>
  );
}

function AnalyticsView() {
  const router = useRouter();
  const params = useSearchParams();
  const action = params.get("action") ?? "";
  const siteParam = (params.get("site") ?? "").split(",").filter(Boolean);
  const versionParam = params.get("version") ?? "";
  const from = params.get("from") ?? "";
  const to = params.get("to") ?? "";
  const custom = Boolean(from || to);
  const days = Number(params.get("days") ?? "30");
  const group = params.get("group") ?? "";

  // The filters cascade, using the catalog of the last answer: the action decides which sites exist, and the site
  // (with a single action) decides which versions exist.
  const state = useAsync(
    () => analyticsApi.get({ action, sites: siteParam, version: versionParam ? Number(versionParam) : undefined, days, from, to }),
    `${action}|${siteParam.join(",")}|${versionParam}|${days}|${from}|${to}`,
  );
  const catalog = state.data?.catalog ?? [];
  const siteOptions = catalog
    .filter((s) => !action || action === LEARN || s.actions.some((a) => a.action === action))
    .map((s) => ({ id: s.site_id, name: s.name || s.site_id }));
  const selectedSites = siteParam.filter((s) => siteOptions.some((o) => o.id === s));
  const oneSite = selectedSites.length === 1 || (selectedSites.length === 0 && siteOptions.length === 1);
  const siteId = oneSite ? (selectedSites[0] ?? siteOptions[0]?.id) : undefined;
  const siteActions = catalog.find((s) => s.site_id === siteId)?.actions ?? [];
  const versionAction =
    oneSite && action !== LEARN ? (action ? siteActions.find((a) => a.action === action) : siteActions.length === 1 ? siteActions[0] : undefined) : undefined;
  const versionOptions = versionAction?.versions ?? [];

  function go(next: { action?: string; site?: string[]; version?: string; days?: number; from?: string; to?: string; group?: string }) {
    const q = new URLSearchParams();
    const a = next.action ?? action;
    const s = next.site ?? siteParam;
    const v = next.version ?? (next.action !== undefined || next.site !== undefined ? "" : versionParam);
    const f = next.from ?? from;
    const e = next.to ?? to;
    const d = next.days ?? days;
    const g = next.group ?? (next.action !== undefined ? "" : group);
    if (a) q.set("action", a);
    if (s.length) q.set("site", s.join(","));
    if (v) q.set("version", v);
    if (f || e) {
      if (f) q.set("from", f);
      if (e) q.set("to", e);
    } else if (d !== 30) q.set("days", String(d));
    if (g) q.set("group", g);
    router.replace(`/app/analytics${q.size ? `?${q}` : ""}`);
  }

  return (
    <>
      <PageHeader
        title="Analytics"
        description="What scraper0 got done, which errors it hit and which attributes came back missing. Pick an action and sites (and, for one site and one action, a version). The same for everyone, across every tenant."
      />
      <div className="mb-4 flex flex-wrap items-end gap-3">
        <div>
          <label htmlFor="days-filter" className="mb-1 block text-xs font-medium text-subtle">
            Window
          </label>
          <Select
            id="days-filter"
            value={custom ? CUSTOM : String(days)}
            onChange={(e) => (e.target.value === CUSTOM ? go({ from: istDay(14), to: istDay() }) : go({ days: Number(e.target.value), from: "", to: "" }))}
            className="h-9 w-44"
          >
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
              <Input id="from-filter" type="date" value={from} max={to || istDay()} onChange={(e) => go({ from: e.target.value })} className="h-9 w-40" />
            </div>
            <div>
              <label htmlFor="to-filter" className="mb-1 block text-xs font-medium text-subtle">
                To
              </label>
              <Input id="to-filter" type="date" value={to} min={from || undefined} max={istDay()} onChange={(e) => go({ to: e.target.value })} className="h-9 w-40" />
            </div>
          </>
        )}
        <div>
          <label htmlFor="action-filter" className="mb-1 block text-xs font-medium text-subtle">
            Action
          </label>
          <Select id="action-filter" value={action} onChange={(e) => go({ action: e.target.value })} className="h-9 w-64">
            <option value="">All actions</option>
            {actionOptions(catalog).map((o) => (
              <option key={o.value} value={o.value}>
                {o.label}
              </option>
            ))}
          </Select>
        </div>
        <div>
          <span className="mb-1 block text-xs font-medium text-subtle">Sites</span>
          <SitePicker options={siteOptions} selected={selectedSites} onChange={(next) => go({ site: next })} />
        </div>
        {versionAction && versionOptions.length > 0 && (
          <div>
            <label htmlFor="version-filter" className="mb-1 block text-xs font-medium text-subtle">
              Version
            </label>
            <Select id="version-filter" value={versionParam} onChange={(e) => go({ version: e.target.value })} className="h-9 w-56">
              <option value="">All versions</option>
              {versionOptions.map((v) => (
                <option key={v.version} value={v.version}>
                  {v.label}
                  {v.version === versionAction.locked_version ? " (live)" : v.status === "retired" ? " (retired)" : ""}
                </option>
              ))}
            </Select>
          </div>
        )}
      </div>
      <DataView state={state} isEmpty={() => false}>
        {(data) => (
          <Body
            data={data}
            oneSite={oneSite}
            group={group ? group : action ? "site" : "action"}
            setGroup={(g) => go({ group: g })}
            from={from}
            to={to}
            days={days}
          />
        )}
      </DataView>
    </>
  );
}

function Body({
  data,
  oneSite,
  group,
  setGroup,
  from,
  to,
  days,
}: {
  data: Analytics;
  oneSite: boolean;
  group: string;
  setGroup: (g: string) => void;
  from: string;
  to: string;
  days: number;
}) {
  const charts = useMemo(() => {
    const today = istDay();
    const sorted = data.daily.map((d) => d.date).sort();
    const first = from || (days > 0 ? istDay(days - 1) : (sorted[0] ?? today));
    const last = to || (days > 0 || from ? today : (sorted[sorted.length - 1] ?? today));
    const dates = daysBetween(first <= last ? first : last, last);
    const key = (r: { label: string; site_id: string }) => (group === "site" ? r.site_id : r.label);
    const doneBars = stackByDay(dates, data.daily, (r: (typeof data.daily)[number]) => [[key(r), r.done]]);
    const errorBars = stackByDay(dates, data.daily, (r: (typeof data.daily)[number]) => [[key(r), r.failed]]);
    const attrBars = stackByDay(dates, data.daily, (r: (typeof data.daily)[number]) => [
      ...Object.entries(r.missing),
      ...Object.entries(r.dropped).map(([k, v]): [string, number] => [`${k} (dropped)`, v]),
    ]);
    const names = (bars: typeof doneBars) => bars.flatMap((b) => Object.keys(b.parts));
    return {
      doneBars,
      errorBars,
      attrBars,
      groupColors: colorMap([...names(doneBars), ...names(errorBars)]),
      attrColors: colorMap(names(attrBars)),
    };
  }, [data, group, from, to, days]);

  const cards = [...data.cards].sort((a, b) => a.label.localeCompare(b.label));
  const doneTitle = cards.length === 1 ? cards[0].label : "Work done";
  const by = group === "site" ? "site" : "action";
  const runTime = data.run_time;

  return (
    <div className="space-y-4">
      {data.truncated && (
        <p className="rounded-md border border-border bg-warning-soft px-3 py-2 text-sm text-warning-soft-fg">
          This window has more runs than can be counted at once; the oldest are left out. Pick a shorter window or fewer sites.
        </p>
      )}
      <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
        {cards.map((c) => {
          const h = cardHint(c);
          return <Stat key={c.label} label={c.label} value={n(c.done)} hint={<span className={h.warn ? "text-warning-soft-fg" : undefined}>{h.text}</span>} />;
        })}
        {oneSite && runTime.runs > 0 && runTime.p50 !== null && (
          <Stat label="Run time p50 / p95" value={`${runTime.p50} s / ${runTime.p95} s`} hint="successful runs" />
        )}
      </div>

      <Card>
        <CardHeader
          title="Over time"
          actions={
            <div className="flex items-center gap-2 text-xs text-subtle">
              Group by
              <div className="flex overflow-hidden rounded-md border border-border">
                {(["action", "site"] as const).map((g) => (
                  <button
                    key={g}
                    type="button"
                    onClick={() => setGroup(g)}
                    className={`h-8 px-3 text-sm ${group === g ? "bg-accent text-accent-fg" : "text-muted hover:bg-surface-2"}`}
                  >
                    {g === "action" ? "Action" : "Site"}
                  </button>
                ))}
              </div>
            </div>
          }
        />
        <div className="grid gap-6 px-4 py-4 sm:px-5 lg:grid-cols-2">
          <div className="lg:col-span-2">
            <StackedBars
              title={`${doneTitle}, per day`}
              note={`Stacked by ${by}`}
              bars={charts.doneBars}
              colors={charts.groupColors}
              caption={`${doneTitle} per day by ${by}`}
            />
          </div>
          <StackedBars
            title="Errors, per day"
            note={`Failed runs, stacked by ${by}`}
            bars={charts.errorBars}
            colors={charts.groupColors}
            caption={`Failed runs per day by ${by}`}
          />
          <StackedBars
            title="Attributes missing, per day"
            note="Items stored without an attribute, stacked by attribute"
            bars={charts.attrBars}
            colors={charts.attrColors}
            caption="Attributes missing per day"
          />
        </div>
      </Card>

      <Card>
        <CardHeader
          title="Errors"
          description={
            data.errors.length
              ? `${n(data.errors.reduce((a, e) => a + e.count, 0))} failed run${data.errors.reduce((a, e) => a + e.count, 0) === 1 ? "" : "s"}, ${data.errors.length} different error${data.errors.length === 1 ? "" : "s"}. Each row is one exact error message on one site, action and version. Errors that differ only by a number or an id are grouped, and the latest text is shown.`
              : undefined
          }
        />
        {data.errors.length === 0 ? (
          <EmptyState title="No failed runs" description="Nothing failed for these filters in this window." />
        ) : (
          data.errors.map((e) => <ErrorRow key={`${e.site_id}|${e.action}|${e.version}|${e.message}`} e={e} />)
        )}
      </Card>

      <Card>
        <CardHeader
          title="Attributes missing"
          description="What the latest successful run of each version stored without an attribute the entity defines. A required attribute drops the item. The others are stored without it."
        />
        {data.attributes.length === 0 ? (
          <EmptyState
            title="Nothing missing"
            description={
              data.attribute_runs.reporting === 0 && data.attribute_runs.refresh_runs > 0
                ? "No run in this window has reported its attributes yet: only runs after this was released do."
                : "No attribute came back missing for these filters in this window."
            }
          />
        ) : (
          data.attributes.map((g) => <AttributeGroup key={`${g.site_id}|${g.action}|${g.version}`} g={g} />)
        )}
        {data.attribute_runs.refresh_runs > 0 && (
          <p className="border-t border-border px-4 py-3 text-xs text-muted sm:px-5">
            {n(data.attribute_runs.reporting)} of {n(data.attribute_runs.refresh_runs)} refresh runs in this window report their attributes. Runs
            from before this was released do not.
          </p>
        )}
      </Card>
    </div>
  );
}

export default function AnalyticsPage() {
  return (
    <Suspense fallback={null}>
      <AnalyticsView />
    </Suspense>
  );
}
