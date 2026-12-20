import type { Config } from "@netlify/functions";

// The landing page on Netlify posts here. Leads belong in the same Postgres database
// as the owner dashboard, so the form body is forwarded to the app's /submit-lead
// handler instead of being written to a separate Netlify database.
const BACKEND_URL = (process.env.BACKEND_URL || "https://bizstackperks.com").replace(/\/+$/, "");

export default async (req: Request) => {
  const body = await req.text();

  let upstream: Response;
  try {
    upstream = await fetch(`${BACKEND_URL}/submit-lead`, {
      method: "POST",
      headers: { "content-type": "application/x-www-form-urlencoded" },
      body,
    });
  } catch {
    return Response.json(
      { status: "error", message: "We couldn't save your request just now. Please call or text us." },
      { status: 502 },
    );
  }

  return new Response(await upstream.text(), {
    status: upstream.status,
    headers: { "content-type": "application/json" },
  });
};

export const config: Config = {
  path: "/submit-lead",
  method: "POST",
};
