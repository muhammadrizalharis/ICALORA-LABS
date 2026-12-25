import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  // Jangan umumkan "X-Powered-By: Next.js" (memudahkan pemindaian versi).
  poweredByHeader: false,
  // Halaman tidak boleh disematkan situs lain (clickjacking) dan <base> tidak bisa dibelokkan.
  async headers() {
    return [
      {
        source: "/:path*",
        headers: [
          { key: "X-Frame-Options", value: "SAMEORIGIN" },
          { key: "Content-Security-Policy", value: "frame-ancestors 'self'; base-uri 'self'; object-src 'none'" },
          { key: "Referrer-Policy", value: "strict-origin-when-cross-origin" },
        ],
      },
    ];
  },
  cacheComponents: true,
  partialPrefetching: true,
  turbopack: {
    rules: {
      "*.css": {
        loaders: ["@tailwindcss/turbopack"],
        as: "*.css",
      },
    },
  },
  // Proxy same-origin ke backend ditangani oleh Route Handler
  // (src/app/api/backend/[...path]/route.ts) agar tidak terkena batas
  // waktu 30 detik milik rewrites bawaan Next untuk tugas LLM yang berat.
};

export default nextConfig;
