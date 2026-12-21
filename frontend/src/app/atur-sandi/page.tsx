"use client";

import { useEffect, useState } from "react";
import Image from "next/image";
import Link from "next/link";
import { API_BASE } from "@/lib/api";

const MIN_LEN = 10;

// Halaman tautan atur-sandi sekali pakai (dibuat Super Admin). Token dibaca dari fragmen URL
// (#token=...), sehingga tidak ikut terkirim ke server sebagai bagian path/query, lalu
// dihapus dari bilah alamat begitu halaman dimuat.
export default function SetPasswordPage() {
  const [token, setToken] = useState<string | null>(null);
  const [ready, setReady] = useState(false);
  const [pw, setPw] = useState("");
  const [pw2, setPw2] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [done, setDone] = useState(false);

  useEffect(() => {
    const params = new URLSearchParams(window.location.hash.replace(/^#/, ""));
    const t = params.get("token");
    if (window.location.hash) window.history.replaceState(null, "", window.location.pathname);
    // eslint-disable-next-line react-hooks/set-state-in-effect -- fragmen URL hanya ada di klien
    setToken(t && t.length >= 20 ? t : null);
    setReady(true);
  }, []);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setError("");
    if (pw.length < MIN_LEN) {
      setError(`Kata sandi minimal ${MIN_LEN} karakter.`);
      return;
    }
    if (pw !== pw2) {
      setError("Konfirmasi kata sandi tidak sama.");
      return;
    }
    setBusy(true);
    try {
      const res = await fetch(`${API_BASE}/auth/set-password`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token, new_password: pw }),
        cache: "no-store",
      });
      if (res.ok) {
        setDone(true);
        setPw("");
        setPw2("");
      } else {
        let detail = "Gagal menyimpan kata sandi.";
        try {
          const d = await res.json();
          if (typeof d?.detail === "string") detail = d.detail;
        } catch {
          /* abaikan */
        }
        setError(detail);
      }
    } catch {
      setError("Gagal menghubungi server. Coba lagi.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="mx-auto flex min-h-[70vh] max-w-md flex-col items-center justify-center p-8">
      <div className="w-full rounded-2xl border border-c surface p-8 text-center shadow-sm">
        <Image src="/icon.png" alt="ICALORA-LABS" width={64} height={64} className="mx-auto mb-4" />
        <h1 className="text-xl font-bold text-neutral-900 dark:text-neutral-50">Atur Kata Sandi</h1>

        {!ready ? (
          <div className="mt-6 h-12 animate-pulse rounded-lg border border-c surface-2" />
        ) : done ? (
          <div className="mt-6 space-y-4">
            <div className="rounded-lg border border-emerald-200 bg-emerald-50 p-3 text-sm text-emerald-800 dark:border-emerald-900 dark:bg-emerald-950 dark:text-emerald-300">
              Kata sandi tersimpan. Semua sesi lama telah dikeluarkan; silakan masuk dengan email
              dan kata sandi baru Anda.
            </div>
            <Link
              href="/login"
              className="inline-block rounded-lg bg-[color:var(--brand)] px-4 py-2.5 text-sm font-medium text-white"
            >
              Ke halaman masuk
            </Link>
          </div>
        ) : !token ? (
          <div className="mt-6 rounded-lg border border-amber-200 bg-amber-50 p-3 text-sm text-amber-800 dark:border-amber-900 dark:bg-amber-950 dark:text-amber-300">
            Tautan tidak lengkap atau sudah dipakai. Minta tautan baru ke admin lewat kanal resmi.
          </div>
        ) : (
          <form onSubmit={submit} className="mt-6 space-y-3 text-left">
            <p className="text-xs text-neutral-500 dark:text-neutral-400">
              Tautan ini hanya bisa dipakai sekali. Admin tidak pernah meminta kata sandi atau
              kode OTP Anda.
            </p>
            <input
              type="password"
              value={pw}
              onChange={(e) => setPw(e.target.value)}
              placeholder={`Kata sandi baru (min. ${MIN_LEN} karakter)`}
              autoComplete="new-password"
              className="w-full rounded-lg border border-c surface-2 px-4 py-3 text-sm outline-none focus:border-[color:var(--brand)]"
            />
            <input
              type="password"
              value={pw2}
              onChange={(e) => setPw2(e.target.value)}
              placeholder="Ulangi kata sandi baru"
              autoComplete="new-password"
              className="w-full rounded-lg border border-c surface-2 px-4 py-3 text-sm outline-none focus:border-[color:var(--brand)]"
            />
            {error && <div className="text-xs text-red-500">{error}</div>}
            <button
              type="submit"
              disabled={busy || !pw || !pw2}
              className="w-full rounded-lg bg-[color:var(--brand)] px-4 py-3 text-sm font-medium text-white disabled:opacity-50"
            >
              {busy ? "Menyimpan…" : "Simpan kata sandi"}
            </button>
          </form>
        )}
      </div>
    </div>
  );
}
