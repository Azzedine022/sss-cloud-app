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

