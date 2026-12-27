-- Run once per cluster as a superuser. Set real passwords outside development.
do $$ begin
  perform pg_advisory_xact_lock(724001);  -- parallel test workers share one cluster
  if not exists (select from pg_roles where rolname = 'omniqa_app') then
    create role omniqa_app login password 'omniqa_app' nosuperuser nobypassrls;
  end if;
  if not exists (select from pg_roles where rolname = 'omniqa_system') then
    create role omniqa_system login password 'omniqa_system' nosuperuser bypassrls;
  end if;
end $$;
