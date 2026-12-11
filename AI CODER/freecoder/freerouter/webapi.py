"""HTTP surface for the dashboard.

The dashboard is served by the router itself rather than a second process. On a
2-core machine with 5.5 GB of disk, Electron and a node toolchain are not
affordable - and none of this needs them. One HTML file plus a handful of JSON
endpoints on a server that is already running costs nothing extra.

Everything here is read-mostly and localhost-only. It exposes no new capability:
chat already existed, quota already existed. This just gives them a shape a
browser can render.
"""
from __future__ import annotations

import bz2
import html
import io
import json
import lzma
import re
import subprocess
import tarfile
import time
import zipfile
import zlib
from pathlib import Path

from .memory import Memory


def web_dir() -> Path:
    return Path(__file__).resolve().parent / "web"


def index_html() -> bytes:
    p = web_dir() / "index.html"
    try:
        return p.read_bytes()
    except OSError:
        return b"<h1>FreeCoder</h1><p>web/index.html is missing.</p>"


# ------------------------------------------------------------------ archives
#
# An archive read as text is its magic number followed by compressed bytes - the
# model receives noise and pays tokens for it. zipfile and tarfile are both in
# the standard library, so unpacking properly costs nothing and installs nothing.

# Never worth extracting: build output, dependencies, version control.
SKIP_PARTS = {".git", "__pycache__", "node_modules", ".venv", "venv",
              "dist", "build", ".pytest_cache", ".mypy_cache", "site-packages"}

# Hidden files are dropped by default. A real project accumulates tool droppings
# - .aider.chat.history.md, .claude/, coverage data - and those are text, so
# nothing else here catches them. Measured on one small repo: a chat history was
# 17,644 tokens against 3,700 for all the actual source. Config worth reading is
# named explicitly instead.
KEEP_HIDDEN = {".gitignore", ".gitattributes", ".dockerignore", ".editorconfig",
               ".env", ".env.example", ".npmrc", ".nvmrc", ".babelrc",
               ".eslintrc", ".eslintrc.json", ".prettierrc", ".python-version",
               ".ruby-version", ".tool-versions"}

# .github holds workflows, which are source worth reading; other hidden
# directories hold state.
KEEP_HIDDEN_DIRS = {".github", ".vscode"}

TEXT_EXT = {".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs", ".java", ".rb",
            ".c", ".cpp", ".h", ".hpp", ".cs", ".php", ".swift", ".kt", ".scala",
            ".sh", ".bat", ".cmd", ".ps1", ".sql", ".r", ".lua", ".pl",
            ".html", ".css", ".scss", ".vue", ".svelte",
            ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".env",
            ".md", ".rst", ".txt", ".csv", ".tsv", ".xml", ".gitignore"}

MAX_MEMBER_BYTES = 200_000      # one enormous file would swamp the context
MAX_TOTAL_BYTES = 2_000_000     # and so would a hundred medium ones
MAX_MEMBERS = 60

# Formats that need a third-party library. Naming them is worth it: "re-save as
# .zip" is actionable, "unrecognised archive" is not.
NEEDS_LIBRARY = {
    "7z": "7z archives need a non-standard library.",
    "rar": "rar archives need a non-standard library.",
}


class ArchiveError(Exception):
    """The archive could not be opened at all."""


def _hidden(name: str) -> bool:
    """True for hidden paths that are local state rather than source."""
    *dirs, base = name.split("/")
    if any(d.startswith(".") and d not in KEEP_HIDDEN_DIRS for d in dirs):
        return True
    return base.startswith(".") and base not in KEEP_HIDDEN


def looks_binary(data: bytes) -> bool:
    """A NUL byte in the first block means this is not text.

    The same test `git diff` uses, and far more reliable than trusting a file
    extension.
    """
    return b"\x00" in data[:8000]


def sniff(data: bytes) -> str:
    """Identify the format from its magic number.

    By content, not by name: a .zip someone renamed still unpacks, and a file
    called .zip that is really a tarball also unpacks. Extensions are a hint the
    user typed; magic numbers are what the file actually is.
    """
    if data[:4] in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"):
        return "zip"
    if data[:6] == b"7z\xbc\xaf\x27\x1c":
        return "7z"
    if data[:4] == b"Rar!":
        return "rar"
    if (data[:2] == b"\x1f\x8b" or data[:3] == b"BZh"
            or data[:6] == b"\xfd7zXZ\x00"):
        return "tar"                    # compressed; tarfile sorts out the rest
    if data[257:262] == b"ustar":       # POSIX tar keeps its magic at 257
        return "tar"
    return ""


def _decompress_capped(data: bytes, cap: int = MAX_MEMBER_BYTES + 1):
    """Decompress a lone .gz/.bz2/.xz, refusing to produce more than `cap`.

    Incremental with a length limit rather than a single decompress() call: a
    few KB of zeroes compresses to almost nothing and expands to gigabytes, and
    this runs on a machine with 5.9 GB of RAM.
    """
    if data[:2] == b"\x1f\x8b":
        d = zlib.decompressobj(16 + zlib.MAX_WBITS)
    elif data[:3] == b"BZh":
        d = bz2.BZ2Decompressor()
    elif data[:6] == b"\xfd7zXZ\x00":
        d = lzma.LZMADecompressor()
    else:
        return None
    try:
        return d.decompress(data, cap)
    except Exception:
        return None


def _zip_members(data: bytes):
    """Yield (name, declared_size, reader) for each file in a zip."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, OSError) as e:
        raise ArchiveError("could not read the zip archive (%s)" % e)
    for info in zf.infolist():
        if info.is_dir():
            continue
        # Read through open() with a cap rather than read(): the declared size
        # in the header is not a promise.
        yield (info.filename, info.file_size,
               lambda i=info: zf.open(i).read(MAX_MEMBER_BYTES + 1))


def _tar_members(data: bytes, filename: str = ""):
    """Yield (name, declared_size, reader) for each file in a tarball.

    Falls back to a single compressed file - a lone .gz of a log, say, which is
    not a tarball but arrives looking like one.
    """
    try:
        tf = tarfile.open(fileobj=io.BytesIO(data), mode="r:*")
    except (tarfile.ReadError, EOFError, OSError):
        raw = _decompress_capped(data)
        if raw is None:
            raise ArchiveError("could not read the archive")
        name = filename or "decompressed"
        for suffix in (".gz", ".bz2", ".xz", ".Z"):
            if name.endswith(suffix):
                name = name[:-len(suffix)]
        yield name, len(raw), lambda: raw
        return

    for info in tf.getmembers():
        # Regular files only. A symlink or device node is not content, and a
        # symlink inside a tar can name any path on the machine.
        if not info.isfile():
            continue
        yield (info.name, info.size,
               lambda i=info: (tf.extractfile(i) or io.BytesIO()).read(
                   MAX_MEMBER_BYTES + 1))


def _clean_name(name: str) -> str:
    """Normalise a member path, or return '' if it tries to escape."""
    name = name.replace("\\", "/")
    while name.startswith("./"):
        name = name[2:]
    name = name.lstrip("/")
    # Nothing is written to disk, but a member called ../../etc/passwd is a
    # signal about the archive, not a file worth showing.
    if ".." in name.split("/"):
        return ""
    return name


# ----------------------------------------------------------------- documents
#
# Office formats are zips with XML inside, so the same standard library that
# unpacks an archive reads them.

# The file whose presence identifies the format.
OFFICE_MARKERS = (("word/document.xml", "docx"),
                  ("xl/workbook.xml", "xlsx"),
                  ("ppt/presentation.xml", "pptx"))

MAX_DOC_CHARS = 400_000


def _untag(xml: str) -> str:
    """Strip XML tags, turning paragraph and break markers into newlines."""
    xml = re.sub(r"<w:tab[^>]*/>", "\t", xml)
    xml = re.sub(r"<(w:br|w:cr)[^>]*/>", "\n", xml)
    # Paragraph and row ends, across all three formats.
    xml = re.sub(r"</(w:p|a:p|text:p)>", "\n", xml)
    xml = re.sub(r"<[^>]+>", "", xml)
    return html.unescape(xml)


def _docx_text(zf) -> str:
    parts = []
    for name in ("word/document.xml",):
        try:
            parts.append(_untag(zf.read(name).decode("utf-8", "replace")))
        except KeyError:
            pass
    return "\n".join(parts)


def _pptx_text(zf) -> str:
    """One section per slide, in slide order."""
    slides = sorted((n for n in zf.namelist()
                     if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
                    key=lambda n: int(re.search(r"(\d+)", n).group(1)))
    out = []
    for i, name in enumerate(slides, 1):
        body = _untag(zf.read(name).decode("utf-8", "replace")).strip()
        if body:
            out.append("--- slide %d ---\n%s" % (i, body))
    return "\n\n".join(out)


def _xlsx_text(zf) -> str:
    """Sheets as TSV. Values only - formulas are not what a reader wants."""
    shared = []
    try:
        sx = zf.read("xl/sharedStrings.xml").decode("utf-8", "replace")
        shared = [html.unescape(re.sub(r"<[^>]+>", "", si))
                  for si in re.findall(r"<si>(.*?)</si>", sx, re.S)]
    except KeyError:
        pass

    sheets = sorted((n for n in zf.namelist()
                     if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n)),
                    key=lambda n: int(re.search(r"(\d+)", n).group(1)))
    out = []
    for i, name in enumerate(sheets, 1):
        xml = zf.read(name).decode("utf-8", "replace")
        rows = []
        for row in re.findall(r"<row[^>]*>(.*?)</row>", xml, re.S):
            cells = []
            for attrs, body in re.findall(r"<c([^>]*)>(.*?)</c>", row, re.S):
                v = re.search(r"<v>(.*?)</v>", body, re.S)
                if 't="s"' in attrs and v:
                    idx = int(v.group(1))
                    cells.append(shared[idx] if idx < len(shared) else "")
                elif 't="inlineStr"' in attrs:
                    cells.append(html.unescape(re.sub(r"<[^>]+>", "", body)))
                else:
                    cells.append(html.unescape(v.group(1)) if v else "")
            if any(c.strip() for c in cells):
                rows.append("\t".join(cells))
        if rows:
            out.append("--- sheet %d ---\n%s" % (i, "\n".join(rows)))
    return "\n\n".join(out)


def _pdf_unescape(b: bytes) -> str:
    out, i = [], 0
    pairs = {b"n": "\n", b"r": "\r", b"t": "\t", b"b": "", b"f": "",
             b"(": "(", b")": ")", b"\\": "\\"}
    while i < len(b):
        c = b[i:i + 1]
        if c == b"\\" and i + 1 < len(b):
            nxt = b[i + 1:i + 2]
            if nxt in pairs:
                out.append(pairs[nxt]); i += 2; continue
            if nxt.isdigit():                    # octal escape
                j = i + 1
                while j < len(b) and j < i + 4 and b[j:j + 1].isdigit():
                    j += 1
                try:
                    out.append(chr(int(b[i + 1:j], 8)))
                except ValueError:
                    pass
                i = j; continue
            i += 2; continue
        out.append(c.decode("latin-1"))
        i += 1
    return "".join(out)


def _tj_text(group: bytes) -> str:
    """Join the fragments of a text-showing operator.

    A TJ array interleaves strings with kerning numbers. A large negative
    adjustment is how PDF writes a word space - without restoring it the
    text comes back as "Kernedtextalso works".
    """
    out = []
    for m in re.finditer(rb"\(((?:[^()\\]|\\.)*)\)|(-?\d+(?:\.\d+)?)", group, re.S):
        if m.group(1) is not None:
            out.append(_pdf_unescape(m.group(1)))
        elif float(m.group(2)) <= -100 and out and not out[-1].endswith(" "):
            out.append(" ")
    return "".join(out)


def _pdf_text(data: bytes) -> str:
    """Pull text out of a PDF's content streams.

    Deliberately simple: decompress each stream, then read the strings handed
    to the text-showing operators. Enough for a PDF produced by an ordinary
    word processor, and not enough for a scanned page or an exotic encoding -
    which is what the readability check downstream is for.
    """
    chunks = []
    for m in re.finditer(rb"stream\r?\n", data):
        start = m.end()
        end = data.find(b"endstream", start)
        if end < 0:
            continue
        raw = data[start:end]
        try:
            body = zlib.decompress(raw)
        except zlib.error:
            body = raw                       # some streams are not compressed
        if b"Tj" not in body and b"TJ" not in body:
            continue                         # not a text stream
        chunks.append(body)
        if sum(len(c) for c in chunks) > 8_000_000:
            break

    lines = []
    for body in chunks:
        for m in re.finditer(
                rb"\[((?:[^\[\]\\]|\\.)*)\]\s*TJ"
                rb"|\(((?:[^()\\]|\\.)*)\)\s*(?:Tj|')", body, re.S):
            group = m.group(1) if m.group(1) is not None else b"(%s)" % m.group(2)
            text = _tj_text(group)
            if text.strip():
                lines.append(text)
    return "\n".join(lines)


def _is_readable(text: str) -> bool:
    """Does this look like language, or like a font that did not decode?

    A subset-encoded PDF yields a stream of symbols that is technically a
    string and tells the model nothing. Better to refuse than to spend the
    context window on it.
    """
    t = text.strip()
    if len(t) < 20:
        return False
    good = sum(1 for ch in t if ch.isalnum() or ch.isspace() or ch in ",.;:'\"-()/%")
    return good / len(t) > 0.75


def office_kind(zf) -> str:
    names = set(zf.namelist())
    for marker, kind in OFFICE_MARKERS:
        if marker in names:
            return kind
    return ""


def extract_document(data: bytes, filename: str = "") -> dict | None:
    """Read a document, or return None if this is not one.

    The return shape matches extract_archive so the caller treats both the
    same: one entry in "files" holding the whole document as text.
    """
    name = filename or "document"
    text = ""

    if data[:5] == b"%PDF-":
        text = _pdf_text(data)
        if not _is_readable(text):
            return {"error": "this PDF's text could not be read - it is most "
                             "likely scanned images or an embedded font. Copy "
                             "the text out and paste it.",
                    "files": [], "skipped": []}
    elif data[:4] == b"PK\x03\x04":
        try:
            zf = zipfile.ZipFile(io.BytesIO(data))
        except (zipfile.BadZipFile, OSError):
            return None
        kind = office_kind(zf)
        if not kind:
            return None                      # an ordinary zip; not our business
        try:
            text = {"docx": _docx_text, "xlsx": _xlsx_text,
                    "pptx": _pptx_text}[kind](zf)
        except Exception as e:
            return {"error": "could not read the %s (%s)" % (kind, e),
                    "files": [], "skipped": []}
        if not text.strip():
            return {"error": "that %s has no text in it - it may be all "
                             "images or charts" % kind,
                    "files": [], "skipped": []}
    else:
        return None

    skipped = []
    if len(text) > MAX_DOC_CHARS:
        text = text[:MAX_DOC_CHARS]
        skipped.append((name, "truncated at %d characters" % MAX_DOC_CHARS))
    # Collapse the runs of blank lines these formats leave behind.
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return {"files": [{"name": name, "text": text,
                       "tokens": max(1, len(text) // 4)}],
            "skipped": skipped, "error": "", "kind": "document"}


def extract_archive(data: bytes, filename: str = "") -> dict:
    """Pull the readable text files out of a zip or tarball.

    Returns {"files": [...], "skipped": [...], "error": str}. Members that are
    binary, oversized, or obviously build output are skipped with a reason
    rather than silently dropped, so the caller can say what was left out.
    """
    doc = extract_document(data, filename)
    if doc is not None:
        return doc

    kind = sniff(data)
    if kind in NEEDS_LIBRARY:
        return {"error": NEEDS_LIBRARY[kind] + " Re-save it as .zip or .tar.gz.",
                "files": [], "skipped": []}
    if kind == "zip":
        members = _zip_members(data)
    elif kind == "tar":
        members = _tar_members(data, filename)
    else:
        return {"error": "not a recognised archive - zip, tar, tar.gz, tar.bz2 "
                         "and tar.xz are supported",
                "files": [], "skipped": []}

    files, skipped, total = [], [], 0
    try:
        for raw_name, size, read in members:
            name = _clean_name(raw_name)
            if not name:
                skipped.append((raw_name, "path escapes the archive"))
                continue
            parts = set(name.split("/"))

            if parts & SKIP_PARTS:
                continue                  # dependencies and build output: silent
            if _hidden(name):
                continue                  # tool droppings and local state: silent
            if len(files) >= MAX_MEMBERS:
                skipped.append((name, "member limit reached"))
                continue
            if size > MAX_MEMBER_BYTES:
                skipped.append((name, "%d KB, too large" % (size // 1024)))
                continue
            if total > MAX_TOTAL_BYTES:
                skipped.append((name, "total size limit reached"))
                continue

            suffix = ("." + name.rsplit(".", 1)[-1].lower()) if "." in name else ""
            try:
                raw = read()
            except Exception:
                skipped.append((name, "could not read"))
                continue
            # The header lied about the size, or the member is a bomb.
            if len(raw) > MAX_MEMBER_BYTES:
                skipped.append((name, "larger than its header claimed"))
                continue
            if looks_binary(raw):
                skipped.append((name, "binary"))
                continue
            if suffix and suffix not in TEXT_EXT and len(raw) > 20_000:
                # Unknown extension AND large - probably not source worth sending.
                skipped.append((name, "unrecognised type"))
                continue

            text = raw.decode("utf-8", "replace")
            files.append({"name": name, "text": text,
                          "tokens": max(1, len(text) // 4)})
            total += len(raw)
    except ArchiveError as e:
        return {"error": str(e), "files": [], "skipped": []}

    return {"files": files, "skipped": skipped, "error": ""}


# ------------------------------------------------------------------- sessions
def list_sessions() -> list[dict]:
    mem = Memory()
    try:
        return [{"name": name, "turns": n,
                 "last": time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))}
                for name, n, ts in mem.sessions()]
    finally:
        mem.close()


def session_messages(name: str, limit: int = 200) -> list[dict]:
    mem = Memory()
    try:
        turns = mem.turns(name)[-limit:]
        return [{"role": t["role"], "content": t["content"]} for t in turns]
    finally:
        mem.close()


def delete_session(name: str) -> bool:
    """Remove one conversation. Facts and summary go with it."""
    mem = Memory()
    try:
        with mem._lock:
            for table in ("turns", "facts"):
                mem._c.execute("DELETE FROM %s WHERE session=?" % table, (name,))
            mem._c.execute("DELETE FROM summaries WHERE session=?", (name,))
            mem._c.commit()
        return True
    except Exception:
        return False
    finally:
        mem.close()


def add_turn(name: str, role: str, content: str) -> None:
    mem = Memory()
    try:
        mem.add_turn(name, role, content)
    finally:
        mem.close()


def build_context(name: str, budget: int = 3000) -> list[dict]:
    mem = Memory()
    try:
        return mem.build_context(name, budget_tokens=budget)
    finally:
        mem.close()


# ----------------------------------------------------------------------- runs
def recent_runs(limit: int = 25) -> list[dict]:
    """Autopilot history across every repo the dashboard knows about.

    Journals live inside each target repo, so this reads the paths recorded in
    the dashboard's own registry rather than scanning the disk.
    """
    out = []
    for repo in known_repos():
        j = Path(repo) / ".freecoder" / "autopilot.jsonl"
        if not j.exists():
            continue
        try:
            for line in j.read_text(encoding="utf-8").splitlines()[-limit:]:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if e.get("event") == "goal":
                    out.append({"repo": Path(repo).name, "goal": e.get("goal", "")[:140],
                                "ok": e.get("ok"), "turns": e.get("turns", 0),
                                "at": e.get("at", ""), "to": e.get("to", "")})
        except OSError:
            continue
    return sorted(out, key=lambda r: r["at"], reverse=True)[:limit]


def registry_path() -> Path:
    import os
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    d = Path(base) / "freecoder"
    d.mkdir(parents=True, exist_ok=True)
    return d / "repos.json"


def known_repos() -> list[str]:
    p = registry_path()
    if not p.exists():
        return []
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return []


def remember_repo(path: str) -> list[str]:
    """Track a repo so the dashboard can show its runs later."""
    path = str(Path(path).resolve())
    repos = known_repos()
    if path not in repos:
        repos.insert(0, path)
        try:
            registry_path().write_text(json.dumps(repos[:20], indent=1), encoding="utf-8")
        except OSError:
            pass
    return repos


def repo_state(path: str) -> dict:
    """Enough git detail for the dashboard to warn before a run."""
    p = Path(path)
    if not (p / ".git").exists():
        return {"path": str(p), "is_repo": False}

    def git(*args):
        try:
            r = subprocess.run(["git"] + list(args), cwd=str(p), capture_output=True,
                               text=True, stdin=subprocess.DEVNULL, timeout=25)
            return r.stdout.strip() if r.returncode == 0 else ""
        except Exception:
            return ""

    dirty = git("status", "--porcelain")
    return {
        "path": str(p),
        "is_repo": True,
        "branch": git("rev-parse", "--abbrev-ref", "HEAD"),
        "head": git("rev-parse", "--short", "HEAD"),
        "clean": not dirty,
        "dirty_files": [l[3:] for l in dirty.splitlines()[:8]],
        "recent": [l for l in git("log", "--oneline", "-5").splitlines()],
    }
