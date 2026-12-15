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

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>SSS file share</title>
<style>
:root{--bg:#fff;--fg:#1b1b1b;--muted:#6b6b6b;--line:#e5e5e5;--bar:#f3f3f3;--hover:#f0f0f0;
--sel:#cce4f7;--accent:#0067c0;--accent-fg:#fff;--err:#c42b1c}
@media (prefers-color-scheme:dark){:root{--bg:#202020;--fg:#fff;--muted:#a3a3a3;--line:#383838;
--bar:#2b2b2b;--hover:#2d2d2d;--sel:#0c3b5e;--accent:#4cc2ff;--accent-fg:#000;--err:#ff99a4}}
*{box-sizing:border-box}
body{margin:0;font:14px/1.4 "Segoe UI Variable Text","Segoe UI",system-ui,-apple-system,sans-serif;
background:var(--bar);color:var(--fg)}
.window{max-width:1080px;margin:28px auto;background:var(--bg);border:1px solid var(--line);
border-radius:8px;overflow:hidden;box-shadow:0 8px 28px rgba(0,0,0,.10)}
.title{display:flex;align-items:center;gap:8px;padding:10px 14px;background:var(--bar);
border-bottom:1px solid var(--line);font-size:12px;color:var(--muted)}
.title .dot{width:10px;height:10px;border-radius:2px;background:var(--accent)}
.toolbar{display:flex;align-items:center;gap:6px;padding:8px 12px;border-bottom:1px solid var(--line)}
.btn{font:inherit;color:var(--fg);background:transparent;border:1px solid transparent;border-radius:4px;
padding:5px 12px;cursor:pointer;text-decoration:none;display:inline-flex;align-items:center;gap:6px}
.btn:hover{background:var(--hover)}
.btn.primary{background:var(--accent);color:var(--accent-fg)}
.btn.primary:hover{filter:brightness(1.08)}
.btn[disabled]{opacity:.5;cursor:default}
.sp{flex:1}
input[type=search],dialog input{font:inherit;color:var(--fg);background:var(--bg);border:1px solid var(--line);
border-bottom-color:#8a8a8a;border-radius:4px;padding:5px 9px}
input[type=search]{width:220px}
.address{display:flex;align-items:center;gap:6px;padding:8px 14px;color:var(--muted);
border-bottom:1px solid var(--line);font-size:13px}
.address b{color:var(--fg);font-weight:600}
.scroll{overflow-x:auto;min-height:260px}
table{width:100%;border-collapse:collapse}
th{text-align:left;font-weight:400;color:var(--muted);padding:7px 12px;border-bottom:1px solid var(--line);
cursor:pointer;user-select:none;white-space:nowrap}
th:hover{background:var(--hover)}
td{padding:6px 12px;border-bottom:1px solid transparent;vertical-align:middle}
tbody tr:hover{background:var(--hover)}
tbody tr.sel{background:var(--sel)}
td.name{white-space:nowrap}
td.name a{color:var(--fg);text-decoration:none;margin-left:8px}
td.name a:hover{text-decoration:underline}
td.desc{color:var(--muted);max-width:340px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
td.num,th.num{text-align:right;white-space:nowrap}
td.date{white-space:nowrap;color:var(--muted)}
td.empty{text-align:center;color:var(--muted);padding:56px 12px}
.ico{width:16px;height:20px;vertical-align:middle;color:#6b6b6b}
.ico .fill{fill:currentColor;opacity:.14}.ico .line{fill:none;stroke:currentColor;stroke-width:1.2}
.t-pdf{color:#c50f1f}.t-doc{color:#2b579a}.t-xls{color:#217346}.t-ppt{color:#c43e1c}
.t-img{color:#0f7b6c}.t-zip{color:#b58900}
.status{display:flex;justify-content:space-between;padding:6px 14px;border-top:1px solid var(--line);
background:var(--bar);font-size:12px;color:var(--muted)}
dialog{border:1px solid var(--line);border-radius:8px;background:var(--bg);color:var(--fg);padding:0;
width:min(420px,92vw);box-shadow:0 12px 40px rgba(0,0,0,.25)}
dialog::backdrop{background:rgba(0,0,0,.35)}
dialog form{padding:20px}
dialog h2{margin:0 0 14px;font-size:18px;font-weight:600}
dialog label{display:block;margin:10px 0 0;font-size:13px;color:var(--muted)}
dialog input{display:block;width:100%;margin-top:4px;color:var(--fg)}
dialog .hint{font-size:12px;color:var(--muted);margin:12px 0 0;word-break:break-all}
dialog .msg{min-height:20px;margin:10px 0 0;font-size:13px}
dialog .msg.err{color:var(--err)}
dialog .actions{display:flex;justify-content:flex-end;gap:8px;margin-top:12px}
@media (max-width:700px){.window{margin:0;border-radius:0;border-left:0;border-right:0}
th.desc,td.desc{display:none}input[type=search]{width:130px}}
</style></head>
<body data-api="__API__">
<div class="window">
<div class="title"><span class="dot"></span>SSS file share</div>
<div class="toolbar">
__UPLOAD_BUTTON__
<a class="btn" href="/">Refresh</a>
<span class="sp"></span>
<input type="search" id="filter" placeholder="Search files" aria-label="Search files">
</div>
<div class="address">This PC &rsaquo; <b>Shared files</b></div>
<div class="scroll"><table id="files">
<thead><tr><th data-key="name">Name</th><th class="desc" data-key="desc">Description</th>
<th class="num" data-key="size">Size</th><th data-key="date">Date modified</th></tr></thead>
<tbody>__ROWS__</tbody></table></div>
<div class="status"><span id="count">__COUNT__</span><span>app __APP__ &middot; infra __INFRA__</span></div>
</div>
__DIALOG__
<script>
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
</script>
</body></html>"""

UPLOAD_BUTTON = '<button class="btn primary" id="open-upload" type="button">&#43; Upload</button>'

DIALOG = """<dialog id="dlg"><form id="upform">
<h2>Upload a file</h2>
<label>File<input type="file" id="f-file" required accept="__ACCEPT__"></label>
<label>Description<input type="text" id="f-desc" maxlength="500" required></label>
<label>API key<input type="password" id="f-key" autocomplete="off" required></label>
<p class="hint">Up to 4 MB. Sent to __API__</p>
<p class="msg" id="msg" role="status"></p>
<div class="actions"><button class="btn" id="cancel" type="button">Cancel</button>
<button class="btn primary" id="send" type="submit">Upload</button></div>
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
