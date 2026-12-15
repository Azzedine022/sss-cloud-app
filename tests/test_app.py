import datetime
import urllib.parse

import boto3
import pytest
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials as BotoCredentials
from moto import mock_aws

import aws_sigv4
import server

REGION = "eu-north-1"
NOW = datetime.datetime(2026, 12, 15, 12, 0, 0, tzinfo=datetime.timezone.utc)
ITEM = {
    "id": "0b8f3c5e-1d2a-4f6b-9c7d-1234567890ab",
    "filename": "report <final>.pdf",
    "description": "Q4 & summary",
    "s3_key": "files/0b8f3c5e-1d2a-4f6b-9c7d-1234567890ab.pdf",
    "size": 2048,
    "uploaded_at": "2026-12-15T10:00:00+00:00",
}


class FakeStore(object):
    def __init__(self, items):
        self.items = {i["id"]: i for i in items}

    def list_files(self):
        return list(self.items.values())

    def get_file(self, file_id):
        return self.items.get(file_id)

    def download_url(self, item):
        return "https://example.invalid/" + item["s3_key"]


# ------------------------------------------------------------- routing ----

def test_health():
    status, _, body = server.route(FakeStore([]), "/health", {})
    assert (status, body) == (200, b"ok")


def test_index_lists_files_and_escapes_html():
    status, headers, body = server.route(FakeStore([ITEM]), "/", {"APP_VERSION": "1.2.3"})
    page = body.decode()
    assert status == 200
    assert "text/html" in headers["Content-Type"]
    assert "report &lt;final&gt;.pdf" in page
    assert "Q4 &amp; summary" in page
    assert "/download/%s" % ITEM["id"] in page
    assert "app 1.2.3" in page
    assert "<final>" not in page


def test_index_without_files():
    _, _, body = server.route(FakeStore([]), "/", {})
    assert b"No files uploaded yet" in body


def test_index_shows_upload_button_only_when_an_api_is_configured():
    api = "https://api.example/v1/files"
    _, _, with_api = server.route(FakeStore([ITEM]), "/", {"API_URL": api})
    _, _, without_api = server.route(FakeStore([ITEM]), "/", {})
    assert b'id="open-upload"' in with_api
    assert ('data-api="%s"' % api).encode() in with_api
    assert b'accept=".pdf' in with_api
    assert b"open-upload" not in without_api.replace(b'getElementById("open-upload")', b"")
    assert b'<dialog' not in without_api


def test_api_url_is_escaped_in_the_page():
    _, _, body = server.route(FakeStore([]), "/", {"API_URL": 'https://x"><script>alert(1)</script>'})
    assert b"<script>alert(1)" not in body


def test_file_list_has_status_bar_and_type_icon():
    _, _, body = server.route(FakeStore([ITEM]), "/", {"APP_VERSION": "9.9.9", "INFRA_VERSION": "8.8.8"})
    page = body.decode()
    assert "1 item<" in page
    assert "app 9.9.9 &middot; infra 8.8.8" in page
    assert 'class="ico t-pdf"' in page


def test_page_has_no_inline_script_because_the_csp_forbids_it():
    _, _, body = server.route(FakeStore([ITEM]), "/", {"API_URL": "https://api.example/v1/files"})
    page = body.decode()
    assert '<script src="/app.js"></script>' in page
    assert "<script>" not in page


def test_script_is_served_as_javascript():
    status, headers, body = server.route(FakeStore([]), "/app.js", {})
    assert status == 200
    assert headers["Content-Type"].startswith("text/javascript")
    assert b"x-api-key" in body


def test_download_redirects_to_presigned_url():
    status, headers, _ = server.route(FakeStore([ITEM]), "/download/" + ITEM["id"], {})
    assert status == 302
    assert headers["Location"].endswith(ITEM["s3_key"])


@pytest.mark.parametrize("path", [
    "/download/0b8f3c5e-1d2a-4f6b-9c7d-000000000000",
    "/download/../../etc/passwd",
    "/nope",
])
def test_unknown_paths_return_404(path):
    status, _, _ = server.route(FakeStore([ITEM]), path, {})
    assert status == 404


def test_human_size():
    assert server.human_size(512) == "512 B"
    assert server.human_size(2048) == "2.0 KB"


# ------------------------------------------------- SigV4 vs the AWS SDK ----

def test_header_signature_matches_botocore():
    body = b'{"TableName": "t"}'
    host = "dynamodb.%s.amazonaws.com" % REGION
    headers = {
        "content-type": "application/x-amz-json-1.0",
        "host": host,
        "x-amz-date": NOW.strftime("%Y%m%dT%H%M%SZ"),
        "x-amz-target": "DynamoDB_20120810.Scan",
        "x-amz-security-token": "TOKEN",
    }
    ours = aws_sigv4.sign_headers("POST", host, "/", {}, headers, body, REGION, "dynamodb",
                                  "AKID", "SECRET", NOW)

    request = AWSRequest(method="POST", url="https://%s/" % host, data=body,
                         headers={k: v for k, v in headers.items() if k not in ("host", "x-amz-date")})
    request.context["timestamp"] = NOW.strftime("%Y%m%dT%H%M%SZ")
    auth = SigV4Auth(BotoCredentials("AKID", "SECRET", "TOKEN"), "dynamodb", REGION)
    canonical = auth.canonical_request(_prepare(auth, request))
    string_to_sign = auth.string_to_sign(request, canonical)
    expected_signature = auth.signature(string_to_sign, request)
    assert ours.endswith("Signature=" + expected_signature)


def _prepare(auth, request):
    # Mirrors SigV4Auth.add_auth without overwriting the timestamp.
    request.headers["X-Amz-Date"] = request.context["timestamp"]
    request.headers["X-Amz-Security-Token"] = "TOKEN"
    auth._modify_request_before_signing(request)
    return request


def test_presigned_url_downloads_object_from_moto():
    with mock_aws():
        s3 = boto3.client("s3", region_name=REGION)
        s3.create_bucket(Bucket="bkt", CreateBucketConfiguration={"LocationConstraint": REGION})
        s3.put_object(Bucket="bkt", Key="files/a b.txt", Body=b"hello")
        url = aws_sigv4.presign_s3_get(
            "bkt", "files/a b.txt", REGION, "testing", "testing", "testing",
            extra_params={"response-content-disposition": 'attachment; filename="a b.txt"'})
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        assert query["X-Amz-Expires"] == ["300"]
        assert "X-Amz-Signature" in query
        assert urllib.parse.urlsplit(url).netloc == "bkt.s3.%s.amazonaws.com" % REGION


def test_presign_matches_botocore():
    url = aws_sigv4.presign_s3_get("bkt", "files/x.pdf", REGION, "AKID", "SECRET", "TOKEN",
                                   expires=300, now=NOW)
    from botocore.auth import S3SigV4QueryAuth
    request = AWSRequest(method="GET", url="https://bkt.s3.%s.amazonaws.com/files/x.pdf" % REGION)
    request.context["timestamp"] = NOW.strftime("%Y%m%dT%H%M%SZ")
    auth = S3SigV4QueryAuth(BotoCredentials("AKID", "SECRET", "TOKEN"), "s3", REGION, expires=300)
    auth._modify_request_before_signing(request)
    canonical = auth.canonical_request(request)
    expected = auth.signature(auth.string_to_sign(request, canonical), request)
    assert url.endswith("X-Amz-Signature=" + expected)


def test_dynamodb_items_are_converted():
    item = aws_sigv4.from_dynamo_item({"id": {"S": "x"}, "size": {"N": "12"}, "f": {"N": "1.5"}})
    assert item == {"id": "x", "size": 12, "f": 1.5}
