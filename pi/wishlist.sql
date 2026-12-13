-- 欲しいレコード（Supabase の SQL Editor に貼って Run）
create table if not exists wishes(
  id uuid primary key default gen_random_uuid(),
  artist text, title text not null,
  keywords text,          -- 検索ワード（空ならアーティスト＋タイトル）
  max_price int,          -- この値段以下なら「買い時」
  discogs_id text,        -- Discogs の master/release の URL か ID（任意）
  note text,
  recheck boolean default false,
  checked_at timestamptz,
  created_at timestamptz default now());
create table if not exists wish_prices(
  wish_id uuid references wishes(id) on delete cascade,
  source text,
  price int, item_title text, url text, condition text, shop text, extra text,
  low_ever int,
  checked_at timestamptz default now(),
  primary key (wish_id, source));

alter table wishes      enable row level security;
alter table wish_prices enable row level security;

-- Pi（secret キー）は全部できる
grant select, insert, update, delete on wishes, wish_prices to service_role;
-- 未ログインの人は何もできない
revoke all on wishes, wish_prices from anon;
-- ログインした人だけ: 欲しいものの登録・変更・削除、値段は見るだけ
grant select, insert, update, delete on wishes to authenticated;
grant select on wish_prices to authenticated;
create policy "login wishes"      on wishes      for all    to authenticated using (true) with check (true);
create policy "login read prices" on wish_prices for select to authenticated using (true);
