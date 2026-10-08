# Cloud Run deployment

`.github/workflows/deploy-cloud-run.yml` deploys the existing FastAPI app from `main` to the `bizstack-hosts` Cloud Run service only when manually dispatched with the database-readiness confirmation enabled. Pushes and merges do not deploy. Before dispatching, verify that Cloud SQL is ready, the `DATABASE_URL` Secret Manager secret points to it, the Railway schema/data restore is complete, and table counts and representative records match. The workflow builds from the repository (using its Dockerfile), authenticates with GitHub OIDC and Google Workload Identity Federation, and never uses a service-account key. Google Cloud Run with Cloud SQL is the target. Railway is retained only as a migration source and rollback option.

## One-time Google Cloud setup

1. Enable Cloud Run, Cloud Build, Artifact Registry, Cloud SQL Admin, IAM Credentials, and Security Token Service APIs in the target project.
2. Create a GitHub OIDC Workload Identity Pool and provider. Map `google.subject` and `attribute.repository`; restrict the provider condition to repository `get-them666/bizstack-hosts` and branch `refs/heads/main`. Grant that repository principal `roles/iam.workloadIdentityUser` on a dedicated deployment service account. Do not create or download a service-account key.
3. Grant the deployment identity the permissions required to deploy Cloud Run from source, including updating the service and acting as the runtime service account. Configure the Cloud Build identity with the documented Cloud Run source-deployment build permissions.
4. Configure the Cloud Run service's runtime service account and grant it `roles/cloudsql.client` on the Cloud SQL project and `roles/secretmanager.secretAccessor` on the application secrets.
5. Add these **repository variables** under GitHub **Settings → Secrets and variables → Actions → Variables**:

   | Variable | Value |
   | --- | --- |
   | `GCP_PROJECT_ID` | Google Cloud project ID |
   | `GCP_REGION` | Cloud Run region |
   | `GCP_WIF_PROVIDER` | Full provider resource name, e.g. `projects/123456789/locations/global/workloadIdentityPools/github/providers/bizstack-hosts` |
   | `GCP_DEPLOY_SERVICE_ACCOUNT` | Deployment service-account email |
   | `CLOUD_SQL_CONNECTION_NAME` | Instance connection name: `PROJECT_ID:REGION:INSTANCE_ID` |
   | `CLOUD_RUN_SECRETS` | Comma-separated `ENV_VAR=secret-name:version` bindings |

   Bind `DATABASE_URL` in `CLOUD_RUN_SECRETS`, for example `DATABASE_URL=database-url:latest,APP_SECRET=app-secret:latest`. Create those secrets and versions in Secret Manager; never put secret values in this repository or GitHub variables. The workflow checks the required variables and verifies that `DATABASE_URL` is bound.

## Cloud SQL and service configuration

Create and populate the Cloud SQL for PostgreSQL instance, then configure its connection name in `CLOUD_SQL_CONNECTION_NAME`. Compare restored table counts and representative records against the Railway source before deployment. Set the `DATABASE_URL` Secret Manager value to Cloud SQL and ensure it is accessible to the Cloud Run runtime identity. For the standard Unix socket connection, use a psycopg PostgreSQL URI with `/cloudsql/PROJECT_ID:REGION:INSTANCE_ID`; URL-encode reserved characters in credentials. Ensure the database user can perform the schema changes the app runs at startup.

The workflow merges environment variables and Secret Manager bindings rather than replacing existing values. It sets `APP_BASE_URL=https://bizstackperks.com` and `COOKIE_SECURE=true`, retains existing env/secret entries, attaches the configured Cloud SQL instance, and allows unauthenticated access for the public application. Configure the remaining application variables and secrets on Cloud Run before the first deployment. Cloud Run can start multiple instances, so keep the service at one instance until singleton background schedulers are moved to a managed scheduler or otherwise made safe against duplicate execution.

## Smoke test and DNS

After a successful deployment, verify `/health`, login, forms, integrations, and database-backed behavior on the Cloud Run service URL; inspect logs for startup or database errors. Keep Cloudflare as the DNS provider and leave its records unchanged until these checks pass. For production custom domains, use the global external HTTPS load balancer described in the repository deployment section; verify HTTPS for the intended hostnames before changing only the necessary Cloudflare records to the load balancer. Keep Railway available only for the migration/rollback window.
