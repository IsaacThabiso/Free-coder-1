"""Direct OpenAI-compatible HTTP calls. Stdlib only - no litellm.

Measured on this machine: importing litellm costs 485s cold / 66s warm. All six
free providers speak the OpenAI chat-completions shape, so the router talks to
them directly with urllib and boots in ~3s instead. That is the difference
between a daemon you can restart and one you cannot.
"""
from __future__ import annotations

from . import pool

import json
import os
import re
import ssl
import time
import urllib.error
import urllib.request

_SSL = ssl.create_default_context()
# Cloudflare (in front of Groq and Cerebras) returns 403 "error code: 1010"
# to the default Python-urllib User-Agent. Identifying ourselves fixes it.
USER_AGENT = "FreeCoder/1.0 (+https://localhost) python-urllib"



class ProviderError(Exception):
    def __init__(self, provider, status, message, retryable):
        super().__init__("%s: %s" % (provider, message))
        self.provider = provider
        self.status = status
        self.message = message
        self.retryable = retryable


def _request(url, payload, headers, timeout):
    """POST over a pooled connection - saves a TLS handshake per call."""
    body = json.dumps(payload).encode("utf-8")
    r = pool.request("POST", url, body, headers, timeout)
    if r.status >= 400:
        detail = r.read().decode("utf-8", "replace")[:300]
        raise urllib.error.HTTPError(url, r.status, detail, r.headers, None)
    return json.loads(r.read().decode("utf-8", "replace"))


def chat(provider: str, pcfg: dict, model: str, messages, timeout=180, **params) -> dict:
    """One chat completion. Raises ProviderError with a retryable flag on failure."""
    key = os.environ.get(pcfg.get("env", ""), "").strip()
    if not key:
        raise ProviderError(provider, 0, "no API key", retryable=False)

    url = pcfg["base_url"].rstrip("/") + "/chat/completions"
    headers = {
        "Authorization": "Bearer " + key,
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }
    if provider == "openrouter":
        # OpenRouter asks callers to identify themselves; keeps free tier healthy.
        headers["HTTP-Referer"] = "http://localhost:4000"
        headers["X-Title"] = "FreeCoder"

    payload = {"model": model, "messages": messages}
    for k, v in params.items():
        if v is not None:
            payload[k] = v

    started = time.time()
    try:
        data = _request(url, payload, headers, timeout)
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", "replace")[:300]
        except Exception:
            pass
        # Anything that is a PROVIDER-level problem means "try the next one":
        #   429 out of quota, 5xx hiccup, 402 tier not paid for,
        #   401/403 bad key, 404 model withdrawn.
        # Only 400 is the caller's fault and would fail identically everywhere.
        retryable = e.code != 400
        raise ProviderError(provider, e.code, "HTTP %d %s" % (e.code, detail), retryable)
    except Exception as e:
        # Network/timeout - the next provider in the lane may well work.
        raise ProviderError(provider, 0, "%s: %s" % (type(e).__name__, e), retryable=True)

    _strip_reasoning(data)
    data.setdefault("usage", {})
    data["_freerouter"] = {
        "provider": provider,
        "model": model,
        "latency_ms": int((time.time() - started) * 1000),
    }
    return data


_THINK = re.compile(r"<think>.*?</think>\s*", re.DOTALL | re.IGNORECASE)


def _strip_reasoning(data: dict) -> None:
    """Remove <think>...</think> blocks from message content.

    Some models (Groq's qwen3.6-27b) emit chain-of-thought inline. Aider parses
    responses as diffs, so a leaked reasoning block corrupts the edit. Cheaper to
    strip here than to discover it as a mangled patch.
    """
    for ch in data.get("choices") or []:
        msg = ch.get("message") or {}
        txt = msg.get("content")
        if isinstance(txt, str) and "<think" in txt.lower():
            cleaned = _THINK.sub("", txt).strip()
            # An unterminated block means the whole reply was reasoning; keep the tail.
            if not cleaned and "</think>" not in txt.lower():
                cleaned = txt.split(">", 1)[-1].strip()
            msg["content"] = cleaned


def chat_stream(provider: str, pcfg: dict, model: str, messages, timeout=300, **params):
    """Stream one completion, yielding ("delta", text) then ("done", info).

    Every provider here is OpenAI-compatible, so they all speak the same
    server-sent-events shape: lines of `data: {json}` ending with `data: [DONE]`.

    `stream_options.include_usage` asks for a final chunk carrying token counts.
    Without it a streamed call would record nothing in the ledger, and the quota
    accounting that the whole router depends on would silently drift.

    Errors raised before the first delta are ordinary ProviderErrors, so the
    caller can still fall through to the next provider in the lane. Once bytes
    have been sent to the client, falling through is no longer possible - the
    caller is told via the "done" info instead.
    """
    key = os.environ.get(pcfg.get("env", ""), "").strip()
    if not key:
        raise ProviderError(provider, 0, "no API key", retryable=False)

    url = pcfg["base_url"].rstrip("/") + "/chat/completions"
    headers = {
        "Authorization": "Bearer " + key,
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "User-Agent": USER_AGENT,
    }
    if provider == "openrouter":
        headers["HTTP-Referer"] = "http://localhost:4000"
        headers["X-Title"] = "FreeCoder"

    payload = {"model": model, "messages": messages, "stream": True,
               "stream_options": {"include_usage": True}}
    for k, v in params.items():
        if v is not None:
            payload[k] = v

    started = time.time()
    try:
        resp = pool.request("POST", url, json.dumps(payload).encode("utf-8"),
                            headers, timeout)
        if resp.status >= 400:
            detail = resp.read().decode("utf-8", "replace")[:300]
            raise ProviderError(provider, resp.status,
                                "HTTP %d %s" % (resp.status, detail),
                                resp.status != 400)
    except ProviderError:
        raise
    except Exception as e:
        raise ProviderError(provider, 0, "%s: %s" % (type(e).__name__, e), True)

    usage, finish = {}, "stop"
    try:
        for raw in resp:
            line = raw.decode("utf-8", "replace").strip()
            if not line or not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                obj = json.loads(data)
            except ValueError:
                continue
            if obj.get("usage"):
                usage = obj["usage"]
            for ch in obj.get("choices") or []:
                if ch.get("finish_reason"):
                    finish = ch["finish_reason"]
                piece = (ch.get("delta") or {}).get("content")
                if piece:
                    yield ("delta", piece)
    finally:
        try:
            resp.close()
        except Exception:
            pass

    total = int(usage.get("total_tokens") or 0) or (
        int(usage.get("prompt_tokens") or 0) + int(usage.get("completion_tokens") or 0))
    yield ("done", {"provider": provider, "model": model, "tokens": total,
                    "finish_reason": finish,
                    "latency_ms": int((time.time() - started) * 1000)})


def total_tokens(resp: dict) -> int:
    u = resp.get("usage") or {}
    return int(u.get("total_tokens") or 0) or (
        int(u.get("prompt_tokens") or 0) + int(u.get("completion_tokens") or 0)
    )
