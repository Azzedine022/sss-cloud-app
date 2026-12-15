"""File browser APP: lists every uploaded file and lets you download it.

Runs on the EC2 instances behind Nginx (127.0.0.1:8080). Standard library only.

Routes
  GET /                 HTML table of all files
  GET /download/<id>    302 redirect to a presigned S3 link (valid 5 minutes)
  GET /health           200 "ok" (load balancer health check)
"""

import html
import logging
import os
import re
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import aws_sigv4 as aws

LOG = logging.getLogger("sss-app")
ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
DOWNLOAD_EXPIRES = 300


class FileStore(object):
    """Reads metadata from DynamoDB and creates presigned S3 download links."""

    def __init__(self, region, table, bucket, credentials=None, dynamodb=None):
        self.region = region
        self.table = table
        self.bucket = bucket
        self.credentials = credentials or aws.Credentials()
        self.dynamodb = dynamodb or aws.DynamoDB(region, self.credentials)

    def list_files(self):
        items = self.dynamodb.scan_all(self.table)
        return sorted(items, key=lambda i: i.get("uploaded_at", ""), reverse=True)

    def get_file(self, file_id):
        return self.dynamodb.get_item(self.table, "id", file_id)

    def download_url(self, item):
        access_key, secret_key, token = self.credentials.get()
        safe_name = item["filename"].replace('"', "")
        disposition = "attachment; filename=\"%s\"; filename*=UTF-8''%s" % (
            safe_name, urllib.parse.quote(item["filename"]))
        return aws.presign_s3_get(
            self.bucket, item["s3_key"], self.region, access_key, secret_key, token,
            expires=DOWNLOAD_EXPIRES,
            extra_params={"response-content-disposition": disposition})


def human_size(size):
    size = float(size or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return ("%d %s" % (size, unit)) if unit == "B" else ("%.1f %s" % (size, unit))
        size /= 1024.0


def render_index(items, app_version="dev", infra_version="dev", api_url=""):
    esc = html.escape
    rows = "".join(
        "<tr><td><a href=\"/download/{id}\">{name}</a></td><td>{desc}</td>"
        "<td class=\"num\">{size}</td><td>{when}</td></tr>".format(
            id=esc(i["id"]), name=esc(i.get("filename", "")),
            desc=esc(i.get("description", "")), size=esc(human_size(i.get("size"))),
            when=esc(i.get("uploaded_at", "").replace("T", " ").replace("+00:00", " UTC")))
        for i in items
    ) or "<tr><td colspan=\"4\" class=\"empty\">No files uploaded yet.</td></tr>"
    api_hint = ""
    if api_url:
        api_hint = "<p class=\"hint\">Upload: <code>POST %s</code> (form fields <code>file</code>, <code>description</code>, header <code>x-api-key</code>)</p>" % esc(api_url)
    return """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>SSS file share</title>
<style>
body{{font-family:system-ui,sans-serif;margin:2rem auto;max-width:960px;padding:0 1rem;color:#1d2433}}
h1{{font-size:1.5rem}} table{{width:100%;border-collapse:collapse}}
th,td{{text-align:left;padding:.5rem;border-bottom:1px solid #dde1e8;vertical-align:top}}
th{{background:#f4f6f9}} .num{{text-align:right;white-space:nowrap}}
.empty{{text-align:center;color:#667}} .hint,footer{{color:#667;font-size:.85rem}}
code{{background:#f4f6f9;padding:0 .25rem}}
</style></head><body>
<h1>SSS file share</h1>
{api_hint}
<table><thead><tr><th>File</th><th>Description</th><th class="num">Size</th><th>Uploaded</th></tr></thead>
<tbody>{rows}</tbody></table>
<footer><p>{count} file(s) &middot; app {app} &middot; infra {infra}</p></footer>
</body></html>""".format(rows=rows, count=len(items), app=esc(app_version),
                          infra=esc(infra_version), api_hint=api_hint)


def route(store, path, config):
    """Return (status, headers, body_bytes) for a GET request path."""
    path = urllib.parse.urlsplit(path).path
    if path == "/health":
        return 200, {"Content-Type": "text/plain"}, b"ok"
    if path == "/":
        page = render_index(store.list_files(), config.get("APP_VERSION", "dev"),
                            config.get("INFRA_VERSION", "dev"), config.get("API_URL", ""))
        return 200, {"Content-Type": "text/html; charset=utf-8"}, page.encode("utf-8")
    if path.startswith("/download/"):
        file_id = path[len("/download/"):]
        if not ID_RE.match(file_id):
            return 404, {"Content-Type": "text/plain"}, b"not found"
        item = store.get_file(file_id)
        if not item:
            return 404, {"Content-Type": "text/plain"}, b"not found"
        return 302, {"Location": store.download_url(item)}, b""
    return 404, {"Content-Type": "text/plain"}, b"not found"


class Handler(BaseHTTPRequestHandler):
    server_version = "sss-app"
    sys_version = ""
    store = None
    config = {}

    def _send(self, include_body):
        try:
            status, headers, body = route(self.store, self.path, self.config)
        except Exception:
            LOG.exception("request failed: %s", self.path)
            status, headers, body = 500, {"Content-Type": "text/plain"}, b"internal error"
        self.send_response(status)
        headers.setdefault("Cache-Control", "no-store")
        headers["Content-Length"] = str(len(body))
        for key, value in headers.items():
            self.send_header(key, value)
        self.end_headers()
        if include_body:
            self.wfile.write(body)

    def do_GET(self):
        self._send(True)

    def do_HEAD(self):
        self._send(False)

    def log_message(self, fmt, *args):
        LOG.info("%s %s", self.address_string(), fmt % args)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    config = dict(os.environ)
    Handler.config = config
    Handler.store = FileStore(config["AWS_REGION"], config["TABLE_NAME"], config["BUCKET_NAME"])
    port = int(config.get("LISTEN_PORT", "8080"))
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    LOG.info("listening on 127.0.0.1:%d (app %s)", port, config.get("APP_VERSION", "dev"))
    server.serve_forever()


if __name__ == "__main__":
    main()
