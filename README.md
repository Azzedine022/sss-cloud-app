# sss-cloud-app

Application code of **Cloud for SSS**, a small file share on AWS. This repository is
the *application* half of the project; the environment it runs in is built by the
infrastructure repository [`sss-cloud-infra`](https://github.com/Azzedine022/sss-cloud-infra).

| Part | What it is | Where it runs |
| --- | --- | --- |
| **API** (`api/handler.py`) | Upload endpoint: `POST /v1/files` stores the file in S3 and its name and description in DynamoDB | Serverless: API Gateway, Lambda (Python 3.12) |
| **APP** (`app/`) | File browser in the style of a file manager: lists all files, lets you download them (presigned S3 links) and has an **Upload** button that calls the API from the browser (the user types the API key) | IaaS: EC2 Auto Scaling group behind a load balancer and CloudFront, configured with Ansible |

The two parts use different architectures on purpose: the API is bursty and tiny
(serverless), the APP is a classic always-on web server (virtual machines).

## Repository layout

```
api/handler.py            Lambda function (upload API)
app/server.py             file browser (standard library only, no pip install on the servers)
app/aws_sigv4.py          minimal AWS request signing for DynamoDB / S3 links (no boto3 on the servers)
tests/                    29 tests (moto mocks AWS, nothing real is touched)
scripts/deploy.sh         the deployment, called by Pipeline 2
scripts/check_versions.py the version link check
release.json             version of this app and the minimum infra version it needs
.github/workflows/        Pipeline 2
```

## Version link with the infrastructure repo

The two repositories are released independently but are linked by version:

* `release.json` here: `{"version": "1.0.0", "requires_infra": "1.0.0"}`.
  `requires_infra` is the minimum infra version, same major version.
* The infra repo contains this repo as a **git submodule** (`app-src/`), pinned to a tag
  such as `app-v1.0.0`. That is the app version a *fresh* environment starts with.
* Pipeline 2 reads the deployed infra version from SSM Parameter Store (`/sss/infra/version`,
  written by Terraform) and **refuses to deploy** when it does not satisfy `requires_infra`.
* Pipeline 1 in the infra repo does the same check in the other direction.

Rules: a change that needs new infrastructure (a new table, a new permission) bumps
`requires_infra`, so the app can never be deployed onto an environment that lacks it.

## Pipeline 2: test and deploy

File: `.github/workflows/pipeline-2-app.yml`

| Trigger | What happens |
| --- | --- |
| Pull request, push to `main` | **test** job: ruff (lint), bandit (security scan of the code), pytest. No AWS access. |
| Push of a tag `app-vX.Y.Z` | test job, tag must equal `release.json` version, then **deploy** job |
| Manual run on `main` | test and deploy (re-deploy, or roll back by running the workflow on an older tag) |

The **deploy** job (environment `production`, optional manual approval):

1. Logs in to AWS with **OIDC**, no stored keys. Role `sss-gha-app` is least privilege: it can
   update Lambda code, write to the releases bucket, start an instance refresh and read
   `/sss/*` parameters, and nothing else (see `bootstrap/main.tf` in the infra repo).
2. Reads names and URLs from SSM and checks the version link.
3. **API**: uploads the new Lambda code and waits until it is active.
4. **APP**: uploads `app-<version>-<commit>.zip` to the releases bucket, rewrites `current.json`
   (the pointer the servers read at boot) and starts a **rolling instance refresh**
   (at least 50 % of the servers stay healthy, so no downtime). New servers install the new
   package with Ansible at first boot.
5. **Smoke tests**: API health is 200, an upload without API key is refused (403), and the
   public page shows the new version.

### Release steps

```bash
# 1. change the code, bump "version" in release.json (and requires_infra if needed)
git commit -am "app 1.0.1: ..."
git push origin main            # tests run
git tag app-v1.0.1
git push origin app-v1.0.1      # tests, then deploy
```

### One-time GitHub setup

*Settings > Secrets and variables > Actions > Variables*

| Variable | Value |
| --- | --- |
| `AWS_REGION` | `eu-north-1` |
| `AWS_ROLE_APP_ARN` | `arn:aws:iam::113415263173:role/sss-gha-app` (output of the infra bootstrap) |

*Settings > Environments > New environment* `production`. Add yourself as **required reviewer**
if your plan offers it: every deployment then waits for your approval.
The AWS role trusts the `main` branch and this environment only, so a pull request or a
fork can never deploy.

## Run the tests locally

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt -r requirements-ci.txt
ruff check . && bandit -c bandit.yaml -r api app -ll && pytest -q
```

## Security notes

* No secret is stored in this repository. The API key lives in API Gateway, the servers use
  their instance role, the pipeline uses short-lived OIDC credentials.
* The upload API accepts only a fixed list of file extensions and at most 4 MB per file.
* All output on the web page is HTML-escaped; downloads go through short-lived presigned links.
