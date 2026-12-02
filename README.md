# CivicFix AI – Smart City Complaint Resolution (CSB312 CA-4)

Citizens report potholes, garbage, water leakage, streetlight and drainage problems by **text, photo or voice**.
An AI workflow extracts validated structured data, verifies it with independent models, detects duplicates,
prioritises, and routes to the right department – with deterministic backend rules protecting every action.

## Run locally
```bash
cd civicfix
pip install -r requirements.txt
cp .env.example .env          # optional: add API keys
python -m uvicorn app.main:app --port 8765
# open http://127.0.0.1:8765
```
Demo accounts: `citizen@civicfix.local / Citizen@123`, `roads@civicfix.local / Officer@123`
(also `solid@`, `water@`, `electrical@`, `drainage@`, `general@`), `admin@civicfix.local / Admin@123`.
Disable seeding in production with `CIVICFIX_SEED_DEMO=0`.

## AI modes (important)
| Mode | When | Models |
|---|---|---|
| `live` | any of `GEMINI_API_KEY`, `GROQ_API_KEY`, `OLLAMA_URL` set | Gemini Flash + Flash-Lite (Google, free tier), gpt-oss 120B + 20B (Groq, free tier, open-weight), optional Ollama |
| `sim` | no keys (default) / `CIVICFIX_MODE=sim` | three **rule-based offline stand-ins** (`sim-strong`, `sim-balanced`, `sim-local`), NOT real LLMs |

The sim models read the same prompts and return JSON, so the whole pipeline (gateway, schema validation, verification,
rules, budgets) runs identically; they let the project be demoed and tested without keys. **The live provider
adapters (`app/llm/providers.py`) have not been exercised against real APIs in this build** – test with your keys
before the demo. Live models are free-tier (price $0, but rate-limited: 429s are handled by retry/fallback), so
the dollar budget only shows effect in sim mode, whose stand-ins carry notional prices. Free-tier model names change; override them via env.
Groq models are text-only here, so photos are analysed by Gemini.
Images: with a vision-capable live model the photo is analysed; in sim mode only the caption/filename is interpreted.
Voice: browser Web Speech API supplies a transcript (Chrome); WAV upload uses SpeechRecognition if reachable.

## Evaluate
```bash
python -m app.evaluation        # runs the 10 mandatory tasks (+1 bonus) in a temp DB, writes docs/EVALUATION_RESULTS.md
python -m pytest tests -q
```
Admin UI → "Run evaluation" does the same on the deployed instance.
Admin can also inject faults (timeouts, malformed JSON, hallucination, forced naive model) from the Report tab.

## Architecture
```
Browser (static HTML/JS) ──► FastAPI (auth, validation, orchestration) ──► SQLite
                                   │
   preprocess ► route ► prompt ► LLM gateway ► JSON-schema validate ► verify (2nd/3rd model)
   ► grounding checks ► duplicates (TF-IDF) ► business rules ► DB transaction ► audit ► response
                                   │
   gateway: retries/backoff, circuit breaker, fallback chain, budget guard, token/cost ledger
```
| Spec phase | Where |
|---|---|
| Full-stack, auth, CRUD | `main.py`, `auth.py`, `db.py`, `actions.py`, `static/` |
| LLM gateway, ≥3 models, params, retries | `llm/gateway.py`, `llm/providers.py`, `llm/registry.py` |
| Model selection + fallback + recorded reason | `llm/router.py` (stage `model_selection`) |
| Prompt layers, few-shot, versions, untrusted separation | `prompts.py`, `security.py` |
| JSON schemas, bounded retries | `schemas.py`, `llm/structured.py` |
| Orchestration (sequential/parallel/conditional) | `pipeline.py` |
| Multi-model verification | `pipeline._verify` (compare structured fields → tie-break → human review) |
| Business rules / authorization | `rules.py`, `actions.py`, `auth.py` |
| Cost, budgets, caching, chunking | `budget.py`, `tokens.py`, `pipeline._reduce_long_text`, `llm_cache` table |
| Audit & observability | `audit_log`, `workflow_stages`, `llm_calls` tables; Admin tab |
| 10 evaluation tasks | `evaluation.py` |

## Deployment (ByteXL Nimbus)
I could not access the Nimbus platform from here, so **deployment is not done**. A `Dockerfile` is included
(`uvicorn app.main:app --host 0.0.0.0 --port $PORT`, data volume at `/data`). On Nimbus: create the project, set the
env vars from `.env.example` as backend secrets (never in the frontend), mount persistent storage for `/data`
(SQLite), deploy, then open the URL, run Admin → Run evaluation, and capture screenshots for the report.

## Known limitations
- Sim models are not real LLMs; live adapters untested here. Contradiction/location detection is regex-based
  (conservative: may ask an unneeded clarification). English only. SQLite = single instance.
- Token counts are estimates (chars/4) unless the provider reports usage.
- Project-title approval (required by the brief) must be obtained by you from your instructor.
