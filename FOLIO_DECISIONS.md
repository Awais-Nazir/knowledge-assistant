# Folio Product Decisions

Folio lets a business turn its documents into a chatbot. The business can use it privately in Folio, publish a chat link, or add a floating chat button to its website. This document records the launch decisions and the ideas that still need a decision.

## The product

- A business owner signs in at `folio.awaisnazir.tech` and uploads documents to their own workspace. They can ask questions about those documents in private chat.
- Every file starts private. The owner chooses which files the public chatbot can answer from. For example, a café can share its menu and opening hours while keeping its staff handbook private.
- Website visitors can use the published chatbot without creating a Folio account. Each business has its own data, chatbot settings, and usage allowance.

## Sign-in

**We chose Clerk for owner accounts.** The launch plan is to use Clerk Hobby. The owner needs a verified email before their chatbot can go live. Folio still checks that the signed-in owner is allowed to access the documents, questions, or settings they request.

Google sign-in plus a code sent by email is the proposed setup. We still need to choose between Clerk's prebuilt sign-in screen, which shows a small **Secured by Clerk** badge, and a custom Folio screen. There were no real customer accounts to migrate when we discussed the switch.

## Publishing the chatbot

1. **Choose sources.** The owner selects ready documents. Folio tells them that visitors may see excerpts from those files. The preview uses the same documents the public chatbot will use.
2. **Try it first.** The owner asks a sample question and can change the greeting or appearance before going live.
3. **Choose where it goes.** The owner can share a Folio-hosted chat link in WhatsApp, email, or a button on their website. They can also add the floating chat bubble by pasting one snippet into their site. Both options use the same chatbot and message allowance.
4. **Check the website and publish.** For the bubble, the owner enters the website address, follows instructions for their platform, and runs an installation check. Folio shows what to fix if it can't find the install. The normal setup doesn't need a DNS change.
5. **Manage it from Folio.** The owner can pause or resume the bubble without reinstalling it. The hosted link is opt-in and can be turned off separately. Changes to the greeting and source selection happen in Folio.

The **hosted link and copy-and-paste embed come first**. Someone with permission to edit or publish the site installs the bubble once. Folio gives owners instructions they can forward to their web developer. We'll guide the first few pilot customers on a screen share and use their experience to improve self-serve setup. Start with a WordPress plugin if that's what most pilots use. Shopify and other native integrations can follow demand.

## Free plan limits

| Feature | Launch limit |
| --- | --- |
| Chatbots | 1 per account |
| Website domains | 1 allowed domain for the bot |
| Messages | 50 per account per day |
| PDF uploads | 3 per day as the pilot default |
| Maximum file size | 10 MB per PDF |
| Stored pages | 10 pages total across all files |
| Supported files | PDFs with selectable text. Scanned PDFs that need text recognition are outside the Free plan. |
| Private chat history | 30 days, with the option to delete a chat sooner |
| Widget branding | **Powered by Folio** |

**One message pool.** Questions from the website bubble, hosted chat link, dashboard preview, and private chat all count toward the same 50 messages. The dashboard shows a live usage meter and the reset time. Usage resets at midnight in the owner's configured time zone. Changing the time zone doesn't give the account another allowance that day.

**Warnings and limits.** Email the owner at 80% and 100% usage. At the daily limit, the public chat shows a polite message asking visitors to try again after the reset. There is no per-visitor plan allowance. Folio still rate-limits abusive traffic to protect the business's shared allowance.

**Uploads and storage are separate.** Deleting a PDF frees its stored pages. Uploading a replacement still uses one of that day's three uploads.

## Visitor questions and privacy

- **Owners can see what visitors asked.** A Questions inbox shows recent questions from the bubble and hosted link, when they were asked, and whether the bot found a supported answer. Access is limited to the workspace owner.
- **Visitor questions should expire.** The proposed starting point is **7 days** in the owner's inbox, with automatic expiry and an option to delete sooner. The bot's short-lived memory for follow-up questions is separate. We proposed clearing that session after **30 minutes of inactivity**. Neither proposal changes the Free plan's 30-day history for the owner's private chats.
- **Tell visitors before they type.** Show a short notice that the business can review recent questions and ask visitors to avoid sensitive details. Mask obvious contact details before saving questions where possible, and keep question text out of routine logs.
- **Only publish material fit for public view.** Visitors may see information from the selected files. Removing a source stops it from being used in new public answers. Folio should also explain that the AI provider receives the question and relevant excerpts, and that its retention policy is separate from Folio's. [OpenAI API data controls](https://developers.openai.com/api/docs/guides/your-data)

### Pro Insights idea

Group frequent questions by topic and show where the published documents may be missing an answer. For example, **“Parking came up 12 times this week, and the bot couldn't find an answer in your sources.”** Folio can suggest an FAQ for the owner to review and publish. Timeouts, service errors, and quota limits should appear separately. Topic summaries can have their own reporting window while individual questions expire on schedule.

## AI costs and safeguards

- Use a lower-cost answer model on Free. **GPT‑6 Luna is the model to test**, with the switch subject to answer quality, citations, response speed, and measured usage. The backend currently defaults to GPT‑4o mini. OpenAI lists Luna as the replacement for the July 2024 GPT‑4o mini snapshot. [OpenAI deprecation schedule](https://developers.openai.com/api/docs/deprecations)
- Show owners message counts. Internally track the model's input and output tokens and keep a separate daily safety ceiling. Target about **500 characters per question**, limit how much document text and recent history we send, and cap the answer length. Check and reserve capacity before calling the model, including when requests arrive at the same time.
- Use Redis for per-IP abuse limits on public chat. The website snippet contains only a public widget ID. Folio's server checks which site can embed it, whether the bot is enabled, which sources it can use, and whether the account has messages left.
- **Budget estimate:** At 50 messages a day for 30 days, a fully used Free account sends 1,500 messages. Our middle estimate was **US$0.75 for answer generation** on Luna. The provisional planning figure is **about US$1 per such account per 30 days** in API costs. Real usage, repeated uploads, hosting, storage, and email affect the overall cost. [GPT‑6 Luna pricing](https://developers.openai.com/api/docs/models/gpt-6-luna)

## Paid plans and payments

**Customer pricing is still open.** The recommendation is to pilot Free and one paid **Starter** plan, then revisit **Pro** once we know what customers use and what it costs to serve them.

| Feature | Starter idea | Pro idea |
| --- | --- | --- |
| Bots and stored pages | 3 bots, 100 pages | 10 bots, 500 pages |
| Daily messages | About 10× Free | About 50× Free |
| Domains per bot | 3 | Unlimited |
| Answer model | Higher-quality option | Highest-quality option |
| Branding and scanned PDFs | Removable badge, scanned PDF support | Removable badge, scanned PDF support |
| Private chat history | 6 months | 12 months |
| Visitor analytics | Recent Questions inbox | Frequent topics and possible knowledge gaps |

These numbers are illustrative. In particular, measure the cost before committing to the paid message limits or a more expensive model.

For the first Pakistani customers, the suggested payment method is **a manually renewed monthly invoice**. Use a Raast merchant QR for direct payment or a Safepay hosted link for cards. Verify the payment in the merchant dashboard before activating the paid term. If international customers need automatic renewals, evaluate Paddle after confirming onboarding and payouts. No payment provider or price has been finalized. [Raast merchant payments](https://www.sbp.org.pk/circulars/pspod-circular-no-04-of-2023) · [Safepay payment links](https://safepay.com.pk/payment-links) · [Paddle for Pakistani businesses](https://www.paddle.com/billing/pakistan)

## Pilot and remaining decisions

The suggested pilot is **two or three Pakistani businesses we can reach directly**, alongside a small test with **UK web studios** that build sites for service businesses. Offer one chatbot on one site using approved FAQs. See who installs it, whether visitors use it, and who is willing to pay.

**Referrals are out of scope for launch.** A future idea is to reward referrals with extra stored pages, with a cap, after the invitee verifies their email and uploads their first document.

The main choices still open are:

- The Clerk sign-in screen and final sign-in methods.
- The visitor inbox and session expiry, what source excerpts or file labels visitors see, and the idle-account deletion policy.
- The final Luna settings and limits for document excerpts, chat history sent to the model, and answer length.
- The Starter price, paid allowances, payment provider, and timing for Pro.
