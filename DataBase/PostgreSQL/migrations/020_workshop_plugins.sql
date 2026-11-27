CREATE TABLE public.workshop_plugins (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
    request_key VARCHAR(128) NOT NULL,
    brief TEXT NOT NULL,
    name VARCHAR(60) NOT NULL,
    manifest JSONB NOT NULL CHECK (jsonb_typeof(manifest) = 'object'),
    enabled BOOLEAN NOT NULL DEFAULT false,
    preview_conversation_id UUID REFERENCES public.conversations(id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (user_id, request_key),
    UNIQUE (user_id, name)
);

REVOKE ALL ON public.workshop_plugins FROM PUBLIC;
DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'agent_app') THEN
        GRANT SELECT, INSERT, DELETE ON public.workshop_plugins TO agent_app;
        GRANT UPDATE (enabled, preview_conversation_id) ON public.workshop_plugins TO agent_app;
    END IF;
END $$;
