# Session handoff

## Current priorities

1. Finish and verify the SBA loan-outreach workflow in both apps. A lender's
   request for documents or the loan package must be saved for Shaun to review;
   do not send that package automatically.
2. Migrate both apps and every relevant PostgreSQL database from Railway to
   Google Cloud Run and Cloud SQL. Cloudflare remains the DNS provider.

## Loan outreach

- The hosts app has a draft-review implementation in progress on this branch.
  Package/document requests are stored idempotently and are not auto-replied
  to. Admins can review them at `/loan-outreach`, edit the reply, then open a
  mail-app compose window; the reviewer must attach any files and send manually.
- Other existing lender-reply behavior is unchanged.
- Hosts tests last passed: `47 passed` in `test_loan_outreach.py`; Python syntax
  compilation and `git diff --check` passed.
- The equivalent Construction app change is still outstanding; its worktree was
  inaccessible in the prior attempt. Do not claim the feature is complete in
  both apps until Construction is updated and tested.

## Hosting and database migration

- Target: both GitHub repositories deploy their current Dockerfiles to Cloud
  Run on pushes to `main`; migrate the PostgreSQL database(s) to Cloud SQL.
- Inventory whether Railway services share a database or use separate
  databases. Export all relevant schemas and data, migrate them, and validate
  row counts before switching either app's database connection.
- Keep Railway available only as the temporary export source and rollback
  option during verification. Decommission it after both apps and databases
  pass production verification.
- Cloudflare DNS must remain unchanged until verification is complete. Netlify
  is not the desired host.
- No Cloud SQL migration or production cutover has been verified. Google Cloud
  CLI credentials were inaccessible under the current sandbox permissions.
- Previously reported PR state: hosts Cloud Run workflow PR #6 was merged and
  Construction workflow PR #5 was open. Recheck live PR status before relying
  on this.

## Working rules

- Do not add deployment workflow files; the user is creating those separately.
- Do not change Cloudflare DNS or decommission Railway before cutover
  verification.
- Do not store credentials, tokens, or connection strings in this file or in
  source control.
