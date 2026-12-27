-- 富途实时热点板块 TOP15 + 实时龙头股（ECS 引擎写入，App 只读展示/融合选股）
-- 在 Supabase 控制台 → SQL Editor → New query 一次粘贴执行即可
-- service_role 自动绕过 RLS 写入；前端用户（含游客）只读公开榜单

create table if not exists public.live_hot_sectors (
  rank_no integer primary key,
  plate_code text not null,
  sector_name text not null,
  kind text not null default '概念',
  pct_change double precision not null default 0,
  turnover double precision not null default 0,
  turnover_rate double precision not null default 0,
  leader_code text not null default '',
  leader_name text not null default '',
  leader_pct double precision not null default 0,
  leader_price double precision not null default 0,
  top_members jsonb not null default '[]'::jsonb,
  source text not null default 'futu_opend',
  updated_at timestamptz not null default now()
);

alter table public.live_hot_sectors enable row level security;

drop policy if exists live_hot_sectors_read_all on public.live_hot_sectors;
create policy live_hot_sectors_read_all on public.live_hot_sectors
  for select to anon, authenticated using (true);
