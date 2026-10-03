# Handoff to Gemini — BizStack Hosts + Construction

**Date:** 2026-09-29  
**Session:** Opencode → Gemini  
**Projects:** `/Users/shaunoleary/bizstack-hosts` (Broom Service) + `/Users/shaunoleary/bizstack-construction` (Buildstack Construction)  
**Deployed on Railway:** Project `653fd47f-c670-436d-a108-7bca5dc4e38f`, Environment `3f6e720a-3da7-413c-846c-f9aa1f076401`

---

## 1. Current Status (What Works)

### ✅ Deployed & Live
- **Broom Service:** `https://bizstackperks.com` (service `51a99443-10b2-47ec-8e40-c2a67ec6764f`)
- **Buildstack Construction:** `https://construction.bizstackperks.com` (service `ece05f12-7215-4c16-bebe-43a5428c9057`)
- Both sites return 200/303 correctly

### ✅ Email System (Fixed)
- **Duplicate email bug FIXED** — log-first pattern with `WHERE NOT EXISTS` prevents re-sending
- Auto-reply sends emails via Resend (91 sent in last auto-flush)
- Inbound email webhook: `POST /api/email/inbound` works (tested with secret)
- Gmail API integration ready (needs Google sign-in)

### ✅ Google OAuth (Both Sites)
- **Broom:** `/auth/google?service=broom` → redirects to Google with Broom Client ID
- **Construction:** `/auth/google?service=construction` → redirects to Google with Construction Client ID
- "Sign in with Google" buttons on `/login`, `/worker-login`, `/host-login`

### ✅ Lead Enrichment
- `POST /api/google/maps/enrich-lead` — enrich single lead
- `POST /api/leads/enrich-missing` — nightly job for all leads missing phone/website
- Places API integration (needs Places API enabled in Google Cloud)

### ✅ Calendar Sync
- `POST /api/google/calendar/sync` — sync property calendar to Google Calendar
- `POST /api/google/calendar/sync-all` — sync all properties

### ✅ Channel Sync (Hospitable + Turno)
- Hospitable webhook + scheduled sync
- Turno webhook + scheduled sync
- Auto-dispatch on new bookings (only for NEW reservations, not updates)

---

## 2. What Needs Action (Your To-Do)

### 🔴 Critical (Do First)
| Task | Where | Why |
|------|-------|-----|
| **Add SignalWire funds** | https://portal.signalwire.com | SMS failing: "insufficient balance" ($10-20 fixes it) |
| **Enable Places API** | Google Cloud Console → APIs & Services → Library → "Places API" → Enable | Lead enrichment fails with `REQUEST_DENIED` |
| **Sign in with Google (both sites)** | Visit `/auth/google?service=broom` and `/auth/google?service=construction` | Enables Gmail API for unlimited emails (bypasses Resend daily quota) |

### 🟡 Important
| Task | Details |
|------|---------|
| **Enable INBOUND_POLL** | Set `INBOUND_POLL=on` + `INBOUND_IMAP_USER/PASS` in Railway for IMAP polling |
| **Schedule nightly enrichment** | Add cron/scheduled task: `POST /api/leads/enrich-missing` with `company=broom` and `company=construction` |
| **Set up Resend webhook** | In Resend dashboard: add webhook URL `https://bizstackperks.com/api/email/inbound` with secret `290a6602d795218a6f69e48e36a6cdea` |

---

## 3. Key Files Reference

### Broom Service (`/Users/shaunoleary/bizstack-hosts/`)
| File | Purpose |
|------|---------|
| `main.py` | Main FastAPI app, all routes |
| `auto_reply.py` | Outbound auto-reply, inbound ingestion, duplicate prevention |
| `inbound_email.py` | IMAP poller + Resend webhook handler |
| `google_oauth.py` | OAuth flow, token storage, refresh |
| `google_calendar.py` | Calendar API sync |
| `google_gmail.py` | Gmail API send/receive |
| `google_maps.py` | Geocoding, Places autocomplete, enrichment |
| `channel_sync.py` | Hospitable + Turno sync |
| `templates/*.html` | Jinja2 templates |

### Construction (`/Users/shaunoleary/bizstack-construction/`)
| File | Purpose |
|------|---------|
| `construction_main.py` | Main FastAPI app |
| `auto_reply.py` | Shared with Broom (imported) |
| `inbound_email.py` | Shared |
| `google_oauth.py` | Shared |
| `templates/construction/*.html` | Construction-specific templates |

---

## 4. Railway Environment Variables

### Broom Service (`BizStack-Hosts`)
```bash
# Google OAuth
GOOGLE_CLIENT_ID=1092936843441-g2clv449833ulro81489ap18edc0skrj.apps.googleusercontent.com
GOOGLE_CLIENT_SECRET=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
GOOGLE_REDIRECT_URI=https://bizstackperks.com/auth/google/callback

# Construction OAuth (for cross-site)
CON_GOOGLE_CLIENT_ID=1092936843441-hs082020tlir75jv7j4gfvrdkcm45oh2.apps.googleusercontent.com
CON_GOOGLE_CLIENT_SECRET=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
CON_GOOGLE_REDIRECT_URI=https://construction.bizstackperks.com/auth/google/callback

# Maps
GOOGLE_MAPS_API_KEY=AIzaSyCMr--woroUaleRaMz5DWrJyS3g

# Email
RESEND_API_KEY=re_xvQJ1kz6_EuMqGmpiupwe1dKsuLFh
INBOUND_EMAIL_SECRET=290a6602d795218a6f69e48e36a6cdea
SMTP_FROM=hello@bizstackperks.com

# Caps
EMAIL_DAILY_CAP=1000
LEAD_EMAIL_DAILY_CAP=2000

# SignalWire (needs funds)
SIGNALWIRE_PHONE=+17579087121
SIGNALWIRE_PROJECT_ID=...
SIGNALWIRE_API_TOKEN=...
SIGNALWIRE_SPACE_URL=...
```

### Construction Service (`BizStack-Construction`)
```bash
# Google OAuth
CON_GOOGLE_CLIENT_ID=1092936843441-hs082020tlir75jv7j4gfvrdkcm45oh2.apps.googleusercontent.com
CON_GOOGLE_CLIENT_SECRET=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
CON_GOOGLE_REDIRECT_URI=https://construction.bizstackperks.com/auth/google/callback

# Shared Maps
GOOGLE_MAPS_API_KEY=AIzaSyCMr--woroUaleRaMz5DWrJyS3g

# Company identity (set in last deploy)
COMPANY_NAME=Buildstack Construction Co.
COMPANY_PHONE=+1 (757) 908-7121
COMPANY_EMAIL=hello@bizstackperks.com
COMPANY_DOMAIN=construction.bizstackperks.com
SERVICE_AREA=Williamsburg–Hampton Roads, VA · Currituck County & Elizabeth City, NC
```

---

## 5. Common Commands

```bash
# Deploy Broom
railway up --project 653fd47f-c670-436d-a108-7bca5dc4e38f \
  --environment 3f6e720a-3da7-413c-846c-f9aa1f076401 \
  --service BizStack-Hosts --detach

# Deploy Construction
railway up --project 653fd47f-c670-436d-a108-7bca5dc4e38f \
  --environment 3f6e720a-3da7-413c-846c-f9aa1f076401 \
  --service BizStack-Construction --detach

# View logs
railway logs --service=BizStack-Hosts --environment=production --tail=50
railway logs --service=BizStack-Construction --environment=production --tail=50

# Set variables
railway variables set KEY=VALUE --service=BizStack-Hosts --environment=production
railway variables set KEY=VALUE --service=BizStack-Construction --environment=production
```

---

## 6. Testing Checklist

### After Google Sign-In
- [ ] Visit `https://bizstackperks.com/auth/google?service=broom` → sign in → grants Calendar + Gmail scope
- [ ] Visit `https://construction.bizstackperks.com/auth/google?service=construction` → sign in
- [ ] Test Gmail send: `POST /api/google/gmail/send` with cookie
- [ ] Test Calendar sync: `POST /api/google/calendar/sync` with `property_id`
- [ ] Test lead enrichment: `POST /api/google/maps/enrich-lead`

### Inbound Email
- [ ] Set Resend webhook to `https://bizstackperks.com/api/email/inbound`
- [ ] Test webhook with secret: `290a6602d795218a6f69e48e36a6cdea`
- [ ] Enable IMAP poll: `INBOUND_POLL=on` + `INBOUND_IMAP_USER/PASS` in Railway

---

## 7. Known Issues / Watchouts

| Issue | Status | Workaround |
|-------|--------|------------|
| SMS failing | SignalWire balance $0 | Add $10-20 at portal.signalwire.com |
| Places API disabled | `REQUEST_DENIED` on enrichment | Enable in Google Cloud Console |
| Resend daily quota | 100/day free tier | Sign in with Google → use Gmail API |
| IMAP poll not running | `INBOUND_POLL` not set | Add `INBOUND_POLL=on` + IMAP creds |
| Nightly enrichment not scheduled | Manual only | Add cron job to call `/api/leads/enrich-missing` |

---

## 8. Database Notes

- **Tables:** `leads`, `comms_logs`, `users`, `crew`, `properties`, `calendar_events`, `google_tokens`, `outbound_log`, `app_settings`
- **Duplicate prevention:** `comms_logs` has `external_id` unique index; auto-reply uses `WHERE NOT EXISTS` before insert
- **Inbound email:** Matches sender email to `leads.email`, updates `last_reply_at`, appends to `notes`

---

## 9. Next Steps for Gemini

1. **Complete the 3 critical tasks** (SignalWire, Places API, Google sign-in)
2. **Set up Resend webhook** in Resend dashboard
3. **Schedule nightly enrichment** via Railway scheduled task or external cron
4. **Enable IMAP poll** for inbound email polling
5. **Monitor** - check Railway logs daily for first week

---

## 10. Quick Links

- **Railway Dashboard:** https://railway.com/project/653fd47f-c670-436d-a108-7bca5dc4e38f
- **Google Cloud Console:** https://console.cloud.google.com (project: `bizstack-hosts`)
- **SignalWire Portal:** https://portal.signalwire.com
- **Resend Dashboard:** https://resend.com
- **Broom Live:** https://bizstackperks.com
- **Construction Live:** https://construction.bizstackperks.com

---

**All code committed and deployed. Both sites live. Ready for you to complete the 3 critical items above.**