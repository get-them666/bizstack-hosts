import { boolean, integer, pgTable, serial, text, timestamp, varchar } from "drizzle-orm/pg-core";

// Mirrors the Broom Service landing-page columns of the Railway `leads` table so
// data can be migrated across later without reshaping.
export const leads = pgTable("leads", {
  id: serial().primaryKey(),
  name: varchar({ length: 255 }).notNull(),
  email: varchar({ length: 255 }).notNull(),
  phone: varchar({ length: 50 }),
  listingUrl: text("listing_url"),
  status: varchar({ length: 50 }).notNull().default("new"),
  zip: varchar({ length: 10 }),
  analysisJson: text("analysis_json"),
  source: varchar({ length: 100 }).notNull().default("website"),
  referralCode: varchar("referral_code", { length: 50 }),
  campaign: varchar({ length: 100 }),
  fundingNeeded: boolean("funding_needed").notNull().default(false),
  fundingUse: varchar("funding_use", { length: 500 }),
  partnerId: integer("partner_id"),
  createdAt: timestamp("created_at", { withTimezone: true }).notNull().defaultNow(),
});
