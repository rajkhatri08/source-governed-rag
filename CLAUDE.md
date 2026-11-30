# CLAUDE.md — Source-Governed RAG

RAG over regulatory and internal compliance documents in which **document governance overrides similarity ranking**. Every answer is tiered GOLD / SILVER / BRONZE by deterministic rules about its sources (approved or not, past its review date or not, active or retired), and every tier carries a reason.

The developer is Raj, an early-career engineer who must be able to explain every line of this code. Optimise for code he can defend, not for cleverness. The task list is `UPGRADE_PLAN.md`.

## Repositories

| Repo | Local path | GitHub | Deploys to |
|---|---|---|---|
| Backend (this repo) | `~/PycharmProjects/Compliance_App` | `rajkhatri08/source-governed-rag` | Render free instance — **512 MB RAM, ephemeral disk** — https://source-governed-rag.onrender.com |
| Frontend | `../compliance-dashboard` (added with `--add-dir`) | `rajkhatri08/compliance-dashboard` | Vercel — https://compliance-dashboard-omega-amber.vercel.app |

Database: PostgreSQL. Local Postgres 18 for development; **Neon (Singapore) is production**. **Both repos auto-deploy from `main`.**

- Backend: Python 3.14 (`.venv`), FastAPI, SQLAlchemy + psycopg2, ChromaDB in memory with its built-in ONNX `all-MiniLM-L6-v2` embedder, Google Gemini via `google-genai` (model `gemini-3.6-flash`), pypdf.
- Frontend: Next.js 16 App Router, React 19, **JavaScript, not TypeScript**, Tailwind 4, Recharts. Client components with `useState`/`useEffect`. API base URL from `process.env.NEXT_PUBLIC_API_URL`.

## How it works today

`POST /query` calls `pipeline.answer_question`, the same function the eval calls: embed the question at its own length (`retrieve.embed_question`, Ship 2.2), then retrieve the top 5 chunks by its vector (two steps, timed apart for the log since Ship 2.1) → keep those with distance < 1.2 (the single relevance filter) → their documents' governance from Postgres → warnings (`govern.source_warnings`: one per source and problem, first-seen order) → Gemini answers from those chunks only → `classify(chunks, reply, today)` → audit row in Postgres → response `{question, answer, tier, reason, refused, warnings, sources, distances, timings_ms}`.
- **Governance (P1.1).** The index holds none: Chroma metadata is `source`, `chunk_index` and `content_hash` (`pipeline.chunk_ids_and_metadata(filename, chunks)`). After the filter, `db.read_governance` reads `approved`, `retired` and `review_date` for those chunks' documents in one query, every question, so an approve or revoke counts from the next question. `pipeline.governed_chunks` then:
  - drops a retired document's chunk, with `logger.error` (retire removes them, so finding one means the index and Postgres disagree);
  - keeps a chunk whose document has no row as `NO_ROW` (unapproved, no review date), with `logger.error`;
  - attaches its document's `approved` and `review_date` to every other chunk.

  If none is left, it's the "no relevant source" path, without the model. If Postgres can't be read, the error propagates (500) before the model is asked.
- **Refusals (P0.4).** The prompt asks for `NO_ANSWER_IN_CONTEXT` when the context lacks the answer. `govern.is_refusal` counts a reply holding that token anywhere, or holding no text, as a refusal. The answer, in the response and in the audit row, then becomes `pipeline.REFUSAL_ANSWER`. `refused` is also true when no chunk passed.
- **Timings.** `timings_ms` = `{retrieval, governance, generation, audit_write, total}` in whole ms; `governance` is `None` when no chunk passed (nothing read), `generation` when the model wasn't asked. One INFO line per question logs them, never the question; from Ship 2.1 it ends "retrieval: embedding the question X ms, searching the index Y ms" (only the log has that split, not `timings_ms`). The governance read measured a median of 2 ms on local Postgres (P1.1 eval run), and 5–8 ms on Render since Ship 2.2. Before that it was about 100 ms there (101–301 ms at Ship 2), but that was the CPU quota's wait: with the embedding using up each 100 ms period's 15 ms, the read waited for the next period.

The audit row (`db.new_audit_entry`) records the answer and each chunk used as `{chunk_id, source, content_hash, distance, approved, review_date}` in `chunks`: from P1.1, the last two are the state its document had when the tier was decided. `top_distance` is `None` when nothing passed, never `0.0`, and `created_at` is UTC (`timestamptz`). `sources` and the old zone-less `timestamp` are still written for code from before P0.2. `GET /audit` sorts by id and returns `null` for fields that rows from before P0.2 lack.

Tier rules (`govern.py`), in order, failing closed: model refused → BRONZE · no source under the cutoff → BRONZE, "no relevant source in the corpus" (`NO_RELEVANT_SOURCE`; `answer_question` returns it without asking the model, and since P0.6 `classify` does too, instead of GOLD) · any relevant source not approved (anything but `approved is True`, read with `.get`) → BRONZE · any relevant source without a valid review date, or past it → SILVER: the reason names the first such source in retrieval order and which problem it has · else GOLD. `classify` takes the governed chunks and no distances (since P1.1): the filter runs once, in `answer_question`; an empty list is still BRONZE, `NO_RELEVANT_SOURCE`. A NULL `approved` or `review_date` reaches the rules from Postgres as `None`: unapproved (BRONZE whenever it's used), or no valid review date (SILVER, with that reason). The index never sees a nullable column, so such a document still indexes (Chroma refuses `None` metadata values).

Other endpoints: `GET /health`, `GET /documents` (by id, so in upload order, from P1.3: without an `ORDER BY`, Postgres returned an updated row last), `POST /upload` (multipart; new documents unapproved; from P2.1 an optional `doc_type`, `internal_policy` by default), `POST /documents/{filename}/approve|unapprove|retire|reinstate` (a reviewer token, P1.2), `POST /documents/{filename}/doc-type` (P2.1: a reviewer token and a JSON body `{"doc_type": …}`), `GET /reviewer` (P1.3: `{"reviewer": <name>}` for a valid token, else the same 401; the dashboard's sign-in check), `GET /audit`, `GET /governance-events?filename=…` (P1.2: newest first, every document's without `filename`; public like `/audit`).
- **Retire (P1.1).** `db.retire_document` first, then `retrieve.remove_from_index` (`collection.delete(where={"source": …})`), then the name leaves `indexed_documents` and `failed_documents` (so `/health` stops counting it); logs how many chunks left. Its row, text and vectors stay. If the index step failed, the read above still drops its chunks, and a second retire is safe.
- **Reinstate (P1.1).** `api.process_reinstate`, holding `UPLOAD_LOCK`.
  - **Refusals:** unknown → 404; not retired → 409 (the approval is untouched); no stored text → 409.
  - **Vectors:** it chunks the stored text, then uses the stored vectors if every chunk has one (`pipeline.stored_embeddings`), else embeds.
  - **Index first, then one transaction:** `db.reinstate_document` sets `retired=False` and `approved=False` and stores the missing vector rows. Until the commit, the read above drops the chunks.
  - **Any failure:** `remove_from_index` → 500 "nothing was changed".
  - `db.retire_document` and `db.reinstate_document` are the only ways to change `retired`, so a document always comes back unapproved.
- **Document type (P2.1).** `documents.doc_type` is `regulation` or `internal_policy`. Migration 0006 made it NOT NULL with `internal_policy` as its server default, and a CHECK constraint, `ck_documents_doc_type`, refuses anything else.
  - **Why:** Phase 2 compares the two kinds. A regulation sets the floor, and an internal policy is checked against it.
  - **At upload:** the uploader chooses it (`upload.DocType`; `internal_policy` when absent). It counts only once a reviewer approves the document.
  - **Afterwards:** `POST /documents/{filename}/doc-type` (`db.set_doc_type`, a reviewer token) changes it and records the change.
    - **A promotion to regulation** revokes the approval in the same transaction: a regulation sets the floor, so it needs approving again.
    - **A demotion,** or a change that changes nothing, keeps the approval.
    - **The reply** gives the type and the approval.
  - **The seed:** migration 0006 made `gdpr_ch3.txt` (and `gdpr1.pdf`, where present) regulations, recording that change, and left them approved: the one promotion that doesn't revoke. `seed_eval_db.py` sets the types too.
  - **Not read when answering yet:** P2.4 adds it to `read_governance`.
- **Reviewers (P1.2).** The five governance routes (four from P1.2, the type change from P2.1) depend on `api.reviewer`. It reads `Authorization: Bearer <token>` through `HTTPBearer(auto_error=False)`, which also gives `/docs` its Authorize button. `auth.reviewer_for` compares the token with every token in `app.state.reviewers`, as bytes, with `secrets.compare_digest`, without stopping at a match. No match → 401 "a reviewer token is required" with `WWW-Authenticate: Bearer`, before the route reads anything, logged without the token.
  - **The tokens:** `REVIEWER_TOKENS` holds `name:token` pairs, comma-separated, each name its holder's (`raj`, and one named after Raj's referrer, on Render). `auth.reviewer_tokens` refuses an entry that isn't `name:token`, a name over 100 characters, a token under 32, a repeated name or token, naming the entry by position, never quoting it.
  - **At startup** (`api.load_reviewers`): unset → a warning; malformed → an error. Either way there are no reviewers: every change gets 401, and the site keeps answering. That's not a stop, because a failed deploy would leave Render on the previous code, which has no login at all.
- **The history (P1.2).** `governance_events`, one row per change made: `created_at` (UTC), `actor` (the token's name, or a script), `action`, `filename`, and `before` and `after` as JSON text (`db.governance_of`: `approved`, `retired`, `review_date`, and from P2.1 `doc_type`; older events lack it).
  - **Where it's written:** `db.record_event` adds it inside the change's own transaction, in `set_approved`, `retire_document`, `reinstate_document` and (P2.1) `set_doc_type` (each locks the row with `with_for_update()` until its commit), and in `backfill_content.py --retire-unfillable` (actor `backfill_content.py`). Migration 0006 wrote one itself, in SQL, for the GDPR seed documents it made regulations (actor `migration 0006`). `seed_eval_db.py` writes none: it resets a fixture database.
  - **What counts:** a change that changes nothing (approving an approved document) is recorded; one refused (401, 404, 409, 503) or failed (500) is not.
  - **Append-only, in Postgres:** migration 0005's triggers refuse `UPDATE`, `DELETE` and `TRUNCATE` on the table (`alembic check` doesn't see triggers; `test_db.py` tries each).
- **The dashboard (P1.3).** Every call goes through `app/backend.js`'s `callApi`.
  - **It waits first:** `waitForBackend()`, one poll of `/health` at a time, shared by every page (3 s apart, 10 s per attempt, until a 200 or for 5 minutes). `WakeNotice` starts the first when a page opens, and shows the notice for any wait over a second (`currentWait`, through `useSyncExternalStore`).
  - **After a quiet spell (Ship 2.1):**
    - `lastAnswer` is when the backend last answered the tab: a `/health` 200, or any reply from the API itself. Render's error pages don't count.
    - If that's over `QUIET_LIMIT_MS` (10 min) ago and no wait is running, `waitForBackend()` starts a new one, so nothing is sent before `/health` answers.
    - At Ship 2, an old tab's upload woke the sleeping server and was never answered.
  - **Time limits (Ship 2.1):** `timeoutFor(method, path)`:
    - GET 30 s;
    - `/query` 90 s (over the backend's 60 s on the model);
    - approve, unapprove, retire 60 s;
    - upload and reinstate 10 min (100 chunks take about 5.5 min on Render).

    `send` makes a fresh `AbortSignal.timeout` for each attempt. Running out is status 0, as no reply is.
  - **A backend that fell asleep since** (no reply, none in time, or a 503 that isn't the API's): a GET or `POST /query` starts a new wait and is sent once more when `/health` answers.
    - `backendLost` lets only the first request to notice start the wait; the others join it.
    - Uploads and governance changes are never resent, because they may have gone through.
  - **Failures become an `ApiError`:**
    - `status`: 0 when no reply came, shown as "backend unreachable";
    - `message`: the API's `detail` when it's a string, else a plain sentence with the status;
    - `fromApi`: false in that second case.
  - **For an upload or a change** (Ship 2.1), `format.uncertainOutcome` turns status 0, or a reply that isn't the API's, into "No reply from the backend, so it may still have gone through", followed by how to check: the list, or the History.
  - **The reviewer's token:** `GET /reviewer` checks it at sign-in (`app/Nav.js`). `app/reviewer.js` keeps it with the reviewer's name in the tab's `sessionStorage`, read through `useSyncExternalStore` ("signed out" on the server's pre-render). Only a signed-in reviewer sees Approve, Revoke, Retire, Reinstate and (P2.1) Set as regulation / Set as internal policy, and a 401 signs them out.
  - **Display text:** `app/format.js` builds the timing line, the history lines (from P2.1 a type change reads "set type: internal policy → regulation", plus ", approved → unapproved" when a promotion revoked the approval), a document's type (`docTypeLabel`, the Documents page's Type column), an audit chunk's governance and every time shown (`readableTime`: the viewer's local time; an audit row from before P0.2 recorded no zone, so its time is shown as written and marked).
  - **Answers (Ship 2.1):** `app/markdown.js`'s `Markdown`.
    - **What it draws:** paragraphs, line breaks, bullet and numbered lists, nested lists, bold, italics and inline code.
    - **Everything else stays as typed:** HTML, images, links, headings, underscores.
    - **What it creates:** only `p br ul ol li strong em code`, with no attribute taken from the answer. An answer can repeat a planted document's text, and an image would fetch its address.
    - **Written with `createElement`, not JSX,** so Node's runner loads it.
  - **The frame (P2.1):** `app/layout.js` holds every page's `<main>` (`mx-auto w-full max-w-7xl p-8`: full width up to 1280 px, centred on a wider window; `w-full` because auto margins stop a flex item stretching), so the nav stays in one place across pages. The Query page's content and each answer on the Audit page sit in `max-w-prose` (65ch), measured at a median of 73 characters a line over the recorded answers.
  - **Lint:** React 19's `react-hooks/set-state-in-effect` is a lint error, so state is set only in a fetch's callbacks, never synchronously in an effect.
  - **Tests:** `npm test` (Node's own runner, `"type": "module"`, a 10 s limit per test).
    - **What it covers:** `backend.js`, `format.js`, and `markdown.js` through `react-dom/server`'s HTML.
    - **No real server:** `backend.test.js` replaces `fetch` for the whole file, and mocks `Date.now` for the quiet rule.
    - **CI:** the dashboard's runs lint, test, build.

Errors (P0.4):
- **Any route.** `api.internal_error`, an `@app.middleware("http")` registered *before* `CORSMiddleware` so that CORS wraps it (the middleware added last is the outermost), turns any unhandled exception into a logged traceback and a JSON 500 `{"detail": "internal error"}` with CORS headers.
- **The model.** `pipeline.call_model` turns a Gemini `APIError` with code 408/429/500/502/503/504, or an `httpx.TransportError` (a timeout, no connection), into `ModelUnavailable`. `@app.exception_handler(ModelUnavailable)`, which runs inside CORS, answers 503 "model unavailable, please retry". Any other `APIError` (400, 403) and every other exception reach the middleware: 500.
- **The client.** `generate.new_client` sets `HTTP_OPTIONS` (a 60 s timeout per phase; the SDK doesn't retry by default). Calls send `GENERATION_CONFIG` (automatic function calling off; part of the eval's cache key). Thinking stays at the model's default: MINIMAL halved call time but refused questions whose sources disagree (`docs/eval/p0.4.md`).

Logging: `logging.basicConfig` (INFO, time and level on each line) runs once, in `api.py`.
- **Startup** logs "embedding model ready in X s" and "index ready in Y s: …; peak memory P MB".
  - **From Ship 2.1, before them:** `api.cpu_settings()`. It gives the machine's CPUs, those the process may use, and the container's CPU limit as its cgroup files say, or "none found". Render's is `cpu.max` "15000 100000": 15 ms of CPU in every 100 ms, 0.15 of a CPU, on a machine with 8.
  - **After the warm-up:** `api.log_onnx_settings()`, which gives ONNX Runtime's version, threads (0: its own choice) and providers, read from `EMBEDDER.model`, Chroma's undocumented session. It's guarded, so a failure is logged and startup goes on.
- **CORS** (`api.py`) allows three named origins: `http://localhost:3000`, the dashboard's Vercel address, and Vercel's second address for it (Ship 2.1). There's no `allow_origin_regex`: a pattern for `*.vercel.app` would admit anyone's project.
- **Each upload** logs "upload received: N bytes; peak memory so far M MB", then "upload stored <name>: K chunks in S s; peak memory P MB".
- **Peak memory** is `api.peak_memory_mb`, from `ru_maxrss` (KB on Linux, bytes on macOS). It never falls, so only a rise between the two upload lines belongs to that upload.

`POST /upload` (a plain `def`, so it runs in a worker thread) takes `api.UPLOAD_LOCK` without waiting (an upload or a reinstate in progress → 503 "another document is being indexed", `api.indexing_busy`). Then the per-address limit (P1.2): `api.upload_retry_after` allows `UPLOADS_PER_HOUR` = 10 uploads in any rolling hour from `request.client.host`, kept in `app.state.recent_uploads` (in memory, touched only under the lock); rejected files count, a 429 with `Retry-After` doesn't. On Render that address is the visitor's only with `FORWARDED_ALLOW_IPS=*` set (uvicorn trusts `X-Forwarded-For` only from `127.0.0.1` otherwise; at Ship 2 the access log showed each visitor's own address); Render's handling of a visitor-supplied `X-Forwarded-For` is unconfirmed, so the limit is best effort. It then reads at most 10 MB + 1 byte, then `upload.prepare_upload` runs every check before anything is stored, cheapest first:
- **Name:** NFC-normalised. Letters, digits and combining marks in any script, plus space and `. _ - ( ) & , ' + ’ ‘ – —`. No `/ \ : # ? %` or control characters; no leading dot; ≤200 characters; `.pdf`/`.txt` in any case.
- **Fields:** owner ≤100, version ≤50, a real `YYYY-MM-DD`; from P2.1 `doc_type`, exactly `regulation` or `internal_policy` once trimmed (`upload.check_doc_type`), `internal_policy` when absent.
- **Size:** ≤10 MB, else 413.
- **Text** (`extract_text`).
  - **PDFs, in memory via pypdf** (`pdf_pages`):
    - password-protected (the empty password fails) → 422;
    - more than 300 pages → 413, before any text is read;
    - any other pypdf failure → 422, logged (a broad `except` around the pypdf calls only).
  - **Then, for PDFs:** `drop_page_furniture` (a line in a page's first or last 2 lines whose digit-normalised pattern is there on ≥ half of all, odd or even pages, and on ≥ 2; PDFs of ≥ 3 pages); pages joined by one line break; `ingest.join_broken_words` (a hyphen at a line end between lower-case letters); `clean_pdf_text`.
  - **.txt** as UTF-8, with the BOM dropped, line endings normalised and NULs removed.
  - **Then `clean_text`.** No text, or a non-UTF-8 .txt → 422.
- **Chunks:** `chunk_document`; more than `MAX_CHUNKS` → 413. `MAX_CHUNKS` is the env var `MAX_UPLOAD_CHUNKS`, 300 when unset (Render sets 100); a value that isn't a positive whole number stops the app at import (`upload.chunk_limit`).

Each failure is an `UploadRejected(status, message)`. Then:
1. **Name check.** `db.document_exists` → 409 before anything is embedded. It only saves time; the unique constraint in step 3 decides.
2. **Embed.** `retrieve.embed(chunks)`; a failure → 500 "nothing was saved", and nothing was stored.
3. **Insert.** `db.insert_document` stores the row, its `content` and its `document_chunks` rows (`pipeline.chunk_rows`) in one transaction. A duplicate that passed the name check (two simultaneous uploads) is Postgres's unique violation (SQLSTATE 23505 on `documents`), giving `DuplicateDocument` → the same 409.
4. **Index.** `pipeline.index_document` with those vectors. If that fails, `db.delete_document` removes the row (its chunks cascade) → 500 "nothing was saved".

Nothing is written to disk.

Embedding: one instance, `retrieve.EMBEDDER`, of `retrieve.OneThreadMiniLM`, serves startup, uploads and questions. It's Chroma's default model, `ONNXMiniLM_L6_V2`, with one change (Ship 2.2): its `model` property builds the ONNX Runtime session on one thread (`intra_op_num_threads` and `inter_op_num_threads` 1) with only `CPUExecutionProvider`, and keeps Chroma's other two settings.
- **Why one thread:** on Render the container may use 15 ms of CPU per 100 ms of an 8-CPU machine. ONNX Runtime's own choice of threads spent about 75% more CPU on the same text, for bit-identical vectors.
- **Why only the CPU provider:** Azure's runs none of this model, and dropping it is bit-identical too. Both were measured on 48 chunks, with onnxruntime 1.29.0 and 1.32.0.
- **Questions at their own length (Ship 2.2):** `retrieve.embed_question` uses Chroma's tokenizer, cuts the ids and mask to the question's own tokens (the tokenizer pads every text to 256), runs the session, then pools and scales as Chroma does.
  - **Unchanged results:** on the 48 eval questions, the vectors are within 9.7e-8 of the padded ones, with the same top 5 in the same order and distances within 2.4e-7.
  - **The cost:** 7.8 ms of CPU locally, against 217 ms. On Render, 5–6 ms per question once warm (430 ms for the first after a start), against 2.4–3.2 s before.
  - **Chunks:** `embed` is still Chroma's own padded call, on the one-thread session.
- **Pinned in `requirements.txt` (Ship 2.2):** `onnxruntime==1.32.0` and `numpy==2.5.2`, both of which `retrieve.py` imports. Before that, Render took onnxruntime 1.32.0 while the Mac had 1.29.0.
- **The index's distance:** `new_index` passes it as the collection's embedding function with L2 pinned (`DISTANCE`); Chroma would pick cosine for it, and the 1.2 cutoff assumes L2.
- **Batching:** `embed` sends `EMBED_BATCH` = 1 chunk per model call. That measured as the least memory and CPU; the vectors are bit-identical at any batch size.
- **The model name:** `EMBEDDING_MODEL` is stored with every vector. Ship 2.2 left it unchanged: a chunk's vector is bit-identical on one thread, and a question's isn't stored, so startup keeps every stored vector.
- **The model's files (P0.4):** `retrieve.MODEL_FOLDER`, `onnx_models/all-MiniLM-L6-v2` inside the project (gitignored), not Chroma's `~/.cache/chroma`, because on Render only the project folder carries over from the build. Chroma downloads into it only when the files are missing, and checks the archive's SHA-256; the files and vectors are byte-identical to the old location's.
  - **Render's Build Command** downloads it: `pip install -r requirements.txt && python -c "import retrieve; retrieve.embed(['warm-up'])"`. It's set in Render's settings, not in the repository. Without it, every start downloads 79 MB from S3, as before P0.4.
  - **Locally,** the first start after P0.4 downloads it once.

Startup is a FastAPI lifespan handler (importing `api.py` touches neither the database nor Gemini):
- It loads the embedding model first (`embed(["warm-up"])`, from `onnx_models/`; a failure is logged and the first question retries), then creates the Gemini client and an empty index (`retrieve.new_index`).
- It reads `db.read_documents_to_index()` (non-retired rows with their id and stored `content`), retrying `OperationalError` after 1, 2, 4 and 8 s, then failing fast: startup stops and Render restarts it.
- `pipeline.index_documents(collection, docs)` indexes each document separately.
  - **Vectors.** Each document is chunked, then `stored_embeddings` reads its vectors (`db.read_stored_vectors`, one document at a time). They are used only if every chunk has one with the same id, full hash and `EMBEDDING_MODEL`. Otherwise it logs "re-embedding <file>" and calls `retrieve.embed`; a `SQLAlchemyError` reading them also falls back to embedding.
  - **The result:** the filenames indexed and the failures (`{filename, reason}`: "no stored content" or "indexing failed").
- The results go on `app.state`: `client`, `reviewers` (P1.2), `recent_uploads` (P1.2, starts empty), `collection`, `indexed_documents`, `failed_documents`.

`GET /health` always returns 200: `{"status": "ok"|"degraded", "database": <SELECT 1 succeeds>, "documents_indexed", "chunks_indexed", "failed_documents"}`. The engine uses `pool_pre_ping` (Neon closes connections when it sleeps) and `connect_timeout=10`. `documents/` is seed data only.

Indexing chunks each document with `ingest.chunk_document`, which follows the document's structure: a GDPR article over 1,500 characters becomes one chunk per numbered paragraph, a policy one chunk per `Section N.`, each piece prefixed with its heading and title (`Art. 12 GDPR | <title> | 3. …`); a document with neither is packed line by line into chunks of up to 1,000 characters. Since P0.3b, the lines before the first heading are a title only if ≤300 characters (`MAX_TITLE_CHARS`; longer, they are packed as content), and no chunk exceeds 1,500 characters (a longer piece is packed line by line): a wrapped "Section 2." cross-reference once made the 144-page EU AI Act a single chunk. Each chunk's id is `{filename}::{index}::{sha256(text)[:12]}` (`retrieve.make_chunk_id`, built for startup and `/upload` alike by `pipeline.chunk_ids_and_metadata`), so ids are the same after every restart; its Chroma metadata carries `chunk_index` and the full `content_hash`.

## Files (backend)

| File | Role |
|---|---|
| `api.py` | FastAPI routes and the lifespan handler (startup: load the embedding model, read the stored text with retries, index it from stored vectors, keep the results on `app.state`, log the timings). Logging configured once; `internal_error` (the 500 middleware, before CORS) and `model_unavailable` (the 503 handler); `peak_memory_mb`. `/query` delegates to `pipeline.answer_question`; `/upload` holds `UPLOAD_LOCK`, logs size, chunks, seconds and peak memory, and calls `process_upload`: prepare → name check → embed → insert → index. `/retire`: Postgres, then `remove_from_index`, then `app.state`. `/reinstate` holds `UPLOAD_LOCK` too (`indexing_busy`, one 503 for both) and calls `process_reinstate`: checks (404, 409) → stored vectors or embed → index → one transaction (`reinstate_document`); a failure takes the chunks out again (`REINSTATE_FAILED`). From P1.2: `BEARER` and `reviewer` (the dependency of the four governance routes: a reviewer's name or 401), `load_reviewers` (startup: `REVIEWER_TOKENS`, a malformed value → no reviewers), `UPLOADS_PER_HOUR` and `upload_retry_after` (the per-address upload limit → 429), `GET /governance-events`. From P1.3: `GET /reviewer` (`current_reviewer`, the sign-in check). From Ship 2.1: the dashboard's second Vercel address among CORS's named origins, `cpu_settings` and `CPU_LIMIT_FILES` (startup's CPU line), `log_onnx_settings` (startup's ONNX Runtime line, guarded). From P2.1: the upload's `doc_type` form field, `DocTypeChange` and `POST /documents/{filename}/doc-type` (`change_doc_type`, a reviewer token) |
| `auth.py` | P1.2, no web code: `reviewer_tokens(setting)` (`REVIEWER_TOKENS` → `{name: token}`, `ValueError` naming a bad entry by position), `reviewer_for(token, reviewers)` (`compare_digest` against every token, as bytes), `MIN_TOKEN_LENGTH` (32), `MAX_NAME_LENGTH` (100) |
| `upload.py` | `prepare_upload` and its checks (`check_filename`, `check_fields`, `check_size`, `extract_text`, `pdf_pages`, `decode_text`, `check_chunk_count`), the page furniture rule (`line_pattern`, `edge_positions`, `edge_patterns_on_half`, `page_furniture`, `drop_page_furniture`), the limits (`MAX_PAGES`, `chunk_limit` and `MAX_CHUNKS` from `MAX_UPLOAD_CHUNKS`), `UploadRejected(status, message)`, `PreparedUpload` (with `doc_type` from P2.1). From P2.1: `DocType` (the two types, written once for the app), `DOC_TYPES`, `DEFAULT_DOC_TYPE`, `check_doc_type`. Writes nothing. `extract_text` is also used by `backfill_content.py` and `seed_eval_db.py`, so stored text is extracted one way |
| `backfill_content.py` | Fills `documents.content` for rows without it, from `documents/<filename>` (only files really inside `documents/`: an old row named `../.env` can't pull in a secret). One transaction, idempotent; `--dry-run`, `--retire-unfillable` (from P1.2 each retirement is recorded in `governance_events`, actor `backfill_content.py`) |
| `backfill_vectors.py` | Stores the missing `document_chunks` rows (vectors from `retrieve.embed`) for every active document with content; `store_missing_vectors` is also used by `seed_eval_db.py`. One transaction, idempotent; `--dry-run` counts without embedding |
| `pipeline.py` | `chunk_ids_and_metadata(filename, chunks)` (ids and Chroma metadata for one document's chunks: `source`, `chunk_index`, `content_hash`, no governance since P1.1), `chunk_rows` (its `document_chunks` rows), `index_document(collection, filename, chunks, embeddings)` (one document with its vectors; startup, `/upload` and reinstate), `stored_embeddings`, `index_documents` (startup: each document separately, stored vectors or re-embedding; returns indexed and failed), `call_model` (the model's outages → `ModelUnavailable`, from `MODEL_UNAVAILABLE_CODES` and `httpx.TransportError`), `ms_since`, `governed_chunks` (pure: drops a retired document's chunks, keeps one without a row as `NO_ROW`, both logged as errors, and attaches each document's `approved` and `review_date`), and `answer_question` (the body of `/query`, one path: embed the question and search by its vector, timed apart for the log (Ship 2.1), filter, `read_governance`, `governed_chunks`, warnings, generate, refusal → `REFUSAL_ANSWER`, classify, audit row, `timings_ms`); `ModelUnavailable` → 503. Shared by the API and the eval |
| `ingest.py` | `load_document` (a seed .txt by path, for `calibrate.py` and the tests), `clean_text`, `clean_pdf_text` (from P0.6 it replaces `ﬀ ﬁ ﬂ ﬃ ﬄ` from `LIGATURES`, not with NFKC; PDFs uploaded before Ship 2 keep any `ﬀ ﬃ ﬄ`), `join_broken_words` (P0.3b), `chunk_document` (structure-aware chunking, no chunk over 1,500 characters) and its helpers, `chunk_by_article` (its first step; `calibrate.py` still uses it alone, so the historical calibration reproduces), `chunk_text` (cuts a line over 1,500 characters), `load_metadata` (used by `migrate.py`, `calibrate.py`) |
| `retrieve.py` | `content_hash`, `make_chunk_id`; `EMBEDDER` (the one embedding model) and `MODEL_FOLDER` (its files, inside the project), `EMBEDDING_MODEL`, `DISTANCE` (L2, pinned), `EMBED_BATCH`, `embed`; Chroma `new_index` (an empty collection), `add_to_index` (ids and vectors from the caller), `remove_from_index` (one document's chunks; returns how many), `search` (from Ship 2.1, `search_by_vector` with the question's vector; from Ship 2.2 that vector comes from `embed_question`), `search_by_vector`, `onnx_settings` (startup's ONNX Runtime line, from a session). From Ship 2.2: `OneThreadMiniLM` (Chroma's model, its session on one thread with only the CPU provider) and `embed_question` (a question at its own length, pooled as Chroma pools) |
| `generate.py` | `PROMPT_TEMPLATE` (asks for `NO_ANSWER_IN_CONTEXT`), `MODEL`, `GENERATION_CONFIG`, `HTTP_OPTIONS` and `new_client` (the 60 s timeout; used by the API and both eval scripts), `generate_answer` (`""` for a reply without text) |
| `govern.py` | `RELEVANCE_CUTOFF`, `REFUSAL_SENTINEL`, `NO_RELEVANT_SOURCE`, `parse_review_date`, `is_expired(review_date, today=None)` (unreadable → past), `is_approved` (exactly `True`), `is_refusal`, `source_warnings(chunks, today)`, `classify(chunks, reply, today)` (the governed chunks; no distances, no second filter) — the tier rules, failing closed |
| `db.py` | SQLAlchemy models `AuditEntry` (`audit_log`), `Document` (`documents`), `DocumentChunk` (`document_chunks`: id, text, hash, `REAL[]` vector, model; unique on chunk id + model; cascades from its document) and helpers; `new_audit_entry` and `audit_entry_to_dict` build and read an audit row without a database; `read_documents` (by id, from P1.3), `document_exists` (the quick name check before embedding), `insert_document` (with its chunk rows, one transaction; duplicate → `DuplicateDocument`, from `is_unique_violation`), `delete_document`, `read_documents_to_index`, `read_stored_vectors`, `read_governance` (one query per question: `approved`, `retired`, `review_date` by filename; no row → left out), `retire_document` (replaced `set_retired`), `read_document`, `reinstate_document` (one transaction: active, unapproved, missing vector rows stored once), `database_reachable`. From P1.2: `GovernanceEvent` (`governance_events`), `governance_of`, `record_event` (adds a change's event to the caller's session), `read_governance_events`; `set_approved`, `retire_document` and `reinstate_document` take `actor`, lock their row (`with_for_update()`) and record their event in their own transaction. From P2.1: `Document.doc_type` (and its CHECK in `__table_args__`), `set_doc_type` (built like `set_approved`; a promotion to regulation revokes the approval; returns the state after), `doc_type` in `read_documents`, `insert_document` and `governance_of`. No `init_db`: schema comes from the migrations |
| `alembic.ini`, `migrations/` | Alembic. `env.py` (engine from `os.getenv("DATABASE_URL")`; `-x db=eval` targets the eval database, `-x db=test` the test database, any other `-x db=` value stops), `versions/` (`0001` baseline, `0002` audit `answer`, `chunks`, `created_at`, `0003` `documents.content`, `content_sha256`, `created_at`, `0004` the `document_chunks` table, `0005` the `governance_events` table and its triggers, which refuse `UPDATE`, `DELETE` and `TRUNCATE`, `0006` `documents.doc_type` with its CHECK, and the GDPR seed documents made regulations, with an event), `baseline_schema.txt` (what 0001 creates, as `print_schema.py` prints it). Downgrades refuse by design |
| `print_schema.py` | Read-only schema print (`SET TRANSACTION READ ONLY`; host and revision to stderr), to compare a database with `migrations/baseline_schema.txt` before `alembic stamp 0001` |
| `eval_questions.py` | v1 question set (23), untouched; still used by `calibrate.py`. Copied verbatim into `evals/questions_v2.py` |
| `evals/` | Evaluation v2: `questions_v2.py` (48 frozen questions and labels), `run_eval.py` (runner, cache, retries), `scoring.py` (pure scoring), `seed_eval_db.py` and `eval_db.py` (the `compliance_eval` database, with its vectors and, from P2.1, its documents' types, and its safety checks), `results/` (committed runs), `cache/` (gitignored). The PDF test set (P0.3b): `fixtures/pdfs/` (two synthetic PDFs committed; the public ones in `local/`, gitignored, sources and sha256 in its README), `pdf_questions.py` (two frozen questions per PDF), `pdf_robustness.py` (the measurement; `--extract-only` needs no model or database) |
| `tests/`, `pytest.ini` | pytest; nothing calls the model or Gemini. `conftest.py` loads `.env`, checks `TEST_DATABASE_URL` (`testdb.check_test_url`), and points the whole session's `DATABASE_URL` at it, or at an `.invalid` host when it's unset: no test can reach the dev database or Neon. On CI (`CI` set) a missing `TEST_DATABASE_URL` stops the run. Its `database` fixture runs each database test in one transaction that is rolled back (`db.Session` swapped for a `create_savepoint` sessionmaker on that connection), so no test deletes anything; `test_database` (once per run) skips them without `TEST_DATABASE_URL`, and stops the run unless `compliance_test` is at the head revision and its four tables are empty. `fakes.py`: `FakeCollection` (queried by vector; it keeps them in `queried_with`), `fake_gemini` (the real SDK on `httpx.MockTransport`), `reply_with`. `pdf_samples.py` builds test PDFs (multi-page, encrypted) and texts in memory. **Unit tests:** the eval's scoring (P0.1); `REVIEWER_TOKENS` parsing and token matching, a bad entry never quoted (`test_auth.py`, P1.2); the chunker, `join_broken_words` and `clean_pdf_text` (`test_ingest.py`); chunk ids (`test_ids.py`); the audit row (`test_audit.py`); the refusal check, fail-closed approval and dates, warnings, the prompt's sentinel and the order of the tier rules (`test_govern.py`); `answer_question`, startup indexing with or without stored vectors, and model failures through the real SDK; from P1.1, with a fake `read_governance` (`Documents`): one read per question for the passing chunks' documents, an approval change counting from the next question, retired chunks dropped, no row → unapproved, NULLs failing closed, the cutoff boundary, the governance state in the audit row; from Ship 2.1 the question embedded once and the index searched by its vector, and the log line's split, without the question (`test_pipeline.py`); every upload check (from P2.1 the document type too) and the furniture rule (`test_upload.py`); `/upload` against fakes (rejections, the name check, order, 503, the log lines), the empty question, `/query`'s 503 and the 500 on any route (with CORS headers), `/health`, startup's database retries, and from P1.2 the 401s (each governance route: no token, a wrong one, another scheme, an empty one; none configured), the CORS preflight for `Authorization`, and the upload limit, and from P1.3 `GET /reviewer` (each reviewer's name, the same four 401s, none configured, its preflight), and from Ship 2.1 the dashboard's second Vercel address allowed and another Vercel project refused, and the startup CPU line (a cgroup v2 file, v1's two, none) (`test_api.py`); duplicate detection and the test database check (`test_db.py`); `embed`'s batching, the index's distance, `remove_from_index`, a real index with fewer chunks than a search asks for, or none, from Ship 2.1 `search` as the question's vector plus search by vector (on a real index) and the ONNX Runtime line (a fake session), and from Ship 2.2 `embed_question` sending only the question's own tokens and pooling them (a fake tokenizer and session) and `OneThreadMiniLM`'s session asking for one thread and only the CPU provider (a fake `InferenceSession`) (`test_retrieve.py`). **Against `compliance_test` (P0.6):** `db.py`'s paths (insert with chunks, Postgres's real 23505, one transaction, the cascade, stored vectors, retire, `read_governance` with real NULLs, reinstate and its vector rows, the audit round trip; from P1.2 each writer's event, the change and its event as one transaction, the history's order and filter, and Postgres refusing `UPDATE`, `DELETE` and `TRUNCATE` on `governance_events` (inside a savepoint; Raj allowed the `TRUNCATE` test on 29 Nov); from P1.3 `read_documents` keeping upload order after an update; from P2.1 the type's server default for an INSERT without it, Postgres refusing another type, `set_doc_type` revoking the approval on a promotion only, and the change and its event as one transaction; `test_db.py`), and the app through `TestClient` with a real in-memory index and a fake `embed` (`stored_client`: upload, both 409s, the clean-up after a failed index, approve/unapprove/retire/reinstate and their 404s, retire taking the chunks out of the index, reinstate's 409s, vectors, rollback and 503, upload → approve → revoke → retire → reinstate each changing the next answer on one index (`pipeline.embed_question` faked too, so every chunk is at distance 0 from the question), `/query` → `/audit` with Gemini mocked, `/health`; from P1.2 every governance call sends a fake reviewer token (`REVIEWERS`, `AS_RAJ`, `AS_SECOND`), each change recorded under its reviewer and read from `/governance-events`, and a refused change recording nothing; from P2.1 an upload's type, and the type change (its 401s with the other changes, 404, 422, a promotion revoking the approval, a demotion keeping it); `test_api.py`) |
| `testdb.py` | The test database's twin of `evals/eval_db.py`: `check_test_url` (stops on a `neon.tech` host or any database not named `compliance_test`), `use_test_database` (for `alembic -x db=test`) |
| `docs/eval/` | `baseline.md`: the P0.1 baseline, numbers per group, every miss with its cause. `p0.5.md`: structure-aware chunking against the baseline, with a retrieval-only crowding check. `pdf_robustness.md`: the P0.3b PDF test set, cost, memory and startup. `p0.4.md`: the refusal sentinel against P0.5 and the baseline, and the thinking trial with its pre-registered keep rule |
| `calibrate.py` | Historical tier-threshold calibration (the thresholds were removed) |
| `migrate.py` | One-off seed of `documents` from `documents/metadata.json` |
| `documents/` | Seed documents only: the app never reads or writes it at runtime (`backfill_content.py`, `seed_eval_db.py`, `calibrate.py` and the tests read it). `metadata.json` covers only the first three |
| `readme.md` | Public README (lowercase filename) |
| `requirements-dev.txt` | Test tools on top of `requirements.txt`: pinned `pytest`. `httpx`, which FastAPI's `TestClient` needs, has been in `requirements.txt` since P0.4, because the app imports it; so have `onnxruntime` and `numpy` since Ship 2.2, for the same reason (both came with chromadb before, unpinned). Render installs only `requirements.txt` |
| `.github/workflows/ci.yml` | CI (P0.6), on every push and pull request: a `postgres:18` service container (Neon's major version) holding `compliance_test` → Python 3.14 (Render's) → `pip install -r requirements-dev.txt` → `alembic -x db=test upgrade head` → `alembic -x db=test check` → `pytest`. No secrets; the database's password is a placeholder for a container that lives only for the job. The dashboard has its own (Node 24, Vercel's: `npm ci`, `npm run lint`, `npm test` from P1.3, `npm run build`) |
| `.github/workflows/keep-warm.yml` | A best-effort attempt to keep Render's free instance awake for the demo period (temporary). GitHub's schedule fires irregularly (one scheduled run in its first 13 hours, 27–28 Nov, at a time that fits the replaced schedule), so cold starts are expected and the dashboard must wait them out (P1.3). Every 10 minutes from 02:07 to 18:57 UTC (07:37–00:27 IST), `curl --fail` calls `/health`, retrying any failure 12 times, 15 s apart, 30 s per attempt; `workflow_dispatch` runs it by hand. Off minute 0: GitHub delays scheduled runs at the start of each hour and can drop them under load. Scheduled workflows run only from the default branch, so a change to it is committed on `main` alone (Raj allows each such commit), then `main` is merged into `upgrade`, so the ship's `git merge --ff-only upgrade` still works |
| `docs/decisions.md` | Decision log, oldest first. Every task appends an entry (see "Working on a task") |
| `audit_log.json`, `cache.json` | Local leftovers, gitignored. Don't use |
| `UPGRADE_PLAN.md` | Task list. Local only, gitignored, never commit |

## Run locally

```bash
source .venv/bin/activate
uvicorn api:app --reload                       # http://127.0.0.1:8000 (docs at /docs)
cd ../compliance-dashboard && npm run dev      # http://localhost:3000
cd ../compliance-dashboard && npm run lint && npm test && npm run build   # what the dashboard's CI runs
pip install -r requirements-dev.txt            # app + test tools (pytest)
pytest                                         # all tests; the database ones need TEST_DATABASE_URL in .env, else they skip
alembic -x db=test upgrade head                # compliance_test to the latest migration (needed after every new one)
alembic upgrade head                           # dev database to the latest migration (logs host/database first)
alembic -x db=eval upgrade head                # the same for compliance_eval
alembic upgrade 0001:head --sql                # print the migrations' SQL; connects to nothing
alembic check                                  # do the models and the database match?
python print_schema.py                         # read-only schema print; diff it with migrations/baseline_schema.txt
python backfill_content.py --dry-run           # what would be filled from documents/; then run it without --dry-run
python backfill_vectors.py --dry-run           # chunks that would get vectors; then run it without --dry-run
python -m evals.seed_eval_db                   # eval database to its fixed state, with vectors (EVAL_DATABASE_URL in .env)
python -m evals.run_eval --label <name>        # eval v2; writes evals/results/<date>-<name>.json
MAX_UPLOAD_CHUNKS=2000 python -m evals.pdf_robustness   # the PDF test set (--extract-only: no model, no database)
```

`REVIEWER_TOKENS` (`.env`, typed there by Raj himself; never print it) holds the local reviewer tokens. Without it, approve, unapprove, retire and reinstate answer 401, and the rest works.

`MAX_UPLOAD_CHUNKS` (optional, `.env` or the shell) sets the upload chunk limit; 300 when unset. Render sets it to 100, about 5 minutes at most: an upload there takes about 3.0–3.3 s per chunk (timed at Ships 1 and 2).

- Frontend `.env.local` holds `NEXT_PUBLIC_API_URL`. For local work Raj sets it to `http://127.0.0.1:8000` and restarts `npm run dev` (Next.js reads env files only at start), and sets it back to the Render URL afterwards. Vercel uses its own setting, not this file.
- If Next.js starts on port 3001, an old dev server still holds 3000, and CORS only allows `http://localhost:3000`. `lsof -i :3000` finds it.
- Raj runs uvicorn and `npm run dev` in his own terminals so he can watch the logs.

## Safety rules — never break these

1. **Which database?** Before running anything that touches a database (the API, a script, a migration, the eval), print only the host:
   `python -c "import os; from dotenv import load_dotenv; from urllib.parse import urlparse; load_dotenv(); print(urlparse(os.getenv('DATABASE_URL')).hostname)"`
   If it contains `neon.tech`, **stop and ask Raj**. Neon is production. Development, tests and the eval never touch it.
2. **Secrets.** Never open, print, `cat`, `grep` or echo `.env`, `.env.local`, or anything holding an API key, a database URL with a password, or a reviewer token. Read configuration in code with `os.getenv`. Never put a secret in a commit, a log line, a test fixture or the chat.
3. **Git.** Work on branch `upgrade` in both repos. Never push to `main` unless Raj explicitly allows it for that step — a push to `main` deploys production. No `push --force`, `reset --hard`, `git clean`, rebase or branch deletion without asking. Stage files by name, never `git add .` or `git add -A`. Never commit `.env*`, `cache.json`, `audit_log.json`, `.DS_Store`, `.idea/`, `UPGRADE_PLAN.md` or `evals/cache/`.
4. **Destructive SQL** (`DROP`, `TRUNCATE`, `DELETE` without a narrow `WHERE`, dropping columns): ask first, every time, on every database.
5. **Dependencies.** Never `pip freeze > requirements.txt` — it once captured GPU PyTorch (about 2 GB of CUDA libraries) and the 512 MB deploy was SIGKILLed. Direct dependencies only, pinned with `==`. No torch, sentence-transformers, LangChain, LlamaIndex or RAGAS. Ask before adding any dependency. A dependency ships in the same commit as the code that imports it (two past deploys broke on this).
6. **Render's disk is ephemeral.** Anything the app writes to disk at runtime is gone after the next restart or spin-down. Durable state lives in Postgres.

## Design principles

1. **Governance is a veto, not a weight.** The tier is decided by deterministic code in `govern.py`, never by the model.
2. **The LLM extracts; code decides.** The model may draft answers and extract claims. Code verifies every extracted claim against the source text and makes every decision.
3. **Fail closed.** Approved means `approved is True`; `False`, `None`, a missing row or unreadable state all mean unapproved. An unparseable review date counts as past review.
4. **One relevance filter, applied once.** The chunks that pass it are the only chunks used for generation, warnings, tier, conflicts and the audit row.
5. **Postgres is the source of truth** for document text, governance state and history; the vector index is a rebuildable cache. From P1.1, governance is read from Postgres at query time, so changes take effect immediately.
6. **Uploads default to unapproved.** A reinstated document comes back unapproved and needs a fresh approval.
7. **Retire, never hard-delete.** `audit_log` and `governance_events` are append-only.
8. **Validate before side effects.** Reject bad input before any database write or index change.
9. **Never return exception details to clients.** Catch specific exceptions; log with `logging` (`logger.exception` for tracebacks); return a short message. A bug must never be reported as "model unavailable".
10. **Every tier and verdict carries a human-readable reason.**
11. **Measure, don't assume.** Behaviour changes get before/after numbers on the same question set. Report regressions honestly.
12. **Pre-registered evaluation.** Once a question set is committed with its baseline, never edit its questions or labels to improve a metric. New questions go in a new, separately reported group.
13. **Simple beats clever.** No speculative abstractions, frameworks or layers the task doesn't need.

## Code style

- Plain, explicit Python. Small functions with type hints; a one-line docstring when the name isn't enough. f-strings; `zip`/`enumerate` over index loops; two blank lines between top-level definitions; match the surrounding style.
- When replacing code, delete the old version: no duplicate routes, functions or imports, no commented-out code.
- Frontend: keep the existing look (Tailwind utilities, the tier badge colours). A page's width comes from `app/layout.js`'s frame: a page returns a fragment, never its own `<main>`. Every API call goes through `callApi` (`app/backend.js`: it checks `res.ok`) and has an error state. Filenames in URLs go through `encodeURIComponent`. An answer is drawn with `Markdown` (`app/markdown.js`), never as HTML. Set state only in a fetch's callbacks, not synchronously in an effect (React 19's lint fails CI otherwise).

## Database

- Schema changes go through **Alembic** (from P0.2). Never use `create_all` to change an existing table. New revision: `alembic revision -m "<what>" --rev-id 000N`, written by hand, then `alembic check` against a database at head.
- Migrations are **additive** (new nullable columns, NOT NULL ones with a server default such as 0006's `doc_type`, or new tables), so the code already deployed keeps working between "migrate Neon" and "deploy". `downgrade()` raises: a rollback is a redeploy of the old code, never a schema downgrade.
- State on 22 Nov, after Ship 1: local `compliance` and `compliance_eval` are at `0004` with their content and vectors filled (26 chunks each). Neon is at `0004` too (stamped `0001`, then upgraded; `alembic check` clean), with its content and vectors backfilled. Production runs backend `df13fe5` and frontend `107a1f8`; it started with 4 documents and 27 chunks and no "re-embedding" line. Ship 1's timed upload (`bert_two_column.pdf`: 71 chunks, 3 min 34 s for the whole request) finished without an out-of-memory restart, but Render's free tier shows no memory or CPU graph, so the peak there is unmeasured until P0.4 logs it. A Render deploy or restart takes about 3 minutes.
- **The app's own start on Render** (measured 22 Nov from its logs, before P0.4) is about 49 s:
  - 29 s of imports, from Render's "Running 'uvicorn …'" line to "Started server process";
  - 20–21 s of startup, to "Application startup complete.". That included downloading the model, about 6 s on the newest start, but it once began at 17 kiB/s.

  The rest of the 3 minutes is Render's. The imports are the largest part, not yet optimised.
- State on 29 Nov, after Ship 2: Neon is at `0005` (`alembic check` clean). Production runs backend `cbbeef6` and frontend `ed96b22`. Render sets the secrets `DATABASE_URL`, `GOOGLE_API_KEY` and `REVIEWER_TOKENS` (two reviewers: Raj and his referrer), plus `MAX_UPLOAD_CHUNKS=100` and `FORWARDED_ALLOW_IPS=*`, and its Build Command puts the model in the build (P0.4). Both repos are public: a doc or a commit names a secret (a token, a database URL, an API key) but never gives its value, and holds no IP address; settings that aren't secret are written with their values. The deploy's start: model ready in 5.4 s, index ready in 8.3 s (4 documents, 27 chunks, 0 failed), peak memory 370 MB. A 7-chunk upload took 23.4 s, at a peak of 357 MB. A restart from Render's dashboard has no downtime: the old instance answers until the new one is ready.
- **A cold start on Render, 29 Nov** (after P0.4): the server sleeps 15 minutes after the last request. From the container's start, 33–42 s of imports (three starts), then about 10 s of startup: the model from disk in 5.4–6.4 s, then the index from stored vectors in 3–4 s. A page opened while it slept loaded by itself about a minute later.
- State on 29 Nov, after Ship 2.1: production runs backend `986f991` and frontend `890796b`.
  - **The start log:**
    - an 8-CPU machine, with a cgroup CPU limit of "15000 100000": 0.15 of a CPU;
    - ONNX Runtime 1.32.0, where it's 1.29.0 locally: `requirements.txt` doesn't pin it, since it comes with chromadb;
    - threads 0 (ONNX Runtime's own choice), providers Azure and CPU.
  - **Over 5 questions:**
    - embedding the question took 2.4–3.2 s of retrieval's 2.6–3.4 s;
    - searching the index and the governance read took near-whole multiples of 100 ms, as a 15 ms-per-100 ms quota makes them (→ Ship 2.2).
- State on 30 Nov, after Ship 2.2: production runs backend `3e5d980` (frontend still `890796b`).
  - **The start log:**
    - "ONNX Runtime 1.32.0: intra-op threads 1, inter-op threads 1 (0: its own choice), providers CPUExecutionProvider";
    - the embedding model ready in 1.9 s and the index in 4.7 s, a peak of 355 MB; the app's own startup about 5 s (about 11 s before).
  - **Three questions:**
    - embedding the question 5–6 ms (430 ms for the first after the start);
    - searching 1–22 ms, the governance read 5–8 ms, so off the 100 ms steps;
    - 2.8–4.6 s in all, 2.8–4.1 s of it the model.
- `audit_log` has two time columns: `timestamp` (old, no zone, the writing machine's clock: IST from the Mac, UTC on Render) and `created_at` (UTC, from P0.2).
- Raj runs migrations and backfills against Neon himself, by hand, during a ship checkpoint. Never do it for him.
- Tests use a disposable local database, `compliance_test` (`TEST_DATABASE_URL` in `.env`; on CI, a service container). `conftest.py` refuses a `neon.tech` host and any other database name. Its schema comes only from `alembic -x db=test upgrade head`, and it stays empty: each test's writes are rolled back, and nothing ever deletes from it. State on 29 Nov: created by Raj, built by the migrations to `0005` (`alembic check` clean), empty after every run.
- State on 29 Nov, after P1.2: local `compliance`, `compliance_eval` and `compliance_test` are at `0005` (`governance_events` and its triggers; `alembic check` clean on each). Neon went to `0005` at Ship 2 (29 Nov), before the backend deployed: without the table, every governance change would return 500.
- State on 30 Nov, after P2.1: local `compliance`, `compliance_eval` and `compliance_test` are at `0006` (`alembic check` clean on each). In the first two, `gdpr_ch3.txt` is a regulation, with migration 0006's event; the test database stayed empty. Neon stays at `0005` until Ship 3, where `alembic upgrade head` must run before the backend deploys: without the column, `/documents` and every upload would return 500.

## Evaluation

- From P0.1 the eval calls the same function as `/query`, against a dedicated local eval database seeded to a fixed governance state, with a fixed "today".
- The eval database is `compliance_eval` (`EVAL_DATABASE_URL` in `.env`); the scripts refuse any other database name and any `neon.tech` host. Its schema comes from `alembic -x db=eval upgrade head`; `seed_eval_db.py` sets the rows and their content (from `documents/`, through `upload.extract_text`). The eval date is fixed at 2026-11-18. The labels in `evals/questions_v2.py` are frozen since the P0.1 baseline.
- The cache key covers everything that can change a result: question, the exact chunk ids and hashes sent, prompt-template hash, model name.
- Gemini 429/503: retry with exponential backoff. If it still fails, record the question as **failed** — reported separately, never scored as a wrong answer, never dropped. Every configuration is reported over the same denominator.

## Working on a task

1. Read the task in `UPGRADE_PLAN.md`. Inspect the code it touches before proposing anything.
2. Propose a plan — files to change, tests to add, risks — and **wait for Raj to say go**.
3. Implement in small steps. Run `pytest` (from P0.6). Run the eval when the task says so and show the numbers beside the previous run.
4. Append an entry to `docs/decisions.md`: **Context · Decision · Alternatives considered · Consequences and limitations · How it was verified**.
5. Update "Known limitations" in `readme.md` when the task fixes or creates one, and keep "How it works today" and the Files table in this file current.
6. Finish with: what changed, in plain language; how Raj can verify it by hand; what could break.
7. Commit only when Raj says so: one task, one commit per repo, message like `P1.2: require a reviewer token for governance changes`. Then tick the task's box in `UPGRADE_PLAN.md` and add one line under it: the commit hash and anything the next task must know.

Explain in plain language, and define any term an early-career engineer might not know the first time it appears (for example: migration, idempotent, lifespan handler, timing attack).
