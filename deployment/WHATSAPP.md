# WhatsApp AI receptionist

This release handles inbound text and optional voice messages through Meta WhatsApp Cloud API.
It needs PostgreSQL migration f03620261223, Redis and the existing Celery worker with Beat.
Without a provisioned number the owner can view setup and examples but cannot send messages.

## Self-service setup for Saswares

Keep signup disabled until Meta approval and a controlled pilot. Existing manual mappings continue with the original settings below. Use the same secret store for the API and worker. Alongside the app secret, callback verify token and supported Graph version, add these backend settings:

```dotenv
WHATSAPP_APP_ID=<numeric Meta app ID>
WHATSAPP_CONFIG_ID=<Facebook Login for Business configuration ID>
WHATSAPP_TOKEN_KEY=<dedicated Fernet key>
```

Generate a key once with `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` in a secure terminal. Back it up separately from PostgreSQL. Each encrypted grant includes its workspace, account and phone IDs. Losing or replacing the key requires reconnecting affected workspaces. Never log request bodies, OAuth responses, PINs, Authorization headers or webhook queries. Keep database parameter logging disabled. Only public SDK identifiers are returned to the dashboard. To disable new signup, unset the configuration ID and retain the key for existing connections.

1. Complete business verification, Tech Provider onboarding and App Review for the required WhatsApp business management and messaging permissions. Check whether your configuration also requires business_management. Use the client's own billing arrangement. Confirm privacy, data deletion and support URLs. See [Meta Embedded Signup](https://developers.facebook.com/documentation/business-messaging/whatsapp/embedded-signup/overview).
2. In Facebook Login for Business create the WhatsApp Embedded Signup configuration with business token access to the selected account and phone assets. Enable the JS SDK, HTTPS, client and web OAuth login. Allow the dashboard origin and list the exact dashboard URL in valid OAuth redirect URIs, including the staging equivalent for testing. Permit connect.facebook.net SDK scripts and Facebook login frames/popups in deployment policy. See [implementation](https://developers.facebook.com/documentation/business-messaging/whatsapp/embedded-signup/implementation). Verify the app's active flow version and Graph fields during the pilot. The SDK uses the configured Graph version and sessionInfoVersion 3 for Business app onboarding.
3. Configure the callback below in the Meta App Dashboard. Subscribe to messages, smb_message_echoes, history, smb_app_state_sync and account_update. Preserve signatures, allow up to 5 MiB and allow sufficient time for signup calls. Apply the migration before starting the updated API, worker and web app. Require Redis 6.2+ for single-use GETDEL. Keep the public chat paused until reviewed.
4. In WhatsApp choose **Keep my Business app** for an eligible business number or **Cloud API only** for a dedicated number. Choose Connect WhatsApp, then Continue with Meta. Authorize one account and phone. New dedicated numbers need a six-digit registration PIN, kept by the business. A connected Cloud API number skips registration. Folio checks the authorized phone list, subscribes the app to the WABA, and never registers a Coexistence number. An account-only result must resolve to one eligible app number. Use a dedicated WABA per workspace, with no overlap with manual configuration. Lists over 100 numbers may require operator assistance.
5. For [Coexistence](https://developers.facebook.com/documentation/business-messaging/whatsapp/embedded-signup/onboarding-business-app-users), keep the updated Business app open. Folio requests contact and history sync immediately. It discards imported contacts and historical message content and tracks progress only. Refresh status to inspect completion. Meta may send no history events. If interrupted, repair with the same account and number within 24 hours. Successful request IDs are saved so a repair skips those steps. If a response was lost, confirm with Meta before repeating a one-time operation. After the deadline offboard and repeat signup. Do not promise eligibility or support for every linked device.
6. Publish, verify the displayed number, then explicitly turn on replies. A staff echo pauses that recipient for 30 minutes and clears the draft. Up to 20 recent echo previews with masked recipients are kept in Redis for 30 minutes from the most recent echo. Only phone-addressed chats are automated. History and echoes never start AI replies. An already submitted send or confirmed booking cannot be recalled. Avoid other autoresponders and verify linked-device echo support before relying on takeover.
7. Disconnect removes the local grant and invalidates queued replies. Folio attempts WABA unsubscribe unless manual mappings could share the subscription. Verify remote cleanup in Meta and revoke business integration access separately. To leave Coexistence use WhatsApp Business Settings → Account → Business Platform → Disconnect Account. A signed PARTNER_REMOVED also unlinks Folio. For token replacement use Repair connection instead of deleting the link. Re-enable replies after repair. Downgrading f035 deletes credentials and sync receipts. Keep the additive table on application rollback.

### Release checks

Use approved test assets only after approval. Check SDK popup and callback order, server-side token exchange, account membership, registration, subscription and billing, number eligibility, actual echo and history payloads, app-side removal, reconnect and delivery on a controlled recipient. Verify two-workspace isolation and the language, booking and consent scenarios below. No automated test proves approval or real delivery.

The browser smoke test needs a local web build with NEXT_PUBLIC_AUTH_PROVIDER=owned served on 127.0.0.1 port 3299, Playwright and Chromium. From a scratch directory run `node <web-root>/scripts/whatsapp-signup.cjs` with Playwright available to Node. It intercepts the SDK and dashboard APIs and writes three screenshots. The API tests separately exercise the real routes, PostgreSQL, Redis and worker with simulated Graph and AI.

## Manual setup for one workspace

1. Deploy the API and worker with the migration, then the web app. Keep automatic replies off until the number is verified.
2. Under **Test & publish**, select customer-safe sources and publish the chat link. Under **WhatsApp**, copy the workspace ID (the bot public UUID). The workspace ID alone is not proof that the business owns a number. Verify both the owner and number before provisioning.
3. In Meta for Developers, use the WhatsApp Business Platform app and register the business phone. Start with a test number and an approved test recipient. Obtain the app secret, phone number ID and a server-side access token authorized to read the number and send messages. The token needs the relevant WhatsApp business management and messaging permissions on the correct assets.
4. Configure the following in a secret store or protected backend environment for **both** API and worker. Replace all example values. Use one Meta app, with one phone number per workspace. Do not put credentials in the frontend, a Git commit, a support ticket or chat.

```dotenv
WHATSAPP_APP_SECRET=<Meta app secret>
WHATSAPP_VERIFY_TOKEN=<independent high-entropy verification string>
WHATSAPP_GRAPH_VERSION=v25.0
WHATSAPP_NUMBERS='{"123456789012345":{"bot":"00000000-0000-4000-8000-000000000001","token":"<server token>"}}'
```

5. Restart API and worker. Confirm the configured Graph version is supported by the Meta app. Add the callback URL `https://api.saswares.com/api/v1/webhooks/whatsapp` and your verify token to the WhatsApp webhook configuration. Subscribe to the messages field and subscribe the app to the intended WhatsApp Business Account. Preserve the raw request body and X-Hub-Signature-256 header. Exclude query strings from access logs since Meta sends the verification token during the challenge.
6. In **WhatsApp**, refresh status, check the displayed number, and turn on replies. Check that customer-facing wording and the business's privacy notice cover WhatsApp processing. Set callback fields in **Inquiries** and add times in **Appointments**. A verified number lookup alone does not prove delivery.
7. From an approved test phone, send the prompts below. Check actual receipt in WhatsApp and the resulting workspace records. Do not use an existing customer's details for tests.

| Goal | English | اردو | Roman Urdu |
| --- | --- | --- | --- |
| Ask a published question | What are your hours? | آپ کب کھلتے ہیں؟ | Aap kab khultay hain? |
| See appointments | Book | ملاقات کا وقت لینا ہے | Mujhe appointment chahiye |
| Request follow-up | Call | مجھے کال کریں | Mujhe call karein |
| Confirm | Yes | ہاں | Haan |
| Discard the draft | Cancel | منسوخ | Cancel |

## Expected behavior

- Answers use the existing public retrieval scope, grounding, AI budget and plan limits. A contact number is never prepended to the AI query. Owner-defined field labels and choices keep their original wording.
- Chat times default to Asia/Karachi and include the offset. Choose a number, enter a name, valid email and topic, then confirm. A selected slot is not held. A competing reservation refreshes availability. One booking per conversation. CANCEL discards an unfinished flow. Outside a draft it asks before cancelling a booking.
- CALL asks only for required form fields, plus email when phone capture is hidden. It uses the sender number when phone capture is permitted. The customer must confirm the data and retention window before the inquiry is saved. A second submission within the same chat updates that chat's inquiry.
- Free-form replies are limited to the inbound 24-hour service window. All scheduled reminders and missed visits use templates. Keep the number separate from other autoresponders.
- Queue entries expire after 30 minutes without new messages. Session drafts expire after 30 minutes of inactivity. Deduplication keys contain keyed hashes and expire in 48 hours. Protect Redis and its backups as personal data. The normal public question, lead and appointment retention rules apply to saved records.
- Beat checks the inbox every three seconds when the app secret is configured. Confirm that the worker consumes the task and Redis is reachable. Delivery failures set a one-hour warning. Transient failures retry up to five total attempts. A network timeout after Meta accepted a message can produce a duplicate reply. Requests are confirmed by the database before a success reply is attempted.
- To stop, use **Pause replies**. Pausing the public chat also stops answers. Revoke credentials in Meta and remove the mapping from API and worker when disconnecting permanently. Keep the additive migration if rolling back application code so WhatsApp attribution is preserved.

## Testing

Use an isolated database and Redis instance. Apply migrations and set FOLIO_TEST_DATABASE_URL and FOLIO_TEST_REDIS_URL to those same instances. Run `python -m pytest tests/test_whatsapp.py tests/test_voice.py tests/test_hosted_chat.py`. The tests stub model responses and Meta transport. They do not send customer messages.

## Appointment automation

Release paths are apps/api and apps/web. Apply Alembic through f03620261223 before starting API, worker and Beat. Keep WHATSAPP_TOKEN_KEY stable and shared across them, including for manually provisioned numbers. Use a Fernet key. Keep Redis private and persistent. The worker checks for due appointments every minute when WHATSAPP_APP_SECRET is set.

In Appointments → WhatsApp reminders, enter the IANA chat zone, lead time (1–168 hours, default 24), exact approved Meta language code and approved template names for this WABA. Blank disables each template. Use two positional body variables, local date/time with offset then booking code. No header or button variables. Example bodies for submission to Meta follow.

- Your visit is scheduled for {{1}}. Your code is {{2}}. Reply CONFIRM, CANCEL or RESCHEDULE followed by your code. Reply STOP to end alerts.
- We missed you at {{1}}. Reply REBOOK {{2}} to choose a new time. Reply STOP to end alerts.

Bookings made in WhatsApp receive an immediate confirmation in chat. YES ALERTS during the final booking prompt permits storing the encrypted number for alerts. Plain YES only books. Existing appointments and website bookings do not acquire WhatsApp consent. STOP removes recipients on existing bookings. Connection changes invalidate old automation and management commands. Use the schedule for manual contact after reconnecting. A visitor chooses a numbered time and confirms changes in writing. The previous slot reopens after a move or cancellation. Owner deletion remains manual and sends no message.

The scheduler skips reminders booked within the lead time. It checks live availability of the channel, staff pause and pending messages. A row lock and per-attempt Redis key suppress concurrent and repeated sends. Connect failures and rate limits back off up to five attempts. An uncertain send is suppressed to avoid duplicate templates. A crash between claiming and sending can lose that alert. Review WhatsApp delivery warnings and provider receipts. API acceptance does not prove delivery.

Mark attendance after the 30-minute visit. A no-show can trigger a message at the next sweep. Corrections cannot recall a sent message. Attendance is attended divided by all marked visits in the retained seven-day history. Recovered bookings count retained replacement reservations made using REBOOK, including future visits. These are operational counts, not lifetime totals.

## Voice

Set WHATSAPP_VOICE=true and OPENAI_API_KEY on the API and worker only after assessing provider data terms, informing visitors and setting spending limits. Default off. Short Ogg Opus voice notes only, up to 2 MiB and 12 attempts per sender per UTC hour. The worker requests phone-scoped media metadata and downloads only from the allowed HTTPS Meta host without redirects. Audio stays in memory. No local audio file or dedicated transcript store is created. The existing chat, question, lead and appointment retention rules apply to text used by those flows. Provider retention is separate. Unsupported or uncertain speech requests typed clarification. Final consent and appointment changes require typed confirmation. Staff echoes never enter transcription.

Provider references include [Meta media retrieval](https://www.postman.com/meta/whatsapp-business-platform/request/ptjyi84/retrieve-media-url), [WhatsApp messaging policy](https://business.whatsapp.com/policy) and [OpenAI audio transcription](https://developers.openai.com/api/reference/resources/audio/subresources/transcriptions/methods/create).
