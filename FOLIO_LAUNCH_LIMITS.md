# Folio Launch Limits and Payments

Folio owners can upload a private knowledge base, ask questions in their dashboard, and embed a chatbot on their website. The public widget can answer only from documents the owner explicitly shares with that bot. Enforce account isolation, publishing permissions, and usage limits on the server.

## Authentication

Use Clerk for Folio account authentication. There are no real users on the existing deployment. Start with Clerk Hobby. The proposed sign-in methods are Google and email codes. Choose between Clerk's prebuilt screens, which show the Clerk badge, and a custom Folio sign-in flow before implementing the interface.

FastAPI verifies Clerk session tokens and maps each verified Clerk user ID to an internal Folio user UUID. Folio owns document access, roles, quotas, and publishing permissions. Require a verified owner email before a bot can go live. Website visitors use the public widget without a Folio account.

## Widget publishing and installation

- Offer two ways to publish from one **Website widget** screen. **Share a chat link** provides a Folio-hosted URL that works without website access and can be added to a normal website button. **Add a chat bubble** provides one embed snippet, instructions for the selected platform, and a copyable handoff for the owner's web developer. The hosted link is separately opt-in and can be disabled independently. Both use the same approved sources and shared allowance.
- Let the owner explicitly select ready documents, preview the bot with that same source selection, and configure the website address. For the bubble, verify the installation on the approved origin before **Go live**. Tell the owner what to fix if the code is missing or on the wrong address. Keep the snippet stable so changes and pausing can be managed in Folio. [Intercom installation check](https://www.intercom.com/help/en/articles/167-install-intercom-for-visitors-and-leads-on-web) · [Crisp hosted chat link](https://help.crisp.chat/en/article/how-to-create-and-customize-a-direct-link-to-your-crisp-chatbox-174pche/)
- Start with the hosted link and generic embed. Provide site-specific instructions for eligible [Webflow](https://help.webflow.com/hc/en-us/articles/33961357265299-Custom-code-in-head-and-body-tags), [Wix](https://support.wix.com/en/article/wix-editor-embedding-custom-code-on-your-site), and [Squarespace](https://support.squarespace.com/hc/en-us/articles/205815908-Customize-parts-of-your-site-with-code-injection) sites. Guide the first few owners on a screen share, or give their site administrator the handoff. Start with a WordPress plugin if that is where most pilot customers are. Shopify's native path is a theme app embed with merchant activation and app review for public distribution. [WordPress plugin installation](https://wordpress.org/documentation/article/manage-plugins/) · [Shopify theme app embed](https://shopify.dev/docs/apps/build/online-store/theme-app-extensions/configuration) · [Shopify distribution](https://shopify.dev/docs/apps/launch/distribution)
- The embed carries a public widget identifier. Verify bot state, approved sources, and usage on the server. Restrict embedding to the approved origin and apply abuse limits to both public entry points. Render the free-plan badge inside Folio's hosted widget. [WordPress plugin credit guidelines](https://developer.wordpress.org/plugins/wordpress-org/detailed-plugin-guidelines/#10-plugins-may-not-embed-external-links-or-credits-on-the-public-site-without-explicitly-asking-the-users-permission)

## Visitor questions and privacy

- Give workspace owners a **Questions** inbox for the public widget and hosted chat link. Show each visitor question, its time, and whether the bot found an answer in the published sources. The proposed default is seven days of owner-visible question history with automatic expiry and an earlier delete option. Start with the question and answer status. Keep live follow-up context in a separate temporary session with a proposed 30-minute idle expiry and an absolute session cap.
- Before the visitor sends a message, explain that the business can review recent questions and ask them to avoid sensitive details. Use best-effort redaction of obvious contact details before writing questions to the inbox. Limit inbox access to the workspace owner and keep question text out of routine logs. Redaction alone cannot guarantee that question text is anonymous. [OWASP guidance on log contents](https://cheatsheetseries.owasp.org/cheatsheets/Logging_Cheat_Sheet.html#data-to-exclude) · [Sensitive-data detection limitations](https://docs.cloud.google.com/sensitive-data-protection/docs/concepts-de-identification)
- Keep the Free plan's 30-day saved-history rule for signed-in private chats, with an earlier delete option. Keep uploads private by default and tell owners that selected sources may be quoted publicly. Unpublishing or deleting a source removes it from new public answers. Define how deletion affects stored files, search data, and any quotes already saved in private chats.
- Explain what data goes to the configured model and embedding providers. If using OpenAI, API data is excluded from training by default, and abuse-monitoring logs can retain some content for up to 30 days by default. Folio's session expiry covers Folio's own storage. [OpenAI API data controls](https://developers.openai.com/api/docs/guides/your-data)

## Proposed Pro insights

- Group similar questions by topic, count how often each comes up, and surface recurring questions for which the bot found no support in the published sources. Suggest an FAQ to add and leave publishing with the owner.
- Keep model errors, timeouts, and quota rejections separate from possible knowledge gaps. Use topic counts and general topic summaries for longer-term insights while the same short retention applies to individual questions.

## Daily usage

- Give owners a live daily usage meter that shows their share used and when it resets. The Free plan includes 50 messages per account per day. The public widget, hosted chat link, dashboard widget preview, and private knowledge-base chat draw from one shared account allowance. Document uploads have their own limits.
- Reset the allowance at midnight in the workspace owner's configured time zone. All visitors to that workspace's widget share the same reset time. A time zone change must never grant an extra reset.
- Track input and output tokens internally using the provider's usage data where available. Include the system prompt, retrieval context, chat history, and answer in cost estimates. Keep a separate internal daily token ceiling.
- Keep request cost predictable. Target a question limit of about 500 characters, cap the number and size of retrieved passages, keep only the last few conversation turns in the prompt, and cap the answer length.
- Keep per-IP rate limiting in Redis as an internal abuse control. The plan has no per-visitor message allowance.
- Email the owner at 80% and 100% usage. On exhaustion, show a polite message in the widget that it is unavailable until the allowance resets.
- Use measured end-to-end calls to validate the pilot allowance against the monthly model-spend budget per active free account. The budget-based daily allowance is the monthly budget divided by `30 × estimated cost per message`, rounded down.
- The backend defaults to `gpt-4o-mini`. Evaluate `gpt-6-luna` for free-plan answers and measure answer accuracy, citation quality, latency, and token usage before switching. OpenAI lists Luna as the replacement for `gpt-4o-mini-2024-07-18`, which is scheduled to shut down on January 14, 2027. [OpenAI API deprecations](https://developers.openai.com/api/docs/deprecations) · [GPT‑6 Luna model and pricing](https://developers.openai.com/api/docs/models/gpt-6-luna)

## Free plan at launch

- One bot, one allowed domain per bot, and 10 pages currently stored across all files. The working pilot limit is three file uploads per account per day, including replacements. Each file may be up to 10 MB. Deleting a file frees stored pages while the upload that created it still counts for that day.
- Accept text PDFs. Scanned PDFs that require OCR or vision are outside the free plan.
- Use a lower-cost answer model. Require verified email before enabling the public widget and show a **Powered by Folio** badge on free widgets.
- Keep signed-in private chat history for 30 days. Set an inactivity threshold before enabling idle-account deletion.
- Referrals are out of launch scope. A future referral program could grant extra stored pages, for example 10, once the invitee verifies their email and uploads a first document. Cap total rewards if the program is introduced.

## Free account cost estimate

At 50 messages per day, an account using its full allowance for 30 days sends 1,500 messages. With one GPT‑6 Luna call per message and an average of 3,000 input tokens and 400 billed output tokens per call, answer generation costs about **US$0.75**. At 2,000 input and 250 output tokens per call, it costs about **US$0.49**. At 4,000 input and 500 output tokens per call, it costs about **US$0.98**. These estimates use uncached standard rates and count any reasoning tokens in billed output. [GPT‑6 Luna pricing](https://developers.openai.com/api/docs/models/gpt-6-luna) · [OpenAI reasoning token billing](https://developers.openai.com/api/docs/guides/reasoning)

At 100 embedding tokens per query and 10,000 tokens for an initial document upload, the default `text-embedding-3-small` model adds about **US$0.003** over those 30 days. Additional uploads and provider calls increase variable cost. Hosting, storage, and email are separate operating costs. Use **US$1 per fully used free account per 30 days** as a provisional API planning figure and validate it with real pilot usage. [OpenAI embedding pricing](https://developers.openai.com/api/docs/models/text-embedding-3-small)

## Illustrative paid tiers

Price the paid tiers after measuring cost per message. Starter is for a small business. Pro is for agencies and owners with multiple sites. Revisit the tiers after the first 10 paying customers.

| Feature | Free | Starter | Pro |
| --- | --- | --- | --- |
| Bots | 1 | 3 | 10 |
| Stored pages | 10 | 100 | 500 |
| Daily messages | 50 | About 10× Free | About 50× Free |
| Answer model | Lower-cost | Better | Best |
| Branding | Badge | Removable | Removable |
| Allowed domains per bot | 1 | 3 | Unlimited |
| Scanned PDFs | No | Yes | Yes |
| Private chat history | 30 days | 6 months | 12 months |

## Recommended launch market test

Pilot with two or three Pakistani businesses the founder can reach directly. Test international demand in parallel with a small group of UK web studios that build or maintain sites for service businesses. Offer the same pilot to both groups. Set up one chatbot on one site, using approved public FAQs or policy documents, and see who installs it, uses it, and is willing to pay. The [Webflow Certified Partner directory](https://webflow.com/certified-partners/browse) is one place to find UK studios.

## Launch payment recommendation

For a Pakistan-first pilot, offer a manually renewed monthly Starter plan. Send an invoice with a Raast merchant QR for direct domestic payment, or a unique Safepay hosted link if the customer wants to pay by card. Match the amount and reference against the merchant account or provider dashboard, then activate paid access for the invoiced term and record the payment reference and expiry. [State Bank of Pakistan on Raast merchant payments](https://www.sbp.org.pk/circulars/pspod-circular-no-04-of-2023) · [Safepay payment links](https://safepay.com.pk/payment-links)

If the first customers are mainly international and need self-serve renewals, evaluate Paddle as the merchant of record for recurring checkout and sales-tax handling. Confirm onboarding and payouts for Folio's business setup before committing to it. [Paddle for Pakistani businesses](https://www.paddle.com/billing/pakistan)

## Decisions to confirm

- Sign-in experience. Choose the prebuilt Clerk screens or a custom Folio flow and confirm the Google and email-code options.
- Visitor privacy. Confirm the proposed seven-day owner inbox retention, what source text and document labels visitors can see, and the idle-account deletion threshold. Decide the Pro reporting window separately from question retention.
- Usage. Set the retrieval, prompt history, and output caps. Validate the 50-message allowance and per-account spend estimate with Luna during the pilot.
- Paid launch. Confirm the first customer market, Starter price and allowance, and merchant setup. Keep Pro illustrative until the pilot provides cost and demand data.
