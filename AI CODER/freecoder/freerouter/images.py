"""Free image generation.

Pollinations serves images over a plain GET with no API key and no account, which
is why it is the default here - it is the only image route in this stack that is
genuinely unlimited and genuinely free. Measured: 512x512 JPEG in ~6s.

No key means no per-user quota, so there is nothing to meter. It also means no
uptime guarantee: if it goes down, image generation goes down. That is the trade.
"""
from __future__ import annotations

import ssl
import time
import urllib.parse
import urllib.request
from pathlib import Path

_SSL = ssl.create_default_context()
USER_AGENT = "FreeCoder/1.0 (+https://localhost) python-urllib"

BASE = "https://image.pollinations.ai/prompt/"

# Models Pollinations exposes. `flux` is the general-purpose default.
MODELS = ("flux", "turbo")


def generate(prompt: str, out: str | Path | None = None, width: int = 1024,
             height: int = 1024, model: str = "flux", seed: int | None = None,
             nologo: bool = True, timeout: int = 180) -> Path:
    """Generate one image and write it to disk. Returns the path.

    `seed` makes a prompt reproducible - the same seed and prompt give the same
    image, which matters when you are iterating on wording rather than luck.
    """
    params = {"width": width, "height": height, "model": model}
    if nologo:
        params["nologo"] = "true"
    if seed is not None:
        params["seed"] = seed

    url = BASE + urllib.parse.quote(prompt, safe="") + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url)
    req.add_header("User-Agent", USER_AGENT)

    started = time.time()
    with urllib.request.urlopen(req, timeout=timeout, context=_SSL) as r:
        data = r.read()
        ctype = r.headers.get("Content-Type", "")

    if not data:
        raise RuntimeError("image service returned an empty body")
    if not ctype.startswith("image/"):
        raise RuntimeError("expected an image, got %r" % ctype[:60])

    ext = ".png" if data[:4] == b"\x89PNG" else ".jpg"
    if out is None:
        slug = "".join(c if c.isalnum() else "-" for c in prompt.lower())[:40].strip("-")
        out = Path("%s-%d%s" % (slug or "image", int(started), ext))
    out = Path(out)
    if out.suffix == "":
        out = out.with_suffix(ext)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(data)
    return out


def generate_many(prompt: str, count: int = 4, out_dir: str | Path = ".",
                  **kw) -> list[Path]:
    """Several variations of one prompt, seeded so each differs and each repeats."""
    out_dir = Path(out_dir)
    paths = []
    for i in range(count):
        slug = "".join(c if c.isalnum() else "-" for c in prompt.lower())[:32].strip("-")
        paths.append(generate(prompt, out=out_dir / ("%s-%d" % (slug or "image", i + 1)),
                              seed=kw.pop("seed", None) or (1000 + i), **kw))
    return paths
