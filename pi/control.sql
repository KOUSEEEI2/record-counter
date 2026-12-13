-- アプリから Pi を停止・再起動するための表（SQL Editor に貼って Run）
create table if not exists commands(
  id uuid primary key default gen_random_uuid(),
  cmd text not null check (cmd in ('shutdown', 'reboot')),
  created_at timestamptz default now(),
  done_at timestamptz);
create table if not exists device_status(
  id text primary key, last_seen timestamptz, info text);

alter table commands enable row level security;
alter table device_status enable row level security;

grant select, insert, update, delete on commands, device_status to service_role;
grant select, insert on commands to authenticated;
grant select on device_status to authenticated;

-- ログインした人だけが合図を出せる・状態を見られる
create policy "login send command" on commands for insert to authenticated with check (true);
create policy "login read command" on commands for select to authenticated using (true);
create policy "login read status"  on device_status for select to authenticated using (true);
