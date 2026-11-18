# Zoho Campaigns / free email campaign operating notes

This repository currently contains campaign copy and a Construction-side Zoho Campaigns mailing-list integration; it does not yet expose a complete in-app campaign composer/send workflow for both businesses. Treat the campaign kits in `docs/` as drafts, not as sent campaigns. Do not claim an email was sent unless the provider confirms delivery/acceptance and the event is recorded.

## Safe launch checklist

1. Confirm the Zoho Campaigns account’s current plan, recipient limits, API availability, sending domain, and sender authentication in the provider UI. “Free” plan terms can change; do not assume a quota.
2. Set up separate audiences and sending identities for Broom Service and BuildStack Construction. Do not combine contact records between companies.
3. Use only contacts with recorded permission to receive promotional email. Keep event/transactional email distinct from marketing. Remove unsubscribed, bounced, invalid, and suppressed addresses before a send.
4. Draft a truthful subject and message, include business identity, physical postal address, and working unsubscribe mechanism, then preview on desktop and mobile.
5. Send a test to an owner-controlled inbox. Verify links, sender identity, footer/unsubscribe, and the landing page before an owner manually approves the provider’s Send action.
6. Record provider campaign ID, audience/list, approval, final send status, and results. A timeout is **unknown**, not success; check provider status before retrying to avoid duplicate sends.

No autonomous bulk sending or scraped-contact marketing is enabled by these notes. Use the free organic promotion plans if Campaigns is not available on the current Zoho plan.
