"""Minimal AWS client using only the Python standard library.

The APP servers run in private subnets without internet access, so they cannot
download the AWS SDK. AWS Signature Version 4 is implemented here instead:
  * credentials come from the EC2 instance role via IMDSv2
  * DynamoDB calls are signed POST requests
  * S3 downloads use presigned GET URLs that expire after a few minutes
"""

import datetime
import hashlib
import hmac
import json
import os
import threading
import urllib.error
import urllib.parse
import urllib.request

ALGORITHM = "AWS4-HMAC-SHA256"
IMDS = "http://169.254.169.254"


class AwsError(Exception):
    pass


# ---------------------------------------------------------------- signing --

def _hmac(key, msg):
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _sha256(data):
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def _quote(value, safe="-_.~"):
    return urllib.parse.quote(value, safe=safe)


def signing_key(secret_key, date_stamp, region, service):
    k_date = _hmac(("AWS4" + secret_key).encode("utf-8"), date_stamp)
    k_region = hmac.new(k_date, region.encode("utf-8"), hashlib.sha256).digest()
    k_service = hmac.new(k_region, service.encode("utf-8"), hashlib.sha256).digest()
    return hmac.new(k_service, b"aws4_request", hashlib.sha256).digest()


def _canonical_query(params):
    return "&".join(
        "%s=%s" % (_quote(k), _quote(v)) for k, v in sorted(params.items())
    )


def sign_headers(method, host, path, query, headers, payload, region, service,
                 access_key, secret_key, now):
    """Return the Authorization header value for a header-signed request.

    `headers` must already contain host and x-amz-date (lower-case names).
    """
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now.strftime("%Y%m%d")
    canonical_headers = "".join(
        "%s:%s\n" % (k, " ".join(str(v).split())) for k, v in sorted(headers.items())
    )
    signed_headers = ";".join(sorted(headers))
    canonical_request = "\n".join([
        method, path, _canonical_query(query), canonical_headers,
        signed_headers, _sha256(payload),
    ])
    scope = "%s/%s/%s/aws4_request" % (date_stamp, region, service)
    string_to_sign = "\n".join([ALGORITHM, amz_date, scope, _sha256(canonical_request)])
    signature = hmac.new(
        signing_key(secret_key, date_stamp, region, service),
        string_to_sign.encode("utf-8"), hashlib.sha256,
    ).hexdigest()
    return "%s Credential=%s/%s, SignedHeaders=%s, Signature=%s" % (
        ALGORITHM, access_key, scope, signed_headers, signature)


def presign_s3_get(bucket, key, region, access_key, secret_key, token=None,
                   expires=300, now=None, extra_params=None, host=None):
    """Return a presigned https GET URL for an S3 object."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now.strftime("%Y%m%d")
    host = host or "%s.s3.%s.amazonaws.com" % (bucket, region)
    path = "/" + _quote(key, safe="-_.~/")
    scope = "%s/%s/s3/aws4_request" % (date_stamp, region)

    params = {
        "X-Amz-Algorithm": ALGORITHM,
        "X-Amz-Credential": "%s/%s" % (access_key, scope),
        "X-Amz-Date": amz_date,
        "X-Amz-Expires": str(int(expires)),
        "X-Amz-SignedHeaders": "host",
    }
    if token:
        params["X-Amz-Security-Token"] = token
    params.update(extra_params or {})

    query = _canonical_query(params)
    canonical_request = "\n".join([
        "GET", path, query, "host:%s\n" % host, "host", "UNSIGNED-PAYLOAD",
    ])
    string_to_sign = "\n".join([ALGORITHM, amz_date, scope, _sha256(canonical_request)])
    signature = hmac.new(
        signing_key(secret_key, date_stamp, region, "s3"),
        string_to_sign.encode("utf-8"), hashlib.sha256,
    ).hexdigest()
    return "https://%s%s?%s&X-Amz-Signature=%s" % (host, path, query, signature)


# ------------------------------------------------------------ credentials --

class Credentials(object):
    """Credentials from environment variables, else from the EC2 instance role (IMDSv2)."""

    def __init__(self, imds_url=IMDS):
        self._imds = imds_url
        self._lock = threading.Lock()
        self._cached = None
        self._expires = None

    def get(self):
        if os.environ.get("AWS_ACCESS_KEY_ID") and os.environ.get("AWS_SECRET_ACCESS_KEY"):
            return (os.environ["AWS_ACCESS_KEY_ID"], os.environ["AWS_SECRET_ACCESS_KEY"],
                    os.environ.get("AWS_SESSION_TOKEN"))
        with self._lock:
            now = datetime.datetime.now(datetime.timezone.utc)
            if self._cached is None or now >= self._expires:
                self._refresh(now)
            return self._cached

    def _imds_get(self, path, token):
        req = urllib.request.Request(self._imds + path,
                                     headers={"X-aws-ec2-metadata-token": token})
        with urllib.request.urlopen(req, timeout=2) as resp:
            return resp.read().decode("utf-8")

    def _refresh(self, now):
        req = urllib.request.Request(
            self._imds + "/latest/api/token", method="PUT",
            headers={"X-aws-ec2-metadata-token-ttl-seconds": "21600"})
        with urllib.request.urlopen(req, timeout=2) as resp:
            token = resp.read().decode("utf-8")
        role = self._imds_get("/latest/meta-data/iam/security-credentials/", token).strip().split("\n")[0]
        data = json.loads(self._imds_get("/latest/meta-data/iam/security-credentials/" + role, token))
        self._cached = (data["AccessKeyId"], data["SecretAccessKey"], data["Token"])
        expiration = datetime.datetime.strptime(data["Expiration"], "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=datetime.timezone.utc)
        # refresh 10 minutes early so presigned links never outlive their credentials
        self._expires = min(expiration - datetime.timedelta(minutes=10),
                            now + datetime.timedelta(hours=1))


# --------------------------------------------------------------- DynamoDB --

def _from_dynamo(value):
    if "S" in value:
        return value["S"]
    if "N" in value:
        number = value["N"]
        return int(number) if number.lstrip("-").isdigit() else float(number)
    if "BOOL" in value:
        return value["BOOL"]
    if "NULL" in value:
        return None
    raise AwsError("unsupported DynamoDB type: %s" % list(value))


def from_dynamo_item(item):
    return {k: _from_dynamo(v) for k, v in item.items()}


class DynamoDB(object):
    def __init__(self, region, credentials, endpoint=None):
        self.region = region
        self.credentials = credentials
        self.endpoint = endpoint or "https://dynamodb.%s.amazonaws.com/" % region

    def call(self, operation, payload):
        access_key, secret_key, token = self.credentials.get()
        body = json.dumps(payload).encode("utf-8")
        now = datetime.datetime.now(datetime.timezone.utc)
        host = urllib.parse.urlparse(self.endpoint).netloc
        headers = {
            "content-type": "application/x-amz-json-1.0",
            "host": host,
            "x-amz-date": now.strftime("%Y%m%dT%H%M%SZ"),
            "x-amz-target": "DynamoDB_20120810." + operation,
        }
        if token:
            headers["x-amz-security-token"] = token
        headers["authorization"] = sign_headers(
            "POST", host, "/", {}, headers, body, self.region, "dynamodb",
            access_key, secret_key, now)
        req = urllib.request.Request(self.endpoint, data=body, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            raise AwsError("DynamoDB %s failed: %s %s" % (
                operation, err.code, err.read().decode("utf-8", "replace")[:300]))

    def scan_all(self, table):
        items, start_key = [], None
        while True:
            payload = {"TableName": table}
            if start_key:
                payload["ExclusiveStartKey"] = start_key
            result = self.call("Scan", payload)
            items.extend(from_dynamo_item(i) for i in result.get("Items", []))
            start_key = result.get("LastEvaluatedKey")
            if not start_key:
                return items

    def get_item(self, table, key_name, key_value):
        result = self.call("GetItem", {"TableName": table, "Key": {key_name: {"S": key_value}}})
        item = result.get("Item")
        return from_dynamo_item(item) if item else None
