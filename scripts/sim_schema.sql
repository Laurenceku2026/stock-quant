-- 实时模拟盘（ECS 常驻自动买卖）Supabase 建表脚本
-- 在 Supabase 控制台 → SQL Editor → New query 一次粘贴执行即可
-- service_role key 自动绕过 RLS，供 ECS 常驻引擎读写；前端用户仅能读写本人数据

create table if not exists public.sim_accounts (
  user_id text primary key,
  start_cash double precision not null default 50000,
  cash double precision not null default 50000,
  enabled boolean not null default false,
  params jsonb not null default '{}'::jsonb,
  last_scan_at timestamptz,
  updated_at timestamptz not null default now()
);

create table if not exists public.sim_positions (
  user_id text not null,
  ts_code text not null,
  name text not null default '',
  shares integer not null,
  buy_price double precision not null,
  buy_fee double precision not null default 0,
  buy_date text not null,
  source text not null default '',
  primary key (user_id, ts_code)
);

create table if not exists public.sim_trades (
  id bigserial primary key,
  user_id text not null,
  sell_date text not null,
  buy_date text not null,
  ts_code text not null,
  name text not null default '',
  shares integer not null,
  buy_price double precision not null,
  sell_price double precision not null,
  pnl double precision not null,
  pnl_pct double precision not null,
  hold_days integer not null default 0,
  reason text not null default '',
  created_at timestamptz not null default now()
);

create table if not exists public.sim_equity (
  user_id text not null,
  trade_date text not null,
  equity double precision not null,
  cash double precision not null,
  positions integer not null default 0,
  primary key (user_id, trade_date)
);

-- RLS：仅本人可读写
alter table public.sim_accounts enable row level security;
alter table public.sim_positions enable row level security;
alter table public.sim_trades enable row level security;
alter table public.sim_equity enable row level security;

do $$
declare
  tbl text;
begin
  foreach tbl in array array['sim_accounts','sim_positions','sim_trades','sim_equity'] loop
    execute format('drop policy if exists %I on public.%I', tbl || '_select_own', tbl);
    execute format('create policy %I on public.%I for select to authenticated using (auth.uid()::text = user_id)', tbl || '_select_own', tbl);
    execute format('drop policy if exists %I on public.%I', tbl || '_insert_own', tbl);
    execute format('create policy %I on public.%I for insert to authenticated with check (auth.uid()::text = user_id)', tbl || '_insert_own', tbl);
    execute format('drop policy if exists %I on public.%I', tbl || '_update_own', tbl);
    execute format('create policy %I on public.%I for update to authenticated using (auth.uid()::text = user_id) with check (auth.uid()::text = user_id)', tbl || '_update_own', tbl);
    execute format('drop policy if exists %I on public.%I', tbl || '_delete_own', tbl);
    execute format('create policy %I on public.%I for delete to authenticated using (auth.uid()::text = user_id)', tbl || '_delete_own', tbl);
  end loop;
end $$;
