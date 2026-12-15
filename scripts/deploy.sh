#!/usr/bin/env bash
# Deploys the application to the running environment. Called by Pipeline 2 after
# the tests passed and the job logged in to AWS (role sss-gha-app, no stored keys).
#
# What it does:
#   1. reads the environment facts that Terraform published in SSM Parameter Store
#   2. checks that the deployed infra version is compatible with this app version
#   3. API  : uploads the Lambda code and waits until it is active
#   4. APP  : uploads the package, updates current.json, rolls the Auto Scaling group
#   5. smoke tests both parts
#
# Needs: AWS_REGION, GITHUB_SHA. Optional: PROJECT (default sss).
set -euo pipefail

PROJECT="${PROJECT:-sss}"
SHA="${GITHUB_SHA:?GITHUB_SHA is not set}"
cd "$(dirname "$0")/.."

ssm() { aws ssm get-parameter --name "/${PROJECT}/$1" --query Parameter.Value --output text; }
log() { echo "::group::$*"; }
end() { echo "::endgroup::"; }

VERSION=$(python3 -c 'import json; print(json.load(open("release.json"))["version"])')
REQUIRES_INFRA=$(python3 -c 'import json; print(json.load(open("release.json"))["requires_infra"])')

log "Read environment facts from SSM"
INFRA_VERSION=$(ssm infra/version)
LAMBDA_NAME=$(ssm app/lambda-name)
RELEASES_BUCKET=$(ssm app/releases-bucket)
ASG_NAME=$(ssm app/asg-name)
APP_URL=$(ssm app/url)
API_FILES_URL=$(ssm api/url)
API_BASE="${API_FILES_URL%/files}"
echo "app version     : ${VERSION}"
echo "needs infra     : >= ${REQUIRES_INFRA}"
echo "deployed infra  : ${INFRA_VERSION}"
echo "lambda / asg    : ${LAMBDA_NAME} / ${ASG_NAME}"
end

python3 scripts/check_versions.py "${REQUIRES_INFRA}" "${INFRA_VERSION}"

log "Build packages"
rm -rf build && mkdir build
# Same layout as the Terraform archive: files at the root of the zip.
(cd api && zip -qr ../build/api.zip . -x '__pycache__/*' '*.pyc')
(cd app && zip -qr ../build/app.zip . -x '__pycache__/*' '*.pyc')
APP_KEY="app/app-${VERSION}-${SHA:0:7}.zip"
ls -l build
end

log "API: update the Lambda function"
aws lambda update-function-code --function-name "${LAMBDA_NAME}" \
  --zip-file fileb://build/api.zip --query '[FunctionName,CodeSha256]' --output text
aws lambda wait function-updated --function-name "${LAMBDA_NAME}"
end

log "APP: publish the package and the pointer"
aws s3 cp build/app.zip "s3://${RELEASES_BUCKET}/${APP_KEY}" --only-show-errors
python3 - "$VERSION" "$APP_KEY" "$SHA" > build/current.json <<'PY'
import datetime
import json
import sys

version, key, sha = sys.argv[1:4]
print(json.dumps({
    "app_version": version,
    "app_package_key": key,
    "commit": sha[:7],
    "deployed_by": "pipeline-2",
    "deployed_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
}, indent=2))
PY
cat build/current.json
aws s3 cp build/current.json "s3://${RELEASES_BUCKET}/current.json" \
  --content-type application/json --only-show-errors
end

log "APP: rolling replacement of the servers (min 50% healthy, no downtime)"
# AWS allows one refresh at a time. An infra release (Pipeline 1) or an earlier deploy may still be
# replacing servers, so wait for that to finish first instead of failing with InstanceRefreshInProgress.
for _ in $(seq 1 90); do   # up to 30 minutes
  RUNNING=$(aws autoscaling describe-instance-refreshes --auto-scaling-group-name "${ASG_NAME}" \
    --query "InstanceRefreshes[?Status=='Pending'||Status=='InProgress'||Status=='Cancelling']|length(@)" --output text)
  [ "${RUNNING}" = "0" ] && break
  echo "  another instance refresh is still running, waiting..."
  sleep 20
done
[ "${RUNNING}" = "0" ] || { echo "::error::another instance refresh is still running after 30 minutes"; exit 1; }
REFRESH_ID=$(aws autoscaling start-instance-refresh --auto-scaling-group-name "${ASG_NAME}" \
  --preferences '{"MinHealthyPercentage":50,"InstanceWarmup":180}' \
  --query InstanceRefreshId --output text)
echo "instance refresh: ${REFRESH_ID}"
for _ in $(seq 1 90); do   # up to 30 minutes
  read -r STATUS PERCENT < <(aws autoscaling describe-instance-refreshes \
    --auto-scaling-group-name "${ASG_NAME}" --instance-refresh-ids "${REFRESH_ID}" \
    --query 'InstanceRefreshes[0].[Status,PercentageComplete]' --output text)
  echo "  status=${STATUS} complete=${PERCENT}%"
  case "${STATUS}" in
    Successful) break ;;
    Failed|Cancelled|RollbackSuccessful|RollbackFailed)
      echo "::error::instance refresh ended with status ${STATUS}"; exit 1 ;;
  esac
  sleep 20
done
[ "${STATUS}" = "Successful" ] || { echo "::error::instance refresh did not finish in time"; exit 1; }
end

log "Smoke tests"
# API: health answered, and an upload without API key is refused
code=$(curl -s -o /dev/null -w '%{http_code}' "${API_BASE}/health")
[ "${code}" = "200" ] || { echo "::error::API health returned ${code}"; exit 1; }
code=$(curl -s -o /dev/null -w '%{http_code}' -X POST "${API_FILES_URL}")
[ "${code}" = "403" ] || { echo "::error::upload without key returned ${code}, expected 403"; exit 1; }
echo "API ok"
# APP: the page is served over HTTPS and shows the new version
for _ in $(seq 1 12); do
  if curl -fsS "${APP_URL}/" | grep -q "app ${VERSION}"; then
    echo "APP ok: ${APP_URL} runs ${VERSION}"; end; exit 0
  fi
  sleep 10
done
echo "::error::${APP_URL} does not show app ${VERSION}"
exit 1
