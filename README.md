# HiveMind — Multi-LLM Orchestration Framework

> *Also known as "Übermensch of LLMs."*

HiveMind is a full-stack web app that makes **several large language models work together as a team** on a single prompt — instead of relying on one model alone. A lightweight "router" model reads your request, breaks it into subtasks, hands each subtask to the model best suited for it, lets the models build on a shared scratchpad, and finally merges everything into one coherent answer. It ships with a ChatGPT-style streaming chat UI.

Every model is reached through **one OpenRouter API key**, so you can mix GPT, Claude, Gemini, Grok, Llama, and hundreds of other models without managing a key per provider.

---

## What it does (in plain terms)

When you send a message, HiveMind doesn't just forward it to one model. It runs one of two orchestration strategies:

### 🧠 Normal Mode — Router + Parallel Experts + Synthesis
1. **Route.** A small, fast router LLM analyses your prompt and splits it into up to **5 subtasks**, assigning each to one of your selected models with its own word budget.
2. **Execute in parallel rounds.** All pending subtasks run **at the same time**. Every model sees a shared **WorldState** — a live "team scratchpad" showing what every other model has produced so far — so they build on each other instead of duplicating work. Each model's context is split **50/50** between the shared WorldState and its own task.
3. **Self-correct.** After each round, the router model audits the outputs for coherence and **re-queues any model that went off-track**, with feedback.
4. **Synthesize.** One model merges all the expert outputs into a single, de-duplicated final answer — streamed to you token by token.

### 👩‍💻 Code Mode — Dialectical Critique Loop
For coding tasks, one model becomes the **Coder** and the rest become **Critics**:
```
Coder writes code
   → Critics review in parallel → each votes ACCEPT or REVISE (with issues)
       → Coder revises against all feedback
           → repeat until: everyone ACCEPTs (consensus),
                           the code stops changing (converged),
                           the same issues keep recurring (stuck),
                           or a 10-iteration safety ceiling is hit.
```
You get the final code **plus the full debate log** — every critique, every revision.

---

## Key features

- **Two orchestration modes** — Normal (router + parallel experts) and Code (critique loop).
- **Pick your team** — choose 1–5 models per chat; the router decomposes and assigns work among them.
- **Live streaming** — watch each model write in real time, see the routing plan, the synthesis, and the critique rounds via Server-Sent Events.
- **Full provenance** — every answer ships with its routing plan, per-model contributions, shared-context snapshots, debate logs, and timing metrics. Nothing is a black box.
- **Multimodal** — attach images to prompts; supported models receive them.
- **File editing** — attach a text file and ask for changes; models return the complete edited file as a labelled code block, rendered as an artifact.
- **Image generation** — image-capable models can return generated images inline.
- **Projects** — group and organize chats.
- **Word-budget control** — a slider caps total output length (with a live token/cost estimate), and the router distributes that budget across subtasks.
- **Auth** — email/password and Google sign-in via Supabase (optional; falls back to a local dev user when not configured).
- **Resilient model I/O** — rotates across multiple API keys with per-key cooldown on rate limits, exponential-backoff retries, and graceful fallbacks throughout.

---

## Architecture

```
                    ┌────────────────────────────────┐
                    │   Browser SPA (vanilla JS)      │
                    │   marked.js · DOMPurify ·        │
                    │   @supabase/supabase-js          │
                    └────────────────┬─────────────────┘
                         HTTPS · SSE · Bearer JWT
                                     ▼
         ┌───────────────────────────────────────────────────┐
         │              FastAPI backend (api/)               │
         │  REST CRUD · /stream (SSE) · static serving       │
         │  Supabase-JWT auth dependency                     │
         └──────┬───────────────────────────────┬────────────┘
                │                                │
                ▼                                ▼
       ┌─────────────────┐          ┌──────────────────────────────┐
       │  MongoDB Atlas  │          │     Orchestrator engine      │
       │  projects/chats │          │  Router → parallel rounds +  │
       │  /messages      │          │  shared WorldState →         │
       └─────────────────┘          │  coherence audit → synth     │
                                     │  (or) Code-mode critique loop│
       ┌─────────────────┐          └───────────────┬──────────────┘
       │  Supabase       │◄── weekly sync ──┐        ▼
       │  model catalog  │                  │  ┌──────────────────┐
       │  + Auth (JWT)   │                  └──│ OpenRouterAdapter │
       └─────────────────┘                     │ key rotation,    │
                                               │ retry, streaming  │
                                               └────────┬──────────┘
                                                        ▼ HTTPS
                                          openrouter.ai/api/v1
                                   (GPT-4o · Claude · Gemini · Grok · …)
```

**Style:** a modular monolith — a single FastAPI process serves the API, the SSE stream, and the frontend. The "agents" are remote LLMs over HTTP. Persistence is split between **MongoDB Atlas** (chats/projects/messages) and **Supabase Postgres** (the OpenRouter model catalog, synced weekly, plus Auth).

---

## Tech stack

| Layer | Technology |
|-------|-----------|
| Backend | Python 3.11, FastAPI, Uvicorn, `httpx` (async), Pydantic |
| Persistence | MongoDB Atlas (via `motor`), Supabase Postgres (via PostgREST) |
| Auth | Supabase Auth (JWT validated against `/auth/v1/user`) |
| Model gateway | OpenRouter (`/chat/completions`, `/models`) |
| Frontend | Vanilla HTML/CSS/JS, `marked` (markdown), `DOMPurify` (sanitize), `@supabase/supabase-js` |
| Realtime | Server-Sent Events (SSE) |
| Deploy | Docker, docker-compose |

---

## Getting started

### 1. Prerequisites
- Python 3.11+
- An [OpenRouter](https://openrouter.ai/) API key (required)
- A MongoDB connection string (required for persistence — e.g. a free [MongoDB Atlas](https://www.mongodb.com/atlas) cluster)
- A [Supabase](https://supabase.com/) project (optional — enables auth and the model catalog; without it the app runs as a single local dev user)

### 2. Install
```bash
git clone <your-repo-url>
cd hivemind-llms

python -m venv venv
source venv/bin/activate        # macOS/Linux
venv\Scripts\activate           # Windows

pip install -r requirements.txt
```

### 3. Configure
Copy the template and fill in your own values:
```bash
cp .env.example .env
```
At minimum set `OPENROUTER_API_KEY` and `MONGODB_URI`. See [Configuration](#configuration) below for the full list.

### 4. (Optional) Set up Supabase
If you want auth + the synced model catalog, create a Supabase project and run the migration in [`supabase/migrations/001_create_openrouter_models.sql`](supabase/migrations/001_create_openrouter_models.sql) in the Supabase SQL editor, then fill in the `SUPABASE_*` variables in `.env`.

### 5. Run
```bash
uvicorn api.main:app --reload --port 8000
```
Open **http://localhost:8000**.

### Docker
```bash
docker-compose up --build
```
App at **http://localhost:8000** (reads your `.env` via `env_file`).

---

## Configuration

All configuration is via environment variables (see [`.env.example`](.env.example)):

| Variable | Required | Default | Purpose |
|----------|----------|---------|---------|
| `OPENROUTER_API_KEY` | ✅ | — | Primary OpenRouter key |
| `OPENROUTER_API_KEYS` | optional | — | Comma-separated keys for round-robin rotation |
| `MONGODB_URI` | ✅ | — | MongoDB connection string |
| `MONGODB_DB` | optional | `hivemind` | Database name |
| `ROUTER_MODEL` | optional | `google/gemma-4-31b-it` | Lightweight model used for routing & coherence audits |
| `MODEL_TIMEOUT` | optional | `60` | Per-model call timeout (seconds) |
| `MAX_ROUNDS` | optional | `4` | Max parallel execution rounds (Normal mode) |
| `MAX_CRITIQUE_ITERATIONS` | optional | `10` | Safety ceiling for the Code-mode loop |
| `MODEL_SYNC_INTERVAL` | optional | `604800` | Catalog re-sync interval, seconds (7 days) |
| `SUPABASE_URL` | optional | — | Enables auth + model catalog |
| `SUPABASE_ANON_KEY` | optional | — | Public anon key (safe to expose to the browser) |
| `SUPABASE_SERVICE_ROLE_KEY` | optional | — | **Server-only.** Used for catalog sync; never expose |

> ⚠️ **Never commit your `.env`.** It is gitignored. The `SUPABASE_SERVICE_ROLE_KEY` bypasses Row-Level Security — keep it server-side only.

---

## Project structure

```
api/
  main.py            FastAPI app: REST CRUD, SSE /stream, static serving
  database.py        MongoDB (motor) persistence — projects/chats/messages
  auth.py            Supabase JWT validation dependency
orchestrator/
  orchestrator.py    Engine: Normal + Code modes, streaming + blocking
  critique.py        Dialectical critique loop (Code mode)
  context_manager.py Shared WorldState + 50/50 token-budget packer
router/
  llm_router.py      LLM-based prompt decomposition + model assignment
adapter/
  openrouter_adapter.py  Unified model adapter: text/image, key rotation, SSE
models/
  registry.py        Model catalog API + sync orchestration
  supabase_models.py Supabase CRUD + OpenRouter catalog sync (ETL)
supabase/migrations/ Postgres schema for the model catalog (with RLS)
frontend/            Vanilla HTML/CSS/JS chat UI (SSE consumer, artifacts)
```

---

## API overview

| Method | Path | Purpose |
|--------|------|---------|
| `GET` | `/` | Serve the chat UI |
| `GET` | `/api/config` | Public client config (Supabase URL + anon key) |
| `GET` | `/api/models` · `/api/models/search?q=` | List / search available models |
| `POST` | `/api/models/sync` | Force a catalog re-sync (auth) |
| `GET/POST/PUT/DELETE` | `/api/projects/*` | Project CRUD |
| `GET/POST/PUT/DELETE` | `/api/chats/*` | Chat CRUD |
| `POST` | `/api/chats/{id}/message` | Send a message (blocking) |
| `POST` | `/api/chats/{id}/stream` | Send a message (live SSE stream) |
| `GET` | `/api/health` | Health check |

---

## Notes & limitations

- This started as a student project (Manipal University Jaipur, PBL-II). A few folders — `bench/`, `chunker/`, `fusion/`, `verifier/`, and the standalone `adapter/anthropic_adapter.py` / `adapter/openai_adapter.py` — are **experimental / not wired into the live app**; they're kept for reference.
- The `verifier/sandbox_runner.py` Docker code-execution helper is a stub and is **not** invoked by the running system. Don't run untrusted code without proper isolation.
- There's no automated test suite yet (`pytest` is listed but no tests ship).

---

## License

[MIT](LICENSE) © 2026 Ahaan Verma, Aditya Narayan Ray, Taanish Chauhan
