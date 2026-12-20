# WhatsApp AI receptionist

This release handles inbound text messages through Meta WhatsApp Cloud API.
It needs PostgreSQL migration f03420261221, Redis and the existing Celery worker with Beat.
Without a provisioned number the owner can view setup and examples but cannot send messages.

## Connect one workspace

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
- Appointment times use Pakistan time. Choose a number, enter a name, valid email and topic, then confirm. A selected slot is not held. A competing reservation refreshes availability. One booking per conversation. CANCEL discards an unfinished flow and does not cancel an existing appointment.
- CALL asks only for required form fields, plus email when phone capture is hidden. It uses the sender number when phone capture is permitted. The customer must confirm the data and retention window before the inquiry is saved. A second submission within the same chat updates that chat's inquiry.
- Text only. There are no outbound campaigns, template reminders, voice transcription or live staff chat. Respond only to recent inbound messages. Keep the number separate from other autoresponders.
- Queue entries expire after 30 minutes without new messages. Session drafts expire after 30 minutes of inactivity. Deduplication keys contain keyed hashes and expire in 48 hours. Protect Redis and its backups as personal data. The normal public question, lead and appointment retention rules apply to saved records.
- Beat checks the inbox every three seconds when the app secret is configured. Confirm that the worker consumes the task and Redis is reachable. Delivery failures set a one-hour warning. Transient failures retry up to five total attempts. A network timeout after Meta accepted a message can produce a duplicate reply. Requests are confirmed by the database before a success reply is attempted.
- To stop, use **Pause replies**. Pausing the public chat also stops answers. Revoke credentials in Meta and remove the mapping from API and worker when disconnecting permanently. Keep the additive migration if rolling back application code so WhatsApp attribution is preserved.

## Testing

Use an isolated database and Redis instance. Apply migrations and set FOLIO_TEST_DATABASE_URL and FOLIO_TEST_REDIS_URL to those same instances. Run `python -m pytest tests/test_whatsapp.py tests/test_hosted_chat.py -k whatsapp`. The tests stub model responses and Meta transport. They do not send customer messages.
