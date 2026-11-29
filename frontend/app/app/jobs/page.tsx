"use client";

import { useState } from "react";
import { JobsTable } from "@/components/jobs";
import { Alert, Button, ButtonLink, Card, DataView, EmptyState, PageHeader, Select } from "@/components/ui";
import { api, errorMessage, JOB_KINDS, JOB_STATUSES, type JobSummary } from "@/lib/api";
import { useAsync } from "@/lib/hooks";

const PAGE = 50;

export default function JobsPage() {
  const [status, setStatus] = useState("");
  const [kind, setKind] = useState("");
  const [more, setMore] = useState<{ busy: boolean; error: string | null; done: boolean }>({
    busy: false,
    error: null,
    done: false,
  });

  const jobs = useAsync(async () => {
    setMore({ busy: false, error: null, done: false });
    const list = await api.jobs({ status, kind, limit: PAGE });
    if (list.length < PAGE) setMore((m) => ({ ...m, done: true }));
    return list;
  }, `${status}|${kind}`);

  async function loadMore() {
    const last = jobs.data?.[jobs.data.length - 1];
    if (!last) return;
    setMore({ busy: true, error: null, done: false });
    try {
      const next = await api.jobs({ status, kind, limit: PAGE, before: last.created_at });
      jobs.setData((prev: JobSummary[] | undefined) => {
        const seen = new Set((prev ?? []).map((j) => j.id));
        return [...(prev ?? []), ...next.filter((j) => !seen.has(j.id))];
      });
      setMore({ busy: false, error: null, done: next.length < PAGE });
    } catch (err) {
      setMore({ busy: false, error: errorMessage(err), done: false });
    }
  }

  return (
    <>
      <PageHeader
        title="Jobs"
        description="History of every run: learning and repairing site actions, refreshes (reads, Refresh now, schedules) and writes. To scrape something, onboard its site."
        actions={
          <ButtonLink href="/app/sites" variant="primary">
            Sites
          </ButtonLink>
        }
      />
      <Card>
        <div className="flex flex-wrap items-end gap-3 border-b border-border px-4 py-3 sm:px-5">
          <div>
            <label htmlFor="status-filter" className="mb-1 block text-xs font-medium text-subtle">
              Status
            </label>
            <Select id="status-filter" value={status} onChange={(e) => setStatus(e.target.value)} className="h-9 w-40">
              <option value="">All statuses</option>
              {JOB_STATUSES.map((s) => (
                <option key={s} value={s}>
                  {s}
                </option>
              ))}
            </Select>
          </div>
          <div>
            <label htmlFor="kind-filter" className="mb-1 block text-xs font-medium text-subtle">
              Kind
            </label>
            <Select id="kind-filter" value={kind} onChange={(e) => setKind(e.target.value)} className="h-9 w-40">
              <option value="">All kinds</option>
              {JOB_KINDS.map((k) => (
                <option key={k} value={k}>
                  {k.replace("site_", "")}
                </option>
              ))}
            </Select>
          </div>
          <Button size="sm" variant="ghost" className="ml-auto" onClick={jobs.reload} loading={jobs.loading}>
            Refresh
          </Button>
        </div>
        <DataView
          state={jobs}
          empty={
            <EmptyState
              title={status || kind ? "No jobs match these filters" : "No jobs yet"}
              description={
                status || kind
                  ? "Try a different status or kind."
                  : "Jobs appear when a site action is learned, refreshed or read past its freshness."
              }
              action={
                !(status || kind) && (
                  <ButtonLink href="/app/sites" variant="primary" size="sm">
                    Onboard a site
                  </ButtonLink>
                )
              }
            />
          }
        >
          {(list) => (
            <>
              <JobsSummary jobs={list} />
              <JobsTable jobs={list} />
              <div className="flex flex-col items-center gap-2 px-4 py-4">
                {more.error && <Alert>{more.error}</Alert>}
                {!more.done ? (
                  <Button size="sm" onClick={loadMore} loading={more.busy}>
                    Load more
                  </Button>
                ) : (
                  <p className="text-xs text-subtle">{list.length} jobs shown · end of list</p>
                )}
              </div>
            </>
          )}
        </DataView>
      </Card>
    </>
  );
}

/** Totals over the jobs shown: items fetched, new items, and runs that got nothing (a source to look at). */
function JobsSummary({ jobs }: { jobs: JobSummary[] }) {
  const counted = jobs.filter((j) => j.items != null);
  if (counted.length === 0) return null;
  const items = counted.reduce((n, j) => n + (j.items ?? 0), 0);
  const created = counted.reduce((n, j) => n + (j.stored?.created ?? 0), 0);
  const empty = counted.filter((j) => j.items === 0);
  const emptySites = [...new Set(empty.map((j) => j.site_id).filter(Boolean))] as string[];
  return (
    <div className="flex flex-wrap items-baseline gap-x-6 gap-y-1 border-b border-border px-4 py-3 text-sm sm:px-5">
      <span>
        <span className="font-semibold tabular-nums">{items.toLocaleString()}</span>{" "}
        <span className="text-muted">items fetched in {counted.length} run{counted.length === 1 ? "" : "s"}</span>
      </span>
      <span>
        <span className="font-semibold tabular-nums text-success">{created.toLocaleString()}</span>{" "}
        <span className="text-muted">new</span>
      </span>
      <span>
        <span className={`font-semibold tabular-nums ${empty.length ? "text-danger" : ""}`}>{empty.length}</span>{" "}
        <span className="text-muted">run{empty.length === 1 ? "" : "s"} got no items</span>
        {emptySites.length > 0 && <span className="text-muted"> ({emptySites.join(", ")})</span>}
      </span>
      <span className="text-xs text-subtle">Over the jobs shown below</span>
    </div>
  );
}

