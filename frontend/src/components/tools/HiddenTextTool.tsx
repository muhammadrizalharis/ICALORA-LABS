"use client";

import { useState } from "react";
import TextInput from "@/components/TextInput";
import { HiddenTextView } from "@/components/ToolResultViews";
import { API_BASE } from "@/lib/api";
import { runJobForHistory } from "@/lib/transformJob";

type Result = { id: number; data: Record<string, unknown> };

async function loadHistory(id: number): Promise<Record<string, unknown>> {
  const res = await fetch(`${API_BASE}/auth/history/${id}`, { credentials: "include" });
  if (!res.ok) throw new Error("Hasil tidak dapat dimuat.");
  const item = (await res.json()) as { result?: Record<string, unknown> };
  return item.result ?? {};
}

export default function HiddenTextTool() {
  const [text, setText] = useState("");
  const [file, setFile] = useState<File | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<Result | null>(null);

  async function run() {
    if (busy || (!file && !text.trim())) return;
    setBusy(true);
    setError(null);
    setResult(null);
    try {
      const id = file
        ? await runJobForHistory("/tools/hidden-text-file-async", { file })
        : await runJobForHistory("/tools/hidden-text-async", {
            body: { text, check_typos: true },
          });
      if (!id) throw new Error("Hasil tidak tersimpan. Pastikan Anda sudah masuk.");
      setResult({ id, data: await loadHistory(id) });
    } catch (e) {
      setError(e instanceof Error ? e.message : "Proses gagal.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="space-y-4">
      <TextInput
        value={text}
        onChange={(v) => {
          setText(v);
          if (file) setFile(null);
        }}
        onFile={setFile}
        rows={8}
        accept=".txt,.md,.pdf,.docx"
        acceptHint="Mendukung .txt, .pdf, .docx (maks 10 MB). Seluruh dokumen diperiksa."
        placeholder="Tempel teks (atau unggah dokumen) untuk memindai teks tersembunyi & memperbaiki typo…"
      />
      <button
        onClick={run}
        disabled={busy || (!file && !text.trim())}
        className="w-full rounded-xl bg-[color:var(--brand)] px-5 py-3 text-sm font-semibold text-white transition hover:opacity-90 disabled:opacity-40"
      >
        {busy ? "Memeriksa seluruh dokumen… (bisa beberapa menit)" : "Pindai Dokumen"}
      </button>
      {error && (
        <p className="rounded-lg border border-red-500/40 bg-red-500/10 px-3 py-2 text-sm text-red-600 dark:text-red-400">
          {error}
        </p>
      )}
      {result && (
        <div className="space-y-4">
          {result.data.has_docx === true && (
            <a
              href={`${API_BASE}/tools/hidden-text-result/${result.id}`}
              className="inline-block rounded-lg bg-[color:var(--brand)] px-4 py-2 text-sm font-medium text-white hover:opacity-90"
            >
              Unduh Word
            </a>
          )}
          <HiddenTextView result={result.data} />
        </div>
      )}
    </div>
  );
}
