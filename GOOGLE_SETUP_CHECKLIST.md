# Google Cloud Setup Checklist for BizStack

**Time: ~20 minutes**  
**Do this once, then paste the 6 values below into Railway.**

---

## Step 1: Create Project (2 min)

1. Open: https://console.cloud.google.com
2. Top bar → **Select Project** → **New Project**
3. Name: `bizstack-hosts` → **Create**
4. Wait for spinner → **Select Project** (bell icon → select `bizstack-hosts`)

---

## Step 2: Enable APIs (3 min)

**APIs & Services → Library** → Search & Enable each:

| API | Search Term |
|-----|-------------|
| Google Identity (OAuth 2.0) | "Google Identity" |
| Google Calendar API | "Calendar API" |
| Gmail API | "Gmail API" |
| Maps JavaScript API | "Maps JavaScript API" |
| Geocoding API | "Geocoding API" |
| Places API | "Places API" |
| Distance Matrix API | "Distance Matrix API" |

→ Click each → **Enable** → wait for green check.

---

## Step 3: OAuth Consent Screen (3 min)

**APIs & Services → OAuth Consent Screen**

1. **User Type**: `External` → **Create**
2. App name: `Broom Service` → **Save and Continue**
3. **Scopes** → **Add or Remove Scopes** → Check:
   - `openid`
   - `email`
   - `profile`
   - `https://www.googleapis.com/auth/calendar`
   - `https://www.googleapis.com/auth/gmail.send`
   - `https://www.googleapis.com/auth/gmail.readonly`
   → **Save and Continue**
4. **Test Users** → Add your email (`soleary0006@gmail.com`) → **Save and Continue**
5. **Summary** → **Back to Dashboard**

---

## Step 4: Create OAuth Client IDs (3 min)

**APIs & Services → Credentials** → **+ Create Credentials** → **OAuth Client ID**

### A. Broom Service (bizstackperks.com)
- Application type: `Web application`
- Name: `Broom Service Web`
- **Authorized redirect URIs** (add both):
  ```
  https://bizstackperks.com/auth/google/callback
  http://localhost:8000/auth/google/callback
  ```
- **Create** → **Copy Client ID & Secret** → Save as:
  ```
  GOOGLE_CLIENT_ID=xxxxx.apps.googleusercontent.com
  GOOGLE_CLIENT_SECRET=xxxxx
  ```

### B. Buildstack Construction (construction.bizstackperks.com)
- Application type: `Web application`
- Name: `Buildstack Construction`
- **Authorized redirect URIs**:
  ```
  https://construction.bizstackperks.com/auth/google/callback
  http://localhost:8001/auth/google/callback
  ```
- **Create** → **Copy Client ID & Secret** → Save as:
  ```
  CON_GOOGLE_CLIENT_ID=xxxxx.apps.googleusercontent.com
  CON_GOOGLE_CLIENT_SECRET=xxxxx
  ```

---

## Step 5: Create Service Accounts (4 min)

**APIs & Services → Credentials** → **+ Create Credentials** → **Service Account**

### A. Calendar Sync
- Name: `bizstack-calendar-sync` → **Create and Continue**
- **Grant access** → Role: `Project → Viewer` (optional) → **Done**
- Click the created service account → **Keys** tab → **Add Key** → **Create New Key** → **JSON** → **Create**
- **Save file** → `calendar-sa.json`
- **Base64 encode**: `cat calendar-sa.json | base64 -w 0`
- Save output as: `GOOGLE_CALENDAR_SA_JSON`

### B. Gmail Sender
- Name: `bizstack-gmail-sender` → **Create and Continue** → **Done**
- Click it → **Keys** → **Add Key** → **Create New Key** → **JSON** → **Create**
- **Save file** → `gmail-sa.json`
- **Base64 encode**: `cat gmail-sa.json | base64 -w 0`
- Save output as: `GOOGLE_GMAIL_SA_JSON`

---

## Step 6: Domain-Wide Delegation (REQUIRES SUPER ADMIN) (3 min)

**Only works if you're a Google Workspace Super Admin.**

1. Open: https://admin.google.com → **Security** → **API Controls** → **Domain-wide Delegation**
2. **Add New** → Paste each service account's **Client ID** (from service account details page) with scopes:

| Service Account Client ID | OAuth Scopes (comma-separated) |
|---------------------------|--------------------------------|
| `bizstack-calendar-sync` | `https://www.googleapis.com/auth/calendar` |
| `bizstack-gmail-sender` | `https://www.googleapis.com/auth/gmail.send,https://www.googleapis.com/auth/gmail.readonly` |

3. **Authorize** each.

> ⚠️ If you're NOT a super admin, ask your Workspace admin to do this step. Without it, Calendar/Gmail API only work for the service account itself (not as users).

---

## Step 7: Create Maps API Key (2 min)

**APIs & Services → Credentials** → **+ Create Credentials** → **API Key**

1. Copy key → Save as: `GOOGLE_MAPS_API_KEY`
2. Click **Restrict Key** → **Application restrictions** → `HTTP referrers` → Add:
   ```
   https://bizstackperks.com/*
   https://construction.bizstackperks.com/*
   http://localhost:8000/*
   http://localhost:8001/*
   ```
3. **API restrictions** → **Restrict key** → Check:
   - Maps JavaScript API
   - Geocoding API
   - Places API
   - Distance Matrix API
4. **Save**

---

## Step 8: Add to Railway (2 min)

**Railway Dashboard** → `BizStack-Hosts` service → **Variables** → **Add**:

| Variable | Value |
|----------|-------|
| `GOOGLE_CLIENT_ID` | From Step 4A |
| `GOOGLE_CLIENT_SECRET` | From Step 4A |
| `GOOGLE_REDIRECT_URI` | `https://bizstackperks.com/auth/google/callback` |
| `GOOGLE_CALENDAR_SA_JSON` | Base64 from Step 5A |
| `GOOGLE_GMAIL_SA_JSON` | Base64 from Step 5B |
| `GOOGLE_MAPS_API_KEY` | From Step 7 |

**Repeat for `BizStack-Construction` service** with `CON_` prefix:
| Variable | Value |
|----------|-------|
| `CON_GOOGLE_CLIENT_ID` | From Step 4B |
| `CON_GOOGLE_CLIENT_SECRET` | From Step 4B |
| `CON_GOOGLE_REDIRECT_URI` | `https://construction.bizstackperks.com/auth/google/callback` |
| `GOOGLE_CALENDAR_SA_JSON` | Same as above |
| `GOOGLE_GMAIL_SA_JSON` | Same as above |
| `GOOGLE_MAPS_API_KEY` | Same as above |

---

## Step 9: Paste Values Here

Once done, reply with these 6 values (redact secrets if sharing publicly):

```
GOOGLE_CLIENT_ID=
GOOGLE_CLIENT_SECRET=
GOOGLE_CALENDAR_SA_JSON=  (base64)
GOOGLE_GMAIL_SA_JSON=     (base64)
GOOGLE_MAPS_API_KEY=
CON_GOOGLE_CLIENT_ID=
CON_GOOGLE_CLIENT_SECRET=
```

---

## What Happens Next

I'll write:
1. `google_oauth.py` — Sign in with Google flow
2. `google_calendar.py` — 2-way Calendar sync for bookings
3. `google_gmail.py` — Send/receive via Gmail API
4. `google_maps.py` — Geocoding, Places autocomplete
5. Routes in `main.py` — `/auth/google`, `/auth/google/callback`, sync endpoints
6. UI updates — "Sign in with Google" buttons, Calendar sync in Settings, address autocomplete

**Total code: ~500 lines. Deploy time: ~2 min after you paste values.**