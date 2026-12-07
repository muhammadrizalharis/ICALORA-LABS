export interface HistorySummary {
  score?: number;
  score_label?: string;
}

export function fileExt(filename: string | null | undefined): string | null {
  if (!filename) return null;
  const m = /\.([a-z0-9]{1,5})$/i.exec(filename.trim());
  return m ? `.${m[1].toLowerCase()}` : null;
}

export function scoreTone(pct: number): string {
  return pct >= 50 ? "#ef4444" : pct >= 25 ? "#f59e0b" : "var(--brand)";
}

export function ScoreChip({ summary }: { summary?: HistorySummary | null }) {
  if (!summary || typeof summary.score !== "number") return null;
  const pct = Math.round(summary.score);
  const tone = scoreTone(pct);
  return (
    <span
      className="shrink-0 rounded-full px-2 py-0.5 text-[11px] font-semibold"
      style={{ color: tone, background: `color-mix(in srgb, ${tone} 15%, transparent)` }}
      title={summary.score_label}
    >
      {pct}% {summary.score_label ?? ""}
    </span>
  );
}

export function ExpiredChip() {
  return (
    <span
      className="shrink-0 rounded-full bg-neutral-500/15 px-2 py-0.5 text-[11px] font-medium text-neutral-500 dark:text-neutral-400"
      title="Berkas & isi hasil sudah dihapus karena melewati masa simpan"
    >
      File dihapus
    </span>
  );
}
