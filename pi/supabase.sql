-- Supabase の SQL Editor に貼って Run（あとでクラウド同期を始めるとき用）
create table if not exists records(
  id uuid primary key, title text, artist text, source text,
  created_at timestamptz default now());
create table if not exists sides(
  id uuid primary key, record_id uuid references records(id) on delete cascade,
  label text, created_at timestamptz default now());
create table if not exists plays(
  id uuid primary key, side_id uuid references sides(id) on delete cascade,
  started_at timestamptz, ended_at timestamptz, seconds int, track text);

alter table records enable row level security;
alter table sides   enable row level security;
alter table plays   enable row level security;

-- アプリ（公開キー）は読むだけ＋レコード名とA/B面の名前だけ直せる
create policy "read records" on records for select to anon using (true);
create policy "read sides"   on sides   for select to anon using (true);
create policy "read plays"   on plays   for select to anon using (true);
create policy "rename records" on records for update to anon using (true) with check (true);
create policy "relabel sides"  on sides   for update to anon using (true) with check (true);
-- 2026年からテーブルの権限は自分で付ける必要がある
grant select, insert, update, delete on records, sides, plays to service_role;
grant select on records, sides, plays to anon;
grant update (title, artist) on records to anon;
grant update (label) on sides to anon;
-- Pi は secret キーで書き込む（RLS を通らない）。secret キーは Pi の config.ini にだけ書く。
