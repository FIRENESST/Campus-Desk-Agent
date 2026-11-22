ALTER TABLE public.users
    ADD COLUMN is_demo BOOLEAN NOT NULL DEFAULT FALSE,
    ADD CONSTRAINT users_demo_identity_check CHECK (
        NOT is_demo OR (
            role = 'student' AND academic_title IS NULL AND password_hash IS NULL
            AND verified_at IS NULL AND email LIKE '%@demo.campus.invalid'
        )
    );

ALTER TABLE public.auth_sessions
    DROP CONSTRAINT auth_sessions_auth_method_check,
    ADD CONSTRAINT auth_sessions_auth_method_check CHECK (auth_method IN ('password', 'campus_sso', 'demo'));

DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'agent_app') THEN
        GRANT INSERT (is_demo) ON public.users TO agent_app;
    END IF;
END $$;
