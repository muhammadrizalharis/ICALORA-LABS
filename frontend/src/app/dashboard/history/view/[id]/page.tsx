"use client";

import { use, useEffect, useState } from "react";
import Link from "next/link";
import { API_BASE } from "@/lib/api";
import HistoryResultView, { HistoryItemFull } from "@/components/HistoryResultView";
import FileInfoPanel from "@/components/FileInfoPanel";
import { getFeature } from "@/lib/features";
import { scoreTone } from "@/components/HistoryBadges";

function fmtDate(iso: string | null): string {
  if (!iso) return "";
  try {
    return new Date(iso).toLocaleString("id-ID", { dateStyle: "long", timeStyle: "short" });
  } catch {
    return iso;
  }
}

function ExpiredResult({ item }: { item: HistoryItemFull }) {
  const feature = getFeature(item.tool);
  const score = typeof item.summary?.score === "number" ? Math.round(item.summary.score) : null;
  const tone = score != null ? scoreTone(score) : "var(--brand)";
  return (
    <div className="space-y-5">
      <div className="min-w-0">
        <div className="flex items-center gap-2">
          <span className="text-2xl">{feature?.icon ?? "📄"}</span>
          <h1 className="truncate text-xl font-bold text-neutral-900 dark:text-neutral-50">
            {item.title ?? feature?.name ?? item.tool}
          </h1>
        </div>
        <div className="mt-1 flex flex-wrap items-center gap-2 text-xs text-neutral-400">
          {item.filename && <span className="truncate">{item.filename}</span>}
          <span className="rounded-full border border-c px-2 py-0.5">
            {feature?.name ?? item.tool}
          </span>
          <span>{fmtDate(item.created_at)}</span>
          <span className="rounded-full bg-emerald-500/15 px-2 py-0.5 font-medium text-emerald-600 dark:text-emerald-400">
            Selesai
          </span>
        </div>
      </div>
      <div className="grid gap-4 sm:grid-cols-[1fr_14rem]">
        <div className="grid place-items-center rounded-xl border border-dashed border-c surface-2 p-8 text-center">
          <div>
            <div className="text-3xl">🗂️</div>
            <p className="mt-3 text-sm font-medium text-neutral-700 dark:text-neutral-200">
              File hasil sudah melewati masa simpan di website.
            </p>
            <p className="mx-auto mt-1 max-w-md text-xs text-neutral-500 dark:text-neutral-400">
              Demi privasi, berkas &amp; detail hasil hanya disimpan {item.retention_days ?? 3}{" "}
              hari lalu dihapus otomatis. Jalankan pemeriksaan ulang untuk mendapatkan laporan
              lengkap.
            </p>
            {feature && (
              <Link
                href={`/dashboard/tools/${item.tool}`}
                className="mt-4 inline-block rounded-lg bg-[color:var(--brand)] px-4 py-2 text-sm font-medium text-white hover:opacity-90"
              >
                Periksa ulang
              </Link>
            )}
          </div>
        </div>
        <div className="flex flex-col items-center justify-center rounded-xl border border-c surface-2 p-5">
          <h2 className="mb-3 text-sm font-semibold text-neutral-700 dark:text-neutral-200">
            Hasil Pemeriksaan
          </h2>
          {score != null ? (
            <>
              <div
                className="grid h-28 w-28 place-items-center rounded-full"
                style={{
                  background: `conic-gradient(${tone} ${score * 3.6}deg, var(--brand-soft) 0deg)`,
                }}
              >
                <div className="grid h-20 w-20 place-items-center rounded-full surface">
                  <span className="text-xl font-bold" style={{ color: tone }}>
                    {score}%
                  </span>
                </div>
              </div>
              <span className="mt-2 text-xs text-neutral-500 dark:text-neutral-400">
                {item.summary?.score_label ?? "Skor"}
              </span>
            </>
          ) : (
            <span className="text-xs text-neutral-400">Skor tidak tercatat.</span>
          )}
        </div>
      </div>
    </div>
  );
}

export default function HistoryViewPage({ params }: { params: Promise<{ id: string }> }) {
  const { id } = use(params);
  const [item, setItem] = useState<HistoryItemFull | null>(null);
  const [loading, setLoading] = useState(true);
  const [expired, setExpired] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let alive = true;
    (async () => {
      try {
        const res = await fetch(`${API_BASE}/auth/history/${id}`, {
          credentials: "include",
          cache: "no-store",
        });
        if (!alive) return;
        if (res.status === 404) {
          setExpired(true);
          return;
        }
        if (!res.ok) throw new Error(`${res.status}`);
        const d = await res.json();
        if (alive) setItem(d);
      } catch (e) {
        if (alive) setError(e instanceof Error ? e.message : "Gagal memuat.");
      } finally {
        if (alive) setLoading(false);
      }
    })();
    return () => {
      alive = false;
    };
  }, [id]);

  return (
    <div className="mx-auto max-w-6xl p-8">
      <Link href="/dashboard" className="text-xs text-neutral-400 hover:underline">
        ← Beranda
      </Link>
      <div className="mt-4">
        {loading && <p className="text-sm text-neutral-400">Memuat hasil…</p>}
        {!loading && error && (
          <p className="text-sm text-rose-500">Gagal memuat: {error}</p>
        )}
        {!loading && expired && (
          <div className="rounded-xl border border-dashed border-c surface-2 p-8 text-center">
            <div className="text-3xl">🗂️</div>
            <h1 className="mt-3 text-lg font-semibold text-neutral-800 dark:text-neutral-100">
              File hasil sudah melewati masa simpan
            </h1>
            <p className="mx-auto mt-2 max-w-md text-sm text-neutral-500 dark:text-neutral-400">
              Demi privasi, hasil hanya disimpan maksimal 3 hari lalu dihapus otomatis dari
              server. Silakan jalankan pemeriksaan ulang untuk mendapatkan hasil terbaru.
            </p>
            <Link
              href="/dashboard"
              className="mt-4 inline-block rounded-lg bg-[color:var(--brand)] px-4 py-2 text-sm font-medium text-white hover:opacity-90"
            >
              Kembali ke Beranda
            </Link>
          </div>
        )}
        {!loading && item && (
          <div className="grid gap-6 lg:grid-cols-[1fr_20rem]">
            <div className="min-w-0">
              {item.expired ? <ExpiredResult item={item} /> : <HistoryResultView item={item} />}
            </div>
            <FileInfoPanel item={item} />
          </div>
        )}
      </div>
    </div>
  );
}
