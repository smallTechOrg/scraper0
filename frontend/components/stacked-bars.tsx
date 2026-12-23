"use client";

import { useState } from "react";

/** One bar per day: how much of each series (action, site, attribute …) fell on that day. */
export interface DayStack {
  date: string;
  parts: Record<string, number>;
}

export const SERIES_COLORS = ["#818cf8", "#2dd4bf", "#fbbf24", "#f472b6", "#38bdf8", "#a78bfa", "#fb923c", "#4ade80"];

/** A stable colour per series name: the same name has the same colour in every chart on a page. */
export function colorMap(keys: string[]): Record<string, string> {
  const out: Record<string, string> = {};
  [...new Set(keys)].sort().forEach((k, i) => {
    out[k] = SERIES_COLORS[i % SERIES_COLORS.length];
  });
  return out;
}

/** Every day from `from` to `to` (YYYY-MM-DD, both included). */
export function daysBetween(from: string, to: string): string[] {
  const out: string[] = [];
  const end = new Date(to + "T00:00:00Z");
  for (let t = new Date(from + "T00:00:00Z"); t <= end && out.length < 400; t.setUTCDate(t.getUTCDate() + 1)) {
    out.push(t.toISOString().slice(0, 10));
  }
  return out;
}

export function stackByDay(
  dates: string[],
  rows: Array<{ date: string }>,
  parts: (row: never) => Array<[string, number]>,
): DayStack[] {
  const map = new Map<string, Record<string, number>>(dates.map((d) => [d, {}]));
  for (const row of rows) {
    const bucket = map.get(row.date);
    if (!bucket) continue;
    for (const [k, v] of parts(row as never)) if (v > 0) bucket[k] = (bucket[k] ?? 0) + v;
  }
  return dates.map((date) => ({ date, parts: map.get(date) ?? {} }));
}

function shortDay(iso: string) {
  return new Date(iso + "T00:00:00Z").toLocaleDateString(undefined, { month: "short", day: "numeric", timeZone: "UTC" });
}

export function StackedBars({
  title,
  note,
  bars,
  colors,
  caption,
}: {
  title: string;
  note: string;
  bars: DayStack[];
  colors: Record<string, string>;
  /** what the numbers are, for the screen-reader table */
  caption: string;
}) {
  const [hover, setHover] = useState<number | null>(null);
  const totals = bars.map((b) => Object.values(b.parts).reduce((a, n) => a + n, 0));
  const max = Math.max(1, ...totals);
  const nice = Math.ceil(max / 10) * 10;
  const H = 150;
  const keyTotals: Record<string, number> = {};
  for (const b of bars) for (const [k, v] of Object.entries(b.parts)) keyTotals[k] = (keyTotals[k] ?? 0) + v;
  const keys = Object.keys(keyTotals).sort((a, b) => keyTotals[b] - keyTotals[a]);
  const active = hover !== null ? bars[hover] : null;
  const readout = active
    ? `${shortDay(active.date)} · ${Math.round(totals[hover as number]).toLocaleString()}${keys
        .filter((k) => active.parts[k])
        .map((k) => ` · ${k} ${Math.round(active.parts[k]).toLocaleString()}`)
        .join("")}`
    : "Hover a bar for details";

  return (
    <figure className="min-w-0">
      <div className="text-sm font-semibold">{title}</div>
      <div className="text-xs text-subtle">{note}</div>
      <div className="mb-2 mt-1.5 min-h-5 text-xs text-muted" aria-hidden>
        {readout}
      </div>
      {keys.length === 0 ? (
        <div className="flex h-[150px] items-center justify-center rounded-md border border-dashed border-border text-sm text-muted">
          Nothing in this window
        </div>
      ) : (
        <>
          <div className="flex gap-2" style={{ height: H }}>
            <div className="flex w-9 flex-col justify-between text-right text-[11px] text-subtle" aria-hidden>
              <span>{nice.toLocaleString()}</span>
              <span>{Math.round(nice / 2).toLocaleString()}</span>
              <span>0</span>
            </div>
            <div className="flex min-w-0 flex-1 items-end gap-[3px] border-b border-border-strong" onMouseLeave={() => setHover(null)}>
              {bars.map((b, i) => (
                <div
                  key={b.date}
                  className="flex h-full min-w-0 flex-1 flex-col-reverse"
                  style={{ opacity: hover === null || hover === i ? 1 : 0.45 }}
                  onMouseEnter={() => setHover(i)}
                >
                  {keys
                    .filter((k) => b.parts[k])
                    .map((k) => (
                      <div key={k} style={{ height: Math.max(1.5, (b.parts[k] / nice) * H), background: colors[k] }} />
                    ))}
                </div>
              ))}
            </div>
          </div>
          <div className="ml-11 mt-1 flex justify-between text-[11px] text-subtle" aria-hidden>
            <span>{shortDay(bars[0].date)}</span>
            <span>{shortDay(bars[bars.length - 1].date)}</span>
          </div>
          <div className="mt-3 flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted">
            {keys.map((k) => (
              <span key={k} className="inline-flex items-center gap-1.5">
                <span className="size-2.5 rounded-sm" style={{ background: colors[k] }} aria-hidden />
                {k}
              </span>
            ))}
          </div>
          <table className="sr-only">
            <caption>{caption}</caption>
            <thead>
              <tr>
                <th>Day</th>
                {keys.map((k) => (
                  <th key={k}>{k}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {bars
                .filter((b, i) => totals[i] > 0)
                .map((b) => (
                  <tr key={b.date}>
                    <td>{b.date}</td>
                    {keys.map((k) => (
                      <td key={k}>{Math.round(b.parts[k] ?? 0)}</td>
                    ))}
                  </tr>
                ))}
            </tbody>
          </table>
        </>
      )}
    </figure>
  );
}
