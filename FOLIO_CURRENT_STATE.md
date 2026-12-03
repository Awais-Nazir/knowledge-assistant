# Folio Current Project State

**Audit date: 26 November 2026.** This report describes the two local repositories on `feature/folio`, including uncommitted changes.

## Where we are today

Folio is currently a **private document-chat app**. A user can register, sign in, upload documents, wait for them to be processed, ask questions, read the supporting passages, and manage saved conversations. The local working copies also contain a landing-page AI demo and password recovery. The demo answers from two hard-coded fictional policies. It is separate from a customer chatbot.

- **Frontend:** 8 pages covering the landing page, sign-in, registration, recovery, and the private workspace.
- **Backend:** 20 API operations across 17 paths in the working copy. The branch contains 16 committed operations and four local operations.
- **Database:** 7 application tables covering users, refresh tokens, documents, extracted chunks, private chat sessions, messages, and conversation summaries.

## 1. Repositories

| Repository | Current checkout | Committed difference from the cached `origin/main` | Important working-copy changes |
| --- | --- | --- | --- |
| `knowledge-assistant` | `feature/folio` at `dc8da10` | 1 branch-only commit and 8 remote-main-only commits. Cached `origin/main` is `6d75d00`. | Public demo, product info, password recovery, Redis rate limiter, document selection and limits, page-aware extraction, PostgreSQL keyword search, and a new index migration. The Makefile case rename is staged. |
| `ka_front-end` | `feature/folio` at `c406807` | 2 branch-only commits and 0 remote-main-only commits. Cached `origin/main` is `20caef0`. | Live policy demo, recovery pages, product-info hook, ready-document selection, dynamic upload limits, and paginated document fetching. There is an untracked TypeScript build-cache file. |

Both `feature/folio` branches lack an upstream and have uncommitted work. The remote refs above are the last ones available locally. The backend commit adds structured chat events and saved citations. The frontend commit consumes that stream and adds passage previews and guided onboarding. Cached backend `origin/main` streams raw text followed by `[DONE]`. The `feature/folio` frontend parser expects JSON events and a `done` event.

The reported live site is `folio.awaisnazir.tech`. The deployed commits, migration revision, provider settings, and live account and document counts were not verified in this local audit.

## 2. Frontend

The frontend is a **Next.js 16.2.6 App Router** project with React 19, TypeScript, Tailwind, and Radix/shadcn-style components. It calls FastAPI directly. `NEXT_PUBLIC_API_URL` supplies the backend base URL and falls back to `http://localhost:8000/api/v1`. No Next.js API route handlers are present in the checkout.

### Page inventory

| Route | What someone can do today in the working copy | Status |
| --- | --- | --- |
| `/` | Read about Folio, see workflow and FAQs, try a streamed answer about two fictional travel policies, and see product limits and providers when the backend responds | Page committed, live demo and dynamic info local |
| `/auth/register` | Create an account using name, email, and password, then go to sign-in | Committed, uses the current backend login system |
| `/auth/login` | Sign in by email and password | Committed, forgot-password link local |
| `/auth/forgot-password` | Request a password reset when email delivery is configured, or see a support message | Untracked local page |
| `/auth/reset-password` | Open a reset link and set a new password | Untracked local page |
| `/dashboard` | Redirect to the document library | Committed |
| `/dashboard/documents` | Upload, view processing status, open extracted passages, start a chat about a ready file, delete a document, or add the fictional sample | Library and passage preview committed. Page labels, live limits, policy samples, and selecting a file for chat changed locally. |
| `/dashboard/chat` | Start a conversation, read streamed answers and sources, reopen saved chats, search chat titles, rename or delete sessions, and select ready documents for a question | Session tools and structured streaming committed. Document selection and policy prompts are local. |

### What is connected

- **Auth:** `lib/auth-context.tsx` handles registration, sign-in, and profile loading. It stores the current profile and access and refresh tokens in browser `localStorage`. The dashboard guard redirects on the client. FastAPI checks protected requests independently. The frontend sign-out currently clears local state and does not call the backend revoke endpoint.
- **Documents:** `lib/documents-context.tsx` sends multipart uploads, fetches document list pages, and deletes files. The library polls every three seconds while a file is pending or processing. The preview shows extracted passages, not the original PDF layout. The local UI shows page numbers when available and uses a passage label otherwise.
- **Chat:** `lib/chat-context.tsx` tracks sessions and current messages. It reads streamed tokens and source metadata through `lib/chat-stream.ts`, keeps partial text on interruption, and requires a completion event. Chat search filters saved session **titles** in the browser. It does not search the contents of all messages. The detail endpoint returns the latest 50 messages without a page control for older messages.
- **Public sample:** `components/workspace-example.tsx` calls the public `/demo` endpoint. The library's guided upload uses sample text from `/product-info`.
- **Hosting and analytics:** The frontend README documents Vercel deployment. Production builds mount Vercel Analytics in the root layout.

Main entry points: [App Router](../ka_front-end/app), [API client](../ka_front-end/lib/api.ts), [chat state](../ka_front-end/lib/chat-context.tsx), and [documents state](../ka_front-end/lib/documents-context.tsx).

## 3. Backend and processing

The backend uses **Python 3.12, FastAPI, SQLAlchemy's async API, PostgreSQL with pgvector, Alembic, Redis, and Celery**. The API and worker use a shared uploads directory. Configuration is read from environment variables and `.env`.

| Part | Current behavior in the working copy |
| --- | --- |
| Account and session management | Registration lowercases email and stores a bcrypt password hash. Login issues app-signed HS256 access and refresh JWTs. Defaults are 30 minutes for access and 7 days for refresh. Refresh tokens are stored in PostgreSQL and can be revoked. Signed-in routes check the user is active. Local access tokens carry a password-version marker. |
| Password recovery | Local routes store a digest of a single-use reset token in Redis for 30 minutes, send a reset link through SMTP, and revoke refresh tokens after a successful reset. Request throttles are in Redis. Real delivery depends on environment configuration and was not tested. |
| Uploads | A signed-in user sends a PDF, DOCX, or TXT file. The API checks the supplied content type and file-size limit, saves bytes on disk, creates a `PENDING` row, commits it, and queues a Celery job. The working copy caps the number of documents per user. |
| Ingestion | The worker moves a document through `PROCESSING` to `READY` or `FAILED`. It extracts text, chunks it, creates embeddings in batches of 64, writes the search records, and reports errors. Local PDF extraction tracks page numbers, and text-free files fail with an OCR message. There is no OCR stage. The job is configured for up to three retries. |
| Retrieval and generation | The current working copy embeds the question, searches by vector similarity and PostgreSQL keywords, combines rankings, and uses FlashRank to choose up to five passages from up to 20 fused candidates. It builds a prompt with citations, the six most recent messages, and any saved summary. Committed code uses in-process BM25 keyword search. |
| Private chat persistence | The service creates or finds an owned session, saves the question, streams an answer, and saves the completed answer with citation evidence. The wire format is JSON over server-sent events: `session`, `sources`, `token`, `done`, and `error`. A conversation with at least 10 messages can trigger a separate model call to update its summary. |
| Ownership | Documents, passages, and sessions use owner checks in the backend. The local document-selection feature checks explicitly chosen IDs are owned and `READY`. The schema uses `users.id` as the ownership root. |
| Demo and product info | The local demo uses two hard-coded policy texts and sends no private files to the model. It is capped at 10 requests per hour per rate-limit identity. Product info reports configured limits, supported formats, providers, sample text, and whether password recovery is configured. |
| Status, errors, and logging | `/health` checks PostgreSQL and Redis. Startup checks the database. Request middleware adds a request ID and logs method, path, status, and duration. App errors use a JSON response, and generic exceptions hide details when `APP_ENV=production`. |

### Current limits and configuration

| Item | Working-copy default or observed setting |
| --- | --- |
| Uploads | 50 MiB per upload, up to 500 PDF pages per file, 5,000 chunks per document, and 200 documents per user by default. Supported formats are PDF, DOCX, and TXT. |
| Message size | Private chat accepts up to 10,000 characters. The public demo accepts up to 2,000. |
| Rate limits | Redis throttles the public demo and password recovery routes. |
| Answer model | Code default is OpenAI `gpt-4o-mini`. The local backend `.env` selects Ollama `llama3.2`. |
| Embedding model | Code default is OpenAI `text-embedding-3-small` (1,536 dimensions). The local `.env` selects Hugging Face `BAAI/bge-small-en-v1.5` (384 dimensions). |

The committed migration declares `vector(1536)`. The locally configured Hugging Face model returns 384-dimensional vectors and the adapter passes them through. Those vectors are incompatible with the committed column and its index. The local `.env` selects production application mode and turns off debug. These are settings from the local file.

Provider factories implement **OpenAI or Hugging Face** for embeddings, **OpenAI or Ollama** for generation, and **FlashRank** for reranking. Broader provider names in example configuration are not implemented by the factory. [Provider factory](app/rag/factory.py) · [Configuration](app/core/config.py) · [Embedding worker](app/workers/embedding_tasks.py) · [Chat service](app/services/chat_service.py)

## 4. Exact API inventory

Counted from FastAPI's generated OpenAPI schema using the actual working-copy code and dummy local configuration. There are **10 POST, 7 GET, 2 DELETE, and 1 PATCH** operations. **Local only** means the route is wired into the working-copy app and its router is untracked. All routes below except `/health` are under `/api/v1`.

| Method | Full path | Access | Purpose | Availability |
| --- | --- | --- | --- | --- |
| GET | `/health` | Public | Report database and Redis health | Committed |
| POST | `/api/v1/auth/register` | Public | Create an email/password user | Committed |
| POST | `/api/v1/auth/login` | Public | Return access and refresh tokens | Committed |
| POST | `/api/v1/auth/refresh` | Refresh token in request body | Issue a fresh access token | Committed |
| POST | `/api/v1/auth/logout` | Refresh token in request body | Revoke a refresh token | Committed |
| POST | `/api/v1/auth/logout-all` | Bearer token | Revoke all refresh tokens for the current user | Committed |
| GET | `/api/v1/auth/me` | Bearer token | Return the current user's profile | Committed |
| POST | `/api/v1/auth/forgot-password` | Public, rate-limited | Request a reset link. Requires SMTP configuration. | Local only |
| POST | `/api/v1/auth/reset-password` | Valid reset token, rate-limited | Replace the password and revoke existing refresh tokens | Local only |
| POST | `/api/v1/documents` | Bearer token | Accept one multipart file and queue processing | Committed |
| GET | `/api/v1/documents` | Bearer token | List the user's documents with pagination | Committed |
| DELETE | `/api/v1/documents/{document_id}` | Bearer token and ownership | Remove the stored file, metadata, and chunk records | Committed |
| GET | `/api/v1/documents/{document_id}/passages` | Bearer token and ownership | Return extracted text in batches of 20 using an offset | Committed, page metadata added locally |
| POST | `/api/v1/chat` | Bearer token and ownership of an existing session | Stream a private answer. A new session is created if none is supplied. | Committed, document selection added locally |
| GET | `/api/v1/chat/sessions` | Bearer token | List the user's sessions with pagination | Committed |
| GET | `/api/v1/chat/sessions/{session_id}` | Bearer token and ownership | Return the session and up to 50 messages | Committed |
| PATCH | `/api/v1/chat/sessions/{session_id}` | Bearer token and ownership | Rename a session | Committed |
| DELETE | `/api/v1/chat/sessions/{session_id}` | Bearer token and ownership | Delete a session, its messages, and its summary | Committed |
| GET | `/api/v1/product-info` | Public | Return limits, sample documents, provider names, and recovery availability | Local only |
| POST | `/api/v1/demo` | Public, rate-limited | Stream a sample answer over fictional policies | Local only |

The cached backend `origin/main` has **15 operations**. The branch adds the document passage route, then the working copy adds the four local routes above. `/docs`, `/redoc`, `/docs/oauth2-redirect`, and `/openapi.json` are framework routes and excluded. Production mode disables the interactive docs. The app currently leaves `/openapi.json` configured. [Router registration](app/main.py) · [Router source](app/api/routers)

## 5. Database and storage

### PostgreSQL schema

The seven application tables below were verified against the imported SQLAlchemy metadata and the Alembic migration. All use a UUID primary key named `id`. `created_at` and `updated_at` are timezone-aware timestamps where both are present. `chat_messages.created_at` is a numeric Unix timestamp. Alembic's migration bookkeeping is separate from these seven tables.

| Table | All columns other than `id` | Relationships and important constraints |
| --- | --- | --- |
| `users` | `email`, `hashed_password`, `full_name`, `role`, `is_active`, `created_at`, `updated_at` | Unique indexed email. Password hash is required. Default role `user`, active by default. |
| `refresh_tokens` | `user_id`, `token`, `is_revoked`, `expires_at`, `created_at` | Indexed user foreign key. Token is stored as text with a unique index. Default `is_revoked=false`. |
| `documents` | `user_id`, `filename`, `original_name`, `mime_type`, `file_size`, `storage_path`, `status`, `error_message`, `chunk_count`, `created_at`, `updated_at` | Indexed owner and status. Size is stored in bytes. Status is a PostgreSQL enum: `PENDING`, `PROCESSING`, `READY`, `FAILED`. `error_message` is optional. |
| `document_chunks` | `document_id`, `user_id`, `chunk_index`, `content`, `embedding`, `metadata`, `created_at`, `updated_at` | Indexed document and user foreign keys. `embedding` is nullable `vector(1536)` with an IVFFlat cosine index. `metadata` is JSONB. The worker stores the filename and, for newly processed PDFs in the local version, a page number. |
| `chat_sessions` | `user_id`, `title`, `created_at`, `updated_at` | Indexed owner. Title defaults to `New conversation`. The current chat service derives a new session's title from the first message. |
| `chat_messages` | `session_id`, `role`, `content`, `citations`, `token_count`, `created_at` | Indexed session foreign key. Citations are optional JSONB and can contain copied passage text. `token_count` defaults to zero and is not populated from the provider today. |
| `conversation_memory` | `session_id`, `user_id`, `summary`, `summarized_up_to`, `created_at`, `updated_at` | One summary per session, enforced by a unique session index. User and session foreign keys. |

Owner-linked SQL rows cascade on deletion. Deleting a session cascades to its messages and memory. Deleting a document cascades to its chunks. Citations and conversation summaries can contain copied text. They have their own lifetime and are not automatically removed when the source document is deleted.

### Where other data lives

- **Uploaded files:** stored under the configured local uploads directory using a user-scoped path and generated filename. PostgreSQL holds metadata and the storage path. Production Compose shares an uploads volume between the API and worker. No object storage implementation was found.
- **Redis:** separate configured URLs for the app, Celery broker, and result backend. The local changes also put short-lived password reset records and rate-limit counters here.
- **Browser:** the current frontend stores auth tokens and a profile in `localStorage` and keeps document and chat UI state in React.

### Migrations and database evidence

1. `e1febc1b9225` is the committed initial migration. It enables `vector`, creates the enum and seven tables, and adds indexes.
2. `f01020261114` is an untracked child migration. It adds a PostgreSQL GIN full-text index on chunk content. It adds no tables or columns.

The local Docker Desktop engine responded to inspection, but no `ka_` containers were running. Schema inspection was performed from source and ORM metadata. No database was started or migrated during the audit. **Live rows, applied migration revisions, and existing vector dimensions remain unverified.** [DB models](app/models) · [Migration files](alembic/versions)

## 6. Infrastructure and verification

- **Local development:** `docker-compose.yaml` supplies PostgreSQL 16 with pgvector and Redis 7. The Makefile has commands for running the API and worker, applying migrations, and testing.
- **Deployable backend setup:** `docker-compose.prod.yml` defines the API, Celery worker, PostgreSQL, Redis, and nginx. The API startup applies migrations and starts two Uvicorn workers. Celery uses a solo pool. nginx is configured for `api-ai-rag.awaisnazir.tech`, a 55 MB request body limit, unbuffered SSE, and a 300-second upstream read timeout. The Compose file publishes both nginx and the API port. HTTPS termination, backups, and monitoring were not established from these files.
- **Build and CI:** The backend has a Python container image and a GitHub Actions workflow for `dev` and `main`. The workflow installs dependencies, runs Ruff lint and format checks, and calls pytest with database and Redis services. The frontend has Next build scripts and both npm and pnpm lockfiles. No frontend CI workflow was found.

| Check run during this audit | Result |
| --- | --- |
| FastAPI OpenAPI inventory and SQLAlchemy metadata import | Passed. 20 operations, 17 paths, seven application tables. Used dummy connection settings without starting the app lifespan. |
| Backend local tests and basic checks | **13 unittest tests and 3 direct basic checks passed.** Coverage includes SSE shape, source persistence, document scope, page extraction, and mocked password recovery. The repo virtual environment lacked pytest and Ruff, so the configured CI commands could not be reproduced there. |
| Frontend stream tests | **4 passed.** Cover byte boundaries, Unicode, interrupted streams, server errors, and token refresh. |
| Frontend direct TypeScript check | Passed with `tsc --noEmit --incremental false`. Next's build configuration has `ignoreBuildErrors` enabled. |
| Frontend lint | `npm run lint` could not run because ESLint was unavailable. |
| Full integration | The audit used code imports, isolated tests, and a TypeScript check. It did not exercise an end-to-end run with a database, worker, model provider, mail service, and web frontend. |
