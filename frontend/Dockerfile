# ICALORA-LABS frontend (Next.js) — build multi-tahap agar runtime ramping.
# Base image dipin per digest (diperbarui Dependabot setelah masa tunggu).
FROM node:22-slim@sha256:c88745c2d38bc82ba20d2bdfdb18423b1d2b8968dbcfc6dbae140044ed14b31e AS builder

WORKDIR /app

# Install dependency dari lockfile (reproducible, integritas dicek npm). --ignore-scripts:
# skrip lifecycle paket pihak ketiga tidak dijalankan (saat ini tidak ada paket yang butuh).
COPY package.json package-lock.json ./
RUN npm ci --ignore-scripts --no-audit --no-fund

# Salin sumber lalu build produksi.
COPY . .
RUN npm run build

# ---- Tahap runtime ----
FROM node:22-slim@sha256:c88745c2d38bc82ba20d2bdfdb18423b1d2b8968dbcfc6dbae140044ed14b31e AS runner

ENV NODE_ENV=production
WORKDIR /app

# Hanya artefak yang diperlukan untuk `next start`.
COPY --from=builder /app/package.json /app/package-lock.json ./
COPY --from=builder /app/node_modules ./node_modules
COPY --from=builder /app/.next ./.next
COPY --from=builder /app/public ./public
COPY --from=builder /app/next.config.ts ./next.config.ts
COPY --from=builder /app/server.mjs ./server.mjs
COPY --from=builder /app/server ./server

# UID 10001 = sama dengan user backend: kedua kontainer menulis berkas log keamanan harian
# yang sama (bind-mount /var/log/keamanan, berkas 0640).
RUN useradd -m -u 10001 webuser && chown -R webuser /app
USER webuser

EXPOSE 58030

# BACKEND_ORIGIN dipakai Route Handler proxy (default 127.0.0.1:58010 via host net).
# Bind ke 127.0.0.1 saja (host network) — hanya diakses lewat Cloudflare tunnel lokal.
# server.mjs = Next + log keamanan (IP klien tepercaya, cookie did, X-Request-ID).
ENV PORT=58030 HOSTNAME=127.0.0.1
CMD ["node", "server.mjs"]
