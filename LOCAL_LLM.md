# Local LLM routing (Ollama)

Each LLM task in NEXUS can run on **OpenAI** or on the local **Ollama** model
`nexus-it` (the fine-tuned Llama-3.2-3B). The default is OpenAI for every
task, so nothing changes until you switch a task in `.env`.

| Task | Setting | Used by |
|---|---|---|
| `answer` | `LLM_PROVIDER_ANSWER` | AI Knowledge Query answers |
| `web_check` | `LLM_PROVIDER_WEB_CHECK` | Yes/no "is this an IT question" check before a web search |
| `triage` | `LLM_PROVIDER_TRIAGE` | Triage Agent |
| `diagnosis` | `LLM_PROVIDER_DIAGNOSIS` | Diagnosis Agent |
| `security` | `LLM_PROVIDER_SECURITY` | Security Agent |
| `runbook` | `LLM_PROVIDER_RUNBOOK` | Knowledge Agent's runbook writer |

An empty task setting uses `LLM_PROVIDER` (default `openai`).
`LLM_PROVIDER=ollama` is **local mode**: every task goes to Ollama unless its
own setting says `openai`.

If an Ollama call fails or takes longer than `OLLAMA_TIMEOUT_SECONDS` (120),
it is sent to OpenAI instead (`LLM_FALLBACK_TO_OPENAI=true`, needs
`OPENAI_API_KEY`). A slow or stopped local model never blocks a ticket.
Agents ask Ollama for JSON output, which helps a small model return valid JSON.

The code is in `rag/llm.py`; the settings are in `rag/config.py`.

## Try it: Triage on the local model

1. Check that the model is in the Ollama container (Command Prompt, project folder):
   ```
   docker compose exec ollama ollama list
   ```
   `nexus-it` should be listed. If not, see `fine_tuning/deploy_ollama.sh`.
2. Add to `.env`:
   ```
   LLM_PROVIDER_TRIAGE=ollama
   ```
3. Restart the services that call the LLM:
   ```
   docker compose up -d --force-recreate api celery-worker
   ```
4. Create a ticket, then check that triage reached Ollama:
   ```
   docker compose logs ollama --since 15m | findstr "api/chat"
   ```
   A line like `[GIN] ... | 200 | 13.7s | ... | POST "/api/chat"` means the
   local model answered (Docker log times are UTC). No line, a status other
   than 200, or a time of 2 minutes or more means OpenAI answered instead.
   In LangSmith the triage step shows `ChatOllama` with model `nexus-it`, or
   `ChatOpenAI` after a failed Ollama call.
5. Compare the two models on the same 28 labelled test tickets
   (`evals/data/triage_cases.json`, with the priority rubric used to label them).
   The `evals` folder isn't part of the running containers, so start a temporary
   `api` container with it added. It has every package installed and reaches
   Ollama and the database by their Docker names:
   ```
   docker compose run --rm -v "%cd%\evals:/evals" api python -m evals.agent_evals
   ```
   `run --rm` removes the container when the eval finishes; the running app is
   not touched. On Ollama the 28 tickets take a few minutes.

   Run it once with `LLM_PROVIDER_TRIAGE=ollama` in `.env`, then change the line
   to `# LLM_PROVIDER_TRIAGE=ollama` (OpenAI) and run it again. `run` reads
   `.env` each time, so no restart is needed between the two runs.

   Each run ends with a summary table. After the second run it shows both
   providers: tickets with both fields right, category and priority accuracy,
   priority right when triage had to raise, lower or keep the user's priority,
   and the average seconds per ticket. Each provider's last run is kept in
   `evals\results\agent_results_triage_ollama.json` and `..._openai.json`.
   The run ends with "below 70% threshold" and a Docker tip about a compose
   error when accuracy is under 70%; that is the eval's own pass mark, not an
   error.

   (To run the eval from Windows Python instead, activate `backend\.venv` and
   add `OLLAMA_BASE_URL=http://localhost:11434` to `.env.local`; otherwise every
   Ollama call falls back to OpenAI.)

To go back, remove the line (or set it empty) and recreate the containers again.

## Things to know

- The first call after a restart loads the 2 GB model and is slow. `OLLAMA_KEEP_ALIVE`
  (30m) keeps it loaded between calls.
- On a laptop CPU a 3B model is much slower than the OpenAI API. Keep Diagnosis
  and Security on OpenAI unless the evals show the local model is good enough.
- `nexus-it` was fine-tuned on the root-cause / resolution answer format, not on
  triage. The eval comparison shows whether that matters.
- Embeddings are a separate setting (`EMBEDDING_PROVIDER`). Switching them to
  Ollama means re-embedding the whole knowledge base at 768 dimensions.
