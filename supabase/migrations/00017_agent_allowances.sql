create table public.agent_allowances (
    user_id text primary key,
    daily_limit integer not null check (daily_limit >= 0),
    usage_date date not null default (now() at time zone 'UTC')::date,
    used integer not null default 0 check (used >= 0)
);

alter table public.agent_allowances enable row level security;
revoke all on public.agent_allowances from public, anon, authenticated;
grant select, insert, update on public.agent_allowances to service_role;
