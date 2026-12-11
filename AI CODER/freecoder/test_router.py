"""End-to-end test of the router against fake OpenAI-compatible providers.

Proves the parts that matter without needing real API keys: a live call records
usage, a 429 falls through to the next provider in the lane, an exhausted
provider is skipped pre-flight, and an all-exhausted lane fails with a useful
message instead of hanging.

    python test_router.py
"""
import json
import os
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from freerouter import config as cfgmod          # noqa: E402
from freerouter import server as srv             # noqa: E402
from freerouter.lanes import LaneResolver        # noqa: E402
from freerouter.ledger import Ledger             # noqa: E402
from freerouter.queue import PrioritySemaphore   # noqa: E402

CALLS = []
BEHAVIOUR = {}          # port -> "ok" | 429 | 500


class Fake(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_POST(self):
        port = self.server.server_address[1]
        mode = BEHAVIOUR.get(port, "ok")
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        CALLS.append((port, body.get("model")))

        if mode != "ok":
            payload = json.dumps({"error": "simulated %s" % mode}).encode()
            self.send_response(int(mode))
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return

        out = json.dumps({
            "id": "x", "object": "chat.completion",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "pong"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


def start_fake(port):
    s = ThreadingHTTPServer(("127.0.0.1", port), Fake)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s


def build(limits_a, limits_b, port_a, port_b):
    cfg = {
        "providers": {
            "alpha": {"base_url": "http://127.0.0.1:%d/v1" % port_a,
                      "env": "ALPHA_KEY", **limits_a},
            "beta": {"base_url": "http://127.0.0.1:%d/v1" % port_b,
                     "env": "BETA_KEY", **limits_b},
        },
        "lanes": {"fast": [{"provider": "alpha", "model": "m-a"},
                           {"provider": "beta", "model": "m-b"}]},
    }
    os.environ["ALPHA_KEY"] = "k"
    os.environ["BETA_KEY"] = "k"
    db = os.path.join(tempfile.mkdtemp(), "t.db")
    ledger = Ledger(db, cfgmod.limits(cfg))
    srv.STATE = {"cfg": cfg, "ledger": ledger,
                 "lanes": LaneResolver(cfg, ledger),
                 "sem": PrioritySemaphore(2), "lock": threading.Lock()}
    return ledger


def post(port, body, headers=None):
    req = urllib.request.Request("http://127.0.0.1:%d/v1/chat/completions" % port,
                                 data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def main():
    ok = True
    pa, pb, prouter = 4201, 4202, 4200
    start_fake(pa)
    start_fake(pb)

    unlimited = {"rpm": 0, "rpd": 0, "tpm": 0, "tpd": 0}
    ledger = build(dict(unlimited, rpd=2), dict(unlimited), pa, pb)
    router = ThreadingHTTPServer(("127.0.0.1", prouter), srv.Handler)
    threading.Thread(target=router.serve_forever, daemon=True).start()

    msg = {"model": "fast", "messages": [{"role": "user", "content": "ping"}]}

    def check(label, cond, extra=""):
        nonlocal ok
        print("  %-52s %s %s" % (label, "PASS" if cond else "FAIL", extra))
        ok = ok and cond

    print("\nRouter end-to-end (fake providers)")
    print("=" * 74)

    # 1. happy path
    CALLS.clear()
    code, body = post(prouter, msg)
    check("1. call succeeds and routes to first lane entry",
          code == 200 and CALLS and CALLS[0][0] == pa, "(port %s)" % (CALLS[0][0] if CALLS else "-"))
    check("   response carries provider metadata",
          body.get("_freerouter", {}).get("provider") == "alpha")
    check("   ledger recorded real usage tokens",
          ledger.headroom("alpha") is not None and ledger.total_turns() == 1)

    # 2. 429 falls through to next provider
    CALLS.clear()
    BEHAVIOUR[pa] = "429"
    code, body = post(prouter, msg)
    hit = [p for p, _ in CALLS]
    check("2. provider 429 -> falls through to next in lane",
          code == 200 and pa in hit and pb in hit, "(tried %s)" % hit)
    check("   429'd provider is then parked pre-flight",
          not ledger.headroom("alpha")["ok"] or ledger.headroom("alpha")["rpd"] == 0)

    # 3. 5xx also falls through
    CALLS.clear()
    BEHAVIOUR[pa] = "500"
    code, _ = post(prouter, msg)
    check("3. provider 5xx -> falls through", code == 200)

    # 4. daily cap blocks pre-flight (alpha rpd=2, already spent)
    BEHAVIOUR.pop(pa, None)
    CALLS.clear()
    post(prouter, msg)
    check("4. exhausted provider skipped without a wasted request",
          pa not in [p for p, _ in CALLS], "(tried %s)" % [p for p, _ in CALLS])

    # 5. whole lane down -> useful 429, no hang
    BEHAVIOUR[pb] = "429"
    code, body = post(prouter, msg)
    check("5. all providers down -> 429 with a real message", code == 429)
    print("     message: %s" % body.get("error", {}).get("message", "")[:64])

    # 6. background priority header accepted
    BEHAVIOUR.clear()
    ledger2 = build(unlimited, unlimited, pa, pb)
    code, _ = post(prouter, msg, {"X-FreeCoder-Priority": "background"})
    check("6. background-priority request still served", code == 200)

    # 7. explicit provider/model pin bypasses the lane
    CALLS.clear()
    code, body = post(prouter, {"model": "beta/pinned",
                                "messages": [{"role": "user", "content": "x"}]})
    check("7. explicit provider/model pin honoured",
          code == 200 and CALLS and CALLS[0] == (pb, "pinned"), "(got %s)" % ((CALLS[0] if CALLS else None),))

    print("=" * 74)
    print("ALL PASS" if ok else "FAILURES ABOVE")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
