"""Konfigurasi aplikasi ICALORA-LABS (dibaca dari environment / .env)."""

from functools import lru_cache
from urllib.parse import urlsplit

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

# Nilai bawaan kode (publik). WAJIB diganti di produksi lewat SESSION_SECRET.
DEFAULT_SESSION_SECRET = "icalora-dev-secret-change-me"  # noqa: S105
MIN_SESSION_SECRET_LEN = 32


def session_secret_problem(secret: str) -> str | None:
    """Alasan SESSION_SECRET tidak aman, atau None.

    Secret lemah = cookie sesi & token internal bot bisa dipalsukan.
    """
    if not secret or secret == DEFAULT_SESSION_SECRET:
        return "SESSION_SECRET kosong atau masih nilai bawaan publik"
    if len(secret) < MIN_SESSION_SECRET_LEN:
        return f"SESSION_SECRET terlalu pendek (minimal {MIN_SESSION_SECRET_LEN} karakter)"
    return None


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Aplikasi
    app_name: str = "ICALORA-LABS API"
    app_env: str = Field(default="development")
    debug: bool = Field(default=True)
    cors_origins: str = Field(default="http://localhost:3000")

    # PostgreSQL (infra lokal: 127.0.0.1:54432)
    postgres_host: str = Field(default="127.0.0.1")
    postgres_port: int = Field(default=54432)
    postgres_user: str = Field(default="icalora")
    postgres_password: str = Field(default="")
    postgres_db: str = Field(default="icalora")

    # Redis (infra lokal: 127.0.0.1:54379)
    redis_host: str = Field(default="127.0.0.1")
    redis_port: int = Field(default=54379)
    redis_password: str = Field(default="")

    # SeaweedFS S3 (infra lokal: 127.0.0.1:54333)
    s3_endpoint: str = Field(default="http://127.0.0.1:54333")
    s3_access_key: str = Field(default="icalora")
    s3_secret_key: str = Field(default="")
    s3_region: str = Field(default="us-east-1")
    s3_bucket: str = Field(default="icalora")

    # LLM (Ollama bersama di server: 127.0.0.1:11434)
    llm_provider: str = Field(default="ollama")
    ollama_base_url: str = Field(default="http://127.0.0.1:11434")
    # URL khusus embedding (bge-m3). Bila kosong, memakai ollama_base_url. Dipisah
    # agar chat bisa diarahkan ke instance model besar (mis. qwen3.6 di :11438)
    # sementara embedding tetap ke instance bge-m3 ter-pin (:11434) tanpa nyasar.
    ollama_embed_base_url: str = Field(default="")
    ollama_model: str = Field(default="qwen2.5:7b-instruct")
    ollama_embed_model: str = Field(default="bge-m3")
    # Model "thinking" (mis. qwen3.x) mengeluarkan token nalar; tanpa think=false
    # balasan `content` bisa kosong. None = tidak kirim parameter (model non-think).
    ollama_think: bool | None = Field(default=None)
    llm_timeout: int = Field(default=120)
    # Maks. permintaan embedding serempak dari proses ini ke server embedding bersama.
    embed_max_concurrency: int = Field(default=2)
    # Embedding dokumen untuk pencarian korpus lokal: anggaran total (dtk), timeout per-batch,
    # ukuran batch. Bila anggaran habis, vektor yang sudah jadi tetap dipakai (hasil parsial).
    local_embed_budget_seconds: int = Field(default=150)
    local_embed_call_timeout: int = Field(default=60)
    local_embed_batch: int = Field(default=8)
    # Durasi model tetap dimuat di VRAM setelah panggilan terakhir. "5m" = 5 menit
    # (default Ollama), "0" = langsung dilepas setelah tiap panggilan (hemat VRAM
    # saat server dibagi 24/7), "-1" = selalu residen. Dapat diubah via .env.
    ollama_keep_alive: str = Field(default="5m")
    # Replika LLM oportunistik di GPU lain, format "url@gpu,url@gpu" (kosong = mati).
    # Dipakai hanya untuk dokumen >= ollama_replica_min_chunks chunk, bila GPU tujuan
    # punya VRAM bebas >= ollama_replica_min_free_mb; lihat services/llm/replica.py.
    ollama_llm_replicas: str = Field(default="")
    ollama_replica_min_free_mb: int = Field(default=28000)
    ollama_replica_keep_alive: str = Field(default="60s")
    ollama_replica_max_util: int = Field(default=40)
    ollama_replica_min_chunks: int = Field(default=4)
    # keep_alive khusus embedding. Kosong = ikut ollama_keep_alive. "server" = tidak
    # dikirim, sehingga mengikuti OLLAMA_KEEP_ALIVE instance embedding (mis. bge-m3
    # yang sudah di-pin -1 oleh pemiliknya, agar tidak ikut terlepas).
    ollama_embed_keep_alive: str = Field(default="")

    # Ingest korpus
    contact_email: str = Field(default="")  # mailto polite-pool OpenAlex/Crossref
    ingest_page_size: int = Field(default=200)
    core_api_key: str = Field(default="")
    semantic_scholar_api_key: str = Field(default="")
    ncbi_api_key: str = Field(default="")

    # Bot Telegram (akses privat)
    telegram_bot_token: str = Field(default="")
    telegram_allowed_chat_ids: str = Field(default="")  # daftar id dipisah koma
    telegram_bot_secret: str = Field(default="")  # wajib untuk perintah krusial
    backend_base_url: str = Field(default="http://127.0.0.1:58010")

    # Auth / sesi
    session_secret: str = Field(default=DEFAULT_SESSION_SECRET)
    session_cookie: str = Field(default="icalora_session")
    session_ttl_days: int = Field(default=30)
    # Atribut Secure cookie sesi: "auto" (kosong) = aktif bila FRONTEND_BASE_URL https:// atau
    # APP_ENV=production (tidak bergantung header X-Forwarded-Proto dari klien); "true"/"false"
    # memaksa nilainya (false hanya untuk pengembangan lokal lewat http://).
    session_cookie_secure: str = Field(default="auto")
    # Prefiks "__Host-" (wajib Secure, Path=/, tanpa Domain) agar subdomain lain di domain
    # induk yang sama tidak bisa menimpa/menyisipkan cookie sesi (cookie tossing).
    session_cookie_host_prefix: bool = Field(default=True)
    # Tolak POST/PUT/PATCH/DELETE dari browser bila header Origin bukan asal frontend
    # (FRONTEND_BASE_URL, CORS_ORIGINS, CSRF_TRUSTED_ORIGINS). SameSite=Lax tidak melindungi
    # dari subdomain lain karena *.my.id terhitung satu "site".
    csrf_origin_check: bool = Field(default=True)
    csrf_trusted_origins: str = Field(default="")
    # /docs, /redoc, /openapi.json hanya untuk pengembangan lokal.
    enable_api_docs: bool = Field(default=False)
    # Iterasi PBKDF2-HMAC-SHA256 untuk hash kata sandi (OWASP 2023: >= 600.000).
    # Hash lama otomatis di-hash ulang saat login berhasil.
    password_pbkdf2_iterations: int = Field(default=600_000)
    # Masa berlaku tautan atur-sandi sekali pakai dari Super Admin (jam).
    password_link_ttl_hours: int = Field(default=24)
    # Batas deteksi AI per akun per jam (anti "oracle"); 0 = tanpa batas. Super Admin bebas.
    ai_detect_rate_per_hour: int = Field(default=30)
    history_retention_days: int = Field(default=3)
    # Log keamanan terpadu (JSON Lines, app/core/seclog.py): folder berkas harian
    # icalora-YYYY-MM-DD.jsonl. Di Docker = bind-mount host ~/logs/keamanan/icalora. Kosong = mati.
    security_log_dir: str = Field(default="/var/log/keamanan")
    # Rahasia bersama proxy frontend -> backend (header x-icalora-proxy-auth, >= 16 karakter).
    # Bila diisi, IP/port klien & request-id dari header hanya dipercaya dari proxy frontend
    # (loopback + rahasia cocok). Kosong = perilaku lama (CF-Connecting-IP dipercaya).
    icalora_proxy_secret: str = Field(default="")
    frontend_base_url: str = Field(default="http://localhost:58030")
    allow_demo_login: bool = Field(default=False)
    admin_password: str = Field(default="")
    admin_email: str = Field(default="admin@icalora-labs.local")
    admin_name: str = Field(default="Super Admin")
    # Rahasia TOTP (base32, RFC 6238) untuk 2FA login Super Admin. Kosong = 2FA mati.
    admin_totp_secret: str = Field(default="")
    # Batas token yang boleh diberikan admin BIASA dalam satu kali pemberian
    # (Super Admin tanpa batas). Pagar agar akun admin biasa yang bocor tak bisa
    # membagikan saldo tak terbatas.
    staff_max_token_grant: int = Field(default=1_000_000)
    google_client_id: str = Field(default="")
    google_client_secret: str = Field(default="")

    # Email (SMTP) untuk notifikasi kata sandi
    smtp_host: str = Field(default="")
    smtp_port: int = Field(default=587)
    smtp_user: str = Field(default="")
    smtp_password: str = Field(default="")
    smtp_from: str = Field(default="")
    google_redirect_uri: str = Field(
        default="http://localhost:58030/api/backend/auth/google/callback"
    )

    # Cek sumber daring (tanpa unduh) — query API akademik gratis secara
    # real-time. OpenAlex/Crossref/arXiv/Wikipedia bebas; CORE perlu key +
    # aktif hanya bila lisensi mengizinkan (lihat ToS CORE).
    online_check_enabled: bool = Field(default=True)
    # Anggaran waktu maksimum (detik) untuk fase pengumpulan sumber DARING pada
    # satu pemeriksaan. Bila terlampaui, fase daring dibatalkan dan laporan tetap
    # dibuat dari korpus lokal (gagal-aman) — mencegah pemeriksaan menggantung
    # melewati batas waktu klien. Disetel agar menampung pencocokan identitas
    # paper terbit (bisa 12-15 mnt pada dokumen besar dengan banyak teks-penuh)
    # namun tetap di bawah batas polling frontend (20 mnt) dengan sisa untuk
    # pencocokan korpus lokal.
    online_budget_seconds: int = Field(default=840)
    # Anggaran waktu untuk PASS IDENTITAS yang berjalan SEBELUM pencarian luas
    # per-kalimat. Pass ini ringan (resolusi judul/DOI + unduh teks-penuh paper
    # dokumen itu sendiri, biasanya ~9–60 dtk) dan DIDAHULUKAN agar kuerinya tak
    # kena rate-limit oleh banjir permintaan fase luas. Dibuat kecil agar total
    # (identitas + luas + korpus lokal) tetap aman di bawah polling frontend.
    online_identity_budget_seconds: int = Field(default=180)
    # Anggaran TOTAL satu job (identitas + luas + korpus lokal + semantik). Batas per-fase saja
    # bisa berjumlah >20 mnt (180+840+lokal+240) dan melewati polling frontend; anggaran ini
    # memangkas fase luas/semantik secara dinamis sesuai waktu yang sudah terpakai.
    online_total_budget_seconds: int = Field(default=1140)
    # Bila SATU paper teks-penuh OA (dari pass identitas) sudah memuat >= nilai ini % isi dokumen,
    # pencarian luas (80-90% waktu job) dilewati: sumber lain tak mengubah kesimpulan "dokumen ini
    # adalah/menyalin paper itu". 0 = selalu jalankan pencarian luas.
    online_skip_broad_coverage: float = Field(default=90.0)
    core_api_key: str = Field(default="")
    # OpenAlex tanpa key memakai kuota harian gratis yang DIBAGI per-IP (bisa habis
    # → 429 untuk semua). Key gratis dari openalex.org memberi kuota sendiri.
    openalex_api_key: str = Field(default="")
    # Mode hemat: kuota gratis OpenAlex ($1/hari ≈ 1.000 pencarian) dijaga untuk jalur
    # penting (identitas paper terbit). Pencarian PER-KALIMAT di fase luas — paling
    # boros dan hasilnya kecil (hanya judul/abstrak) — dimatikan; penyedia lain
    # (Crossref, Europe PMC, DOAJ, arXiv, web search) tetap menutupnya.
    openalex_enabled: bool = Field(default=True)  # False = OpenAlex tak dipanggil sama sekali
    openalex_sentence_search: bool = Field(default=False)
    core_enabled: bool = Field(default=True)
    # Ambil teks-PENUH open-access (PDF/HTML) untuk paper yang teridentifikasi
    # sebagai publikasi dokumen (DOI/judul sendiri). Diproses ephemeral di
    # memori saat pengecekan — TIDAK disimpan ke disk/DB, jadi tak menambah
    # penyimpanan. Ini membuat % plagiarisme akurat untuk karya terbit/duplikat.
    # Deteksi parafrase semantik terhadap teks penuh paper kandidat (lihat plagiarism/semantic.py).
    online_semantic_enabled: bool = Field(default=True)
    online_semantic_seconds: int = Field(default=240)
    semantic_match_cos: float = Field(default=0.80)  # jendela cocok bila cosine >= ini
    semantic_min_coverage: float = Field(default=35.0)  # % jendela dokumen agar ditandai
    online_fulltext_enabled: bool = Field(default=True)
    online_fulltext_max_bytes: int = Field(default=20 * 1024 * 1024)
    online_fulltext_max_docs: int = Field(default=10)
    # Jumlah percobaan pengambilan teks-PENUH per URL. Unduhan PDF OA (mis.
    # tautan unduh OJS) sesekali gagal transient (koneksi putus/timeout),
    # membuat kandidat identitas jatuh ke abstrak saja → skor anjlok (mis.
    # 55%→23%). Retry singkat memulihkan kegagalan sesaat; hanya berulang saat
    # hasil kosong, jadi tak menambah beban pada kasus normal.
    online_fulltext_fetch_attempts: int = Field(default=3)
    # Selain kandidat ber-identitas-publikasi, ambil teks-PENUH OA untuk
    # kandidat PALING MIRIP (calon sumber plagiarisme) agar perbandingan
    # mencakup seluruh isi sumber, bukan hanya abstrak. Tetap ephemeral
    # (di memori, tak disimpan) → nol tambahan disk.
    online_fulltext_similar_docs: int = Field(default=32)
    # Kandidat SEPOKOK (kata abstrak) yang ikut diunduh teks penuhnya saat naskah tanpa abstrak.
    online_fulltext_topical_docs: int = Field(default=8)
    # Cache teks-penuh OA yang BERHASIL diunduh (disimpan sebagai TEKS di DB,
    # bukan berkas PDF → tetap hemat disk). Tujuannya determinisme: sekali teks
    # penuh sebuah sumber terunduh, pemeriksaan berikutnya MEMAKAI ULANG teks
    # itu alih-alih mengunduh ulang. Tanpa ini, skor berayun liar (mis.
    # 94%→7%) hanya karena server penerbit kebetulan lambat/putus saat cek.
    online_fulltext_cache_enabled: bool = Field(default=True)
    online_fulltext_cache_ttl_days: int = Field(default=45)
    # Penyedia Open Access tambahan (gratis, legal — hanya metadata/abstrak OA).
    # DOAJ: Directory of Open Access Journals (banyak jurnal Indonesia).
    # Unpaywall: resolver DOI → URL PDF OA legal (memperluas cakupan teks-penuh).
    online_doaj_enabled: bool = Field(default=True)
    online_unpaywall_enabled: bool = Field(default=True)
    # Web search umum (ala Google) sebagai VERIFIER bertarget. Menangkap sumber
    # yang lolos dari provider ilmiah (mis. halaman penerbit). Agar hemat kuota
    # API, HANYA dijalankan untuk N kalimat PALING KHAS per dokumen. NONAKTIF
    # otomatis bila `brave_api_key` kosong. Brave Search API gratis = 2.000
    # kueri/bulan → 20 kalimat/paper ≈ 100 paper/bulan. Hasilnya tetap ephemeral
    # (snippet/teks-penuh OA di memori) → nol tambahan disk.
    brave_api_key: str = Field(default="")
    tavily_api_key: str = Field(default="")
    online_websearch_enabled: bool = Field(default=True)
    online_websearch_sentences: int = Field(default=20)
    online_websearch_per_sentence: int = Field(default=8)
    # REM PENGAMAN kuota: batas keras jumlah kueri web-search per BULAN. Begitu
    # tercapai, web-search otomatis nonaktif hingga bulan depan → mustahil
    # melewati kuota gratis penyedia, mustahil kena tagih. Default konservatif
    # (di bawah tier gratis Brave). Naikkan hanya setelah memastikan kuota gratis
    # akun Anda di dashboard penyedia.
    online_websearch_monthly_cap: int = Field(default=900)

    # --- Layanan AI lokal (local-ai stack di host yang sama) ---
    # Semua gratis, berjalan di VM ini (lihat ~/local-ai/INTEGRASI-API.md). Dipakai
    # untuk menaikkan akurasi: SearXNG = mesin cari web gratis (termasuk Google
    # Scholar via categories=science), Crawl4AI = pengambil teks artikel bersih
    # dari URL hasil cari, Tika = ekstraktor PDF/DOCX tangguh (fallback). Semua
    # TETAP ephemeral & fail-safe: bila port mati, fitur mundur anggun ke jalur
    # lama tanpa menggagalkan pengecekan.
    searxng_enabled: bool = Field(default=True)
    searxng_url: str = Field(default="http://127.0.0.1:1003")
    crawl4ai_enabled: bool = Field(default=True)
    crawl4ai_url: str = Field(default="http://127.0.0.1:1004")
    crawl4ai_token: str = Field(default="")
    # Crawl4AI merender JS → lambat (~5-15 dtk/halaman). Agar tetap dalam
    # anggaran waktu cek (5-10 mnt), hanya dipakai sebagai PENYELAMAT untuk
    # halaman tipis/JS-wall (saat penjungkiran tag murah tak memadai), dengan
    # timeout pendek & konkurensi terbatas.
    crawl4ai_timeout: int = Field(default=18)
    crawl4ai_concurrency: int = Field(default=3)
    # Ambang teks hasil tag-strip murah yang dianggap "cukup" → lewati Crawl4AI.
    crawl4ai_min_strip_chars: int = Field(default=1500)
    tika_enabled: bool = Field(default=True)
    tika_url: str = Field(default="http://127.0.0.1:1007")
    # Ambang: bila ekstraksi pypdf menghasilkan teks lebih pendek dari ini,
    # coba Tika (menangkap PDF 2-kolom/tabel lebih lengkap).
    tika_fallback_min_chars: int = Field(default=400)
    # OCR PDF hasil pindaian (tanpa teks). Dijalankan di dalam job latar belakang
    # Plagiarism Checker; membutuhkan data bahasa Tesseract di image backend.
    ocr_enabled: bool = Field(default=True)
    ocr_lang: str = Field(default="ind+eng")
    ocr_max_pages: int = Field(default=40)
    ocr_dpi: int = Field(default=200)
    # PDF dianggap pindaian bila rata-rata karakter teks per halaman di bawah ini.
    scanned_min_chars_per_page: int = Field(default=30)

    @property
    def database_url(self) -> str:
        return (
            f"postgresql+psycopg://{self.postgres_user}:{self.postgres_password}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

    @property
    def redis_url(self) -> str:
        auth = f":{self.redis_password}@" if self.redis_password else ""
        return f"redis://{auth}{self.redis_host}:{self.redis_port}/0"

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def cookie_secure(self) -> bool:
        """Apakah cookie sesi/OAuth diberi atribut Secure (lihat SESSION_COOKIE_SECURE)."""
        mode = (self.session_cookie_secure or "").strip().lower()
        if mode in {"1", "true", "yes", "on"}:
            return True
        if mode in {"0", "false", "no", "off"}:
            return False
        return (self.frontend_base_url or "").strip().lower().startswith("https://") or (
            (self.app_env or "").strip().lower() == "production"
        )

    def cookie_name(self, base: str) -> str:
        """Nama cookie: berprefiks "__Host-" bila Secure aktif (dan prefiks tidak dimatikan)."""
        if self.cookie_secure and self.session_cookie_host_prefix and not base.startswith("__"):
            return f"__Host-{base}"
        return base

    @property
    def session_cookie_name(self) -> str:
        return self.cookie_name(self.session_cookie)

    @property
    def trusted_origins(self) -> set[str]:
        """Asal (scheme://host[:port]) yang boleh mengirim permintaan pengubah dari browser."""
        raw = [self.frontend_base_url, *self.cors_origin_list]
        raw += [o.strip() for o in self.csrf_trusted_origins.split(",") if o.strip()]
        return {o for o in (normalize_origin(x) for x in raw) if o}


def normalize_origin(value: str | None) -> str | None:
    """"https://Host:443/x" -> "https://host"; None bila bukan URL http(s) yang sah."""
    try:
        parts = urlsplit((value or "").strip())
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not host:
        return None
    if ":" in host:
        host = f"[{host}]"
    default = 443 if parts.scheme == "https" else 80
    return f"{parts.scheme}://{host}" + (f":{port}" if port and port != default else "")


@lru_cache
def get_settings() -> Settings:
    return Settings()
