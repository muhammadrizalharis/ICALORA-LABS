import Link from "next/link";

const STEPS = [
  {
    n: 1,
    icon: "🔑",
    title: "Masuk",
    desc: "Masuk dengan akun Google atau email. Akun baru mulai dari 0 token; saldo token ditambahkan oleh admin, lalu dipakai tiap analisis.",
  },
  {
    n: 2,
    icon: "🧭",
    title: "Pilih fitur",
    desc: "Buka menu Fitur di atas lalu pilih alat yang Anda butuhkan — Plagiarism Checker, Grammar Checker, Paraphraser, Humanizer, atau lainnya.",
  },
  {
    n: 3,
    icon: "📋",
    title: "Masukkan teks",
    desc: "Tempel teks langsung ke kotak input, atau ketik manual. Untuk pemeriksaan plagiarisme Anda juga dapat mengunggah dokumen.",
  },
  {
    n: 4,
    icon: "⚡",
    title: "Jalankan analisis",
    desc: "Klik tombol aksi. Mesin kami memproses dengan akselerasi GPU dan membandingkan ke korpus akses-terbuka.",
  },
  {
    n: 5,
    icon: "📊",
    title: "Baca & ekspor laporan",
    desc: "Lihat skor kemiripan/AI, sumber yang cocok, dan sorotan per-kalimat. Salin atau ekspor hasilnya sesuai kebutuhan.",
  },
];

const TIPS = [
  { icon: "✅", t: "Gunakan teks minimal 40 kata agar deteksi lebih akurat." },
  { icon: "🌗", t: "Ganti tema terang/gelap/sistem lewat tombol di kanan atas." },
  { icon: "🔒", t: "Dokumen diproses secara lokal (self-hosted); teks berkas yang diunggah disimpan sebagai pembanding, tidak ditampilkan ke pengguna lain." },
  { icon: "📑", t: "Sumber utama bersifat akses-terbuka (CC0/CC-BY); kiriman pengguna hanya dipakai sebagai pembanding dan tidak ditampilkan." },
];

const FAQ = [
  {
    q: "Seberapa akurat deteksi plagiarisme ICALORA-LABS?",
    a: "Kami membandingkan ke korpus 1 juta+ dokumen akses-terbuka dari OpenAlex, PMC, DOAJ, dan sumber publisher lainnya, lalu akan terus bertambah. Metodologi dan keterbatasannya kami buka secara transparan di halaman Metodologi. Untuk teks akademik berbahasa umum, hasilnya sangat kompetitif.",
  },
  {
    q: "Apakah data saya disimpan atau dijual?",
    a: "Tidak dijual dan tidak dibagikan ke pihak ketiga (platform ini self-hosted). Berkas asli dan hasilnya dihapus otomatis setelah 3 hari. Namun teks dari berkas yang Anda unggah disimpan sebagai pembanding bagi pengecekan berikutnya; isinya tidak ditampilkan kepada pengguna lain dan dihapus bila akun Anda dihapus. Teks yang ditempel langsung tidak disimpan ke korpus.",
  },
  {
    q: "Berapa biayanya?",
    a: "Tanpa biaya langganan: tidak ada paket berbayar. Pemakaian dibatasi dengan token yang diberikan admin (akun baru mulai dari 0 token), agar layanan tetap adil dan terjaga. Tujuan kami menyediakan deteksi plagiarisme yang sah dan terpercaya tanpa langganan mahal.",
  },
  {
    q: "Bagaimana cara mendapat token?",
    a: "Hubungi admin ICALORA-LABS untuk menambah saldo akun Anda. Setiap analisis memakai token sesuai biaya fitur yang ditetapkan admin (umumnya 1 token per analisis). Saldo Anda tampil di Beranda dan halaman Profil & Saldo.",
  },
  {
    q: "Dari mana sumber datanya?",
    a: "Hanya dari repositori akses-terbuka berlisensi CC0/CC-BY sehingga bebas masalah hak cipta.",
  },
];

export default function CaraPakaiPage() {
  return (
    <div className="mx-auto max-w-4xl px-4 py-16 sm:px-6">
      <div className="text-center">
        <span className="inline-flex items-center gap-2 rounded-full border border-c bg-white/70 px-3 py-1 text-xs font-medium text-neutral-700 dark:bg-white/5 dark:text-neutral-200">
          📖 Panduan
        </span>
        <h1 className="mt-4 text-4xl font-extrabold tracking-tight text-neutral-900 dark:text-white">
          Cara <span className="text-gradient">Pakai</span>
        </h1>
        <p className="mx-auto mt-3 max-w-xl text-neutral-600 dark:text-neutral-400">
          Lima langkah sederhana untuk memeriksa integritas tulisan Anda bersama ICALORA-LABS.
        </p>
      </div>

      {/* Langkah */}
      <div className="mt-12 space-y-4">
        {STEPS.map((s) => (
          <div
            key={s.n}
            className="flex gap-5 rounded-2xl border border-c surface p-6"
          >
            <div className="flex h-12 w-12 shrink-0 items-center justify-center rounded-xl brand-grad text-xl text-white">
              {s.icon}
            </div>
            <div>
              <h3 className="flex items-center gap-2 font-semibold text-neutral-900 dark:text-white">
                <span className="text-sm text-neutral-400">Langkah {s.n}</span> · {s.title}
              </h3>
              <p className="mt-1 text-sm text-neutral-600 dark:text-neutral-400">{s.desc}</p>
            </div>
          </div>
        ))}
      </div>

      {/* Tips */}
      <div className="mt-14">
        <h2 className="text-2xl font-bold tracking-tight text-neutral-900 dark:text-white">Tips cepat</h2>
        <div className="mt-6 grid gap-4 sm:grid-cols-2">
          {TIPS.map((t) => (
            <div
              key={t.t}
              className="flex items-start gap-3 rounded-xl border border-c p-4"
            >
              <span className="text-xl">{t.icon}</span>
              <span className="text-sm text-neutral-700 dark:text-neutral-300">{t.t}</span>
            </div>
          ))}
        </div>
      </div>

      {/* FAQ */}
      <div className="mt-14">
        <h2 className="text-2xl font-bold tracking-tight text-neutral-900 dark:text-white">
          Pertanyaan umum
        </h2>
        <div className="mt-6 space-y-3">
          {FAQ.map((f) => (
            <details
              key={f.q}
              className="group rounded-xl border border-c p-5"
            >
              <summary className="flex cursor-pointer list-none items-center justify-between font-medium text-neutral-900 dark:text-white">
                {f.q}
                <span className="text-neutral-400 transition group-open:rotate-45">+</span>
              </summary>
              <p className="mt-3 text-sm text-neutral-600 dark:text-neutral-400">{f.a}</p>
            </details>
          ))}
        </div>
      </div>

      {/* CTA */}
      <div className="mt-14 text-center">
        <Link
          href="/features/plagiarism-checker"
          className="inline-flex items-center gap-2 rounded-xl brand-grad px-7 py-3 text-sm font-semibold text-white shadow-lg shadow-violet-500/25 transition hover:opacity-95"
        >
          🛡️ Coba Sekarang
        </Link>
      </div>
    </div>
  );
}
