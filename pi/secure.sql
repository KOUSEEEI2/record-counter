-- ログインした人だけが見られるようにする（SQL Editor に貼って Run）
drop policy if exists "read records" on records;
drop policy if exists "read sides"   on sides;
drop policy if exists "read plays"   on plays;
drop policy if exists "rename records" on records;
drop policy if exists "relabel sides"  on sides;
revoke all on records, sides, plays from anon;

grant select on records, sides, plays to authenticated;
grant update (title, artist) on records to authenticated;
grant update (label) on sides to authenticated;
create policy "login read records" on records for select to authenticated using (true);
create policy "login read sides"   on sides   for select to authenticated using (true);
create policy "login read plays"   on plays   for select to authenticated using (true);
create policy "login rename records" on records for update to authenticated using (true) with check (true);
create policy "login relabel sides"  on sides   for update to authenticated using (true) with check (true);
-- ※ Authentication の設定で新規登録を止めておくこと（自分以外がアカウントを作れないように）
