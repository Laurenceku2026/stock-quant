-- 市场主线总结（ECS 富途/东财引擎写入，Streamlit App 只读）
create table if not exists public.live_mainline (
  id integer primary key default 1,
  date text,
  summary text not null default '',
  verdict text not null default '',
  sentiment jsonb not null default '{}'::jsonb,
  mainline jsonb,
  hot_sectors jsonb not null default '[]'::jsonb,
  top10_leaders jsonb not null default '[]'::jsonb,
  amount_top10 jsonb not null default '[]'::jsonb,
  pct_top10 jsonb not null default '[]'::jsonb,
  news jsonb not null default '[]'::jsonb,
  zt_map jsonb not null default '{}'::jsonb,
  updated_at timestamptz not null default now()
);
alter table public.live_mainline enable row level security;
drop policy if exists live_mainline_read_all on public.live_mainline;
create policy live_mainline_read_all on public.live_mainline
  for select to anon, authenticated using (true);

-- 微信推送去重日志（ECS 准时推送 + GitHub Actions 兜底共用，避免重复）
create table if not exists public.wechat_push_log (
  user_id text not null,
  push_date text not null,
  slot text not null,
  status text not null default 'ok',
  sent_at timestamptz not null default now(),
  primary key (user_id, push_date, slot)
);
alter table public.wechat_push_log enable row level security;
