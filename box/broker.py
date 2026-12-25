#!/usr/bin/env python3
"""ocb broker: forwards a box's Claude API calls, adding a login the box never sees.

usage: broker.py LISTEN_IP PORT TOKEN_FILE [UPSTREAM]
Runs in its own container on the box's private network. TOKEN_FILE holds only the current
short-lived access token; ccb.py renews it from outside. Logs one line per request, no content.
"""
import http.client, http.server, json, re, socket, socketserver, sys, threading, time, urllib.parse

LISTEN, PORT, TOKEN = sys.argv[1], int(sys.argv[2]), sys.argv[3]
UP = urllib.parse.urlsplit(sys.argv[4] if len(sys.argv) > 4 else "https://api.anthropic.com")
MAX_BODY = 32 << 20                              # the API's own limit
SLOTS = threading.BoundedSemaphore(6)
PACE = threading.Lock()      # at most 50 requests/s, so that a box can't fill the disk with log lines
PATHS = {"POST": r"/v1/messages(/count_tokens)?", "GET": r"/v1/models(/[\w.-]+)?"}
# From the box: only these. Its own credentials, cookies, workspace choice etc. are dropped.
SEND = ("content-type", "accept", "user-agent", "anthropic-version", "anthropic-beta")
DROP = ("connection", "keep-alive", "transfer-encoding", "content-length", "set-cookie", "server", "date")
# Things Anthropic would fetch or run for the caller: a way to send data out past the box's network.
REMOTE = re.compile(r"(web_search|web_fetch|code_execution|mcp_|url$)")

_gai = socket.getaddrinfo                        # IPv4 only, like proxy.py
socket.getaddrinfo = lambda h, p, *a, **k: _gai(h, p, socket.AF_INET, socket.SOCK_STREAM)


def remote_use(x):
    """The first thing in a request that makes Anthropic contact another server, or None."""
    todo = [x]
    while todo:
        x = todo.pop()
        if isinstance(x, list):
            todo += x
        elif isinstance(x, dict):
            t = x.get("type")
            if isinstance(t, str) and REMOTE.match(t):
                return t
            if x.get("mcp_servers"):
                return "mcp_servers"
            todo += [v for k, v in x.items() if k not in ("input", "input_schema")]   # plain data
    return None


class Handler(http.server.BaseHTTPRequestHandler):
    timeout = 60                                 # for the box's side of the connection
    started = False

    def note(self, verdict, what=""):
        path = self.path.split("?")[0] if hasattr(self, "path") else "-"
        print(time.strftime("%F %T"), verdict, getattr(self, "command", "-"), ascii(path[:80])[1:-1],
              ascii(what[:120])[1:-1], flush=True)

    def fail(self, code, msg, kind="invalid_request_error"):
        self.note("DENY" if code < 500 else "ERROR", "%d %s" % (code, msg))
        self.reply(code, [("content-type", "application/json")])
        self.wfile.write(json.dumps({"type": "error", "error": {"type": kind, "message": "ocb broker: " + msg}}).encode())

    def reply(self, code, headers):
        self.started = True
        self.send_response_only(code)
        for h in headers:
            self.send_header(*h)
        self.send_header("connection", "close")
        self.end_headers()

    def do(self):
        with PACE:
            time.sleep(0.02)
        with SLOTS:
            up = None
            try:
                up = http.client.HTTPSConnection if UP.scheme == "https" else http.client.HTTPConnection
                up = up(UP.hostname, UP.port, timeout=900)
                self.forward(up)
            except (OSError, http.client.HTTPException) as e:
                if self.started:                 # too late for an error reply
                    self.note("ERROR", type(e).__name__)
                else:
                    self.fail(502, "can't reach Anthropic (%s)" % type(e).__name__, "api_error")
            finally:
                if up:
                    up.close()

    do_GET = do_POST = do

    def forward(self, up):
        url = urllib.parse.urlsplit(self.path)
        if url.netloc or not re.fullmatch(PATHS[self.command], url.path) or not re.fullmatch(r"[\w=&.-]*", url.query):
            return self.fail(403, "only messages and models are allowed")
        body = model = None
        if self.command == "POST":
            n = self.headers.get("content-length", "")
            if not n.isdigit() or int(n) > MAX_BODY:
                return self.fail(413, "missing or oversized content-length")
            try:
                req = json.loads(self.rfile.read(int(n)))
                model = str(req.get("model"))
            except (ValueError, AttributeError, RecursionError):
                return self.fail(400, "body is not a JSON object")
            if bad := remote_use(req):
                return self.fail(403, "%s is not allowed from a box" % bad)
            body = json.dumps(req).encode()      # what was checked is what is sent (duplicate keys!)
        try:
            with open(TOKEN) as f:
                token = f.read().strip()
        except OSError:
            token = ""
        if not token:
            return self.fail(401, "no login; run `ocb login` on the host", "authentication_error")
        headers = {h: self.headers[h] for h in SEND if h in self.headers}
        headers["authorization"] = "Bearer " + token
        up.request(self.command, url.path + ("?" + url.query if url.query else ""), body, headers)
        r = up.getresponse()
        if r.status == 401:
            return self.fail(401, "Anthropic refused the login; run `ocb login` on the host", "authentication_error")
        self.reply(r.status, [(k, v) for k, v in r.getheaders() if k.lower() not in DROP])
        size = 0
        while d := r.read1(65536):
            self.wfile.write(d)
            size += len(d)
        self.note("OK", "%d %s in=%d out=%d" % (r.status, model or "-", len(body or b""), size))

    def log_message(self, *_):
        pass


class Server(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = daemon_threads = True


with Server((LISTEN, PORT), Handler) as s:
    print(time.strftime("%F %T"), "START broker for", UP.hostname, flush=True)
    s.serve_forever()
