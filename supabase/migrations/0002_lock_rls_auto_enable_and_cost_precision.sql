-- 0002_lock_rls_auto_enable_and_cost_precision.sql  (ticket #1, review fix round 1)
--
-- 1. public.rls_auto_enable() is the event-trigger function the hosted
--    project created for "auto RLS ON". It is SECURITY DEFINER with the
--    default ACL, so anon and authenticated could call it via
--    /rest/v1/rpc (security advisor WARN). Event triggers fire without an
--    EXECUTE check, so revoking it leaves auto RLS working. The local stack
--    has no such function, hence the guard.
-- 2. cost_usd numeric(14,6) rounds each turn to $0.000001 and the error
--    accumulates in totals (a 50-token Haiku 5.5 cache read is
--    $0.0000005). Widen to numeric(18,10) and forbid negatives. Tables are
--    empty when this ships.
--
-- Re-runnable.

do $$
begin
  if to_regprocedure('public.rls_auto_enable()') is not null then
    revoke execute on function public.rls_auto_enable() from public, anon, authenticated;
  end if;
end
$$;

alter table public.chats alter column cost_usd type numeric(18, 10);
alter table public.chats drop constraint if exists chats_cost_usd_check;
alter table public.chats add constraint chats_cost_usd_check check (cost_usd >= 0);

alter table public.turns alter column cost_usd type numeric(18, 10);
alter table public.turns drop constraint if exists turns_cost_usd_check;
alter table public.turns add constraint turns_cost_usd_check check (cost_usd >= 0);
