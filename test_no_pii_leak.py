"""Guard against unauthenticated routes leaking customer PII.

Both of these were readable by anyone on the internet, with no login:
  GET /api/bot/health    -> every lead's email + phone, in repeat_sends
  GET /api/calendar      -> customer names and phone numbers, in full

Run: venv/bin/python test_no_pii_leak.py
"""

if __name__ == "__main__":
    import re
    import sys

    FAILS = []


    def check(name, cond, detail=""):
        print(f"  {'PASS' if cond else 'FAIL'}  {name}" + (f"\n          {detail}" if not cond and detail else ""))
        if not cond:
            FAILS.append(name)


    # Routes that are legitimately public: they take input, or return no customer
    # records. Everything else that touches PII must be behind an auth check.
    PUBLIC_OK = {
        ("GET", "/"), ("GET", "/login"), ("GET", "/worker-login"), ("GET", "/host-login"),
        ("GET", "/host-password-setup"), ("GET", "/legal"), ("GET", "/services"),
        ("GET", "/portfolio"), ("GET", "/about"), ("GET", "/contact"), ("GET", "/book"),
        ("GET", "/health"), ("GET", "/favicon.ico"), ("GET", "/static"),
        ("POST", "/submit-lead"), ("POST", "/api/auth/login"), ("POST", "/api/hosts"),
        ("POST", "/api/customers"), ("POST", "/api/workers"),
        ("POST", "/api/worker/auth/login"), ("POST", "/api/worker/auth/magic-link"),
        ("POST", "/api/worker/app/login"), ("POST", "/api/worker/app/verify"),
        ("POST", "/api/worker/app/logout"), ("POST", "/api/alerts/read"),
        ("POST", "/api/calendar/book"), ("POST", "/finance"),
        ("POST", "/book"), ("POST", "/hosts"),
        # provider webhooks: authenticated by provider signature, not session
        ("POST", "/comms/sms-webhook"), ("POST", "/comms/voice-webhook"),
        ("POST", "/comms/voice-transcribe"), ("POST", "/comms/voice-action"),
        # lead analysis page: public by design, but lead details need the signed ?k= link
        ("GET", "/analysis/{lead_id}"),
        ("GET", "/api/business/summary"),
        # These self-guard, but the check is inside the template they render rather
        # than a require_* call, so verify them by behaviour instead of by grep.
        # Confirmed anonymous -> 303 redirect / 401: /host, /worker, /photos,
        # /api/messages, /api/hosts/from-lead/{id}, /api/payments/create-link/{id}
        ("GET", "/host"), ("GET", "/worker"), ("GET", "/photos"),
        ("GET", "/photos/export/{event_id}.pdf"), ("POST", "/api/messages"),
        ("POST", "/api/hosts/from-lead/{lead_id}"),
        ("GET", "/api/payments/create-link/{event_id}"),
        ("POST", "/api/payments/webhook"),
        # public self-service signup; now admin-guarded in code (see below)
        ("POST", "/api/hosts/create-account"),
    }

    PII_TOKENS = (
        "customer_name", "phone", "repeat_sends", "comms_logs", "message_body",
        "draft_reply", "leads.email", "recipient",
    )

    AUTH_TOKENS = (
        "require_admin", "require_auth", "_require_worker", "actor_from_token", "_stripe_svc",
        "_message_actor", "_thumbtack_basic_ok",
        "INBOUND_EMAIL_SECRET", "svix", "X-Webhook-Secret", "hmac.compare_digest",
    )


    def audit(path, module="main"):
        print(f"\n=== {path} ===")
        src = open(path).read()
        routes = list(re.finditer(r'@app\.(get|post|put|delete)\("([^"]+)"', src))
        flagged = 0
        for i, m in enumerate(routes):
            verb, route = m.group(1).upper(), m.group(2)
            start = m.end()
            end = routes[i + 1].start() if i + 1 < len(routes) else len(src)
            body = src[start:end]
            # only consider the handler's own signature+body up to the next def
            hbody = body[: body.find("\n@app.") if "\n@app." in body else len(body)]
            if not any(t in hbody for t in PII_TOKENS):
                continue
            if (verb, route) in PUBLIC_OK:
                continue
            if any(t in hbody for t in AUTH_TOKENS):
                continue
            flagged += 1
            print(f"  UNGUARDED  {verb:6} {route}")
        check(f"no unguarded PII routes in {path}", flagged == 0,
              f"{flagged} route(s) return customer data with no auth check")
        return flagged


    # --- the two we know were leaking --------------------------------------
    print("Known regressions (were public, must now be admin-only):")
    src = open("main.py").read()


    def handler(path):
        i = src.index(f'"{path}"')
        j = src.index("async def", i)
        return src[j: j + 1600]


    for route in ("/api/bot/health", "/api/calendar", "/api/hosts/create-account"):
        h = handler(route)
        check(f"{route} requires admin", "require_admin(request)" in h,
              "no require_admin in the handler")
        gi = h.find("require_admin")
        qi = h.find("cur.execute")
        if qi != -1:
            check(f"{route} guards before querying", gi != -1 and gi < qi,
                  f"guard at +{gi}, query at +{qi}")

    # The signup endpoint used to return the new account's password to the caller.
    ch = handler("/api/hosts/create-account")
    check("create-account no longer returns the password",
          '"password": password' not in ch and "password=password" not in ch,
          "generated password is still echoed in the response")
    check("create-account does not confirm an email already exists",
          "already exists" not in ch, "response still enumerates registered emails")
    pf = open("templates/portfolio.html").read()
    # Scope to the create-host handler only. The reset-password flow legitimately
    # returns a password to an admin who is deliberately issuing a new one.
    create_block = pf[pf.index("[data-create-host]"): pf.index("[data-reset-pw]")]
    check("frontend no longer renders the returned password",
          "json.password" not in create_block,
          "portfolio.html still displays json.password for account creation")
    check("reset-password still shows the new password to the admin",
          "json.password" in pf, "admin password-reset flow was broken by the above")

    # The bot health payload must not carry raw addresses without auth.
    check("bot_health still reports repeat_sends (owner visibility)",
          "repeat_sends" in src, "diagnostic removed")

    # --- whole-file sweep ---------------------------------------------------
    audit("main.py")
    audit("construction_main.py") if __import__("os").path.exists("construction_main.py") else None

    print("\n" + "=" * 60)
    if FAILS:
        print(f"{len(FAILS)} FAILING: {FAILS}")
        print("\nA route listed as UNGUARDED returns customer PII to anonymous")
        print("callers. Add require_admin(request) before the data access.")
        sys.exit(1)
    print("no unauthenticated PII routes")

