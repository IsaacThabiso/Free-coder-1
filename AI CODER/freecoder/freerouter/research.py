"""Look things up: fetch any page without a key, search only with one.

Two capabilities with genuinely different requirements, kept separate on
purpose.

FETCH works today with no key and no account. Verified against
docs.python.org: HTTP 200, readable text. This covers most real coding
research - reading a library's docs, a PyPI page, a GitHub raw file, an RFC.

SEARCH needs an API key. There is no keyless search that does not involve
defeating bot detection: DuckDuckGo's HTML endpoint answers HTTP 202 with zero
results to anything that looks automated. Working around that is not something
this project will do, so with no key configured `search` returns an empty list
and says why. It never silently falls back to scraping.

Free search tiers that work here, both roughly 1-2k queries/month:
    BRAVE_API_KEY    https://api-dashboard.search.brave.com
    TAVILY_API_KEY   https://tavily.com
"""
from __future__ import annotations

import html
import json
import os
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request

_SSL = ssl.create_default_context()
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) FreeCoder/1.0"

MAX_PAGE_CHARS = 12000

_SCRIPT = re.compile(r"<(script|style|noscript)[^>]*>.*?</\1>", re.S | re.I)
_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"\n\s*\n\s*\n+")


class ResearchError(RuntimeError):
    pass


# ----------------------------------------------------------------------- fetch
def readable(body: str) -> str:
    """Strip markup down to something a model can read cheaply."""
    body = _SCRIPT.sub(" ", body)
    body = re.sub(r"<br\s*/?>|</p>|</div>|</li>|</h[1-6]>", "\n", body, flags=re.I)
    body = _TAG.sub(" ", body)
    body = html.unescape(body)
    body = "\n".join(line.strip() for line in body.splitlines())
    body = _WS.sub("\n\n", body)
    return re.sub(r"[ \t]{2,}", " ", body).strip()


def fetch(url: str, max_chars: int = MAX_PAGE_CHARS, timeout: int = 45) -> dict:
    """Retrieve one page as readable text. No key required."""
    if not url.lower().startswith(("http://", "https://")):
        url = "https://" + url
    req = urllib.request.Request(url)
    req.add_header("User-Agent", USER_AGENT)
    req.add_header("Accept", "text/html,application/xhtml+xml,text/plain;q=0.9")
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_SSL) as r:
            raw = r.read(1_500_000).decode("utf-8", "replace")
            ctype = r.headers.get("Content-Type", "")
            final = r.geturl()
    except urllib.error.HTTPError as e:
        raise ResearchError("HTTP %d fetching %s" % (e.code, url))
    except Exception as e:
        raise ResearchError("%s fetching %s" % (type(e).__name__, url))

    title = ""
    m = re.search(r"<title[^>]*>(.*?)</title>", raw, re.S | re.I)
    if m:
        title = html.unescape(_TAG.sub("", m.group(1))).strip()

    text = raw if "text/plain" in ctype else readable(raw)
    truncated = len(text) > max_chars
    return {"url": final, "title": title, "text": text[:max_chars],
            "truncated": truncated, "chars": len(text)}


# ---------------------------------------------------------------------- search
def search_provider() -> str | None:
    if os.environ.get("BRAVE_API_KEY", "").strip():
        return "brave"
    if os.environ.get("TAVILY_API_KEY", "").strip():
        return "tavily"
    return None


def search(query: str, count: int = 5, timeout: int = 40) -> list[dict]:
    """Real search when a key is configured. Never scrapes.

    Returns [] when no key is present - the caller is expected to say so rather
    than pretend the web is empty.
    """
    provider = search_provider()
    if not provider:
        return []

    if provider == "brave":
        url = ("https://api.search.brave.com/res/v1/web/search?q=%s&count=%d"
               % (urllib.parse.quote(query), count))
        req = urllib.request.Request(url)
        req.add_header("X-Subscription-Token", os.environ["BRAVE_API_KEY"].strip())
        req.add_header("Accept", "application/json")
        req.add_header("User-Agent", USER_AGENT)
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=_SSL) as r:
                data = json.loads(r.read())
        except Exception as e:
            raise ResearchError("brave search failed: %s" % type(e).__name__)
        return [{"title": w.get("title", ""), "url": w.get("url", ""),
                 "snippet": readable(w.get("description", ""))}
                for w in (data.get("web", {}).get("results") or [])[:count]]

    body = json.dumps({"api_key": os.environ["TAVILY_API_KEY"].strip(),
                       "query": query, "max_results": count}).encode()
    req = urllib.request.Request("https://api.tavily.com/search", data=body)
    req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", USER_AGENT)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_SSL) as r:
            data = json.loads(r.read())
    except Exception as e:
        raise ResearchError("tavily search failed: %s" % type(e).__name__)
    return [{"title": x.get("title", ""), "url": x.get("url", ""),
             "snippet": x.get("content", "")[:400]}
            for x in (data.get("results") or [])[:count]]


def why_no_search() -> str:
    return ("No search key configured, so discovery is unavailable - fetching a "
            "URL directly still works.\nSet BRAVE_API_KEY or TAVILY_API_KEY "
            "(both have free tiers) to enable search.\nThere is no keyless "
            "search that does not involve defeating bot detection, and this "
            "project does not do that.")
