"use client";

import type { ReactNode } from "react";
import { Checkbox, cx } from "@/components/ui";

/** The window presets the dashboards share. `days` 0 means all history. */
export const TIME_PRESETS = [
  { days: 1, label: "24h" },
  { days: 7, label: "7d" },
  { days: 30, label: "30d" },
  { days: 90, label: "90d" },
  { days: 0, label: "All" },
];

/** The box the filters of a dashboard sit in. */
export function FilterCard({ children }: { children: ReactNode }) {
  return (
    <div className="mb-4 flex flex-wrap items-end gap-x-4 gap-y-3 rounded-lg border border-border bg-surface px-4 py-3.5 shadow-sm sm:px-5">
      {children}
    </div>
  );
}

/** A small label over a control, the same on every filter. */
export function FilterField({ label, htmlFor, children }: { label: string; htmlFor?: string; children: ReactNode }) {
  return (
    <div>
      {htmlFor ? (
        <label htmlFor={htmlFor} className="mb-1.5 block text-xs font-medium text-subtle">
          {label}
        </label>
      ) : (
        <span className="mb-1.5 block text-xs font-medium text-subtle">{label}</span>
      )}
      {children}
    </div>
  );
}

/** 24h / 7d / 30d / 90d / All and Custom, as one segmented control. */
export function TimeRange({
  days,
  custom,
  onPreset,
  onCustom,
}: {
  days: number;
  custom: boolean;
  onPreset: (days: number) => void;
  onCustom: () => void;
}) {
  const button = (active: boolean) =>
    cx("h-9 min-w-12 px-3.5 text-sm", active ? "bg-accent text-accent-fg" : "text-muted hover:bg-surface-2");
  return (
    <FilterField label="Time range">
      <div role="group" aria-label="Time range" className="flex overflow-hidden rounded-md border border-border">
        {TIME_PRESETS.map((p) => (
          <button key={p.days} type="button" aria-pressed={!custom && days === p.days} onClick={() => onPreset(p.days)} className={button(!custom && days === p.days)}>
            {p.label}
          </button>
        ))}
        <button type="button" aria-pressed={custom} onClick={onCustom} className={button(custom)}>
          Custom
        </button>
      </div>
    </FilterField>
  );
}

/** Several sites at once, as a checkbox list. */
export function SitePicker({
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
