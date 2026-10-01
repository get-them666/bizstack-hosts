# SESSION.md — 2026-09-30

Pick-up notes for BizStack Hosts (Broom) + BizStack Construction.

**Status: both sites are UP. An outage on 2026-09-30 caused every DB-backed page
to 500; root cause and fix are in §0 — read that first, it will bite again.**
The automated sending bot is switched OFF on purpose (§7).

---

## 0. 🚨 MOST RECENT: both sites 500'd on every DB page (2026-09-30 ~18:38–19:26, RESOLVED)

**Symptom:** `https://bizstackperks.com/hosts` and `/api/bot/health` returned a
bare `Internal Server Error`. Both apps were `RUNNING`, both root pages returned
200 — it looked like the sites were "up" while every real page was dead. So
**don't judge health by the root URL.** Check `/hosts` (expect 303) and
`/api/bot/health` (expect 401) — both are auth-gated, so those codes prove the DB
round-trip works.

**Root cause — a rotated DB password that PgBouncer never picked up:**

1. The production `DATABASE_URL` password was rotated (this was the §9 credential
   rotation). `railway variables` was updated on **Postgres, PgBouncer, and both
   apps**, and Postgres was redeployed at 18:38. On restart, Postgres applied the
   new password to the live `postgres` role.
2. **PgBouncer was never redeployed.** Its `userlist.txt` is generated from
   `POSTGRES_PASSWORD` **at container start**, so the long-running PgBouncer
   container (last deployed 2026-09-26) was still holding the *old* password.
3. Apps → PgBouncer succeeded. **PgBouncer → Postgres** failed, so every query
   died with `FATAL: SASL authentication failed`. Nothing that checked only the
   root URL or only the app's health would have caught it.

The tell-tale in the PgBouncer log is the connection prefix:
`railway/postgres@10.x.x.x password authentication failed` — the client got in,
the *upstream* hop is what broke.

**Fix (took ~90s, no rebuild, no data loss):**

```bash
railway redeploy --service PgBouncer --environment production --yes
```

Verified after: last Postgres auth failure was `18:48:52`, restart was `19:25:48`,
and there were **zero** auth failures or app tracebacks after it.

### 🚩 Rule: after ANY Postgres password rotation, redeploy PgBouncer too

```bash
railway variables set POSTGRES_PASSWORD=<new> PGPASSWORD=<new> \
  --service Postgres --environment production
railway variables set POSTGRES_PASSWORD=<new> PGPASSWORD=<new> \
  --service PgBouncer --environment production
railway redeploy --service Postgres --environment production --yes
railway redeploy --service PgBouncer --environment production --yes   # <- easy to forget
railway redeploy --service BizStack-Hosts --environment production --yes
railway redeploy --service BizStack-Construction --environment production --yes
```

All four services must agree, and **all four must be redeployed.** Setting the
variable without the restart is a no-op; that is the whole bug.

Also note: the old password is still recoverable from git history in commit
`bda6fce` (it was a hardcoded `DATABASE_URL` fallback, host
`roundhouse.proxy.rlwy.net:35421`). Treat the current password as compromised
too until that history is scrubbed.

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

Live right now (verified 2026-09-30 19:27Z):

- Broom: deployment `8c1ffb32` — https://bizstackperks.com
- Construction: deployment `b67c8c04` — https://construction.bizstackperks.com
  (correctly serving "Buildstack Construction Co.")
- Postgres `4907780a`, PgBouncer redeployed `19:25:48Z` (see §0)

**§5 is now RESOLVED — `1ced89b` did get promoted.** The deployment-promotion
problem described previously no longer applies; the code is live and the Gmail
inbound path is running. **What is still missing is the Google sign-in itself**
(§6) — the code runs but has no token, so it logs
`Gmail list failed: No valid access token for hello@bizstackperks.com`.

That distinction matters: *the code deployed, the credential never arrived.*
Inbound is still effectively dead. See §7.

Note the app **is** correct and healthy on the current deploy — this was a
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

## 7. 🚨 Bot is ON and auto-sending — but inbound is DEAD (read this)

**This section has changed since it was last written. The bot is no longer off.**
Actual live values, verified on both services 2026-09-30 19:27Z:

```
EMAIL_BOT_ENABLED=true      <-- bot loop is RUNNING
LEAD_AUTO_SEND=1            <-- auto-SENDS, no human approval
LEAD_SOURCE_AUTO_EMAIL=false
LEAD_EMAIL_DAILY_CAP=50
TEXT_DAILY_CAP=50
EMAIL_BOT_POLL_SECONDS=900
LEAD_RETOUCH_DAYS=5         <-- new, replaces EMAIL_FOLLOWUP_DAYS
LEAD_SUPPRESSION_DAYS=3650  <-- was 30
GMAIL_INBOUND=on
```

The loop is genuinely firing — logs show e.g.
`📧[emailbot] broom: skipped 30 lead(s) excluded from automated email` and 66
`source 'sam-gov' is blocked` skips.

### Why this is still dangerous, despite the guardrails

A lot of real safety work landed after §2 (see §13), and the old runaway
failure mode is genuinely closed — there is now a hard 50/day cap per service
instead of 116,992 in a day, federal addresses are blocked on every path, and
each address gets at most two touches ever. That is a big improvement.

**But the single most important brake is missing: inbound.** The live log says:

```
📧[emailbot] gmail inbound construction: Gmail list failed:
  No valid access token for hello@bizstackperks.com
```

Nobody has completed the Google sign-in in §6. So:

- Inbound records **nothing**. `inbound_today` will stay 0.
- `last_reply_at` is never written.
- `_lead_replied()` therefore never fires.
- The bot **cannot know when a human has replied**, and so cannot stop emailing
  someone who just wrote back.

That is the same blind spot that caused §3 and §4. The outbound caps limit the
blast radius to 50/day; they do not stop the bot from mailing a person who
already replied.

The Zoho IMAP poller is also still erroring, as expected, since IMAP is disabled
server-side:
`[ALERT] You are yet to enable IMAP for your account`

### Recommended, in order

```bash
# 1. Finish inbound FIRST - this needs your browser, I cannot do it
#    https://bizstackperks.com/auth/google?service=broom
#    https://construction.bizstackperks.com/auth/google?service=construction
#    then confirm /api/bot/health shows inbound_today > 0

# 2. Until then, put outbound back in review mode
railway variables set LEAD_AUTO_SEND=0 --service BizStack-Hosts --environment production
railway variables set LEAD_AUTO_SEND=0 --service BizStack-Construction --environment production
```

Only go back to `LEAD_AUTO_SEND=1` once `inbound_today` is non-zero and
`repeat_sends` on `/api/bot/health` is staying at zero.

## 8. Still outstanding

- [ ] **Google sign-in per site (§6) — highest priority.** Until this is done
      inbound is dead and the bot cannot see replies. Everything else is
      downstream of it.
- [ ] **Decide on `LEAD_AUTO_SEND`** (§7) — it is `1` right now, with no inbound.
- [ ] **SignalWire balance is $0** — every text fails `insufficient_balance`.
      Needs a top-up at portal.signalwire.com. Until then SMS is dead.
- [ ] **Rotate exposed secrets** (below) — and note `DATABASE_URL` was rotated
      on 2026-09-30, which caused the §0 outage
- [ ] **Delete the stale handoff docs** `HANDOFF_TO_GEMINI.md` and
      `HANDOFF_2026-09-28.md` — they contain live credentials in plaintext and
      make false claims. They're untracked so they never hit git, but they're in
      your working tree. This file supersedes both.
- [ ] `calendar-sa.json` is in the working tree — add to `.gitignore`
- [ ] Consider an apology note to the worst-hit recipients (§2)

## 9. Credential rotation checklist

These were pasted in plaintext in the old handoff docs — treat as compromised:

- [x] `DATABASE_URL` password — **rotated 2026-09-30**, but the old value is still
      recoverable from git history in commit `bda6fce`, so history needs
      scrubbing too. Also see §0.
- [ ] `GOOGLE_CLIENT_SECRET` (broom)
- [ ] `CON_GOOGLE_CLIENT_SECRET` (construction)
- [ ] `RESEND_API_KEY`
- [ ] `GOOGLE_MAPS_API_KEY`
- [ ] `INBOUND_EMAIL_SECRET` (value was pasted in `HANDOFF_TO_GEMINI.md`)
- [ ] `OPENAI_API_KEY`, `SIGNALWIRE_API_TOKEN`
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
d90b3de  Contact once, then only on a response       <- the outreach rule
8c670bc  Research property leads into a reachable contact
9afc881  Two-touch outreach policy, and reconnect loan replies to Gmail
b09ee70  Block sam-gov and federal contacts from every outbound channel
8226da4  Dedupe sweep candidates by address so one person gets one email
c726358  Surface the photo quote on the booking page
bda6fce  Stop defaulting DATABASE_URL to a hardcoded production password
2ee5754  Keep credential-bearing handoff notes out of the image
347090c  Add Cloud Vision photo-to-quote flow
1ced89b  Make Gmail the inbound path (mail moved off Zoho/Resend)
```

Construction: `f40819e` (contact once, then only on a response — same fix, plus
`test_contact_policy.py`, its first coverage of `contact_policy_allows`),
`90b3b59`, `b195a23`, `8d5ba3d`, and earlier `a5878cc` (Gmail inbound), `c11a449`,
`13de25b`, `f03517f`, `756dd8b`.

## 12. Quick sanity check after any deploy

**Do not use the root URL as your health check.** In the §0 outage both root
pages returned 200 while every DB-backed page was a 500. Check an auth-gated
DB-backed page instead — the redirect/auth code proves the query worked:

```bash
# expect 303 (redirect to login) — NOT 500. This is the real canary.
curl -s -o /dev/null -w 'broom /hosts: %{http_code}\n' https://bizstackperks.com/hosts
# expect 401 unauthenticated — NOT 500. Proves comms_logs queries work.
curl -s -o /dev/null -w 'broom /api/bot/health: %{http_code}\n' https://bizstackperks.com/api/bot/health
# expect 404 — proves the construction app is a different app
curl -s -o /dev/null -w 'con /hosts: %{http_code}\n' https://construction.bizstackperks.com/hosts

curl -s https://bizstackperks.com | grep -oE '<title>[^<]*</title>'
curl -s https://construction.bizstackperks.com | grep -oE '<title>[^<]*</title>'
# expect "Broom Service" and "Buildstack Construction Co." respectively

curl -s -o /dev/null -w '%{http_code}\n' https://bizstackperks.com/host-password-setup
# expect 200; and 404 on the construction domain (proves apps are not mixed up)
```

And after **anything** touching Postgres or its password:

```bash
# last Postgres auth failure must predate the redeploy
railway logs --service Postgres --environment production -n 20 | grep 'authentication failed'
railway logs --service PgBouncer --environment production -n 20 | grep -i 'authentication failed'
# the connection prefix tells you which hop broke:
#   railway/postgres@...  = pgbouncer -> postgres  (the §0 bug)
#   <app ip>@...          = app -> pgbouncer
```

## 13. Guardrail work landed after the §2 runaway (undocumented until now)

These eight commits were made after this file was last written and were never
recorded here. They are the reason the bot can be on at all:

- **`8226da4`** — the `leads` table held **248 duplicate addresses**; a sweep
  returning every row mailed one person once per row. One VA.gov address got 6
  identical emails in 4 seconds. Now `DISTINCT ON (LOWER(email))`: broom 48→31
  rows, construction 72→36, same distinct address set.
- **`b09ee70`** — `LEAD_SOURCE_AUTO_EMAIL` only stopped *new* sam-gov ingestion,
  so the **126 rows already in the table kept being swept**. 13 federal emails
  went out on the day this was fixed. `blocked_reason()` now gates all four
  contact paths (sweep, auto-flush, `auto_reply_to_lead`, Vapi dialer) plus
  `send_bid_inquiry`, and blocks `.gov`/`.mil` by domain as well as by source,
  because a federal address can arrive from any source.
- **`9afc881`** — at most **two touches per lead per channel, ever**. First
  always goes; a second only if the lead replied or `LEAD_RETOUCH_DAYS` (5)
  elapsed. After that the address is closed permanently — a count, not a window,
  which is what `EMAIL_FOLLOWUP_DAYS` could never express. Every withholding
  decision is written to `leads.notes` behind an `[outreach-policy]` marker so
  it is auditable in Postico. Also reconnected loan replies to Gmail.
- **`8c670bc`** — `permit_finder` and `reddit` rows held a property event, not a
  person, so the send pipeline looked idle. `lead_research` geocodes the address,
  looks for a business, and optionally skip-traces the owner. It never invents a
  contact: unresolvable rows are recorded as unresolved, with the reason, in
  `leads.notes`.
- **`bda6fce`** — removed the hardcoded `DATABASE_URL` fallback that had the live
  production password in source, in git history, and in every built image. This
  is the commit the §0 outage traces back to.

With those in place the old runaway mode is genuinely closed. The remaining gap
is inbound — see §7.

## 14. The outreach rule (as of 2026-09-30 — this is the real one)

**Contact once. A follow-up may follow a reply, or once 5 days have passed.
After that, never again unless the lead responds.**

This is the rule to hold to. It is enforced in
`auto_reply.contact_policy_allows()` on both apps:

| Prior touches | Lead replied? | Result |
|---|---|---|
| 0 | — | **sends** — first contact always |
| 1 | no, < 5 days | withheld: `follow-up waits N.Nd` |
| 1 | no, ≥ 5 days | **sends** — the one timed follow-up |
| 1 | yes | **sends** — a reply reopens it |
| 2+ | no | withheld: `contacted Nx with no reply — never again without a response` |
| 2+ | yes | **sends**, until `LEAD_MAX_TOUCHES_REPLIED` (3) |
| any | count unreadable | withheld — **fails closed** |

Env: `LEAD_MAX_TOUCHES=2`, `LEAD_RETOUCH_DAYS=5`, `LEAD_MAX_TOUCHES_REPLIED=3`
(set explicitly on both services).

Two things worth remembering about this rule:

- **Elapsed time is not a reason to contact anyone.** The 5-day timer buys
  exactly one follow-up and no more. It is not a recurring cadence.
- **`LEAD_MAX_TOUCHES_REPLIED` has to exist.** `_lead_replied()` means *ever
  replied*, so a reply-unlock with no ceiling would leave any address that once
  responded permanently eligible, and the sweep would never stop. The ceiling is
  what makes "unless they respond" safe to implement.

Both repos now assert this behaviour, so it cannot drift back:
`venv/bin/python test_dedup.py` (broom, §4) and
`venv/bin/python test_contact_policy.py` (construction). The construction file
is new — that repo previously had **no** coverage of `contact_policy_allows`,
which is exactly how the old two-touch rule survived there unnoticed.

### The federal exclusion is a domain block, not a fuzzy match

`blocked_reason()` blocks a lead if its source is blocklisted **or** its address
domain ends in `.gov` or `.mil`. Because the suffix is dot-anchored, every real
federal mailbox is caught including subdomains (`mail.va.gov`, `a.b.nps.gov`),
while private domains that merely contain the word are not — `govtrack.us` is a
nonprofit, and `va.gov.evil.com` is attacker-controlled. `govtrack.us` being
sendable is correct, not a gap.

---

## 15. A mailed letter counts as one touch (2026-09-30)

**Read this before recording any mailed letter against a lead.**

The rule: contact once, then one follow-up 5 days later, then never again unless
the lead responds. **A printed letter mailed to a lead consumes that same single
touch.** It is not a free extra channel. If it were, a lead could receive two
letters *and* two emails — four contacts against a two-touch rule.

This bites hardest on exactly the leads the owner now wants to write to. The
permit feeds return an address and nothing else — no name, phone or email — so
those leads have no channel the email/text bot can reach. They sit at **zero
touches**, never contacted, precisely because there was nothing to send to.
Mailing them is their first contact, and it counts as one.

### What was wrong

`comms_logs` had **no `lead_id`** and counted only per `(channel, recipient)`:

```sql
WHERE direction = 'outbound' AND channel = %s AND LOWER(recipient) = LOWER(%s)
```

A letter logged as `channel='mail'` therefore opened its own counter at zero.
The lead's mail count and their email count were unrelated numbers, so nothing
stopped a letter + email + letter + email.

### The fix, mirrored in both repos

`bizstack-hosts` and `bizstack-construction` each carry their **own** copy of
`auto_reply.py`. They are separate repos with separate `contact_policy_allows`;
editing one does nothing for the other. Both were changed.

- `comms_logs.lead_id INTEGER` (nullable) + partial index, via idempotent
  `ALTER TABLE ... ADD COLUMN IF NOT EXISTS`. Declared in `init_db.py` **and**
  `main.py` here — `CREATE TABLE IF NOT EXISTS` will not alter a table that
  already exists, so a fresh init needs the same statement the running app
  issues.
- `contact_policy_allows` counts every outbound touch to the lead across **all**
  channels when `lead_id` is known, then takes the **max** of that and the old
  per-`(channel, recipient)` count.

The `max` is not defensive padding. Historical rows have `lead_id = NULL`, so a
lead-wide-only count would read every previously-contacted lead as **zero**
touches and re-contact people who already ignored us. Under-counting here is
the failure mode that actually does damage.

### Verified on this repo's copy

| State | Result |
|---|---|
| letter mailed 0d ago | email blocked — `follow-up waits 5.0d` |
| letter mailed 6d ago | email allowed (the one timed follow-up) |
| 2 letters, any age | closed — `contacted 2x with no reply` |

**Not verified:** against a real database. Behaviour was confirmed with a fake
cursor standing in for the two queries.

### Still outstanding

`test_contact_policy.py` (construction) now covers the cross-channel count: a
letter blocks a same-day email, permits the one 5-day follow-up, closes the
lead after two, and legacy NULL-`lead_id` history still counts. 22 pass. Its old
`policy is per-channel: text starts fresh` assertion passed *vacuously* — the
fake DB returned the same count for every query — so it could never have caught
the per-channel bug. Verified the new assertions fail (3 failures) when the
cross-channel branch is disabled.

Letters themselves are rendered by `mail_letters.py` in the **construction**
repo — `python mail_letters.py --list` to preview, `--out <dir>` to render. It
is offline by design and writes nothing to `comms_logs`; recording a mailed
letter is a separate deliberate step.
