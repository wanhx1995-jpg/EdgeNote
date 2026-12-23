-- 在 Supabase 项目的 SQL Editor 中执行以下语句，创建便签表并启用账号数据隔离
create table if not exists public.notes (
  id text primary key,
  user_id uuid not null references auth.users(id) on delete cascade,
  title text default '',
  content_html text default '',
  updated_at double precision not null,
  is_deleted boolean default false
);

alter table public.notes enable row level security;

drop policy if exists "users_own_notes" on public.notes;
create policy "users_own_notes"
on public.notes
for all
using (auth.uid() = user_id)
with check (auth.uid() = user_id);
