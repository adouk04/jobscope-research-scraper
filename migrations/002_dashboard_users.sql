-- Dashboard logins shared by the hosted and local dashboards.
-- The dashboard and scripts/create_dashboard_user.py create this table
-- automatically on first write; running it by hand is optional.

CREATE TABLE IF NOT EXISTS public.dashboard_users (
    username TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT 'viewer' CHECK (role IN ('viewer', 'admin')),
    password_hash TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Keep password hashes away from Supabase's public REST API. The dashboard
-- connects directly as the postgres role and is unaffected.
ALTER TABLE public.dashboard_users ENABLE ROW LEVEL SECURITY;
