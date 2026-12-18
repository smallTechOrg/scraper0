"use client";

import { useState } from "react";
import type { MonitoringDay } from "@/lib/api";

/** Colour per kind of implementation. Always paired with a text legend and the hover read-out. */
export const IMPLEMENTATION_COLOR: Record<string, string> = {
  "hard-coded": "var(--subtle)",
  recipe: "var(--accent)",
  "action plan": "var(--success)",
  removed: "var(--border-strong)",
};

export interface DayBar {
  date: string;
  parts: Record<string, number>;
  total: number;
}

/** One bar per IST day with events created, split by implementation. Days with no run are filled in. */
export function bucketDays(days: MonitoringDay[], labelOf: (d: MonitoringDay) => string, from: string, to: string): DayBar[] {
  const map = new Map<string, DayBar>();
  for (const d of days) {
    const bar = map.get(d.date) ?? { date: d.date, parts: {}, total: 0 };
    const label = labelOf(d);
    bar.parts[label] = (bar.parts[label] ?? 0) + d.created;
    bar.total += d.created;
    map.set(d.date, bar);
  }
  const out: DayBar[] = [];
  const end = new Date(to + "T00:00:00Z");
  for (let t = new Date(from + "T00:00:00Z"); t <= end; t.setUTCDate(t.getUTCDate() + 1)) {
    const key = t.toISOString().slice(0, 10);
    out.push(map.get(key) ?? { date: key, parts: {}, total: 0 });
  }
  return out;
}

function shortDay(iso: string) {
  return new Date(iso + "T00:00:00Z").toLocaleDateString(undefined, { month: "short", day: "numeric", timeZone: "UTC" });
}

export function EventsCreatedChart({ bars, labels }: { bars: DayBar[]; labels: string[] }) {
  const [hover, setHover] = useState<number | null>(null);
  if (bars.length === 0) return null;
  const max = Math.max(...bars.map((b) => b.total), 1);
  const W = 720;
  const H = 170;
  const pad = { l: 40, r: 8, t: 10, b: 22 };
  const bw = (W - pad.l - pad.r) / bars.length;
  const plotH = H - pad.t - pad.b;
  const active = hover !== null ? bars[hover] : null;

  return (
    <figure>
      <div className="mb-2 flex min-h-5 flex-wrap items-center gap-x-4 gap-y-1 text-xs text-muted">
        {labels.map((l) => (
          <span key={l} className="inline-flex items-center gap-1.5">
            <span className="size-2.5 rounded-sm" style={{ background: IMPLEMENTATION_COLOR[l] ?? "var(--border-strong)" }} aria-hidden />
            {l}
          </span>
        ))}
        <span className="ml-auto" aria-hidden>
          {active ? (
            <>
              <span className="font-medium text-fg">{shortDay(active.date)}</span> · {active.total} created
              {labels
                .filter((l) => active.parts[l])
                .map((l) => ` · ${l} ${active.parts[l]}`)
                .join("")}
            </>
          ) : (
            "Hover a bar for details"
          )}
        </span>
      </div>
      <svg viewBox={`0 0 ${W} ${H}`} className="h-44 w-full" role="img" aria-label="Events created per day, by implementation">
        {[0, max / 2, max].map((tick, i) => {
          const y = pad.t + plotH * (1 - tick / max);
          return (
            <g key={i}>
              <line x1={pad.l} x2={W - pad.r} y1={y} y2={y} stroke="var(--border)" strokeDasharray={i === 0 ? undefined : "3 3"} />
              <text x={pad.l - 6} y={y + 3} textAnchor="end" fontSize="10" fill="var(--subtle)">
                {Math.round(tick)}
              </text>
            </g>
          );
        })}
        {bars.map((b, i) => {
          let y = pad.t + plotH;
          return (
            <g key={b.date} onMouseEnter={() => setHover(i)} onMouseLeave={() => setHover(null)}>
              <rect x={pad.l + i * bw} y={pad.t} width={bw} height={plotH} fill="transparent" />
              {labels.map((l) => {
                const v = b.parts[l] ?? 0;
                if (!v) return null;
                const h = Math.max(1.5, (v / max) * plotH);
                y -= h;
                return (
                  <rect
                    key={l}
                    x={pad.l + i * bw + bw * 0.15}
                    y={y}
                    width={bw * 0.7}
                    height={h}
                    fill={IMPLEMENTATION_COLOR[l] ?? "var(--border-strong)"}
                    opacity={hover === null || hover === i ? 1 : 0.45}
                  />
                );
              })}
            </g>
          );
        })}
        {[0, Math.floor(bars.length / 2), bars.length - 1].map((i) => (
          <text
            key={i}
            x={pad.l + i * bw + bw / 2}
            y={H - 6}
            textAnchor={i === 0 ? "start" : i === bars.length - 1 ? "end" : "middle"}
            fontSize="10"
            fill="var(--subtle)"
          >
            {shortDay(bars[i].date)}
          </text>
        ))}
      </svg>
      <table className="sr-only">
        <caption>Events created per day, by implementation</caption>
        <thead>
          <tr>
            <th>Day</th>
            {labels.map((l) => (
              <th key={l}>{l}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {bars
            .filter((b) => b.total > 0)
            .map((b) => (
              <tr key={b.date}>
                <td>{b.date}</td>
                {labels.map((l) => (
                  <td key={l}>{b.parts[l] ?? 0}</td>
                ))}
              </tr>
            ))}
        </tbody>
      </table>
    </figure>
  );
}
