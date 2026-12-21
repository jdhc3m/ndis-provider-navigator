#!/usr/bin/env bash
# Cloud Run deploy (ticket 41): build the image on Cloud Build, then replace the
# service from deploy/service.yaml. Replaces `fly deploy` (tickets 25–32).
#
# One-time setup is docs/runbooks/google-cloud-setup.md + the Cloud Run additions in
# docs/deploy.md. Runtime env facts (PROJECT_ID, REGION, bucket, connection name) are
# read from the environment, never committed.
set -euo pipefail

: "${PROJECT_ID:?set PROJECT_ID}"
: "${REGION:?set REGION (australia-southeast1)}"
: "${ARTIFACTS_BUCKET:?set ARTIFACTS_BUCKET (the GCS bucket holding register.csv, pages/, extraction/)}"
: "${CLOUDSQL_CONNECTION:?set CLOUDSQL_CONNECTION (PROJECT:REGION:INSTANCE)}"
: "${RUNTIME_SA:?set RUNTIME_SA (the runtime service account email)}"

IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/ndis/ndis-navigator:$(git rev-parse --short HEAD)"

gcloud builds submit \
  --project "$PROJECT_ID" \
  --tag "$IMAGE" \
  .

sed -e "s|{PROJECT_ID}|${PROJECT_ID}|g" \
    -e "s|{REGION}|${REGION}|g" \
    -e "s|{SA}|${RUNTIME_SA}|g" \
    -e "s|{ARTIFACTS_BUCKET}|${ARTIFACTS_BUCKET}|g" \
    -e "s|{CONNECTION}|${CLOUDSQL_CONNECTION}|g" \
    -e "s|{IMAGE}|${IMAGE}|g" \
    deploy/service.yaml > /tmp/ndis-service.yaml

gcloud run services replace /tmp/ndis-service.yaml \
  --project "$PROJECT_ID" --region "$REGION"

rm /tmp/ndis-service.yaml

echo "deployed: $(gcloud run services describe ndis-navigator \
  --project "$PROJECT_ID" --region "$REGION" --format 'value(status.url)')"
