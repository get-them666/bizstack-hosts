# Master Architecture & Rules: Broom Service

> **MANDATORY FIRST STEP:** Every AI session MUST read `SESSIONS.md` before starting any work, and MUST append a dated entry after finishing. This is the single source of truth for what has been done, what is broken, and what is next. Never skip this step.

> **POST-DEPLOYMENT RULE:** After every deployment to DigitalOcean (159.203.175.39), commit all changes (excluding .env files) and push to GitHub. This keeps the repo in sync with production.

## 1. Brand & Domain Mapping
- **Domain 1 (`bizstackperks.com`):** **Broom Service** (Short-Term Rental Cleaning & Co-Hosting). Phone: `+1 (757) 908-7121`. Features: Flat-Rate Turnover Calculator, Rental Analysis Report, Passwordless Client Portal, Worker/Cleaner Dispatch App, AI Voice Assistant.
- **Domain 2 (`construction.bizstackperks.com`):** **BuildStack Construction LLC** (General Contractor & STR Make-Ready). Phone: `+1 (757) 846-9275`, Email: `hello@bizstackperks.com`. Features: Free Estimate Form, Standard Scopes/Pricing, Client Portal, Owner/Admin Login, 24/7 AI Call/Text Assistant, Live Chat Widget.
- **Cross-Brand Loop:** Investors moving from a BuildStack renovation into Broom Service STR management must share unified customer/property records in the backend.

## 2. Strict Coding Rules
- **No Mock Data or Stubs:** Every form submission, calculator quote, chat message, email trigger, and voice webhook must hit real database tables and live API endpoints.
- **Isolation:** Fix one module at a time. Never rewrite working UI layouts when wiring backend logic.
- **Verification:** Run `python3 -m py_compile` on every modified Python file after every phase. Do not mark a phase done until it compiles with zero errors.

## 3. Brand Phone Isolation
- **Broom Service:** +1 (757) 908-7121 — used in `bot_knowledge.md`, `main.py`, `auto_reply.py`, `signalwire_service.py`, all templates, and all voice/SMS/webhook responses.
- **BuildStack Construction:** +1 (757) 846-9275 — used in `construction_knowledge.md`, `construction_main.py`, all construction templates and voice/SMS/webhook responses.
- **Never mix them.** A Broom Service customer must never see the Construction number, and vice versa.

## 4. Shared Inbox Classification
- `hello@bizstackperks.com` is shared between both brands.
- `_company_for_recipients()` in `main.py` classifies brand intent from subject/body content using keyword scoring.
- Construction keywords: estimate, bid, roofing, kitchen, renovation, permit, contractor, etc.
- Broom keywords: cleaning, turnover, booking, guest, STR, Airbnb, checkout, etc.

## 5. Production Architecture
- **Host:** DigitalOcean droplet `bizstack-prod` at `159.203.175.39`
- **Container:** `bizstack-hosts-1` (Broom Service)
- **Database:** Postgres `db-hosts`
- **Deploy dir:** `/opt/bizstack/hosts` — a plain **rsync target, not a git checkout**. Sync from `~/bizstack-hosts` with `rsync`, then rebuild `bizstack-hosts-1`; never `git pull` in the deploy dir.
- **Deploy:** `rsync -a --exclude .env ~/bizstack-hosts/ /opt/bizstack/hosts/`, then `docker compose up -d --build hosts`.
- **Secrets:** `/opt/bizstack/hosts.env` (never committed to Git)

## 6. Suppress & Log Everything
- Every outbound email/SMS must pass `suppression.py` checks (DNC, opt-outs, federal blocks).
- Every inbound/outbound communication must be logged to `comms_logs`.
- Every transport send must be recorded in `transport_health`.
- Fail closed: if the suppression table is unreachable, do not send.

## 7. Copilot Memory
- Every Copilot turn must be persisted to `copilot_messages` via `copilot_memory.py`.
- History is replayed on every turn via `process_conversation()`.
- Retention: 10 years for owner, 30 days for visitors.

## 8. Outbound Channel Isolation
- `auto_reply.fire_lead_draft` records one `attempts` entry per channel it tries (`channel`, `ok`, `transport`, `why`). `fire_all_drafts` and `auto_flush_drafts` circuit-break each transport **independently**: three consecutive transport failures stop that channel for the sweep only, and queued drafts for the healthy channel keep sending.
- Policy holds (suppression, cadence, daily cap, replied) are not transport failures. They are reported as `transport=False` and must never trip a breaker.
- A lead with a real email is never put through the paid lookup. `lead_research.research_leads` excludes it, and `email_bot.email_outstanding_leads` stages/sends its first touch independently of any enrichment.
- A 401/402/403/429 from a paid lookup short-circuits that provider for the rest of the pass. It must never stop the free Google half or the email sweep.
- `suppression.py` speaks `sms`, not `text`; map the channel before calling `check_outbound` or a DNC phone entry is never consulted.
- **Never couple email delivery to SMS transport health or paid skip-trace balances.** A dead 10DLC campaign or a zero Tracerfy balance must not stop email drafts or the free email lane.
- No-reply/system notification addresses are **absolute blocks**: `auto_reply.is_no_reply` rejects `do-not-reply@*`, `noreply@*`, `no-reply@*`, `mailer-daemon@*`, `postmaster@*` **and every `*@pro.thumbtack.com` sender** in `blocked_reason`, `contact_policy_allows`, and `ensure_lead_reply`. Never stage or send an email to one. Drop only the email leg and let SMS run when a phone exists; with no phone, skip cleanly.
- Thumbtack ingest must use a real Reply-To/body address or a `@lead.local` placeholder, never the system sender.
- A disabled automation switch must be loud at boot: `email_bot.startup_warnings()` prints `[startup-warning]` when `BOT_AUTO_SEND_EMAIL` is false, `LEAD_SOURCE_AUTO_EMAIL=0`, or `LEAD_AUTO_SEND` is not on. `LEAD_AUTO_SEND` is the switch `_review_mode()` actually reads; `BOT_AUTO_SEND_EMAIL=true` alone does not make the app send.
- Regression coverage: `test_email_isolation.py`.

## 9. Test Fixture Privacy
- **Never** use a real person's name, email address, phone number, street address, or account number in a unit test fixture.
- Use generic placeholders: `Test Customer`, `owner@example.com`, `customer@example.com`, `+15555550100`, `123 Main St`.
- Real owner and customer details belong in env vars or the secret store, never in the test suite. Historical fixtures may exist; do not add new ones and anonymise them when touched.

## 10. Row-Shape Resilience
- Batch and CLI entry points (`fire_all_drafts`, `research_leads`, research loops) must accept **both** `dict_row` rows and plain tuple rows. Normalize with a helper before calling `.get()` or indexing `["id"]`.
- The worker uses `dict_row`, but a CLI script may pass a standard `psycopg.connect()` cursor; neither shape may raise `tuple indices must be integers` or `'tuple' object has no attribute 'get'`.
