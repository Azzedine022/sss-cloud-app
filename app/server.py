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


UPLOAD_EXTENSIONS = (
    "pdf", "txt", "md", "csv", "json", "png", "jpg", "jpeg", "gif", "webp",
    "docx", "xlsx", "pptx", "odt", "zip",
)  # the same list as the upload API accepts (api/handler.py)
ICON_TYPES = {
    "pdf": "pdf", "png": "img", "jpg": "img", "jpeg": "img", "gif": "img", "webp": "img",
    "docx": "doc", "odt": "doc", "txt": "doc", "md": "doc", "xlsx": "xls", "csv": "xls",
    "pptx": "ppt", "zip": "zip", "json": "doc",
}
ICON = ('<svg class="ico t-%s" viewBox="0 0 16 20" aria-hidden="true">'
        '<path d="M2 1h8l4 4v14H2z" class="fill"/><path d="M2 1h8l4 4v14H2z" class="line"/>'
        '<path d="M10 1v4h4" class="line"/></svg>')

SCRIPT = r"""
(function () {
  var rows = [].slice.call(document.querySelectorAll("#files tbody tr[data-name]"));
  var count = document.getElementById("count");
  function label(n) { return n + (n === 1 ? " item" : " items"); }

  var filter = document.getElementById("filter");
  filter.addEventListener("input", function () {
    var q = filter.value.toLowerCase(), n = 0;
    rows.forEach(function (r) {
      var show = (r.dataset.name + " " + r.dataset.desc).indexOf(q) > -1;
      r.hidden = !show;
      if (show) { n++; }
    });
    count.textContent = label(n);
  });

  rows.forEach(function (r) {
    r.addEventListener("click", function () {
      rows.forEach(function (x) { x.classList.remove("sel"); });
      r.classList.add("sel");
    });
    r.addEventListener("dblclick", function () { location.href = r.querySelector("a").href; });
  });

  var order = {};
  [].forEach.call(document.querySelectorAll("th[data-key]"), function (th) {
    th.addEventListener("click", function () {
      var key = th.dataset.key, dir = order[key] = -(order[key] || -1);
      var body = document.querySelector("#files tbody");
      rows.slice().sort(function (a, b) {
        var x = a.dataset[key], y = b.dataset[key];
        if (key === "size") { x = +x; y = +y; }
        return (x < y ? -1 : x > y ? 1 : 0) * dir;
      }).forEach(function (r) { body.appendChild(r); });
    });
  });

  var api = document.body.dataset.api;
  var dlg = document.getElementById("dlg");
  if (!api || !dlg) { return; }
  var form = document.getElementById("upform"), msg = document.getElementById("msg");
  var send = document.getElementById("send");
  function say(text, bad) { msg.textContent = text; msg.className = "msg" + (bad ? " err" : ""); }
  document.getElementById("open-upload").addEventListener("click", function () {
    form.reset(); say("", false); dlg.showModal();
  });
  document.getElementById("cancel").addEventListener("click", function () { dlg.close(); });
  form.addEventListener("submit", function (ev) {
    ev.preventDefault();
    var file = document.getElementById("f-file").files[0];
    if (!file) { return; }
    if (file.size > 4 * 1024 * 1024) { say("This file is larger than 4 MB.", true); return; }
    var data = new FormData();
    data.append("file", file);
    data.append("description", document.getElementById("f-desc").value);
    send.disabled = true;
    say("Uploading...", false);
    fetch(api, { method: "POST", headers: { "x-api-key": document.getElementById("f-key").value }, body: data })
      .then(function (res) {
        return res.json().catch(function () { return {}; }).then(function (body) {
          if (res.status === 201) { location.reload(); return; }
          say(res.status === 403 ? "Wrong or missing API key." : (body.error || body.message || "Upload failed (" + res.status + ")."), true);
        });
      })
      .catch(function () { say("Could not reach the upload API.", true); })
      .then(function () { send.disabled = false; });
  });
})();
"""

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>SSS file share</title>
<style>
body{margin:0;min-height:100vh;background:#008080;color:#000;
font:12px "MS Sans Serif",Tahoma,Arial,sans-serif}
.window{max-width:960px;margin:16px auto;background:#c0c0c0;padding:2px;
border:2px solid;border-color:#dfdfdf #000 #000 #dfdfdf;box-shadow:inset 1px 1px #fff,inset -1px -1px #808080}
.title{display:flex;align-items:center;gap:2px;padding:2px 3px;background:#000080;color:#fff;font-weight:bold}
.title .sp{flex:1}
.cap{width:16px;height:14px;background:#c0c0c0;color:#000;font:bold 10px/12px Arial;text-align:center;
border:2px solid;border-color:#fff #000 #000 #fff}
.toolbar{display:flex;align-items:center;gap:4px;padding:4px 2px}
.btn,dialog button{font:inherit;color:#000;background:#c0c0c0;padding:2px 14px;line-height:14px;cursor:pointer;
text-decoration:none;display:inline-block;border:2px solid;border-color:#fff #000 #000 #fff;
box-shadow:inset -1px -1px #808080,inset 1px 1px #dfdfdf}
.btn:active,dialog button:active{border-color:#000 #fff #fff #000;box-shadow:inset 1px 1px #808080}
.btn[disabled],dialog button[disabled]{color:#808080}
.sp{flex:1}
input{font:inherit;color:#000;background:#fff;padding:2px 3px;border:2px solid;
border-color:#808080 #fff #fff #808080;box-shadow:inset 1px 1px #000}
input[type=search]{width:170px}
.address{padding:2px 4px}
.scroll{overflow-x:auto;min-height:230px;background:#fff;border:2px solid;
border-color:#808080 #fff #fff #808080;box-shadow:inset 1px 1px #000}
table{width:100%;border-collapse:collapse}
th{text-align:left;font-weight:normal;padding:2px 8px;background:#c0c0c0;cursor:pointer;user-select:none;
white-space:nowrap;border:2px solid;border-color:#fff #000 #000 #fff;box-shadow:inset -1px -1px #808080}
th:active{border-color:#000 #fff #fff #000}
td{padding:1px 8px;vertical-align:middle}
tbody tr.sel{background:#000080;color:#fff}
tbody tr.sel a,tbody tr.sel td.desc,tbody tr.sel td.date{color:#fff}
td.name{white-space:nowrap}
td.name a{color:#000;text-decoration:none;margin-left:6px}
td.name a:hover{text-decoration:underline}
td.desc{max-width:300px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
td.num,th.num{text-align:right;white-space:nowrap}
td.date{white-space:nowrap}
td.empty{text-align:center;padding:40px 8px}
.ico{width:14px;height:17px;vertical-align:middle}
.ico .fill{fill:#fff}.ico .line{fill:none;stroke:#000;stroke-width:1.2}
.t-pdf .line{stroke:#800000}.t-doc .line{stroke:#000080}.t-xls .line{stroke:#008000}
.t-ppt .line{stroke:#804000}.t-img .line{stroke:#008080}.t-zip .line{stroke:#808000}
.status{display:flex;justify-content:space-between;gap:4px;margin-top:3px}
.status span{flex:1;padding:1px 4px;border:1px solid;border-color:#808080 #fff #fff #808080}
.status span+span{flex:none}
dialog{padding:2px;background:#c0c0c0;color:#000;width:min(340px,94vw);font:12px "MS Sans Serif",Tahoma,Arial,sans-serif;
border:2px solid;border-color:#dfdfdf #000 #000 #dfdfdf;box-shadow:inset 1px 1px #fff,inset -1px -1px #808080}
dialog::backdrop{background:rgba(0,0,0,.2)}
dialog form{padding:0 10px 10px}
dialog h2{margin:0 -10px 8px;padding:2px 4px;font-size:12px;background:#000080;color:#fff}
dialog label{display:block;margin:8px 0 0}
dialog input{display:block;width:100%;margin-top:2px}
dialog .hint{margin:10px 0 0;word-break:break-all}
dialog .msg{min-height:16px;margin:8px 0 0}
dialog .msg.err{color:#800000}
dialog .actions{display:flex;justify-content:flex-end;gap:6px;margin-top:10px}
@media (max-width:700px){.window{margin:0}th.desc,td.desc{display:none}input[type=search]{width:110px}}
</style></head>
<body data-api="__API__">
<div class="window">
<div class="title">SSS file share<span class="sp"></span><span class="cap">_</span><span class="cap">&#9633;</span><span class="cap">x</span></div>
<div class="toolbar">
__UPLOAD_BUTTON__
<a class="btn" href="/">Refresh</a>
<span class="sp"></span>
<input type="search" id="filter" placeholder="Search files" aria-label="Search files">
</div>
<div class="scroll"><table id="files">
<thead><tr><th data-key="name">Name</th><th class="desc" data-key="desc">Description</th>
<th class="num" data-key="size">Size</th><th data-key="date">Date modified</th></tr></thead>
<tbody>__ROWS__</tbody></table></div>
<div class="status"><span id="count">__COUNT__</span><span>app __APP__ &middot; infra __INFRA__</span></div>
</div>
__DIALOG__
<script src="/app.js"></script>
</body></html>"""

UPLOAD_BUTTON = '<button class="btn" id="open-upload" type="button">Upload</button>'

DIALOG = """<dialog id="dlg"><form id="upform">
<h2>Upload a file</h2>
<label>File<input type="file" id="f-file" required accept="__ACCEPT__"></label>
<label>Description<input type="text" id="f-desc" maxlength="500" required></label>
<label>API key<input type="password" id="f-key" autocomplete="off" required></label>
<p class="hint">Up to 4 MB. Sent to __API__</p>
<p class="msg" id="msg" role="status"></p>
<div class="actions"><button id="cancel" type="button">Cancel</button>
<button id="send" type="submit">Upload</button></div>
</form></dialog>"""


def file_row(item):
    esc = html.escape
    name = item.get("filename", "")
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    when = item.get("uploaded_at", "").replace("T", " ").replace("+00:00", "")[:16]
    when = (when + " UTC") if when else ""
    return (
        '<tr data-name="{lname}" data-desc="{ldesc}" data-size="{raw}" data-date="{date}">'
        '<td class="name">{icon}<a href="/download/{id}">{name}</a></td>'
        '<td class="desc" title="{desc}">{desc}</td><td class="num">{size}</td>'
        '<td class="date">{when}</td></tr>'
    ).format(
        lname=esc(name.lower()), ldesc=esc(item.get("description", "").lower()),
        raw=esc(str(item.get("size", 0))), date=esc(item.get("uploaded_at", "")),
        icon=ICON % ICON_TYPES.get(ext, "doc"), id=esc(item["id"]), name=esc(name),
        desc=esc(item.get("description", "")), size=esc(human_size(item.get("size"))), when=esc(when))


def render_index(items, app_version="dev", infra_version="dev", api_url=""):
    esc = html.escape
    rows = "".join(file_row(i) for i in items) or (
        '<tr><td class="empty" colspan="4">No files uploaded yet.</td></tr>')
    dialog = ""
    if api_url:
        dialog = (DIALOG.replace("__ACCEPT__", ",".join("." + e for e in UPLOAD_EXTENSIONS))
                  .replace("__API__", esc(api_url)))
    count = "%d item%s" % (len(items), "" if len(items) == 1 else "s")
    return (PAGE.replace("__UPLOAD_BUTTON__", UPLOAD_BUTTON if api_url else "")
            .replace("__DIALOG__", dialog).replace("__ROWS__", rows).replace("__COUNT__", count)
            .replace("__APP__", esc(app_version)).replace("__INFRA__", esc(infra_version))
            .replace("__API__", esc(api_url, quote=True)))


def route(store, path, config):
    """Return (status, headers, body_bytes) for a GET request path."""
    path = urllib.parse.urlsplit(path).path
    if path == "/health":
        return 200, {"Content-Type": "text/plain"}, b"ok"
    if path == "/app.js":
        return 200, {"Content-Type": "text/javascript; charset=utf-8"}, SCRIPT.encode("utf-8")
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
