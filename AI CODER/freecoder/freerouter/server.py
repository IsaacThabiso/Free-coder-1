"""FreeCoder router: one OpenAI-compatible endpoint over six free tiers.

Stdlib http.server, not FastAPI/uvicorn. On this machine every dependency import
is expensive (litellm measured at 485s cold / 66s warm), and a reverse proxy for
chat completions needs none of FastAPI's features. Boots in ~3s, idles ~25 MB.

    POST /v1/chat/completions   model = "fast" | "smart" | "code" | "provider/model"
    GET  /v1/models             lanes + configured models
    GET  /quota                 per-provider headroom, and turns served in 5h
    GET  /health

Send `X-FreeCoder-Priority: background` to yield to interactive work.
"""
from __future__ import annotations

import json
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import config as cfgmod
from . import pool
from . import providers
from . import webapi
from .lanes import LaneResolver
from .ledger import Ledger, estimate_tokens
from .queue import BACKGROUND, INTERACTIVE, PrioritySemaphore, Slot

STATE = {}

# Longest a request will wait for a per-minute window to clear before
# giving up. Daily caps are never waited on - they do not clear.
MAX_LANE_WAIT = 75


def attempts_forced(model: str) -> bool:
    """An explicit provider/model pin bypasses lane selection entirely."""
    return "/" in model


class ProviderUnavailable(Exception):
    pass


def build_state(slots: int = 2) -> dict:
    cfgmod.load_env()
    cfg = cfgmod.load()
    ledger = Ledger(limits=cfgmod.limits(cfg))
    tier = cfg.get("tier", {})
    return {
        "cfg": cfg,
        "ledger": ledger,
        "lanes": LaneResolver(cfg, ledger),
        "sem": PrioritySemaphore(tier.get("concurrency", slots)),
        "reserve": tier.get("reserve_slots", 0),
        "tier": tier.get("name", "free"),
        "lock": threading.Lock(),
    }


def _resolve(lane_or_model: str, messages, params) -> list:
    """Ordered (provider, model, entry_params) to try, best first.

    Shared by the blocking and streaming paths so both honour the same
    pre-flight quota checks and the same per-entry params.
    """
    cfg = STATE["cfg"]
    lanes = STATE["lanes"]
    need = estimate_tokens(messages)

    caps = cfg.get("tier", {}).get("max_tokens", {})
    if "max_tokens" not in params and lane_or_model in caps:
        params["max_tokens"] = caps[lane_or_model]

    if "/" in lane_or_model:
        prov, _, model = lane_or_model.partition("/")
        if prov not in cfg["providers"]:
            raise ProviderUnavailable("unknown provider %r" % prov)
        return [(prov, model, {})]

    cands = lanes.candidates(lane_or_model, need_tokens=need)
    if not cands:
        blocked = lanes.candidates(lane_or_model, need_tokens=need, include_blocked=True)
        if not blocked:
            raise ProviderUnavailable(
                "lane %r has no providers with keys - check %s"
                % (lane_or_model, cfgmod.env_path()))
        waits = sorted({int(h["reset_in"]) for item in blocked for h in [item[3]]})
        raise ProviderUnavailable(
            "lane %r: all %d providers out of quota; next reset in ~%ds"
            % (lane_or_model, len(blocked), waits[0]))
    return [(p, m, ep) for p, m, ep, _h in cands]


def _dispatch(lane_or_model: str, messages, params, priority: int) -> dict:
    """Walk a lane, trying each provider with headroom until one answers."""
    cfg = STATE["cfg"]
    ledger = STATE["ledger"]
    lanes = STATE["lanes"]
    need = estimate_tokens(messages)

    tier = cfg.get("tier", {})
    caps = tier.get("max_tokens", {})
    if "max_tokens" not in params and lane_or_model in caps:
        # "Maximum high output": each lane defaults to its provider's real
        # ceiling rather than a conservative value. An explicit request wins.
        params["max_tokens"] = caps[lane_or_model]

    if "/" in lane_or_model:
        # Explicit provider/model pin, e.g. "groq/llama-3.3-70b-versatile".
        prov, _, model = lane_or_model.partition("/")
        if prov not in cfg["providers"]:
            raise ProviderUnavailable("unknown provider %r" % prov)
        attempts = [(prov, model, {})]
    else:
        cands = lanes.candidates(lane_or_model, need_tokens=need)
        if not cands:
            blocked = lanes.candidates(lane_or_model, need_tokens=need, include_blocked=True)
            if not blocked:
                raise ProviderUnavailable(
                    "lane %r has no providers with keys - check %s"
                    % (lane_or_model, cfgmod.env_path()))
            waits = sorted({int(h["reset_in"]) for item in blocked for h in [item[3]]})
            raise ProviderUnavailable(
                "lane %r: all %d providers out of quota; next reset in ~%ds"
                % (lane_or_model, len(blocked), waits[0]))
        attempts = [(p, m, ep) for p, m, ep, _h in cands]

    # A whole lane can be briefly unavailable when several providers hit their
    # per-minute ceiling at once. Those windows recover in about a minute, so
    # waiting is nearly always better than failing the caller - a mid-run abort
    # loses the entire pipeline, and that is what used to happen.
    if not attempts_forced(lane_or_model):
        waited = 0
        while waited < MAX_LANE_WAIT:
            cands = lanes.candidates(lane_or_model, need_tokens=need)
            if cands:
                # Must stay 3-tuples: the dispatch loop unpacks per-entry params.
                attempts = [(p, m, ep) for p, m, ep, _h in cands]
                break
            blocked = lanes.candidates(lane_or_model, need_tokens=need,
                                       include_blocked=True)
            if not blocked:
                break
            # Only wait on per-minute exhaustion. A daily cap will not clear.
            soonest = min(int(h["reset_in"]) for *_r, h in blocked)
            if soonest > 120:
                break
            nap = min(soonest + 2, MAX_LANE_WAIT - waited)
            print("  lane %s exhausted, waiting %ds for the window to clear"
                  % (lane_or_model, nap), flush=True)
            time.sleep(nap)
            waited += nap

    errors = []
    if priority != INTERACTIVE and STATE.get("reserve", 0):
        # Priority access at busy times: background work is refused the last
        # free slot so an interactive request never queues behind it.
        free = STATE["sem"]._slots - STATE["sem"].in_flight
        if free <= STATE["reserve"]:
            raise ProviderUnavailable(
                "busy: %d/%d slots in use, last slot reserved for interactive work"
                % (STATE["sem"].in_flight, STATE["sem"]._slots))
    with Slot(STATE["sem"], priority, timeout=300):
        for prov, model, entry_params in attempts:
            # Config extras first; anything the caller sent explicitly wins.
            call = dict(entry_params)
            call.update(params)
            try:
                resp = providers.chat(prov, cfg["providers"][prov], model, messages, **call)
            except providers.ProviderError as e:
                errors.append(str(e))
                if e.status == 429:
                    # Believe the provider over our estimate: park it for a minute
                    # by charging its whole per-minute token budget.
                    ledger.record(prov, tokens=cfg["providers"][prov].get("tpm", 0) or 0)
                if e.retryable:
                    continue
                raise ProviderUnavailable("; ".join(errors))
            ledger.record(prov, providers.total_tokens(resp) or need)
            return resp
    raise ProviderUnavailable("all providers failed: " + "; ".join(errors))


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass  # quiet; we print our own one-line summaries

    def handle_error(self, request, client_address):
        """Swallow the noise of a client that hung up.

        A caller pressing Ctrl+C, or a command timing out, drops the socket
        mid-request. socketserver's default is to dump a full traceback, which
        looks exactly like the router crashing when it has done nothing wrong.
        Real errors still surface - only disconnects are hidden.
        """
        import sys as _sys
        exc = _sys.exc_info()[0]
        if exc and issubclass(exc, (ConnectionResetError, ConnectionAbortedError,
                                    BrokenPipeError, TimeoutError)):
            return
        super().handle_error(request, client_address)

    def _send(self, code, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _err(self, code, msg):
        self._send(code, {"error": {"message": msg, "type": "freerouter_error"}})

    def do_GET(self):
        path = self.path.split("?")[0].rstrip("/") or "/"
        ledger = STATE["ledger"]
        lanes = STATE["lanes"]

        if path in ("/", "/index.html", "/dashboard"):
            body = webapi.index_html()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            # Without this the browser caches the dashboard heuristically, so
            # updating FreeCoder leaves the old UI on screen until a hard
            # reload. The file is local and small; revalidating costs nothing.
            self.send_header("Cache-Control", "no-cache, must-revalidate")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/api/sessions":
            return self._send(200, webapi.list_sessions())
        if path == "/api/session":
            name = urllib.parse.parse_qs(
                urllib.parse.urlparse(self.path).query).get("name", [""])[0]
            if not name:
                return self._err(400, "name is required")
            return self._send(200, webapi.session_messages(name))
        if path == "/api/limits":
            cfg = STATE["cfg"]
            tier = cfg.get("tier", {})
            out = {}
            for lane, entries in cfg.get("lanes", {}).items():
                # A lane's usable input budget is the best DOCUMENTED tpm among
                # its providers, because the router falls through to whichever
                # one can take the request.
                #
                # tpm = 0 means "not documented", NOT "unlimited". Treating it
                # as unlimited made every lane report 128k and the size warning
                # never fired - which defeats the point of having one.
                documented = [int(cfg["providers"].get(e["provider"], {}).get("tpm") or 0)
                              for e in entries]
                documented = [t for t in documented if t > 0]
                out[lane] = {"tpm": max(documented) if documented else 30000,
                             "first_tpm": documented[0] if documented else 30000,
                             "max_output": tier.get("max_tokens", {}).get(lane, 4096)}
            return self._send(200, out)
        if path == "/api/runs":
            return self._send(200, webapi.recent_runs())
        if path == "/health":
            return self._send(200, {"status": "ok",
                                    "tier": STATE.get("tier", "free"),
                                    "lanes": STATE["lanes"].lane_names(),
                                    "slots": STATE["sem"]._slots,
                                    "reserved": STATE.get("reserve", 0),
                                    "in_flight": STATE["sem"].in_flight,
                                    "queued": STATE["sem"].queued})
        if path == "/quota":
            return self._send(200, {
                "providers": ledger.snapshot(),
                "turns_last_5h": ledger.total_turns(),
                "in_flight": STATE["sem"].in_flight,
                "queued": STATE["sem"].queued,
            })
        if path in ("/v1/models", "/models"):
            data = [{"id": n, "object": "model", "owned_by": "freerouter"}
                    for n in lanes.lane_names()]
            seen = {d["id"] for d in data}
            for entries in STATE["cfg"]["lanes"].values():
                for e in entries:
                    mid = "%s/%s" % (e["provider"], e["model"])
                    if mid not in seen:
                        seen.add(mid)
                        data.append({"id": mid, "object": "model", "owned_by": e["provider"]})
            return self._send(200, {"object": "list", "data": data})
        return self._err(404, "no route %s" % path)

    def _sse(self, event: str, obj) -> bool:
        """Write one SSE frame. False when the client has gone away."""
        try:
            self.wfile.write(("event: %s\ndata: %s\n\n"
                              % (event, json.dumps(obj))).encode("utf-8"))
            self.wfile.flush()
            return True
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return False

    def _chat_stream(self):
        """Stream a reply token by token over server-sent events.

        Lane fallback still applies, but only until the first byte reaches the
        client. After that the response has begun and switching provider
        mid-answer would splice two different replies together, so a later
        failure is reported rather than retried.
        """
        try:
            n = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(n) or b"{}")
        except Exception as e:
            return self._err(400, "bad JSON: %s" % e)

        session = (req.get("session") or "default").strip()
        lane = req.get("lane") or "chat"
        text = (req.get("message") or "").strip()
        if not text:
            return self._err(400, "message is required")

        webapi.add_turn(session, "user", text)
        messages = webapi.build_context(session)
        params = {}

        try:
            attempts = _resolve(lane, messages, params)
        except ProviderUnavailable as e:
            return self._err(429, str(e))

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

        cfg = STATE["cfg"]
        pieces, info, errors, alive = [], None, [], True

        with Slot(STATE["sem"], INTERACTIVE, timeout=300):
            for prov, model, entry_params in attempts:
                call = dict(entry_params)
                call.update(params)
                sent_any = False
                try:
                    for kind, val in providers.chat_stream(
                            prov, cfg["providers"][prov], model, messages, **call):
                        if kind == "delta":
                            pieces.append(val)
                            sent_any = True
                            if not self._sse("delta", {"text": val}):
                                alive = False
                                break
                        else:
                            info = val
                    if info or sent_any:
                        break
                except providers.ProviderError as e:
                    errors.append(str(e))
                    if e.status == 429:
                        STATE["ledger"].record(
                            prov, tokens=cfg["providers"][prov].get("tpm", 0) or 0)
                    if sent_any:
                        # Already streaming - cannot switch provider now.
                        break
                    continue                      # nothing sent yet: try the next
                except Exception as e:
                    errors.append("%s: %s" % (type(e).__name__, e))
                    if sent_any:
                        break
                    continue

        reply = "".join(pieces)
        if not reply and not info:
            self._sse("error", {"message": "all providers failed: " + "; ".join(errors[:2])})
            return

        if info:
            STATE["ledger"].record(info["provider"], info["tokens"] or len(reply) // 4)
            print("  %-11s %-42s %5dms  %d tok  [stream%s]" % (
                info["provider"], info["model"], info["latency_ms"], info["tokens"],
                " TRUNCATED" if info["finish_reason"] == "length" else ""), flush=True)

        # Persist even when the browser hung up - the user still said it, and
        # a half-received answer is better than a lost one.
        webapi.add_turn(session, "assistant", reply)

        if alive:
            self._sse("done", {
                "provider": (info or {}).get("provider"),
                "model": (info or {}).get("model"),
                "ms": (info or {}).get("latency_ms", 0),
                "tokens": (info or {}).get("tokens", 0),
                "finish_reason": (info or {}).get("finish_reason", "stop"),
                "truncated": (info or {}).get("finish_reason") == "length",
            })

    def do_DELETE(self):
        path = self.path.split("?")[0].rstrip("/")
        if path == "/api/session":
            name = urllib.parse.parse_qs(
                urllib.parse.urlparse(self.path).query).get("name", [""])[0]
            if not name:
                return self._err(400, "name is required")
            return self._send(200, {"deleted": webapi.delete_session(name)})
        return self._err(404, "no route %s" % path)

    def do_POST(self):
        path = self.path.split("?")[0].rstrip("/")

        if path == "/api/extract":
            # Raw body plus a filename header - multipart parsing would be a
            # lot of code for one field.
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if n > 25_000_000:
                    return self._err(413, "archive too large (25 MB limit)")
                data = self.rfile.read(n)
            except Exception as e:
                return self._err(400, "could not read upload: %s" % e)
            fname = urllib.parse.unquote(self.headers.get("X-Filename") or "")
            result = webapi.extract_archive(data, fname)
            if result["error"]:
                return self._err(400, result["error"])
            print("  extracted %d file(s) from an archive, %d skipped [web]"
                  % (len(result["files"]), len(result["skipped"])), flush=True)
            return self._send(200, result)

        if path == "/api/chat/stream":
            return self._chat_stream()

        if path == "/api/chat":
            # The dashboard's chat: same dispatch as /v1, plus persistence, so
            # a conversation survives closing the window.
            try:
                n = int(self.headers.get("Content-Length") or 0)
                req = json.loads(self.rfile.read(n) or b"{}")
            except Exception as e:
                return self._err(400, "bad JSON: %s" % e)
            session = (req.get("session") or "default").strip()
            lane = req.get("lane") or "chat"
            text = (req.get("message") or "").strip()
            if not text:
                return self._err(400, "message is required")
            webapi.add_turn(session, "user", text)
            try:
                resp = _dispatch(lane, webapi.build_context(session), {}, INTERACTIVE)
            except ProviderUnavailable as e:
                return self._send(200, {"error": str(e)})
            except Exception as e:
                return self._send(200, {"error": "%s: %s" % (type(e).__name__, e)})
            choice = resp["choices"][0]
            reply = choice["message"]["content"]
            webapi.add_turn(session, "assistant", reply)
            meta = resp.get("_freerouter", {})
            # finish_reason == "length" means the model was cut off by
            # max_tokens, not that it finished. The UI needs to know so it can
            # offer to continue rather than leaving a sentence hanging.
            finish = choice.get("finish_reason", "stop")
            print("  %-11s %-42s %5dms  %d tok  [web%s]" % (
                meta.get("provider", "?"), meta.get("model", "?"),
                meta.get("latency_ms", 0), providers.total_tokens(resp),
                " TRUNCATED" if finish == "length" else ""), flush=True)
            return self._send(200, {"reply": reply, "provider": meta.get("provider"),
                                    "model": meta.get("model"),
                                    "ms": meta.get("latency_ms", 0),
                                    "finish_reason": finish,
                                    "truncated": finish == "length",
                                    "tokens": providers.total_tokens(resp)})

        if path not in ("/v1/chat/completions", "/chat/completions"):
            return self._err(404, "no route %s" % path)
        try:
            n = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(n) or b"{}")
        except Exception as e:
            return self._err(400, "bad JSON: %s" % e)

        messages = req.get("messages")
        if not messages:
            return self._err(400, "messages is required")
        if req.get("stream"):
            # Honest failure beats a malformed SSE stream the client cannot parse.
            return self._err(400, "streaming not supported yet; set stream=false")

        model = req.get("model") or "fast"
        want_bg = (self.headers.get("X-FreeCoder-Priority", "").lower() == "background")
        prio = BACKGROUND if want_bg else INTERACTIVE
        # Forward everything the caller sent except what the router owns itself.
        # A denylist, not an allowlist: an allowlist silently swallows valid
        # provider params (reasoning_effort, response_format, frequency_penalty,
        # logprobs, n, ...) and the caller gets no hint they were dropped.
        ROUTER_OWNED = {"model", "messages", "stream"}
        params = {k: v for k, v in req.items()
                  if k not in ROUTER_OWNED and v is not None}

        try:
            resp = _dispatch(model, messages, params, prio)
        except ProviderUnavailable as e:
            return self._err(429, str(e))
        except TimeoutError as e:
            return self._err(503, str(e))
        except Exception as e:
            return self._err(500, "%s: %s" % (type(e).__name__, e))

        meta = resp.get("_freerouter", {})
        print("  %-11s %-42s %5dms  %d tok" % (
            meta.get("provider", "?"), meta.get("model", "?"),
            meta.get("latency_ms", 0), providers.total_tokens(resp)), flush=True)
        return self._send(200, resp)


def serve(host="127.0.0.1", port=4000, slots=2):
    global STATE
    STATE = build_state(slots)
    have = sorted(cfgmod.available_providers(STATE["cfg"]))
    print("FreeCoder router  http://%s:%d" % (host, port))
    print("  dashboard           : http://%s:%d/  (or run dashboard.cmd)" % (host, port))
    print("  providers with keys : %s" % (", ".join(have) if have else "NONE - see docs/SETUP.md"))
    print("  lanes               : %s" % ", ".join(STATE["lanes"].lane_names()))
    print("  tier                : %s" % STATE.get("tier", "free"))
    print("  concurrency         : %d (%d reserved for interactive)"
          % (STATE["sem"]._slots, STATE.get("reserve", 0)))
    print("  ledger              : %s" % STATE["ledger"].path)

    # Pay DNS and the TLS handshake now, in the background, so the first real
    # message does not. Cold-start used to cost 4-6s; this moves it off the
    # user's first request entirely.
    def _warm():
        hosts = {p["base_url"] for name, p in STATE["cfg"]["providers"].items()
                 if name in cfgmod.available_providers(STATE["cfg"])}
        n = pool.prewarm(hosts)
        if n:
            print("  connections warmed  : %d provider(s)" % n, flush=True)
    threading.Thread(target=_warm, daemon=True).start()
    print()
    ThreadingHTTPServer((host, port), Handler).serve_forever()


if __name__ == "__main__":
    serve(port=int(sys.argv[1]) if len(sys.argv) > 1 else 4000)
