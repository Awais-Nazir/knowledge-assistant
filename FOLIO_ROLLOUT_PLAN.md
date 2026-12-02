# Folio rollout plan

Updated 28 November 2026. Applies to `feature/folio` in `knowledge-assistant` (FastAPI backend and infrastructure) and `ka_front-end` (Next.js frontend). The [current-state audit](FOLIO_CURRENT_STATE.md) describes the existing code. Use this plan for implementation order and acceptance checks.

## Target for the first pilot

A Pakistani clinic owner can sign in, upload approved public FAQs, ask private questions, preview the chatbot, and share a Folio link on WhatsApp. Visitors can ask administrative questions without an account. The clinic can review recent questions, see its daily usage, and pause public access. Folio can recover from a failed deployment and stop AI spending if it reaches the budget.

The hosted link comes first. Phase 3a and the pre-pilot checks in Phase 4 are required before sharing a link with real visitors. The website bubble in Phase 3b can ship during the pilot. Start outreach during Phase 1.

## Launch rules

| Area | Pilot rule |
| --- | --- |
| Owner sign-in | Clerk Hobby, prebuilt sign-in with Google and an email code. Verified email is required to go live. |
| Free bots and domains | One bot per account and one allowed website domain per bot. The hosted link is opt-in and can be disabled independently of the bubble. |
| Free daily usage | 50 messages per account, shared across private chat, dashboard preview, hosted link, and website bubble. Resets at midnight in the owner's configured time zone. |
| Free uploads and storage | Three uploads per day, 10 MB per PDF, and 10 stored pages across the account. PDFs must contain selectable text. Deleting a file frees stored pages. Re-uploading uses another daily upload. |
| Owners' private chats | 30 days on Free, with an option to delete sooner. |
| Visitor Questions inbox | Available on Free. Show the masked question, time, and answer status for seven days, with an option to delete sooner. Retain full replies only as needed for short-lived session memory. Expire that memory after 30 minutes of inactivity. |
| Public branding | Powered by Folio on Free. |
| AI budget | US$100 per month across Folio's paid AI activity. Owners see messages. Folio tracks billed tokens and applies daily token and monthly spend controls. |
| Model and payments | Pilot GPT‑6 Luna once it passes the checks below. Collect paid pilot invoices manually via Raast merchant QR or bank transfer. |

## Phase 0 — Deployment and recovery baseline

**Estimate:** 1–2 focused days. Allow extra time for a required provider or data migration.

1. Review both working trees, stage the intended changes, integrate each repo's latest `main` into `feature/folio`, and get CI green on the merged result. Record the currently deployed frontend and backend revisions, database migration revision, and rollback steps. Keep the public demo disabled if it would otherwise make unmetered model calls.
2. Confirm the live setup the owner reported. The API subdomain under `awaisnazir.tech` uses a DNS A record pointing to the server, and nginx handles HTTPS. Inspect the active nginx configuration to confirm where TLS terminates, how the certificate renews, and that HTTPS and streaming work through the public hostname. Remove the API's host port mapping if nginx reaches it over Docker's internal network. Bind it to `127.0.0.1` if a host-level proxy needs that port.
3. Check the effective answer and embedding providers and model names in the running API and worker. The repository defaults to OpenAI, while the local environment uses Ollama and Hugging Face. Verify the production vector schema and the model that generated existing vectors. If the embedding model or dimension needs to change, plan and verify re-embedding before switching retrieval to the new model.
4. Keep Folio's production OpenAI usage in the project covered by the US$100 budget. Enable the project's enforceable spend limit and alerts at 50% and 80%. Leave a buffer for in-flight calls and the provider's enforcement delay when implementing the app-side stop in Phase 2. [OpenAI spend limits](https://developers.openai.com/api/docs/guides/spend-limits)
5. Check memory and disk headroom and add swap on the small VM where appropriate. Rotate the active Postgres credential and update the API and worker together. Configure nightly encrypted, off-VM backups for Postgres and uploaded files. Restore a backup to an isolated environment before the first production migration and open a restored file through the app.
6. Configure `gpt-6-luna` in staging. Verify supported request parameters, output limits, and streaming through nginx, including citations, the completion event, and graceful failure. Run an upload, ingestion, and private answer against a sample PDF. Deploy the matching backend and frontend revisions after the smoke test and verify the live flow. Target the model switch before the 14 January 2027 shutdown of `gpt-4o-mini-2024-07-18`. [OpenAI deprecations](https://developers.openai.com/api/docs/deprecations)

**Done when** both repos have a reviewed, green deployment baseline, HTTPS and streaming work, the running providers are recorded, Luna passes the live smoke test, and a nightly backup has been restored successfully.

## Phase 1 — Clerk and workspace isolation

**Estimate:** 5–8 focused days.

1. Add Clerk to the frontend and FastAPI. Check the session JWT signature, issuer, expiry, and authorized frontend where applicable. Look up the local account by a unique `clerk_user_id`. Create the account and its first bot in an idempotent transaction so concurrent sign-ins create one of each. Use trusted Clerk state for the email-verification requirement.
2. Verify whether production contains any accounts or data that need preserving. Stage the authentication cutover with test accounts and a rollback path. Remove the custom auth endpoints, password recovery, and `refresh_tokens` in a migration after the Clerk cutover works and any data mapping is verified.
3. Add `bots` with an owner, public widget ID, publish controls, and settings for greeting, colors, fallback contact, and allowed domain. Keep documents and chunks owned by their workspace. Record each bot's selected documents in a `bot_sources` table. Files start private and must be ready before an owner can publish them.
4. Require an explicit scope for retrieval. Private chat uses the signed-in workspace's authorized documents. Public chat and owner preview use the bot's ready, published sources. Apply these restrictions inside both keyword and vector queries before ranking. No selected sources means zero results. Start with exact vector search for the pilot, and benchmark scoped queries before keeping or removing the IVFFlat index in a reviewed migration. [pgvector filtering](https://github.com/pgvector/pgvector#filtering)
5. Run CI tests for wrong-workspace access to files, passages, chats, and bot settings. Cover zero published sources, private and unpublished files, and public or preview follow-ups that must never use private history. Verify logout, expired sessions, and denied access with invalid tokens.

**Done when** an owner can sign up through Google or email code, receives exactly one bot, can upload and chat privately, and the isolation tests pass. Begin conversations with two or three Pakistani clinics during this phase.

## Phase 2 — Plans, daily quotas, and cost controls

**Estimate:** 4–6 focused days.

1. Add server-owned plan configuration, an account plan, and a plan expiry for manual billing. Enforce the Free rules first. Keep Starter and Pro pricing, quotas, and premium models provisional. Define how access falls back at expiry and let owners view and remove existing content if an account exceeds Free limits.
2. Enforce file size at upload and use bounded checks for file type, page count, encrypted or corrupt files, and usable text before embedding work. Count queued files against the stored-page allowance, and reserve upload and page capacity safely when uploads overlap. Release storage reservations on failure or deletion. A replacement still uses the daily upload allowance.
3. Reserve the shared message allowance atomically in Redis before any generation call. Return the message once if Folio fails to deliver a usable answer. Keep a separate record of provider costs, including failed calls that used tokens. Handle parallel requests, retries, and midnight while a request is still running. Ensure an owner changing time zones cannot receive a second allowance for the same active usage window.
4. Record provider, model, surface, request outcome, and available usage in `usage_events`. On streamed OpenAI replies, capture the usage event and handle interrupted streams with unknown usage conservatively. Check the hidden daily token allowance and the Folio-wide monthly spend stop before paid AI work. Include answers, retries, embeddings, summaries, and any public demo that makes paid calls. Provide a separate audited admin switch to pause public bots. [OpenAI streaming usage fields](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create)
5. Enforce the 500-character question limit on the server. Set explicit limits for source chunks, history, and billed output. Use Redis for generous per-IP bursts and per-session throttling. Scope trusted proxy headers correctly so rate limiting sees the visitor address. Use a short-lived visitor session token for the embed. Show owners a live usage meter and reset time, send one email at each threshold of 40 and 50 messages, and show visitors a polite try-again-after-reset message when the pool is exhausted.
6. Evaluate Luna against Sol on 25–30 real or representative clinic questions in English, Urdu, and Roman Urdu. Include citations, follow-ups, unsupported questions, and safe redirection when visitors ask for medical advice. Test ignoring unrelated instructions in documents or questions. Start with 4–5 chunks, a few recent exchanges, and a 300–400 billed-output-token target. Tune based on grounding, response time, and measured cost. Require all isolation tests to pass before choosing the pilot settings.

**Done when** server tests cover quotas, concurrent requests, failures and resets. The meter and threshold emails work, the monthly spend stop covers all AI entry points, and Luna passes the agreed pilot evaluation.

## Phase 3a — Hosted link and Questions inbox

**Estimate:** 5–7 focused days.

1. Build the owner flow to choose ready sources, confirm that visitors may see excerpts, and preview with the public retrieval scope and the same daily pool. Let owners enable and disable the hosted link separately. Unpublishing a source must take effect for new answers and invalidate public session context that could still contain that source.
2. Give each hosted chat an unguessable, revocable link and set `noindex`. Anyone with an active link can use it. On public requests, confirm the bot and surface are enabled and the owner is verified before loading the published sources. Enforce the pool, token controls, and rate limits. Apply the Free branding and show the owner's contact fallback when the bot lacks a supported answer.
3. Use only approved clinic administrative FAQs, such as hours, location, and how to book. Ask visitors to avoid sensitive details before they type. Route medical questions and personal details to the clinic's normal contact channels. Mask obvious personal contact details before inbox storage and keep question text out of routine logs and error reporting. Explain that the AI provider processes questions and relevant excerpts and has its own retention policy. [OpenAI data controls](https://developers.openai.com/api/docs/guides/your-data)
4. Use Redis for visitor memory with a 30-minute inactivity expiry, scoped to the bot and session. Keep a separate owner-only inbox with the masked question, timestamp, and answer status. Hide expired questions on read and run a cleanup job to remove them after seven days. Let owners delete questions sooner. Keep service failures and quota events out of the unsupported-question count. Use fictional data in any clinic sample on the landing page.

**Done when** a test owner can share the link on WhatsApp, a visitor can get a grounded answer, and the owner can find the question and disable the link. Real visitor traffic also requires the Phase 4 pre-pilot gate.

## Phase 3b — Website bubble

**Estimate:** 3–5 focused days. Can run during the hosted-link pilot.

1. Provide one small loader snippet, a first-party iframe route, and instructions the owner can follow or forward to their web editor. Set the iframe's per-bot `Content-Security-Policy: frame-ancestors` from the allowed website origin. Keep authorization and spend controls on the API. Support the same source scope, privacy notice, inbox, and message pool as the hosted link.
2. Add an installation check-in after the widget loads and display its reported host and last-seen time. Build pause/resume, greeting, and color settings. Pausing the bubble leaves the hosted link available if the owner has enabled it. Customers install the snippet without changing their DNS.

**Done when** an allowed external test site can load and use the bubble, a disallowed site cannot frame it, and the owner can check installation and pause the bubble without reinstalling it.

## Phase 4 — Operations before and during the pilot

**Estimate:** 4–6 focused days across both parts. Start the pre-pilot checks alongside Phase 3a.

### Required before real traffic

- Publish Folio's Terms and Privacy pages and verify the visitor notice. Have a working, tested deletion process covering account data, files, embeddings, private chat, the visitor inbox, and active sessions. Document backup expiry and provider retention accurately. An operator-assisted process is sufficient for the closed pilot if owners know how to use it.
- Run an uptime check and set up error alerts with visitor questions and document contents excluded from reporting. Verify the backup schedule and repeat the restore drill after significant schema changes. Have a rollback procedure and a public pause switch the operator can use promptly.
- Test a representative upload while chats are streaming. Use a controlled 20-concurrent-chat staging test to check response latency, memory, and CPU headroom, including CPU credits if the VM is burstable. Upgrade the VM before sharing real links if it cannot handle pilot traffic with headroom, then repeat the test.
- Prepare the manual invoice flow, Raast merchant QR or bank transfer details, and a WhatsApp contact. Use an invoice reference, verify receipt against the merchant or bank statement, and record the paid term and expiry. Tell clinics what the paid pilot includes before they pay.

### Can continue during the pilot

- Build a simple admin page for setting plans and expiry, pausing individual bots, and reviewing usage. Add the billing page and self-service account deletion if the operator is handling these safely during the pilot.
- Review costs, errors, memory and disk trends, backup success, and inbox cleanup during the pilot. Use recorded usage to refine the hidden limits before broadening access.

**Done when** the operator can detect a problem, pause service, restore data, process a deletion request, and verify a manual payment. Complete the items in the first subsection before real visitor traffic.

## Phase 5 — Four-week clinic pilot

1. Recruit two or three Pakistani clinics in one segment. Aim for three if using the proposed success rule. Start outreach, NTN and Raast merchant setup, and Terms and Privacy drafts during Phase 1. Offer a screen share to help each clinic prepare its FAQs and publish the hosted link.
2. Offer a paid pilot from week one and track whether clinics pay, publish, and keep getting visitor questions. Each week review active clinics, genuine visitor questions, unsupported topics, support time, and costs. Keep outreach to UK studios in discovery while the live pilot runs locally.
3. At week four, use the proposed target of at least one paying clinic and at least two clinics reaching 20 genuine visitor questions per week. If only two clinics enroll, agree how to interpret the target before launch. Use the results to decide Starter pricing and quotas and whether a Pro tier or Insights is justified.

## Timing and scope decisions

- Use 150 focused hours to the end of Phase 3a as a working estimate, roughly 6–7½ weeks at 20–25 hours per week. Re-estimate after Phase 1. The pre-pilot work in Phase 4 can overlap with Phase 3a and may extend the real-traffic launch date.
- If time runs short, cut custom colors and the landing-page demo first, then defer the website bubble. Keep the basic Questions inbox so the hosted-link pilot tests whether owners get value from visitor questions. Preserve the launch checks for isolation, privacy, cost, and recovery.
- Defer the WordPress plugin, scanned-PDF support, model upgrades, Pro Insights, and automated payment integrations until pilot demand and measured costs support them. Referrals are out of scope for launch. Keep a 14- or 20-day trial as a future option if Free becomes too costly. Set any idle-account deletion rule only after deciding how bot activity and owner warnings should work.
