#!/usr/bin/env python3
"""Unified reverse proxy for tegra-ubuntu web UIs - dual protocol ports.

Device ports (each accepts BOTH plain HTTP and TLS HTTPS on the SAME port):
  8088  -> path routing: / -> nav, /gaode/ /carrot/ /orin/  (maps local 80/443)
  8443  -> same as 8088 (kept for the https local mapping)
  15080 -> fixed gaode   (maps local :5080)
  17000 -> fixed carrot  (maps local :7000)
  18080 -> fixed orin    (maps local :8080)

TLS is detected by peeking the first byte (0x16 = TLS ClientHello); everything
else is treated as plain HTTP. So one port serves both http:// and https://.

On the fixed-service ports, HTML is NOT rewritten: the port itself isolates
the service, so absolute asset/API paths ("/css/", "/api/...") return to the
same port and land on the correct backend.
"""
import http.server
import socketserver
import ssl
import socket
import urllib.request
import urllib.error
import urllib.parse
import re
import sys
import threading

CERT_DIR = "/userdata/tegra_proxy"

BACKEND = {
    "gaode": "https://127.0.0.1:5080",   # gaode webuid is HTTPS (self-signed)
    "carrot": "http://127.0.0.1:7000",
    "orin": "http://127.0.0.1:8080",
}

_BACKEND_SSL = ssl.create_default_context()
_BACKEND_SSL.check_hostname = False
_BACKEND_SSL.verify_mode = ssl.CERT_NONE
_OPENER = urllib.request.build_opener(urllib.request.HTTPSHandler(context=_BACKEND_SSL))

CARROT_API = ("/api/egpu", "/api/inference-status", "/api/local-model")
CARROT_ROOT = ("/css/", "/assets/", "/navigation", "/js/", "/img/")

NAV_HTML = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>控制域服务入口</title>
<style>body{font-family:system-ui,-apple-system,"Microsoft YaHei";background:#f2f5fa;margin:0;padding:24px;color:#222}
h1{font-size:22px}a{display:block;padding:16px 20px;margin:10px 0;background:#fff;border-radius:8px;
text-decoration:none;color:#1a5fb4;font-size:17px;box-shadow:0 1px 4px #0001}
a:hover{background:#e8f0fe}small{color:#666;display:block;font-size:12px;margin-top:4px}
code{background:#eef;padding:2px 6px;border-radius:4px}h3{font-size:15px;color:#555;margin-top:24px}
.badge{display:inline-block;background:#2a7;color:#fff;font-size:11px;padding:2px 8px;border-radius:10px;margin-left:8px}</style></head>
<body><h1>腾势D9 控制域 · 服务入口</h1>
<p><small>当前访问地址：<b id="curhost"></b> <span class="badge" id="scheme"></span></small></p>
<p><small>下面的链接会自动用你当前的地址生成，点进去就能开；http 和 https 都支持。</small></p>
<h3>方式一：统一入口（推荐）</h3>
<div id="style1"></div>
<h3>方式二：原端口</h3>
<div id="style2"></div>
<script>
var host=location.hostname, proto=location.protocol;
document.getElementById('curhost').textContent=host+(location.port?':'+location.port:'');
document.getElementById('scheme').textContent=(proto==='https:'?'HTTPS':'HTTP');
// 判断是否为笔记本隧道(映射端口5080/7000/8080)还是设备直连(15080/17000/18080)
var isTunnel = (location.port==='80'||location.port==='443'||location.port===''||location.port==='5080'||location.port==='7000'||location.port==='8080');
var base = proto+'//'+host;
var p1 = (location.port==='8088'||location.port==='8443')?location.port:(isTunnel?'':'');
var root = base+(p1?':'+p1:'');
var s1=[
  ['高德地图', root+'/gaode/', '/gaode/'],
  ['Carrot / OpenPilot', root+'/carrot/', '/carrot/'],
  ['域控测控中心', root+'/orin/', '/orin/']
];
var portStyle2 = isTunnel?{g:'5080',c:'7000',o:'8080'}:{g:'15080',c:'17000',o:'18080'};
var s2=[
  ['高德地图', base+':'+portStyle2.g+'/gaode/', ':'+portStyle2.g+'/gaode/'],
  ['Carrot / OpenPilot', base+':'+portStyle2.c+'/', ':'+portStyle2.c],
  ['域控测控中心', base+':'+portStyle2.o+'/', ':'+portStyle2.o]
];
function render(id,arr){var h='';arr.forEach(function(x){h+='<a href="'+x[1]+'"><b>'+x[0]+'</b><small><code>'+x[2]+'</code></small></a>';});document.getElementById(id).innerHTML=h;}
render('style1',s1);render('style2',s2);
</script>
</body></html>""".encode("utf-8")


def route(path, referer, fixed=None):
    """Return (service, backend_path, html_prefix)."""
    if fixed:
        # Port-isolated service: no HTML rewrite needed.
        if fixed == "gaode":
            return "gaode", ("/gaode/" if path == "/" else path), ""
        prefix = "/" + fixed
        rest = path[len(prefix):] or "/" if path.startswith(prefix) else path
        return fixed, rest, ""
    # Path-based routing on 8088/8443
    if path in ("", "/"):
        return None, None, None
    if path.startswith("/gaode") or path.startswith("/api/gaode"):
        return "gaode", path, ""
    if path.startswith("/carrot"):
        return "carrot", path[len("/carrot"):] or "/", "/carrot"
    if path.startswith("/orin"):
        return "orin", path[len("/orin"):] or "/", "/orin"
    if referer:
        if "/carrot" in referer:
            return "carrot", path, "/carrot"
        if "/orin" in referer:
            return "orin", path, "/orin"
    if path.startswith(CARROT_ROOT) or any(path.startswith(x) for x in CARROT_API):
        return "carrot", path, "/carrot"
    if path.startswith("/api/"):
        return "orin", path, "/orin"
    return None, None, None


def rewrite_html(body, prefix):
    if not prefix:
        return body
    p = prefix.encode("utf-8")
    return re.sub(rb'(["\'])(/[^"\']+)', lambda m: m.group(1) + p + m.group(2), body)


class Proxy(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write("[%s] %s\n" % (self.address_string(), fmt % args))

    def do_GET(self):
        self._handle()

    def do_POST(self):
        self._handle()

    def do_HEAD(self):
        self._handle()

    def _send(self, status, body, headers=None, ctype=None):
        self.send_response(status)
        if ctype:
            self.send_header("Content-Type", ctype)
        if headers:
            for k, v in headers.items():
                if k.lower() in ("transfer-encoding", "content-length", "connection", "content-encoding"):
                    continue
                self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _handle(self):
        parts = urllib.parse.urlsplit(self.path)
        path = parts.path
        referer = self.headers.get("Referer", "")
        fixed = getattr(self.server, "fixed", None)
        svc, rpath, prefix = route(path, referer, fixed)

        if svc is None:
            self._send(200, NAV_HTML, ctype="text/html; charset=utf-8")
            return

        url = BACKEND[svc] + rpath
        if parts.query:
            url += "?" + parts.query

        length = int(self.headers.get("Content-Length", 0) or 0)
        data = self.rfile.read(length) if length else None
        req = urllib.request.Request(url, data=data, method=self.command)
        for k, v in self.headers.items():
            if k.lower() in ("host", "content-length", "accept-encoding", "connection"):
                continue
            req.add_header(k, v)
        req.add_header("Accept-Encoding", "identity")

        try:
            resp = _OPENER.open(req, timeout=25)
            body, status, hdrs = resp.read(), resp.status, resp.headers
        except urllib.error.HTTPError as e:
            body, status, hdrs = e.read(), e.code, e.headers
        except Exception as e:
            body, status, hdrs = ("proxy error: %s" % e).encode("utf-8"), 502, {}

        ctype = hdrs.get("Content-Type", "") if hasattr(hdrs, "get") else ""
        if "text/html" in ctype.lower() and prefix:
            body = rewrite_html(body, prefix)
        self._send(status, body, hdrs if hasattr(hdrs, "items") else None, ctype or None)


class DualServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """Accept plain HTTP and TLS HTTPS on the same port."""
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, handler, ssl_ctx, fixed=None):
        self.ssl_ctx = ssl_ctx
        self.fixed = fixed
        super().__init__(addr, handler)

    def get_request(self):
        sock, addr = super().get_request()
        try:
            sock.settimeout(3)
            first = sock.recv(1, socket.MSG_PEEK)
            if first == b"\x16":  # TLS ClientHello
                sock = self.ssl_ctx.wrap_socket(sock, server_side=True)
            sock.settimeout(None)
        except Exception:
            pass
        return sock, addr


def run():
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(CERT_DIR + "/cert.pem", CERT_DIR + "/key.pem")

    configs = [
        (8088, None),      # path routing, http+https
        (8443, None),      # path routing, http+https (kept)
        (15080, "gaode"),  # fixed gaode  -> local :5080
        (17000, "carrot"), # fixed carrot -> local :7000
        (18080, "orin"),   # fixed orin   -> local :8080
    ]
    for port, fixed in configs:
        srv = DualServer(("0.0.0.0", port), Proxy, ctx, fixed)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        print("listening 0.0.0.0:%d fixed=%s" % (port, fixed), flush=True)

    threading.Event().wait()


if __name__ == "__main__":
    run()
