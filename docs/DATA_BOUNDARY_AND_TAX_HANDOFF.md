# Broom Service: separate data boundary and tax handoff

Broom Service has its own application, operational data, contacts, calendar, and marketing audience. BuildStack Construction is a separate business application. A common owner or Zoho login is not permission to combine their records.

## Integration separation

- Keep Broom and BuildStack CRM records, Campaigns lists, Books organizations, calendars, credentials, and webhook endpoints distinct. Use separate Zoho accounts/orgs/lists where supported and restrict the connection in each deployment to its intended business unit.
- Broom reservations, Hospitable/Turno events, hosts, properties, guests, workers, messages, and marketing contacts stay with Broom. Do not import BuildStack leads or bid contacts.
- A Broom request must not be relabeled as a Construction lead. Cross-business referral data is shared only after the person explicitly asks for a referral and only the minimum relevant details are transferred.

## Tax-only handoff

Share an accountant-approved export rather than a live DB connection or full Books/CRM access. Use transaction date, amount, tax category, payment method, vendor/payee if needed, entity/tax year, and stable transaction reference. Exclude guest/host marketing lists, guest messages, booking schedules, property access/device codes, personal contact enrichment, and credentials.

Have the accountant confirm the allowed fields, legal-entity allocation, retention, and any redaction before sharing. The export is bookkeeping support, not tax advice. Preserve the source record and audit trail.

## Safe isolation / migration

Do not point Broom at BuildStack’s production database, or vice versa. Before a production migration, back up, inventory integrations and tables, map records to the correct business, rehearse into separate databases, compare counts and representative workflows, and keep a rollback route. No production data migration is performed by this guide.
