# Demo payment and activation flow

This is a demo launch gate, not a payment processor or proof of purchase. The
placeholder bank and Raast references displayed by the frontend cannot be used
to transfer money. Approval does not grant paid quotas or change account plans.

Deploy the backend and frontend together. Before starting the updated API:

```sh
alembic upgrade head
```

The migration adds activation fields to users. Existing accounts default to
`not_required`, so existing trial/workspace publishing behavior is preserved.
Production Compose applies the reviewed additive f031 migration before starting
the updated API; deploy the API/worker together. Existing auth/provider keys remain.

After signup/sign-in, the selected plan's payment screen sends the authenticated
`POST /api/v1/activation/demo` request with `{"plan":"starter","demo":true}`.
The server records a pending request. Setup, documents and private previews remain
available; publishing links, enabling widgets and public visitor requests are
blocked server-side while pending. The frontend also explains the restriction.

An authenticated administrator can read `GET /api/v1/admin/activations`, then
approve a request using `POST /api/v1/admin/activations/{user_id}/approve-demo`.
An owner cannot approve themselves. Approval is idempotent; revisiting the
payment screen cannot move an approved workspace back to pending. Demo review
time is shown as **within 24 hours**; it is an illustrative estimate, not automatic
approval. Change `DEMO_REVIEW_HOURS` and the pending-message copy for actual terms.

The dashboard checks status every 30 seconds while visible and on window focus.
An approval displays an activation notification and refreshes launch permission
without replacing setup edits in progress. Publishing still requires the normal
verified-account and ready-source checks.

Activation emails use the configured notification provider (production SES from
hello@saswares.com), the Celery worker and Celery beat.
The `send-activation-emails` scheduled task retries delivery from persisted
unsent approval records every minute. It marks email delivery only after the
SMTP call succeeds. The dashboard distinguishes queued and sent emails.
