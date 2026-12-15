"""Upload API (AWS Lambda behind API Gateway).

POST /files  multipart/form-data
    file         the file to store (required)
    description  free text, max 500 characters (required)
    filename     optional name to store the file under (default: the uploaded name)

The file goes to S3 under a random key; the metadata goes to DynamoDB.
"""

import base64
import datetime
import json
import logging
import mimetypes
import os
import re
import uuid
from email import policy
from email.parser import BytesParser

import boto3
from botocore.exceptions import BotoCoreError, ClientError

LOG = logging.getLogger()
LOG.setLevel(logging.INFO)

ALLOWED_EXTENSIONS = {
    "pdf", "txt", "md", "csv", "json",
    "png", "jpg", "jpeg", "gif", "webp",
    "docx", "xlsx", "pptx", "odt", "zip",
}
MAX_DESCRIPTION = 500
MAX_FILENAME = 200


class BadRequest(Exception):
    """Client error: becomes HTTP 400."""


def _max_bytes():
    return int(os.environ.get("MAX_BYTES", str(4 * 1024 * 1024)))


def _response(status, body):
    headers = {
        "Content-Type": "application/json",
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "no-store",
    }
    # The upload button on the web page calls this API from another origin (CloudFront),
    # so the browser needs to be told that this one origin is allowed to read the answer.
    origin = os.environ.get("ALLOWED_ORIGIN")
    if origin:
        headers["Access-Control-Allow-Origin"] = origin
        headers["Vary"] = "Origin"
    return {"statusCode": status, "headers": headers, "body": json.dumps(body)}


def _header(headers, name):
    for key, value in (headers or {}).items():
        if key.lower() == name.lower():
            return value
    return None


def parse_multipart(content_type, body):
    """Return {field_name: (filename_or_None, bytes)} for a multipart/form-data body."""
    if not content_type or "multipart/form-data" not in content_type.lower():
        raise BadRequest("Content-Type must be multipart/form-data")
    if "boundary=" not in content_type.lower():
        raise BadRequest("multipart boundary missing")

    raw = (
        b"Content-Type: " + content_type.encode("latin-1")
        + b"\r\nMIME-Version: 1.0\r\n\r\n" + body
    )
    message = BytesParser(policy=policy.HTTP).parsebytes(raw)
    if not message.is_multipart():
        raise BadRequest("malformed multipart body")

    fields = {}
    for part in message.iter_parts():
        name = part.get_param("name", header="content-disposition")
        if not name:
            continue
        fields[name] = (part.get_filename(), part.get_payload(decode=True) or b"")
    return fields


def sanitize_filename(name):
    """Strip any path and unsafe characters; enforce the extension allowlist."""
    if not name:
        raise BadRequest("filename missing")
    base = name.replace("\\", "/").split("/")[-1]
    base = re.sub(r"[^A-Za-z0-9._ -]", "_", base).strip(" .")
    base = base[:MAX_FILENAME]
    if not base or "." not in base:
        raise BadRequest("filename must have an extension")
    ext = base.rsplit(".", 1)[1].lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise BadRequest("file type .%s is not allowed" % ext)
    return base, ext


def validate(fields):
    """Turn parsed form fields into a clean upload request, or raise BadRequest."""
    if "file" not in fields or fields["file"][0] is None:
        raise BadRequest("form field 'file' (a file) is required")
    uploaded_name, data = fields["file"]
    if not data:
        raise BadRequest("file is empty")
    if len(data) > _max_bytes():
        raise BadRequest("file is larger than %d bytes" % _max_bytes())

    wanted_name = uploaded_name
    if "filename" in fields and fields["filename"][1].strip():
        wanted_name = fields["filename"][1].decode("utf-8", "replace").strip()
    filename, ext = sanitize_filename(wanted_name)

    if "description" not in fields:
        raise BadRequest("form field 'description' is required")
    description = fields["description"][1].decode("utf-8", "replace").strip()
    if not description:
        raise BadRequest("description must not be empty")
    if len(description) > MAX_DESCRIPTION:
        raise BadRequest("description is longer than %d characters" % MAX_DESCRIPTION)

    return {"filename": filename, "ext": ext, "description": description, "data": data}


def store(upload, s3=None, dynamodb=None):
    """Write the file to S3 and the record to DynamoDB. Removes the S3 object if the DB write fails."""
    s3 = s3 or boto3.client("s3")
    dynamodb = dynamodb or boto3.resource("dynamodb")
    bucket = os.environ["BUCKET_NAME"]
    table = dynamodb.Table(os.environ["TABLE_NAME"])

    file_id = str(uuid.uuid4())
    key = "files/%s.%s" % (file_id, upload["ext"])
    content_type = mimetypes.guess_type(upload["filename"])[0] or "application/octet-stream"
    now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()

    s3.put_object(Bucket=bucket, Key=key, Body=upload["data"], ContentType=content_type)
    record = {
        "id": file_id,
        "filename": upload["filename"],
        "description": upload["description"],
        "s3_key": key,
        "content_type": content_type,
        "size": len(upload["data"]),
        "uploaded_at": now,
    }
    try:
        table.put_item(Item=record, ConditionExpression="attribute_not_exists(id)")
    except Exception:
        s3.delete_object(Bucket=bucket, Key=key)
        raise
    return record


def lambda_handler(event, context):
    try:
        body = event.get("body") or ""
        raw = base64.b64decode(body) if event.get("isBase64Encoded") else body.encode("utf-8")
        content_type = _header(event.get("headers"), "content-type")
        upload = validate(parse_multipart(content_type, raw))
        record = store(upload)
    except BadRequest as err:
        return _response(400, {"error": str(err)})
    except (ClientError, BotoCoreError):
        LOG.exception("AWS call failed")
        return _response(500, {"error": "internal error"})

    LOG.info("stored file id=%s size=%s", record["id"], record["size"])
    public = {k: record[k] for k in ("id", "filename", "description", "size", "uploaded_at")}
    return _response(201, public)
