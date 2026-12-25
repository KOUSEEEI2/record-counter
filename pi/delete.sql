-- アプリからいらない盤を消すための表（SQL Editor に貼って Run。何度実行しても大丈夫）
-- アプリは「消してほしい」と書くだけ。実際に消すのは Pi（Pi の中の指紋と、クラウドの両方）
create table if not exists deletions(
  id uuid primary key default gen_random_uuid(),
  record_id uuid not null,
  created_at timestamptz default now(),
  done_at timestamptz);

alter table deletions enable row level security;
revoke all on deletions from anon, authenticated;
grant select, insert, update, delete on deletions to service_role;
grant select, insert on deletions to authenticated;

-- ログインした人だけが頼める・見られる
drop policy if exists "login ask delete"  on deletions;
drop policy if exists "login read delete" on deletions;
create policy "login ask delete"  on deletions for insert to authenticated with check (done_at is null);
create policy "login read delete" on deletions for select to authenticated using (true);
notify pgrst, 'reload schema';
