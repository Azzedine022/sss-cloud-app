import base64
import json

import boto3
import pytest
from moto import mock_aws

import handler

BUCKET = "test-uploads"
TABLE = "test-files"
BOUNDARY = "----sssboundary"


def multipart(fields):
    """Build a multipart/form-data body. fields: name -> str or (filename, bytes)."""
    parts = []
    for name, value in fields.items():
        if isinstance(value, tuple):
            filename, data = value
            parts.append(
                ("--%s\r\nContent-Disposition: form-data; name=\"%s\"; filename=\"%s\"\r\n"
                 "Content-Type: application/octet-stream\r\n\r\n" % (BOUNDARY, name, filename)).encode()
                + data + b"\r\n")
        else:
            parts.append(
                ("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n"
                 % (BOUNDARY, name, value)).encode())
    return b"".join(parts) + ("--%s--\r\n" % BOUNDARY).encode()


def event(fields):
    return {
        "httpMethod": "POST",
        "headers": {"Content-Type": "multipart/form-data; boundary=%s" % BOUNDARY},
        "isBase64Encoded": True,
        "body": base64.b64encode(multipart(fields)).decode(),
    }


@pytest.fixture
def aws(monkeypatch):
    monkeypatch.setenv("BUCKET_NAME", BUCKET)
    monkeypatch.setenv("TABLE_NAME", TABLE)
    with mock_aws():
        s3 = boto3.client("s3", region_name="eu-north-1")
        s3.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": "eu-north-1"})
        ddb = boto3.client("dynamodb", region_name="eu-north-1")
        ddb.create_table(TableName=TABLE, BillingMode="PAY_PER_REQUEST",
                         KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
                         AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}])
        yield s3, boto3.resource("dynamodb", region_name="eu-north-1").Table(TABLE)


def test_upload_stores_file_and_metadata(aws):
    s3, table = aws
    resp = handler.lambda_handler(
        event({"file": ("report.pdf", b"%PDF-1.4 hello"), "description": "Quarterly report"}), None)

    assert resp["statusCode"] == 201
    body = json.loads(resp["body"])
    assert body["filename"] == "report.pdf"
    assert body["description"] == "Quarterly report"

    item = table.get_item(Key={"id": body["id"]})["Item"]
    assert item["s3_key"] == "files/%s.pdf" % body["id"]
    stored = s3.get_object(Bucket=BUCKET, Key=item["s3_key"])["Body"].read()
    assert stored == b"%PDF-1.4 hello"


def test_filename_field_overrides_uploaded_name(aws):
    _, table = aws
    resp = handler.lambda_handler(event({
        "file": ("tmp123.txt", b"data"), "description": "notes", "filename": "../../My Notes.txt"}), None)
    assert resp["statusCode"] == 201
    assert json.loads(resp["body"])["filename"] == "My Notes.txt"


@pytest.mark.parametrize("fields, message", [
    ({"description": "no file"}, "file"),
    ({"file": ("a.pdf", b"x")}, "description"),
    ({"file": ("a.pdf", b"x"), "description": "   "}, "description"),
    ({"file": ("evil.exe", b"MZ"), "description": "nope"}, "not allowed"),
    ({"file": ("empty.txt", b""), "description": "empty"}, "empty"),
    ({"file": ("a.txt", b"x"), "description": "d" * 501}, "longer"),
])
def test_invalid_uploads_are_rejected(aws, fields, message):
    s3, _ = aws
    resp = handler.lambda_handler(event(fields), None)
    assert resp["statusCode"] == 400
    assert message in json.loads(resp["body"])["error"]
    assert s3.list_objects_v2(Bucket=BUCKET).get("KeyCount", 0) == 0


def test_too_large_file_is_rejected(aws, monkeypatch):
    monkeypatch.setenv("MAX_BYTES", "10")
    resp = handler.lambda_handler(event({"file": ("big.txt", b"x" * 11), "description": "big"}), None)
    assert resp["statusCode"] == 400


def test_wrong_content_type_is_rejected(aws):
    resp = handler.lambda_handler(
        {"headers": {"content-type": "application/json"}, "body": "{}", "isBase64Encoded": False}, None)
    assert resp["statusCode"] == 400


def test_s3_object_removed_when_database_write_fails(aws, monkeypatch):
    s3, _ = aws
    monkeypatch.setenv("TABLE_NAME", "does-not-exist")
    resp = handler.lambda_handler(event({"file": ("a.txt", b"x"), "description": "d"}), None)
    assert resp["statusCode"] == 500
    assert s3.list_objects_v2(Bucket=BUCKET).get("KeyCount", 0) == 0


def test_cors_header_only_when_an_origin_is_configured(aws, monkeypatch):
    fields = {"file": ("a.txt", b"hi"), "description": "d"}
    assert "Access-Control-Allow-Origin" not in handler.lambda_handler(event(fields), None)["headers"]
    monkeypatch.setenv("ALLOWED_ORIGIN", "https://d111.cloudfront.net")
    response = handler.lambda_handler(event(fields), None)
    assert response["headers"]["Access-Control-Allow-Origin"] == "https://d111.cloudfront.net"
    assert response["statusCode"] == 201
    bad = handler.lambda_handler(event({"file": ("a.txt", b"hi")}), None)
    assert bad["statusCode"] == 400
    assert bad["headers"]["Access-Control-Allow-Origin"] == "https://d111.cloudfront.net"
