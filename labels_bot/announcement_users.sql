-- Safe, additive migration for announcement recipients. Does not edit orders or tickets.
begin;

create table if not exists public.label_announcement_users (
    telegram_user_id bigint primary key check (telegram_user_id > 0),
    announcements_enabled boolean not null default true,
    created_at timestamptz not null default now()
);
alter table public.label_announcement_users enable row level security;
revoke all on table public.label_announcement_users from anon, authenticated;
grant select, insert, update on table public.label_announcement_users to service_role;

-- Recover existing users without overwriting their announcement preferences.
insert into public.label_announcement_users (telegram_user_id)
select telegram_user_id
from (
    select telegram_user_id from public.label_orders
    union
    select telegram_user_id from public.label_tickets
) as existing_users
where telegram_user_id > 0
on conflict (telegram_user_id) do nothing;

commit;
