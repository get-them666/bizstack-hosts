import type { Config } from "@netlify/functions";
import { db } from "../../db/index.js";
import { leads } from "../../db/schema.js";

const EMAIL_RE = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;

const field = (form: URLSearchParams, key: string, max: number) =>
  (form.get(key) ?? "").trim().slice(0, max);

// Port of the FastAPI `POST /submit-lead` landing-page handler. Rental analysis,
// partner lookup, and email follow-up are not ported yet, so every lead is stored
// with status "new" and no analysis link is returned.
export default async (req: Request) => {
  let form: URLSearchParams;
  try {
    form = new URLSearchParams(await req.text());
  } catch {
    return Response.json({ status: "error", message: "Invalid form body." }, { status: 400 });
  }

  const name = field(form, "name", 255);
  const email = field(form, "email", 255).toLowerCase();
  if (!name || !EMAIL_RE.test(email)) {
    return Response.json(
      { status: "error", message: "A name and a valid email address are required." },
      { status: 400 },
    );
  }

  const referralCode = field(form, "ref", 50).toLowerCase();
  let source = field(form, "source", 100).toLowerCase() || "website";
  if (referralCode && source === "website") source = "referral";

  const fundingNeeded = ["on", "true", "1", "yes"].includes(field(form, "funding_needed", 10).toLowerCase());

  const [lead] = await db
    .insert(leads)
    .values({
      name,
      email,
      phone: field(form, "phone", 50) || null,
      listingUrl: field(form, "url", 2000) || null,
      source,
      referralCode: referralCode || null,
      campaign: field(form, "campaign", 100).toLowerCase() || null,
      fundingNeeded,
      fundingUse: field(form, "funding_use", 500) || null,
    })
    .returning({ id: leads.id });

  return Response.json({ status: "success", lead_id: lead.id, analysis_ready: false });
};

export const config: Config = {
  path: "/submit-lead",
  method: "POST",
};
