-- catalog-wide grants. Local default privileges still grant ALL
-- to anon/authenticated on new objects, so this catches any future
-- migration that forgets to revoke.
begin;
create extension if not exists pgtap with schema extensions;
select plan(7);

create temporary table _rels on commit drop as
  select c.oid, n.nspname || '.' || c.relname as name
    from pg_class c join pg_namespace n on n.oid = c.relnamespace
   where n.nspname in ('public', 'private') and c.relkind in ('r', 'p', 'v', 'm', 'f');

create temporary table _privs on commit drop as
  select unnest(array['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER']) as priv;

select is_empty(
  $$select r.name || ' ' || p.priv from _rels r cross join _privs p
     where has_table_privilege('anon', r.oid, p.priv)$$,
  'anon has no privilege on any table or view in public/private');

select is_empty(
  $$select r.name || ' ' || p.priv from _rels r cross join _privs p
     where p.priv <> 'SELECT' and has_table_privilege('authenticated', r.oid, p.priv)$$,
  'authenticated has nothing but SELECT on tables and views in public/private');

select is_empty(
  $$select n.nspname || '.' || c.relname || ' ' || p.priv
      from pg_class c join pg_namespace n on n.oid = c.relnamespace
      cross join (values ('USAGE'), ('SELECT'), ('UPDATE')) p(priv)
     where n.nspname in ('public', 'private') and c.relkind = 'S'
       and (has_sequence_privilege('anon', c.oid, p.priv)
            or has_sequence_privilege('authenticated', c.oid, p.priv))$$,
  'anon and authenticated have no privilege on any sequence in public/private');

select is_empty(
  $$select p.oid::regprocedure::text from pg_proc p join pg_namespace n on n.oid = p.pronamespace
     where n.nspname in ('public', 'private') and has_function_privilege('anon', p.oid, 'EXECUTE')$$,
  'anon can execute no function in public/private');

select is_empty(
  $$select p.oid::regprocedure::text from pg_proc p join pg_namespace n on n.oid = p.pronamespace
     where n.nspname in ('public', 'private')
       and p.oid <> 'private.is_owner()'::regprocedure
       and has_function_privilege('authenticated', p.oid, 'EXECUTE')$$,
  'authenticated can execute no function in public/private except private.is_owner()');

select ok(not has_schema_privilege('anon', 'private', 'USAGE'), 'anon has no usage on schema private');
select ok(not has_schema_privilege('authenticated', 'private', 'CREATE'), 'authenticated cannot create in schema private');

select * from finish();
rollback;
