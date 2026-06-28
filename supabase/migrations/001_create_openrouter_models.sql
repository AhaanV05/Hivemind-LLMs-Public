-- Supabase migration: Create openrouter_models table
-- Run this in Supabase SQL Editor or via migration

create table if not exists public.openrouter_models (
  model_id       text primary key,
  name           text not null,
  provider       text not null,
  context_length integer not null default 100000,
  max_completion_tokens integer,
  input_modalities  text[] not null default '{text}',
  output_modalities text[] not null default '{text}',
  tokenizer      text,
  pricing_prompt text,
  pricing_completion text,
  description    text default '',
  knowledge_cutoff text,
  expiration_date  text,
  supported_parameters text[] not null default '{}',
  is_deprecated  boolean not null default false,
  created_at_openrouter bigint,
  last_synced_at timestamptz not null default now(),
  created_at     timestamptz not null default now()
);

-- Enable trigram extension for fuzzy search (must be before the trgm index)
create extension if not exists pg_trgm;

-- Indexes for common queries
create index if not exists idx_models_provider on public.openrouter_models (provider);
create index if not exists idx_models_deprecated on public.openrouter_models (is_deprecated);
create index if not exists idx_models_output on public.openrouter_models using gin (output_modalities);
create index if not exists idx_models_name_search on public.openrouter_models using gin (name gin_trgm_ops);

-- RLS: models table is read-only for authenticated users, write via service key
alter table public.openrouter_models enable row level security;

-- Everyone can read models (including anon for the model picker)
create policy "Models are publicly readable"
  on public.openrouter_models for select
  using (true);

-- Only service role can insert/update (sync from backend)
-- (No INSERT/UPDATE policy for anon/authenticated = they can't write)
