# Folio implementation notes

Branch: codex/folio-improvements (one branch in each repository).

Deploy the backend and frontend together: the chat endpoint now sends JSON SSE
events with types session, sources, token, done, and error. Token text is JSON
escaped so newlines, whitespace and Unicode survive transport. The frontend
checks for a completion event and retains partial text on interrupted streams.

New answers persist the retrieved passages in the existing citations JSONB
column; no schema migration is required. Old answers with null citations cannot
be retroactively verified and remain without source controls. Page numbers are
shown only when present in extraction metadata; the current ingestion pipeline
does not retain PDF page numbers. Sources display original chunk text instead.

Document previews are paginated extracted passages and enforce document/user
ownership before querying chunks. They are not a PDF layout viewer.

The library provides a real fictional sample upload, a fresh-chat action, and
document previews. The public example is explicitly labeled as prepared answers.
The landing page explains processing and saved-chat retention; legacy DOC
support was removed from claims because the backend rejects that format.

Remaining operational validation: test with a local database, worker, and AI
provider configured for development, including an actual uploaded PDF and a
live stream through the deployment proxy. Do not use production data for this.
Password-reset email delivery and commercial pricing are not configured by this
change. No invented pricing, deletion guarantees, or security claims were added.
