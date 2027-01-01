--liquibase formatted sql

--changeset itera:001-review-history dbms:postgresql
CREATE TABLE public.itera_review_run (
    review_id uuid NOT NULL,
    version integer NOT NULL CHECK (version > 0),
    created_at timestamp with time zone NOT NULL,
    payload jsonb NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
    PRIMARY KEY (review_id, version)
);

CREATE TABLE public.itera_review_event (
    review_id uuid NOT NULL,
    version integer NOT NULL,
    sequence integer NOT NULL CHECK (sequence > 0),
    action text NOT NULL,
    actor text NOT NULL,
    created_at timestamp with time zone NOT NULL,
    PRIMARY KEY (review_id, version, sequence),
    FOREIGN KEY (review_id, version) REFERENCES public.itera_review_run (review_id, version)
);

GRANT SELECT, INSERT ON public.itera_review_run, public.itera_review_event TO itera_app;

--changeset itera:002-review-authorization dbms:postgresql
CREATE TABLE public.itera_review_authorization (
    review_id uuid NOT NULL,
    version integer NOT NULL,
    authorization_id uuid NOT NULL UNIQUE,
    claims jsonb NOT NULL CHECK (jsonb_typeof(claims) = 'object'),
    PRIMARY KEY (review_id, version),
    FOREIGN KEY (review_id, version) REFERENCES public.itera_review_run (review_id, version)
);

CREATE TABLE public.itera_fixture_execution (
    authorization_id uuid PRIMARY KEY REFERENCES public.itera_review_authorization (authorization_id),
    completed_at timestamp with time zone NOT NULL,
    snapshot jsonb NOT NULL CHECK (jsonb_typeof(snapshot) = 'object')
);

GRANT SELECT, INSERT ON public.itera_review_authorization, public.itera_fixture_execution TO itera_app;

--changeset itera:003-jira-dispatch dbms:postgresql
CREATE TABLE public.itera_jira_dispatch (
    review_id uuid NOT NULL,
    version integer NOT NULL,
    site text NOT NULL,
    issue_key text NOT NULL,
    PRIMARY KEY (review_id, version),
    FOREIGN KEY (review_id, version) REFERENCES public.itera_review_authorization (review_id, version)
);

CREATE INDEX itera_jira_dispatch_target ON public.itera_jira_dispatch (site, issue_key);
GRANT SELECT, INSERT ON public.itera_jira_dispatch TO itera_app;
