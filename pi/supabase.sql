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

-- 権限（2026年からテーブルごとに付ける必要がある）
grant select, insert, update, delete on records, sides, plays to service_role;
-- 画面からの閲覧はログインした人だけ（secure.sql と同じ内容）

grant select on records, sides, plays to authenticated;
grant update (title, artist) on records to authenticated;
grant update (label) on sides to authenticated;
create policy "login read records" on records for select to authenticated using (true);
create policy "login read sides"   on sides   for select to authenticated using (true);
create policy "login read plays"   on plays   for select to authenticated using (true);
create policy "login rename records" on records for update to authenticated using (true) with check (true);
create policy "login relabel sides"  on sides   for update to authenticated using (true) with check (true);
-- ※ Authentication の設定で新規登録を止めておくこと（自分以外がアカウントを作れないように）
