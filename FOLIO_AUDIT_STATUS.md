# Folio audit follow-up

Reviewed against both `feature/folio` repos on 29 November 2026. The fixes in this review were tested locally. GitHub and production checks refer to the release already published.

| # | Finding | Result |
| --- | --- | --- |
| 1 | Merge and confirm production | Both GitHub branches were checked. Backend `main` is 19 commits behind `feature/folio`. Frontend `main` is 13 commits behind. The public frontend returned 200 and the backend reported healthy database and Redis dependencies. Production commit verification requires the VM and Vercel deployment details. |
| 2 | Continuous integration | Existing backend Actions passed for `745201e`. PRs targeting `feature/folio` now also trigger CI locally in the workflow definition, and the test job uses a dummy OpenAI key. The new frontend workflow uses the npm lockfile, checks the loader, runs the stream tests, and builds Next.js. It will run on GitHub after push. [Published backend CI run](https://github.com/Awais-Nazir/knowledge-assistant/actions/runs/46189690755) |
| 3 | Keyword search | Replaced all-word matching with an OR query across meaningful terms. PostgreSQL integration tests show that a single question can match separate chunks while preserving owner, publication, and readiness filters. |
| 4 | Dates and contact details | Tightened detection around phone formats and currency. Hosted chat tests verify that dates, timestamps, and prices reach the owner inbox normally. Email and regional phone formats still trigger redaction. |
| 5 | Publisher verification | Publishing still makes a fresh Clerk check. Public requests reuse a positive result for up to ten minutes. Once it expires, a Clerk failure stops access. Test cases cover warm cache, expiry, and revoked verification. |
| 6 | Structured answers | Hosted replies request a strict schema and keep local validation before any text is displayed. Invalid responses still refund the message and emit a distinct diagnostic without response text. Stream tests also cover usage metering. |
| 7 | Relevance gate | Added a configurable check that returns the fallback when all dense matches are weak and none has keyword evidence. The local test checks that no model call or unreviewed inbox entry results. The gate defaults to disabled pending calibration. FlashRank alone performed poorly across the three languages. Automatic review rejected sending the local fixture to the external embedding API, so the gate was verified with local scores. |
| 8 | `www` and bare domains | A new owner setting permits the exact alternate hostname when the business uses both. Existing installations start with one origin. Browser and API checks covered both approved versions, an unrelated hostname, and switching the option off. |
| 9 | Abuse protection | Public widget and hosted turns share a configurable per-bot cap, initially 25 requests per hour. Added an IP limit to frame configuration. Turnstile remains an option if actual abuse warrants it. |
| 10 | Backup interruption | The existing timer runs at 04:00 Pakistan time. The database and upload archive use a short write pause for consistency. |
| 11 | Restore and backup alerts | The earlier Windows restore verified three referenced uploads from the Drive archive. The new optional heartbeat reports success after the encrypted copy and retention checks pass. Its ordering, dry-run behavior, and failure behavior passed a local shell fixture. The live monitor needs its private URL in the VM backup environment. |
| 12 | Container startup and permissions | Pinned uv, bundled FlashRank, and set UID/GID 10001 for the app and worker. The Docker smoke test loaded FlashRank without networking and wrote to uploads as the non-root user. The existing Azure uploads volume needs a one-time ownership update before cutover. |
| 13 | Worker queues | The production worker uses a solo pool on the 1 GB VM. Queue separation belongs with the capacity upgrade so ingestion and scheduled work can run independently. |
| 14 | Multilingual eval | Added multi-page fictional clinic material, holiday dates, and unsupported questions in English, Urdu, and Roman Urdu. The offline test verifies the seeded chunks and page metadata. Pre-deploy live model comparison needs provider authorization and representative clinic PDFs cleared for use. |
| 15 | Public legal and contact links | Added Privacy, Terms, and Contact from the homepage. Checked both public routes and the contact link at 320 px and desktop. Folio owner review is needed before publishing the policy text. |
| 16 | Account deletion | An authenticated owner can request deletion with typed confirmation. The API disables the account immediately, and the worker cleans up the identity, files, and workspace data with retries. Integration tests cover another account remaining intact and unsigned, stale, and duplicate webhook deliveries. The production Clerk endpoint needs a signing secret and a delivery test. |
| 17 | Manual billing | Usage links to an upgrade page with email, optional business WhatsApp, and instructions for paying a confirmed quote by Raast. Browser tests used a fictional WhatsApp number. A live contact number and approved quote details come from the business owner. |
| 18 | Repository hygiene | Removed the committed zip, duplicate pnpm lockfile, and stale implementation notes. The frontend docs now use npm. Branch cleanup depends on completing the merge and checking which branches are still in use. |
| 19 | Legacy authentication | Clerk mode already disables the legacy API routes and redirects the password recovery pages. Remove the old implementation after checking for production accounts without a Clerk ID and resolving any access they still need. |

## Verify the exact Azure release

These commands are read-only and can run on the Azure VM.

```bash
git -C "$HOME/folio-release" log -1 --format='%h %s'
docker inspect --format '{{.Name}} {{.Config.Image}} {{.Image}}' ka_app ka_worker
```

Compare the frontend against the commit shown under the active production deployment in Vercel. The new backend migrations end at `f02020261129`. Follow the production runbook for the backup, uploads volume permissions, and smoke tests before promoting a frontend that uses the new backend.

## Final local verification

- PostgreSQL migrated to `f02020261129`. The complete backend suite passed 57 tests and 18 subtests. Ruff passed for the app and the changed tests.
- The frontend passed a clean npm install, six stream tests, a production build, and browser flows on phone, tablet, and desktop. The webhook and account purge were tested on synthetic identities with mocked Clerk deletion.
- The final backend image passed an offline reranking and upload-permissions smoke test. The backup heartbeat was tested against fixture commands without contacting Drive or a monitor.
