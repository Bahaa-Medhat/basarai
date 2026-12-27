-- Generation presets used by the current web and MCP tools. Older migrations
-- declared a smaller/different preset enum, so add any missing values.
alter type public.platform_preset_t add value if not exists 'instagram_reel_cover';
alter type public.platform_preset_t add value if not exists 'facebook_cover';
alter type public.platform_preset_t add value if not exists 'tiktok_video_cover';

create table public.agent_generation_requests (
    id uuid primary key default gen_random_uuid(),
    user_id text not null,
    connection_id uuid not null references public.agent_connections(id) on delete cascade,
    request_id text not null check (char_length(request_id) between 1 and 200),
    fingerprint text not null check (char_length(fingerprint) = 64),
    generation_id uuid not null references public.generations(id) on delete cascade,
    state text not null default 'pending'
        check (state in ('pending', 'dispatched', 'succeeded', 'failed', 'uncertain')),
    usage_date date not null,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),
    dispatched_at timestamptz,
    completed_at timestamptz,
    unique (connection_id, request_id)
);

create index agent_generation_requests_owner
    on public.agent_generation_requests(user_id, connection_id, request_id);
create index agent_generation_requests_generation
    on public.agent_generation_requests(generation_id);

alter table public.agent_generation_requests enable row level security;
revoke all on public.agent_generation_requests from public, anon, authenticated;
grant select, insert, update, delete on public.agent_generation_requests to service_role;

comment on table public.agent_generation_requests is
    'Durable idempotency reservations and Generation association for remote MCP agents';

create or replace function public.reserve_agent_generation(
    p_user_id text,
    p_connection_id uuid,
    p_request_id text,
    p_fingerprint text,
    p_brand_id uuid,
    p_prompt text,
    p_provider text,
    p_model text,
    p_platform_preset text,
    p_width integer,
    p_height integer,
    p_logo_mode text,
    p_now timestamptz
) returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
    v_existing public.agent_generation_requests%rowtype;
    v_generation public.generations%rowtype;
    v_allowance public.agent_allowances%rowtype;
    v_new_request public.agent_generation_requests%rowtype;
    v_new_generation public.generations%rowtype;
    v_today date;
    v_reset timestamptz;
    v_used integer;
    v_remaining integer;
begin
    -- Serializes reservations for one user across all connections, so identical
    -- requests and competing connections share one atomic allowance.
    perform pg_advisory_xact_lock(hashtextextended(p_user_id, 0));

    select * into v_existing
    from public.agent_generation_requests
    where connection_id = p_connection_id and request_id = p_request_id;

    if found then
        if v_existing.user_id <> p_user_id
           or v_existing.fingerprint <> p_fingerprint then
            return jsonb_build_object('status', 'conflict');
        end if;
        if v_existing.state <> 'pending'
           or v_existing.updated_at >= p_now - interval '150 seconds' then
            select * into v_generation
            from public.generations
            where id = v_existing.generation_id;
            return jsonb_build_object(
                'status', 'replay',
                'request', to_jsonb(v_existing),
                'generation', to_jsonb(v_generation)
            );
        end if;
    end if;

    v_today := (p_now at time zone 'UTC')::date;
    v_reset := ((v_today + 1)::timestamp at time zone 'UTC');

    select * into v_allowance
    from public.agent_allowances
    where user_id = p_user_id
    for update;

    if not found then
        return jsonb_build_object(
            'status', 'unconfigured',
            'allowance', jsonb_build_object(
                'daily_limit', null,
                'remaining', 0,
                'reset_at', v_reset
            )
        );
    end if;

    if v_allowance.daily_limit = 0 then
        return jsonb_build_object(
            'status', 'paused',
            'allowance', jsonb_build_object(
                'daily_limit', 0,
                'remaining', 0,
                'reset_at', v_reset
            )
        );
    end if;

    v_used := case
        when v_allowance.usage_date = v_today then v_allowance.used
        else 0
    end;

    -- Credit the old reservation only if it was counted in today's usage.
    if v_existing.usage_date = v_today then
        v_used := greatest(0, v_used - 1);
    end if;

    if v_used >= v_allowance.daily_limit then
        return jsonb_build_object(
            'status', 'exhausted',
            'allowance', jsonb_build_object(
                'daily_limit', v_allowance.daily_limit,
                'remaining', 0,
                'reset_at', v_reset
            )
        );
    end if;

    v_used := v_used + 1;
    v_remaining := greatest(0, v_allowance.daily_limit - v_used);
    update public.agent_allowances
    set usage_date = v_today, used = v_used
    where user_id = p_user_id;

    -- Replace the reservation ID so the interrupted worker cannot dispatch
    -- or release the new attempt if it resumes.
    if v_existing.id is not null then
        delete from public.agent_generation_requests where id = v_existing.id;
        delete from public.generations
        where id = v_existing.generation_id and status = 'pending';
    end if;

    insert into public.generations (
        brand_id, prompt, provider, model, platform_preset, width, height,
        logo_mode, status, created_at, updated_at
    ) values (
        p_brand_id, p_prompt, p_provider::public.provider_t, p_model,
        p_platform_preset::public.platform_preset_t, p_width, p_height,
        p_logo_mode::public.logo_mode_t, 'pending', p_now, p_now
    )
    returning * into v_new_generation;

    insert into public.agent_generation_requests (
        user_id, connection_id, request_id, fingerprint, generation_id,
        state, usage_date, created_at, updated_at
    ) values (
        p_user_id, p_connection_id, p_request_id, p_fingerprint,
        v_new_generation.id, 'pending', v_today, p_now, p_now
    )
    returning * into v_new_request;

    return jsonb_build_object(
        'status', 'reserved',
        'request', to_jsonb(v_new_request),
        'generation', to_jsonb(v_new_generation),
        'allowance', jsonb_build_object(
            'daily_limit', v_allowance.daily_limit,
            'remaining', v_remaining,
            'reset_at', v_reset
        )
    );
end;
$$;

create or replace function public.mark_agent_generation_dispatched(
    p_user_id text,
    p_connection_id uuid,
    p_request_id text,
    p_reservation_id uuid,
    p_now timestamptz
) returns boolean
language plpgsql
security definer
set search_path = public
as $$
declare
    v_request public.agent_generation_requests%rowtype;
begin
    perform pg_advisory_xact_lock(hashtextextended(p_user_id, 0));

    select * into v_request
    from public.agent_generation_requests
    where user_id = p_user_id
      and connection_id = p_connection_id
      and request_id = p_request_id
      and id = p_reservation_id
      and state = 'pending';

    if not found then
        return false;
    end if;

    update public.agent_generation_requests
    set state = 'dispatched', dispatched_at = p_now, updated_at = p_now
    where id = v_request.id;

    update public.generations
    set status = 'processing', updated_at = p_now
    where id = v_request.generation_id and status = 'pending';

    return true;
end;
$$;

create or replace function public.release_agent_generation(
    p_user_id text,
    p_connection_id uuid,
    p_request_id text,
    p_reservation_id uuid
) returns boolean
language plpgsql
security definer
set search_path = public
as $$
declare
    v_request public.agent_generation_requests%rowtype;
begin
    perform pg_advisory_xact_lock(hashtextextended(p_user_id, 0));

    select * into v_request
    from public.agent_generation_requests
    where user_id = p_user_id
      and connection_id = p_connection_id
      and request_id = p_request_id
      and id = p_reservation_id
      and state = 'pending';

    if not found then
        return false;
    end if;

    update public.agent_allowances
    set used = greatest(0, used - 1)
    where user_id = p_user_id
      and usage_date = v_request.usage_date
      and used > 0;

    delete from public.agent_generation_requests where id = v_request.id;
    delete from public.generations
    where id = v_request.generation_id and status = 'pending';

    return true;
end;
$$;

revoke all on function public.reserve_agent_generation(
    text, uuid, text, text, uuid, text, text, text, text, integer, integer, text, timestamptz
) from public, anon, authenticated;
revoke all on function public.mark_agent_generation_dispatched(
    text, uuid, text, uuid, timestamptz
) from public, anon, authenticated;
revoke all on function public.release_agent_generation(
    text, uuid, text, uuid
) from public, anon, authenticated;

grant execute on function public.reserve_agent_generation(
    text, uuid, text, text, uuid, text, text, text, text, integer, integer, text, timestamptz
) to service_role;
grant execute on function public.mark_agent_generation_dispatched(
    text, uuid, text, uuid, timestamptz
) to service_role;
grant execute on function public.release_agent_generation(
    text, uuid, text, uuid
) to service_role;
