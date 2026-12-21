-- ICALORA-LABS — role aplikasi NON-superuser + pindah kepemilikan objek (temuan audit #35).
--
-- TIDAK dijalankan otomatis. Operator menjalankannya SEKALI sebagai superuser DB (role
-- POSTGRES_USER bawaan container), SETELAH DB pindah ke container lokal dan backup penuh
-- terenkripsi sukses. Langkah lengkap & rollback: docs/08-database-security.md §2a.
--
--   docker exec -i icalora-postgres psql -X -v ON_ERROR_STOP=1 -U <superuser> -d <db> \
--     -v app_role=icalora_app < infra/postgres/least-privilege.sql
--   docker exec -it icalora-postgres psql -U <superuser> -d <db> -c '\password icalora_app'
--
-- Sandi TIDAK ditulis di berkas ini dan tidak lewat argumen perintah: `\password` menghitung
-- hash SCRAM di sisi klien sehingga log server hanya memuat hash.
-- Idempoten: aman dijalankan ulang (misalnya setelah aplikasi membuat tabel baru sebagai
-- superuser sebelum .env dialihkan).

\set ON_ERROR_STOP on

-- 1) Role aplikasi: LOGIN, bukan superuser, tanpa CREATEDB/CREATEROLE/REPLICATION/BYPASSRLS.
SELECT format(
  'CREATE ROLE %I LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS '
  'CONNECTION LIMIT 60', :'app_role')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'app_role') \gexec

SELECT format(
  'ALTER ROLE %I WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS',
  :'app_role') \gexec

-- Peran bawaan berbahaya (COPY ... TO PROGRAM, baca/tulis berkas server) tidak boleh dimiliki.
SELECT format('REVOKE %I FROM %I', r, :'app_role')
FROM unnest(ARRAY['pg_execute_server_program', 'pg_read_server_files',
                  'pg_write_server_files']) AS r
WHERE pg_has_role(:'app_role', r, 'MEMBER') \gexec

-- 2) Hak database & skema: hanya CONNECT/TEMP ke DB ini; PUBLIC tidak boleh membuat objek.
SELECT format('REVOKE ALL ON DATABASE %I FROM PUBLIC', current_database()) \gexec
SELECT format('GRANT CONNECT, TEMPORARY ON DATABASE %I TO %I', current_database(), :'app_role') \gexec
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
-- Aplikasi membuat/mengubah tabelnya sendiri saat runtime (CREATE/ALTER ... IF NOT EXISTS).
SELECT format('GRANT USAGE, CREATE ON SCHEMA public TO %I', :'app_role') \gexec

-- 3) Pindahkan kepemilikan objek aplikasi di skema public ke role aplikasi. Objek milik
--    ekstensi (mis. tipe/fungsi pgvector) tetap milik superuser. ALTER TABLE ... OWNER ikut
--    memindahkan indeks dan sequence SERIAL/IDENTITY milik tabel itu.
SELECT set_config('icalora.app_role', :'app_role', false);
DO $$
DECLARE
  app text := current_setting('icalora.app_role');
  r record;
BEGIN
  FOR r IN
    SELECT c.oid, c.oid::regclass AS obj, c.relkind
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'public'
      AND c.relkind IN ('r', 'p', 'v', 'm', 'S', 'f')
      AND pg_get_userbyid(c.relowner) <> app
      AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_class'::regclass
                      AND d.objid = c.oid AND d.deptype = 'e')
    ORDER BY c.relkind DESC
  LOOP
    IF r.relkind = 'S' THEN
      CONTINUE WHEN EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_class'::regclass
                            AND d.objid = r.oid AND d.deptype IN ('a', 'i'));
      EXECUTE format('ALTER SEQUENCE %s OWNER TO %I', r.obj, app);
    ELSIF r.relkind = 'v' THEN
      EXECUTE format('ALTER VIEW %s OWNER TO %I', r.obj, app);
    ELSIF r.relkind = 'm' THEN
      EXECUTE format('ALTER MATERIALIZED VIEW %s OWNER TO %I', r.obj, app);
    ELSIF r.relkind = 'f' THEN
      EXECUTE format('ALTER FOREIGN TABLE %s OWNER TO %I', r.obj, app);
    ELSE
      EXECUTE format('ALTER TABLE %s OWNER TO %I', r.obj, app);
    END IF;
  END LOOP;

  FOR r IN
    SELECT p.oid::regprocedure AS fn, p.prokind
    FROM pg_proc p
    JOIN pg_namespace n ON n.oid = p.pronamespace
    WHERE n.nspname = 'public'
      AND p.prokind IN ('f', 'p')
      AND pg_get_userbyid(p.proowner) <> app
      AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_proc'::regclass
                      AND d.objid = p.oid AND d.deptype = 'e')
  LOOP
    EXECUTE format('ALTER %s %s OWNER TO %I',
                   CASE r.prokind WHEN 'p' THEN 'PROCEDURE' ELSE 'FUNCTION' END, r.fn, app);
  END LOOP;

  FOR r IN
    SELECT t.oid::regtype AS typ, t.typtype
    FROM pg_type t
    JOIN pg_namespace n ON n.oid = t.typnamespace
    WHERE n.nspname = 'public'
      AND t.typtype IN ('e', 'd', 'r')
      AND pg_get_userbyid(t.typowner) <> app
      AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_type'::regclass
                      AND d.objid = t.oid AND d.deptype = 'e')
  LOOP
    EXECUTE format('ALTER %s %s OWNER TO %I',
                   CASE r.typtype WHEN 'd' THEN 'DOMAIN' ELSE 'TYPE' END, r.typ, app);
  END LOOP;
END
$$;

-- 4) Verifikasi: role bukan superuser & semua objek aplikasi sudah milik role aplikasi.
SELECT rolname, rolsuper, rolcreaterole, rolcreatedb, rolreplication, rolbypassrls
FROM pg_roles WHERE rolname = :'app_role';

SELECT count(*) AS objek_public_bukan_milik_app
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public'
  AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
  AND pg_get_userbyid(c.relowner) <> :'app_role'
  AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_class'::regclass
                  AND d.objid = c.oid AND d.deptype = 'e');
