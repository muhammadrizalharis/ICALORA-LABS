// Sidik perangkat sisi klien ("fpjs", log keamanan): hanya dikirim pada permintaan login/2FA
// sebagai header X-Device-FP. Hanya ciri layar/zona waktu/bahasa/platform/jumlah inti/memori/
// titik sentuh — TANPA canvas, WebGL, audio, atau font. Modul ter-bundel (bukan skrip inline).

function hex(bytes: Uint8Array): string {
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

/** 16 heks (64 bit pertama SHA-256) atau null bila tidak tersedia. */
export async function deviceFingerprint(): Promise<string | null> {
  try {
    if (typeof window === "undefined" || !window.crypto?.subtle) return null;
    const nav = navigator as Navigator & { deviceMemory?: number };
    const parts = [
      screen.width,
      screen.height,
      screen.colorDepth,
      window.devicePixelRatio,
      Intl.DateTimeFormat().resolvedOptions().timeZone,
      (nav.languages ?? []).join(","),
      nav.platform,
      nav.hardwareConcurrency,
      nav.deviceMemory,
      nav.maxTouchPoints,
    ].map((v) => (v === undefined || v === null ? "" : String(v)));
    const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(parts.join("|")));
    return hex(new Uint8Array(digest).slice(0, 8));
  } catch {
    return null;
  }
}

/** Header untuk fetch login/2FA: { "X-Device-FP": … } bila sidik tersedia. */
export async function deviceFpHeader(): Promise<Record<string, string>> {
  const fp = await deviceFingerprint();
  return fp ? { "X-Device-FP": fp } : {};
}
