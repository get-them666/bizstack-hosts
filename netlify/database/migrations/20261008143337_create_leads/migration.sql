CREATE TABLE "leads" (
	"id" serial PRIMARY KEY,
	"name" varchar(255) NOT NULL,
	"email" varchar(255) NOT NULL,
	"phone" varchar(50),
	"listing_url" text,
	"status" varchar(50) DEFAULT 'new' NOT NULL,
	"zip" varchar(10),
	"analysis_json" text,
	"source" varchar(100) DEFAULT 'website' NOT NULL,
	"referral_code" varchar(50),
	"campaign" varchar(100),
	"funding_needed" boolean DEFAULT false NOT NULL,
	"funding_use" varchar(500),
	"partner_id" integer,
	"created_at" timestamp with time zone DEFAULT now() NOT NULL
);
