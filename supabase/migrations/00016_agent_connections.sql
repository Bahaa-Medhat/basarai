create table public.agent_connections (
    id uuid primary key default gen_random_uuid(),
    user_id text not null,
    client_name text not null,
    scopes text[] not null check (cardinality(scopes) > 0 and scopes <@ array['read','modify','generate']),
    revoked_at timestamptz,
    created_at timestamptz not null default now()
);
create index agent_connections_owner on public.agent_connections(user_id, created_at desc);
alter table public.agent_connections enable row level security;
revoke all on public.agent_connections from public, anon, authenticated;
grant select, insert, update on public.agent_connections to service_role;
