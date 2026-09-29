# SESSION.md — 2026-09-29

Pick-up notes for BizStack Hosts (Broom) + BizStack Construction.

**Status: all three reported bugs are fixed and live. The automated sending bot
is switched OFF on purpose. One follow-up deploy (Gmail inbound) is committed but
not yet promoted — see §5.**

---

## 1. What you reported, and what it actually was

| You said | Real root cause | Fixed? |
|---|---|---|
| `/hosts` gives an internal server error | `templates/hosts.html` had a **duplicated `{% endfor %}`/`{% endif %}`**, so the template failed to compile and every admin page extending it 500'd | ✅ live |
| Construction is pointing to Broom | `construction_main.py` imported `google_oauth`, which **was never copied into that repo**. The app crashed on boot, so the domain kept being served by a stale Broom build | ✅ live |
| Emails/texts aren't recording to `comms_logs` | Four separate breaks — see §3 | ✅ live |
| Emails/texts keep going to the same leads | Five separate breaks, no working brake at all — see §4 | ✅ live |

## 2. 🚨 Read this before turning anything back on

The bot was sending **116,992 messages in one day**. From the live
`/api/bot/health` endpoint:

- **68,000 emails** → `Richard.C.Klein@usace.army.mil`
- **39,203 texts** → `+17034283639`
- ~14,300 → `Giuseppe.G.Mirizzi@usace.army.mil`
- ~7,000 each → `CHANEL.JOHNSON@VA.GOV`, `jonathan.long.civ@socom.mil`,
  `Wendy_Deleon@nps.gov`, `sonny.z.smith@usace.army.mil`

These are **real US Army Corps of Engineers / .mil / .gov mailboxes**. This is
very likely reportable as email/SMS abuse, and it has almost certainly damaged
the sending reputation of your sending domain and your SignalWire number.

Also: `inbound_today: 0`. Inbound never worked at all, so nobody who replied was
ever recorded, and therefore nobody was ever removed from the send cadence.

**Recommended follow-ups (not done, needs your judgement):**
- Rotate the Resend key and the SignalWire token
- Consider a short apology note to the worst-affected recipients
- Expect a carrier/complaint notice

## 3. Why inbound recorded nothing (4 bugs, all fixed)

1. **The webhook rejected every real delivery.** It checked
   `X-Webhook-Secret` / `X-Resend-Signature`, but Resend signs with Svix and
   sends **`svix-signature`**. Every genuine POST got a 401 before reaching the
   ingest code. The old handoff claimed this was "tested with secret" — that was
   a manual `?secret=` query-param test, which the code did accept.
2. **`external_id` operator-precedence bug.** `"wh|" + str(id) or ""` evaluates
   as `("wh|" + id) or ""`, so any payload without an id produced the constant
   string `"wh|"`. Every later such message hit `ON CONFLICT DO NOTHING` and was
   **silently discarded**.
3. **Hardcoded company.** The ingest always passed `"broom"`, so every
   construction-lead reply matched no lead row and was dropped.
4. **Unmatched senders dropped entirely** — `continue` fired *before* the
   `comms_logs` insert, so the message was never recorded anywhere.

Plus: the inbound SMS webhook ran the AI agent **before** the insert with no
`try/except`, so any agent error 500'd it and the text was lost. And the whole
batch shared one transaction, so a single failure discarded rows already written.

## 4. Why the same leads were hit repeatedly (5 bugs, all fixed)

1. **Daily caps were hard-disabled.** `_channel_allowed()` had been edited to
   `return True, ""` with the real logic commented out — every cap was dead code.
2. **Drafts never cleared.** `_fire_sent_effect` used
   `... WHERE id = %s AND status = 'new'`. Once a lead was past `new`, the
   `draft_reply` was never cleared, so the 45-second auto-flush loop re-sent the
   identical message **forever**. This is the main "texted over and over" cause.
3. **No text suppression existed at all.** Nothing anywhere queried
   `channel = 'text'`. The email check also swallowed errors and sent anyway
   (fail-open).
4. **Replies didn't stop anything.** `last_reply_at` was written by the inbound
   path and **read by nothing**.
5. **The SMS block was mis-indented inside the email branch**, so a phone-only
   lead was unreachable and `to` could be referenced unbound.

Fixes: fail-closed per-recipient suppression (`_recipient_recently_sent`),
per-channel text suppression, a `_lead_replied` check, restored caps,
`last_reply_at IS NULL` in the sweep, and draft clearing regardless of status.
`_outbound_sent_today` now returns the cap on error rather than 0, so a DB blip
can no longer read as "budget remaining".

**The owner dashboard now shows `repeat_sends`** — the top repeat-offending
addresses with counts — so this class of bug is visible at a glance. It used to
always error, because `bot_health` queried a table called `outbound_log` that
**does not exist anywhere in the schema**.

## 5. Deploy state — one thing is NOT live

Live right now:

- Broom: deployment `0008eaa2` — https://bizstackperks.com
- Construction: deployment `7418439a` — https://construction.bizstackperks.com
  (correctly serving "Buildstack Construction Co.")

Both contain the `/hosts` fix, the construction-repair, and the inbound +
repeat-send fixes.

**Not yet live:** commit `1ced89b` "Make Gmail the inbound path". The build
finishes but Railway reports the deployment `stopped` with no running instance,
so Railway keeps the previous deployment. Confirmed by the live log still saying
the old message:

```
📧[emailbot] disabled (EMAIL_BOT_ENABLED unset or no IMAP user)
```

whereas the new code says *"no IMAP user and no Google token connected"*.

Note the app **is** correct and healthy on the current deploy — this is a
Railway deploy-promotion problem, not a broken build. To retry:

```bash
cd /Users/shaunoleary/bizstack-hosts
railway up --service BizStack-Hosts --environment production --detach
```

Check with:

```bash
railway status --json   # look for a deployment with inst=['RUNNING']
```

### A gotcha worth knowing

`.dockerignore` is now committed in both repos. Before that, `COPY . .` packaged
the local `venv/` (1.3GB) + `signalwire-python/` (1.1GB) — a **2.4GB build
context**. Builds appeared to succeed but containers never started, and the old
build silently kept serving. Context is now ~2.1MB. If you ever add a large
directory, add it to `.dockerignore`.

## 6. Mail is on Google now — what's needed

You moved to Google Enterprise, which is why there were so many issues: the Zoho
IMAP account is **disabled server-side**, so the old IMAP poller could never
run (`[ALERT] You are yet to enable IMAP for your account`).

Code is in place and committed:
- `inbound_email.poll_gmail_inbox()` — polls the connected Google mailbox via the
  Gmail API, reuses the fixed `_ingest`, and dedups on `gmail|<message id>` so
  re-polling is harmless
- Broom: the worker loop polls Gmail first; the Zoho poller is a fallback.
  `start_email_bot` no longer requires a Zoho IMAP user — a connected Google
  token is enough, which is what finally lets the loop (and inbound) start.
- Construction: a `_gmail_inbound_loop` thread, gated on `GMAIL_INBOUND=on` (set)

**You must do these two things (I can't — `gcloud` needs interactive auth):**

```bash
gcloud auth login hello@bizstackperks.com
```

Then in Google Cloud console → APIs & Services → Library, enable:
- **Gmail API** (inbound + outbound)
- **Google Calendar API**
- **Places API** (lead enrichment currently fails `REQUEST_DENIED`)

OAuth consent screen: set to **Internal** unless the app is verified — it
requests `gmail.send` and `calendar`, which are sensitive scopes.

Redirect URIs must match exactly or you get `redirect_uri_mismatch`:
```
Broom:        https://bizstackperks.com/auth/google/callback
Construction: https://construction.bizstackperks.com/auth/google/callback
```

Then sign in once per site:
- https://bizstackperks.com/auth/google?service=broom
- https://construction.bizstackperks.com/auth/google?service=construction

Tokens land in `google_tokens`. Outbound prefers Gmail over Resend, which also
sidesteps the Resend free-tier quota that was causing the SMTP fallback mess.

## 7. Bot is OFF — the current safe state

Set on **both** services:

```
EMAIL_BOT_ENABLED=0        logs: "emailbot disabled"
LEAD_AUTO_SEND=0           review mode: drafts stage, nothing auto-sends
LEAD_SOURCE_AUTO_EMAIL=false
TEXT_DAILY_CAP=50
LEAD_EMAIL_DAILY_CAP=50    (was 2000)
LEAD_SUPPRESSION_DAYS=30
EMAIL_BOT_POLL_SECONDS=900 (was 45)
EMAIL_FOLLOWUP_DAYS=30     (was 2)
GMAIL_INBOUND=on
GMAIL_INBOUND_INTERVAL_SECONDS=900
GMAIL_OWNER=hello@bizstackperks.com
```

**When you re-enable, do it in this order** so inbound comes back first but you
still approve every send:

```bash
# inbound live, all outbound reviewed by you
railway variables set EMAIL_BOT_ENABLED=1 LEAD_AUTO_SEND=0 \
  --service BizStack-Hosts --environment production
```

Do **not** set `LEAD_AUTO_SEND=1` until you've confirmed suppression works on
live data via `/api/bot/health` → `repeat_sends` staying at zero.

## 8. Still outstanding

- [ ] **SignalWire balance is $0** — every text fails `insufficient_balance`.
      Needs a top-up at portal.signalwire.com. Until then SMS is dead.
- [ ] **Deploy `1ced89b`** (§5) to activate Gmail inbound
- [ ] **Google API enablement + one sign-in per site** (§6)
- [ ] **Rotate exposed secrets** (below)
- [ ] **Delete the stale handoff docs** `HANDOFF_TO_GEMINI.md` and
      `HANDOFF_2026-09-28.md` — they contain live credentials in plaintext and
      make false claims. They're untracked so they never hit git, but they're in
      your working tree. This file supersedes both.
- [ ] `calendar-sa.json` is in the working tree — add to `.gitignore`
- [ ] Consider an apology note to the worst-hit recipients (§2)

## 9. Credential rotation checklist

These were pasted in plaintext in the old handoff docs — treat as compromised:

- [ ] `GOOGLE_CLIENT_SECRET` (broom)
- [ ] `CON_GOOGLE_CLIENT_SECRET` (construction)
- [ ] `RESEND_API_KEY`
- [ ] `GOOGLE_MAPS_API_KEY`
- [ ] `INBOUND_EMAIL_SECRET` (value was pasted in `HANDOFF_TO_GEMINI.md`)
- [ ] `OPENAI_API_KEY`, `SIGNALWIRE_API_TOKEN`, `DATABASE_URL` password
- [ ] `HOSPITABLE_PAT` (a live Hospitable token)

## 10. Tests

No pytest in the venv — run directly with `venv/bin/python <file>`:

```bash
venv/bin/python test_dedup.py          # 40 checks: caps, suppression, inbound, Gmail
venv/bin/python test_schema_safety.py  # DDL deadlock recovery
```

Both pass. Existing suites also pass: `test_loan_outreach`,
`test_documents_service`, `test_stayapi_service`, `test_stayingapi_service`,
`test_str_seed_source`, `test_vapi_materials`.

`test_dedup.py` deliberately fails if someone re-disables the caps, re-nests the
SMS block, or removes the suppression. Worth running after any future change to
`auto_reply.py` or `inbound_email.py`.

## 11. Commits (Broom, newest first)

```
1ced89b  Make Gmail the inbound path (mail moved off Zoho/Resend)   <- NOT LIVE
ca583d2  Exclude signalwire-python/ (1.1GB) from the image too
3248a4b  Add .dockerignore: keep venv/ (1.3GB) and credentials out of the image
19df990  Make schema DDL startup-safe: retry on deadlock instead of aborting
0f57aa4  Fix /hosts 500, inbound 401, and runaway repeat-sends to the same lead
602e829  (previous HEAD) Degrade to SMTP when Resend daily quota is exhausted
```

Construction: `a5878cc` (Gmail inbound, not live), `c11a449`, `13de25b`,
`f03517f`, `756dd8b` (Google modules + main fix batch).

## 12. Quick sanity check after any deploy

```bash
curl -s https://bizstackperks.com | grep -oE '<title>[^<]*</title>'
curl -s https://construction.bizstackperks.com | grep -oE '<title>[^<]*</title>'
# expect "Broom Service" and "Buildstack Construction Co." respectively

curl -s -o /dev/null -w '%{http_code}\n' https://bizstackperks.com/host-password-setup
# expect 200; and 404 on the construction domain (proves apps are not mixed up)
```
