# Apology — draft, review before sending

**Do not send this from the app.** Use your own Gmail account. The app is the
thing that caused this; sending a 68,000-recipient mail through it is how we got
here. Send manually, in small batches, from a real mailbox.

---

## Who to send to

From `/api/bot/health` (`repeat_sends`) — you need to log in now, it returns 401
to anonymous callers:

| Recipient | Channel | Count |
|---|---|---|
| `Richard.C.Klein@usace.army.mil` | email | 68,000 |
| `+17034283639` | text | 39,203 |
| `Giuseppe.G.Mirizzi@usace.army.mil` | email | 14,325 |
| `+17034287081` | text | 8,236 |
| `CHANEL.JOHNSON@VA.GOV` | email | 7,171 |
| `jonathan.long.civ@socom.mil` | email | 7,159 |
| `Wendy_Deleon@nps.gov` | email | 7,154 |
| `sonny.z.smith@usace.army.mil` | email | 6,787 |
| `+19109089405` | text | 4,135 |
| `+17573153934` | text | 4,126 |

**Send by email, not SMS, where you have an address.** A 39,000-text apology
storm is a second incident. Text only the phone-only recipients, and space them
out.

### The `.mil` / `.gov` recipients need care

These are federal employees. Before you contact them:

- Consider whether you'd rather reach out through a **personal** email (yours,
  not `hello@`) so it reads as coming from a person.
- Do not use a bulk-mail tool or BCC. Individual sends only.
- If you don't have a relationship, a short and plain apology with no ask is
  the right register. Do not pitch them anything.

If any of them have already complained, your mail provider or SignalWire may
have notified you separately — that message takes priority over this one.

---

## Draft — email

**Subject:** Apology — too many emails from us

> Subject: Apology — incorrect emails sent to you
>
> Hi [name],
>
> I need to apologise. Our automated follow-up system malfunctioned and sent you
> a very large number of repeated emails over the past [period]. This was our
> error entirely — a bug in our own software, not anything you did or asked for.
>
> I've shut the automation down and fixed the underlying fault. You should not
> receive anything further from that system. If anything reaches you from us
> that looks automated, please treat it as spam and delete it; you will not be
> contacted again by it.
>
> If you believe you've been harmed in any way, or if this has caused a problem
> with your organisation's mail filtering, please reply to this message
> directly and I will deal with it personally.
>
> I'm sorry for the disruption and the noise.
>
> [Your name]
> [Business name]
> [phone]

**Adjust:** `[period]` should be the actual dates involved. If you don't know
them, say "recently" rather than guessing.

---

## Draft — SMS (phone-only recipients, send sparingly)

> Hi — this is [name] from [business]. Our system sent you a large number of
> repeated texts by mistake. That was a bug on our end, not spam you asked for.
> We've fixed it and stopped it. Sorry about the noise.

Keep it under 160 characters where you can. Don't send this to the same person
more than once.

---

## Before you send

- [ ] Add every one of these addresses to a **suppression list** so they can
      never be contacted again by any system. This matters more than the apology.
- [ ] Confirm the bot is still off: `EMAIL_BOT_ENABLED=0`, `LEAD_AUTO_SEND=0`
- [ ] Rotate the Resend key and the SignalWire token (they were used to send all
      of this); keep credentials out of session notes and source control
- [ ] If you contact any `.mil`/`.gov` address, keep a record of what you sent
- [ ] Check whether Resend or SignalWire has already sent you a complaint notice
