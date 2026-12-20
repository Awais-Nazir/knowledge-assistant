# Folio production rollout

Folio serves the frontend at `https://folio.awaisnazir.tech` on Vercel and
the API at `https://api-ai-rag.awaisnazir.tech` on Azure. Deploy matching
`feature/folio` revisions from both repositories in one maintenance window.
Use a separate release worktree to preserve the VM checkout that currently
holds the working HTTPS configuration and Certbot files.

## 1. Prepare Clerk and Vercel

1. In Clerk, create the **Production** instance for the Folio frontend.
   Follow its Domains screen, copy the displayed DNS records into Cloudflare,
   and wait for Clerk to verify them. Enable email verification and the email
   verification code sign-in method. [Clerk production guide](https://clerk.com/docs/guides/development/deployment/production)
2. For Google sign-in, create a Google OAuth Web application. Use
   `https://folio.awaisnazir.tech` as its JavaScript origin and copy the redirect
   URL from the **production** Clerk Google connection. Install the Google
   credentials in Clerk and publish the Google OAuth app before onboarding
   customers. [Clerk Google setup](https://clerk.com/docs/guides/configure/auth-strategies/social-connections/google)
3. In Vercel's existing Folio project, open **Settings → Environment
   Variables** and set these for **Production**. Use Node.js 24.x, select
   Next.js as the framework preset, and use the repository's `npm ci`
   install command. Record the deployment currently assigned to
   `folio.awaisnazir.tech` for rollback.

   ```dotenv
   NEXT_PUBLIC_API_URL=https://api-ai-rag.awaisnazir.tech/api/v1
   NEXT_PUBLIC_AUTH_PROVIDER=clerk
   NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY=pk_live_REPLACE_ME
   ```

   Clerk's server secret belongs in the Azure backend. Keep the publishable
   key, backend secret, and backend issuer on the same Clerk instance. Set the
   issuer to the full HTTPS origin of Clerk's **Frontend API**, using the
   production dashboard's value without a path.

### Clerk production sign-in and verification email

Select the **Production** instance in the Clerk Dashboard. In **User & authentication**,
open the **Email** tab and enable **Email verification code** under **Sign-in with
email**. In the **Password** tab, turn off **Sign-up with password** and save.
Turning off **Require a password at sign-up** alone leaves passwords enabled as an
optional credential. Keep Google enabled under **Social connections**. Open Folio in
a private browser window and check Google and the email code flow after saving.

Clerk preserves passwords that existing users have already set. Check whether any
accounts rely on a password before planning a transition to email codes.
[Clerk sign-in settings](https://clerk.com/docs/guides/configure/auth-strategies/sign-up-sign-in-options#password)

To receive deletions made in Clerk, subscribe the production instance to
`user.deleted` at `https://api-ai-rag.awaisnazir.tech/api/v1/webhooks/clerk`.
Put the endpoint's signing secret in the backend environment as
`CLERK_WEBHOOK_SIGNING_SECRET`. Verify the endpoint on a development instance
with a disposable account. Confirm the Celery worker and beat are running so
queued deletions are retried. After a restore, reconcile accounts deleted since
the backup before re-enabling public chat.
[Clerk webhook setup](https://clerk.com/docs/guides/development/webhooks/overview)

In the production application settings, set the display name to **Folio** and upload
the Folio logo under **Branding**. This updates the application name and logo in
Clerk's email branding.

Under **Emails**, edit the email verification code template. Keep **Delivered by Clerk**
enabled. Set the subject to **Your Folio verification code** and use
**Your sign-in code** as the heading. Keep the existing code variable and expiration
copy. Use **Enter this code in Folio to continue.** above the code, and
**If you didn’t request this code, you can ignore this email.** below it.
Use the editor controls for a white card, a warm background (`#f7f6f2`), and
Folio blue (`#314dd5`) for the heading or code. The Clerk editor generates table-based
HTML. Preview the desktop and mobile layouts, save, and request a real code from a
signed-out test account. Check receipt and legibility in Gmail and Outlook when
both inboxes are available. [Clerk email templates](https://clerk.com/docs/guides/customizing-clerk/email-sms-templates)

## 2. Prepare the Azure release

Run this from SSH on the Azure VM. The commands assume the container names
in the current live installation and the existing `~/knowledge-assistant`
checkout. Check that the Docker project label is populated before continuing.

```bash
cd ~/knowledge-assistant
project="$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' ka_postgres)"
test -n "$project" && test "$project" != '<no value>' && printf '%s\n' "$project"
git rev-parse HEAD
git status --short
free -h
swapon --show
df -h "$HOME"
docker system df
docker inspect -f '{{range .Mounts}}{{println .Name .Destination}}{{end}}' ka_postgres ka_app
docker exec ka_nginx nginx -t
docker exec ka_postgres psql -X -U postgres -d knowledge_assistant -v ON_ERROR_STOP=1 \
  -c "SELECT version_num FROM alembic_version;
      SELECT format_type(atttypid, atttypmod)
      FROM pg_attribute
      WHERE attrelid = 'document_chunks'::regclass AND attname = 'embedding';
      SELECT count(*) AS existing_accounts FROM users;"
```

The reported production embedder is `text-embedding-3-small` using 1,536
dimensions. The migration can also preserve historical 384-dimensional
vectors, in which case those documents use keyword search until re-embedded.
If the schema shows another vector dimension or you find accounts that need
to keep access, resolve that before switching authentication. Clerk
development users and legacy password accounts need explicit account linking.

Check that the API record in Cloudflare is **DNS only**, as expected by this
deployment. nginx forwards the immediate client address and Uvicorn trusts
only the nginx container. If you use a proxy in front of nginx, configure
trusted client-IP forwarding for that proxy before relying on per-IP limits.
Keep the existing certificate renewal schedule and ensure it reloads nginx
after successful renewal.

If swap is absent and the VM has enough disk space, add a swap file before the
deployment build. On the VM, first check that the path is unused:

```bash
if ! sudo test -e /swapfile && [ -z "$(swapon --noheadings --show=NAME)" ]; then
  sudo fallocate -l 2G /swapfile &&
    sudo chmod 600 /swapfile &&
    sudo mkswap /swapfile &&
    sudo swapon /swapfile &&
    printf '/swapfile none swap sw 0 0\n' | sudo tee -a /etc/fstab
fi
swapon --show
```

```bash
git fetch origin feature/folio
git worktree add --detach "$HOME/folio-release" origin/feature/folio
cd ~/folio-release
git rev-parse HEAD
install -m 600 "$HOME/knowledge-assistant/.env" .env
nano .env
```

Replace or add these keys in the release worktree's `.env`. Preserve a strong
existing `SECRET_KEY`. Enter secrets directly on the VM. Use a separate
sending-only Resend key scoped to `notify.awaisnazir.tech`.

```dotenv
APP_ENV=production
DEBUG=false
SECRET_KEY=REPLACE_WITH_EXISTING_SERVER_SECRET
AUTH_PROVIDER=clerk
CLERK_SECRET_KEY=sk_live_REPLACE_ME
CLERK_ISSUER_URL=https://REPLACE_WITH_PRODUCTION_CLERK_FRONTEND_API
CLERK_AUTHORIZED_PARTIES=https://folio.awaisnazir.tech
ALLOWED_ORIGINS=https://folio.awaisnazir.tech
FRONTEND_URL=https://folio.awaisnazir.tech
POSTGRES_PASSWORD=REPLACE_WITH_NEW_HEX_PASSWORD
DATABASE_URL=postgresql+asyncpg://postgres:REPLACE_WITH_NEW_HEX_PASSWORD@postgres:5432/knowledge_assistant
REDIS_URL=redis://redis:6379/0
CELERY_BROKER_URL=redis://redis:6379/1
CELERY_RESULT_BACKEND=redis://redis:6379/2
LOCAL_UPLOAD_DIR=/app/uploads
STORAGE_BACKEND=local
EMBEDDER_PROVIDER=openai
EMBEDDER_MODEL=text-embedding-3-small
LLM_PROVIDER=openai
LLM_MODEL=gpt-6-luna
OPENAI_API_KEY=REPLACE_WITH_FOLIO_PROJECT_KEY
AI_MONTHLY_BUDGET_USD=95
FOLIO_CERTBOT_DIR=/home/azureuser/knowledge-assistant/certbot
FOLIO_IMAGE=folio-backend:REPLACE_WITH_RELEASE_SHORT_SHA
SMTP_HOST=smtp.resend.com
SMTP_PORT=587
SMTP_STARTTLS=true
SMTP_USERNAME=resend
SMTP_PASSWORD=REPLACE_WITH_PRODUCTION_RESEND_KEY
SMTP_FROM="Folio <alerts@notify.awaisnazir.tech>"
```

With the same `project` variable from above, define this shell helper. Use it
for all release Compose commands in this SSH session. It retains the current
named volumes by using the existing project name.

```bash
folio_release() {
  test -n "${project:-}" && docker compose --project-name "$project" \
    --env-file "$HOME/folio-release/.env" --project-directory "$HOME/folio-release" \
    -f "$HOME/folio-release/docker-compose.prod.yml" "$@"
}
folio_release config --quiet
folio_release build app
cert_dir="$HOME/knowledge-assistant/certbot"
docker run --rm --network none \
  -v "$HOME/folio-release/deployment/nginx.conf:/etc/nginx/conf.d/default.conf:ro" \
  -v "$cert_dir/conf:/etc/letsencrypt:ro" \
  nginx:alpine nginx -t
```

Record the old `ka_app`, `ka_worker`, and `ka_nginx` image IDs with
`docker inspect --format '{{.Name}} {{.Image}}' ka_app ka_worker ka_nginx`.
Keep those images through the pilot. On the 1 GB VM the new Compose starts one
API worker and one Celery worker. Check memory, disk, and swap before building
and again during the first ingestion and chat.

## 3. Verify a backup before the first production migration

Use an `age` key pair with the private identity on a separate trusted machine.
Install `age` on the VM and copy only the public recipient beginning with
`age1`. On an Ubuntu VM the distro package is `age`.

During the maintenance window, stop the VM's `ka_app` and `ka_worker` to
quiesce writes. Make the encrypted snapshot with the existing containers
still present, then copy or upload it off the VM.

```bash
docker stop -t 90 ka_app ka_worker
backup="$(bash ~/folio-release/deployment/backup.sh "$HOME/folio-backups" 'age1REPLACE_WITH_PUBLIC_RECIPIENT')"
printf '%s\n' "$backup"
```

Download the resulting `folio-*.tar.age` from the off-VM destination onto a
trusted machine with Bash, Docker, Python 3 and `age`. Use the checkout's
verification command on the **downloaded** copy. It restores PostgreSQL into
a disposable, isolated container and checks that the upload archive contains
each file referenced by the database.

```bash
bash deployment/verify-backup.sh /path/to/downloaded.tar.age /path/to/age-identity.txt
```

If you cannot finish this check during the maintenance window, start the old
containers with `docker start ka_app ka_worker` and take a fresh snapshot
when you resume. Before inviting clinics, schedule the same encrypted backup
and off-VM transfer nightly and confirm the first job completes.

### Nightly Google Drive backups

1. Sign in to Google Cloud with the account that owns the backup Drive.
   Create a dedicated **Personal mode** project and choose **Desktop app**
   in the onboarding flow. Download the OAuth credentials JSON and enable
   Google Drive API in that project. Personal mode limits authorization to
   the Google account that created the project and has no publishing step
   or seven-day Testing token expiry. [Google Personal mode setup](https://support.google.com/cloud/answer/15544987) · [Personal mode onboarding](https://console.cloud.google.com/auth/overview/personal)
2. Install Rclone on the VM. Add
   `-L 127.0.0.1:53682:127.0.0.1:53682` to the Windows SSH command.
   In that SSH session, run `rclone config` as `azureuser` and create a
   remote named `folio-drive`, type `drive`, with scope `drive.file`.
   Supply the desktop client credentials when prompted. Answer **Yes**
   when asked whether to use a browser, then open the printed localhost URL
   in the Windows browser. Sign in with the Google account that created
   the Personal mode project. Keep Rclone's config private.
   [Rclone SSH tunnel setup](https://rclone.org/remote_setup/#configuring-using-ssh-tunnel)
3. Create the destination with Rclone using
   `rclone mkdir 'folio-drive:Folio Nightly Backups'`. Keep the dedicated
   folder private and confirm it appears in `rclone lsd folio-drive:`.
   Store the private Age identity separately.
4. Create `/home/azureuser/.config/folio/backup.env` with permissions `600`
   and one `FOLIO_BACKUP_AGE_RECIPIENT=age1…` line containing the same
   public recipient. Run the following at a quiet time for the first fresh
   backup. It briefly stops the app and worker while taking the snapshot,
   restarts them before uploading, and lists retention candidates in dry-run
   mode.

```bash
cd "$HOME/folio-release"
(
  set -a
  source "$HOME/.config/folio/backup.env"
  set +a
  bash deployment/nightly-backup.sh --dry-run-retention
)
```

After verifying the restored Drive copy and the retention preview, install
the scheduler. The timer runs at 04:00 Pakistan time, skips a missed run
after downtime, and keeps up to seven verified nightly archives for up to
seven days. Expired job archives are deleted once a new upload passes its
integrity check. Schedule deployments outside the backup window.

To alert on a missed backup, create a daily heartbeat monitor with a grace period
that covers the backup job's 30-minute timeout. Set `FOLIO_BACKUP_HEARTBEAT_URL`
to the monitor's private HTTPS ping URL in `$HOME/.config/folio/backup.env`.
Keep that file mode 600. The job pings only after the Drive copy and retention
checks pass. Retention dry runs leave the monitor untouched. Keep the age
private key outside the VM and verify a downloaded Drive archive on a separate
machine.

```bash
sudo install -m 644 deployment/folio-backup.service deployment/folio-backup.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now folio-backup.timer
systemctl list-timers folio-backup.timer
sudo journalctl -u folio-backup.service -n 50 --no-pager
```

## 4. Cut over and run the smoke tests

Before a release that changes retrieval, prompts, providers, or answer parsing,
run the clinic eval against the release model with an isolated
`folio_hosted_*` database. The eval sends its synthetic fixtures to the configured
provider and incurs API usage. Use a dedicated test project and run
`uv run python -m tests.clinic_eval gpt-6-luna`. Check all three languages and
the unsupported cases before enabling `HOSTED_MIN_DENSE_SIMILARITY`. The gate
defaults to disabled. Choose its value with a representative set of approved
documents for the production embedding model.

The backend image runs the API and worker as UID and GID 10001. When first
upgrading from a root-run image, take and verify the pre-cutover backup and stop
both writers. Give the existing uploads volume to the new runtime user before
recreating the containers. Use the exact image tag you built for the release.

```bash
release_image=folio-backend:REPLACE_WITH_RELEASE_SHORT_SHA
docker run --rm --network none --user 0:0 --volumes-from ka_app \
  --entrypoint chown "$release_image" -hR 10001:10001 /app/uploads
docker run --rm --network none --volumes-from ka_app \
  --entrypoint test "$release_image" -w /app/uploads
```

1. With the old app and worker stopped, rotate the **existing** Postgres role
   using `docker exec -it ka_postgres psql -X -U postgres -d knowledge_assistant`.
   At the Postgres prompt enter `\password postgres` and paste the same new
   hex password you saved to both places in the release `.env`. Exit with
   `\q`. The environment variable only initializes new data directories.
2. Start the release and check its health over HTTPS.

   ```bash
   folio_release up -d --no-build --wait --wait-timeout 180 app worker nginx
   folio_release ps
   curl --fail-with-body --show-error https://api-ai-rag.awaisnazir.tech/health
   folio_release exec -T worker uv run --no-sync celery -A app.workers.celery_app inspect --timeout 15 ping
   folio_release exec -T postgres psql -X -U postgres -d knowledge_assistant \
     -c 'SELECT version_num FROM alembic_version;'
   ```

   Expect `healthy`, a worker `pong`, and a revision matching `alembic heads`
   in the release image. If the
   worker is still starting, wait for the `ready` line in its logs and repeat
   the ping. Close any Azure inbound rule for port 8000 because Compose now
   publishes the API through nginx on 443. If Compose fails,
   use `folio_release logs --tail 100 app worker nginx` and stop the rollout
   while the frontend is still on the previous deployment.
3. In Vercel, locate the Ready preview for the exact frontend release commit
   on `feature/folio`, then choose **Promote to Production**. Vercel builds it
   with the production variables. Verify the new commit is serving
   `folio.awaisnazir.tech`. [Vercel promotion and rollback](https://vercel.com/docs/deployments/promoting-a-deployment)
4. Run the checks with a dedicated test account and fictional content.

   - Sign in with an email code and with Google using a regular browser. Open
     the dashboard and check that it loads without an API or Clerk error.
   - Upload a text PDF, wait for it to finish processing, and ask a private
     question. Verify the streamed answer, citation and allowance meter.
   - Publish an approved file and open the hosted link signed out. Try the
     bubble on one approved and one unapproved website. Check the install
     timestamp, inbox and shared meter. Pause just the bubble and verify the
     hosted link still answers.
   - Queue the two usage emails in the next section and confirm **Delivered**
     in Resend and receipt in an inbox you control.
   - Check `docker stats --no-stream` during the first upload and the first
     answer. Watch for restart loops, out-of-memory errors and long queues.

### Send the production test alerts

From the same VM shell with `folio_release` defined, supply your test inbox
without changing any workspace counters.

```bash
read -r -p 'Test inbox you control: ' test_inbox
folio_release exec -T worker uv run --no-sync python - "$test_inbox" <<'PY'
import sys
from datetime import UTC, datetime

from app.core.config import settings
from app.services.usage_quota import next_midnight
from app.workers.usage_tasks import send_usage_alert

recipient = sys.argv[1].strip()
if not recipient or not settings.SMTP_HOST or not settings.SMTP_FROM:
    raise SystemExit("Provide a test inbox and configure SMTP first.")
zone = "Asia/Karachi"
reset = int(next_midnight(datetime.now(UTC), zone).timestamp())
for used in (40, 50):
    send_usage_alert.delay(recipient, used, 50, reset, zone)
print("Queued the 80% and 100% test alerts.")
PY
```

### Verify streaming before inviting pilot users

- Ask one question in private chat, the signed-in preview, the shared link,
  and the website bubble. Use a dedicated account and a fictional PDF. In
  the browser's Network panel, the answer request should return
  `Content-Type: text/event-stream`. Private chat should deliver token events.
  Public chat and preview should deliver progress events followed by the
  checked answer and its citations.
- Confirm that the meter charges each successful turn once. Check that the
  public turns reach the Questions inbox and that the preview stays out.
- Point the uptime monitor at the HTTPS `/health` endpoint. Alert on a
  non-200 result or sustained timeout. Keep the monitor unauthenticated and
  exclude visitor traffic and document content from monitoring payloads.
- For the 20-chat check, use a staging deployment with the pilot VM's
  resource limits, test accounts and a fictional PDF. Use separate visitor
  sessions and at least two test bots so the per-IP, per-bot limit stays
  active. Upload a PDF during the run. Record time to first event and final
  answer, error counts, peak memory, swap, and CPU credits if applicable.
  Repeat on a larger VM if the test shows insufficient headroom. Local
  regression tests use a simulated provider to exercise concurrency and
  charging independently of this capacity check.

### Enable backend error alerts

Create a FastAPI project for Folio in Sentry with **Error monitoring**
selected. Add its client key to the Azure release environment as
`SENTRY_DSN`. The API and worker read the same release `.env`. Build the
updated backend image and recreate those two services using the normal
Compose release command.

The backend reports curated errors with the operation, exception class,
route template when available, and Folio source locations. It omits
request bodies, raw URLs, exception messages, document contents, local
variables, and credentials. Expected client errors and account usage
limits are excluded.

Send a synthetic event from the running API container:

```bash
folio_release exec -T app uv run --no-sync python -m app.core.error_reporting
```

Find the reported event ID in the Sentry project's Issues view. Check that
the event contains only the expected technical fields, then verify the
email alert for the project. The command reports that it queued an event.
The event appearing in Sentry confirms receipt.

## 5. Recovery decision

Keep the original worktree, previous Vercel deployment, previous image IDs,
and encrypted backup until the launch is verified. Vercel can roll back the
frontend in its Deployments dashboard. For a backend rollback, stop the
release app and worker, keep the current volumes for investigation, and
restore the pre-cutover backup into fresh recovery volumes before starting
the original images against them. Update the old backend's database
connection to match the restored database's role password. The migration
history and current volumes are useful evidence, so preserve them until you
have a working restore. Avoid `docker compose down -v` and destructive
schema downgrades.

The deployment smoke test can use fictional data. Real clinic rollout follows
the planned privacy pages, account deletion and monitoring checks.
