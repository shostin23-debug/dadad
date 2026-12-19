-- Delivery reports: additive upgrade; never writes to label_orders or label_tickets.
begin;
alter table public.label_announcement_users
    add column if not exists telegram_username text,
    add column if not exists display_name text;

with past_users as (
    select telegram_user_id, telegram_username, customer_name, created_at
    from public.label_orders
    union all
    select telegram_user_id, telegram_username, customer_name, created_at
    from public.label_tickets
),
latest as (
    select distinct on (telegram_user_id)
        telegram_user_id, nullif(trim(telegram_username), '') as username,
        nullif(trim(customer_name), '') as display_name
    from past_users
    order by telegram_user_id, created_at desc
)
update public.label_announcement_users as u
set telegram_username = coalesce(u.telegram_username, latest.username),
    display_name = coalesce(u.display_name, latest.display_name)
from latest
where u.telegram_user_id = latest.telegram_user_id
  and (u.telegram_username is null or u.display_name is null);

create table if not exists public.label_announcement_reports (
    id text primary key,
    results jsonb not null default '[]'::jsonb,
    complete boolean not null default true,
    created_at timestamptz not null default now()
);

alter table public.label_announcement_reports enable row level security;
revoke all on public.label_announcement_reports from anon, authenticated;
grant select, insert, update on public.label_announcement_reports to service_role;
commit;
