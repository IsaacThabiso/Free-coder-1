"""Regression tests for the agent harness.

Every case here corresponds to something that actually went wrong while running
this harness on a real project. Each safeguard was added reactively, after a
failure, and until now nothing stopped them regressing.

No network, no quota - the agents that need an LLM are not exercised here; the
mechanical checks are, and those are the ones that do the blocking.

    python test_agents.py
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from freerouter.agents import acceptance                      # noqa: E402
from freerouter.agents.base import Budget, BudgetExceeded, parse_json  # noqa: E402
from freerouter.agents.contract import build_contract         # noqa: E402
from freerouter.agents.mocks import find_self_mocks           # noqa: E402
from freerouter.agents.orchestrator import targets_tests      # noqa: E402
from freerouter.agents.tester import (detect_test_command,    # noqa: E402
                                      symbol_definitions)

PASSED = []
FAILED = []


def check(label, cond, extra=""):
    (PASSED if cond else FAILED).append(label)
    print("  %-58s %s %s" % (label, "PASS" if cond else "FAIL", extra))


def git(args, cwd):
    return subprocess.run(["git"] + args, cwd=str(cwd), capture_output=True,
                          text=True, stdin=subprocess.DEVNULL, timeout=60)


def make_repo():
    """A small git repo shaped like the project that exposed these bugs."""
    d = Path(tempfile.mkdtemp())
    git(["init", "-q"], d)
    git(["config", "user.email", "t@local"], d)
    git(["config", "user.name", "T"], d)
    (d / "engine.py").write_text(
        "from dataclasses import dataclass\n\n\n"
        "@dataclass\nclass Player:\n"
        "    name: str\n    three_dart_average: float\n    checkout_percent: float\n\n\n"
        "MIN_EDGE = 2.0\n\n\n"
        "def edge_percent(model_prob, odds):\n"
        "    return round((model_prob - 1.0 / odds) * 100, 1)\n",
        encoding="utf-8")
    (d / "tests").mkdir()
    git(["add", "-A"], d)
    git(["commit", "-qm", "init"], d)
    return d


def commit(repo, path, text, msg):
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).write_text(text, encoding="utf-8")
    git(["add", "-A"], repo)
    git(["commit", "-qm", msg], repo)
    return git(["rev-parse", "HEAD"], repo).stdout.strip()


def main():
    print("\nAgent harness regression suite")
    print("=" * 74)

    # ------------------------------------------------------------- contract
    print("\n[contract] spec drift - a nine-field dataclass got a four-arg call")
    repo = make_repo()
    c = build_contract(repo)
    check("dataclass fields appear in declaration order",
          "Player(name, three_dart_average, checkout_percent)" in c)
    check("module-level constants are included (MIN_EDGE 2.0 vs 0.02)",
          "MIN_EDGE = 2.0" in c)
    check("function signatures are included",
          "edge_percent(model_prob, odds)" in c)
    check("test files are excluded from the contract",
          "test_" not in c)

    # ----------------------------------------------------------- self-mocks
    print("\n[mocks] a green suite over mocked-out code")
    commit(repo, "tests/test_bad.py",
           "from unittest.mock import patch\n\n"
           "def test_thing():\n"
           "    with patch('engine.edge_percent', return_value=9.9):\n"
           "        assert True\n", "bad test")
    found = find_self_mocks(repo)
    check("patching this project's own module is flagged",
          any("engine.edge_percent" in f[2] for f in found), "(%d found)" % len(found))

    commit(repo, "tests/test_ok.py",
           "from unittest.mock import patch\n\n"
           "def test_network():\n"
           "    with patch('requests.get'):\n"
           "        assert True\n", "legit mock")
    ok_hits = [f for f in find_self_mocks(repo) if "test_ok" in f[0]]
    check("patching a third-party module is NOT flagged", not ok_hits)

    commit(repo, "tests/test_allowed.py",
           "from unittest.mock import patch\n\n"
           "def test_thing():\n"
           "    with patch('engine.edge_percent'):  # freecoder: allow-mock\n"
           "        assert True\n", "opt-out")
    allowed = [f for f in find_self_mocks(repo) if "test_allowed" in f[0]]
    check("the allow-mock marker suppresses the finding", not allowed)

    # ---------------------------------------------------------- acceptance
    print("\n[acceptance] fragment commits counted as success")
    base = git(["rev-parse", "HEAD"], repo).stdout.strip()
    frag = commit(repo, "engine.py",
                  "import math\n" + (repo / "engine.py").read_text(encoding="utf-8"),
                  "add import")
    st = {"title": "implement the constructor", "detail": "populate every field"}
    accepted, why = acceptance.check(repo, st, base, frag, run_verify=False)
    check("an import-only diff is rejected", not accepted, "(%s)" % why[:40])

    base2 = git(["rev-parse", "HEAD"], repo).stdout.strip()
    real = commit(repo, "engine.py",
                  (repo / "engine.py").read_text(encoding="utf-8") +
                  "\n\ndef kelly_fraction(p, odds, cap=0.05):\n"
                  "    b = odds - 1.0\n"
                  "    if b <= 0:\n        return 0.0\n"
                  "    f = (p * b - (1.0 - p)) / b\n"
                  "    return max(0.0, min(f * 0.25, cap))\n", "real work")
    accepted, why = acceptance.check(repo, st, base2, real, run_verify=False)
    check("a substantive diff is accepted", accepted, "(%s)" % why[:40])

    accepted, why = acceptance.check(repo, st, real, real, run_verify=False)
    check("no commit at all is rejected", not accepted)

    # --------------------------------------------------------------- guard
    print("\n[guard] 'the test is wrong' halt, and when to suspend it")
    check("armed for a source subtask",
          not targets_tests({"files": ["engine.py"], "title": "add median",
                             "detail": "implement median"}))
    check("suspended when the subtask targets a test file",
          targets_tests({"files": ["tests/test_x.py"], "title": "x", "detail": ""}))
    check("suspended when the wording asks to fix a test",
          targets_tests({"files": [], "title": "Fix the test file", "detail": ""}))

    # ------------------------------------------------------------ evidence
    print("\n[evidence] diagnosis blamed correct code when shown only a traceback")
    out = ("TypeError: Player.__init__() got an unexpected keyword argument 'throw'")
    defs = symbol_definitions(repo, out)
    check("the definition of a symbol named in the error is located",
          "class Player" in defs, "(%d chars)" % len(defs))

    # -------------------------------------------------------------- budget
    print("\n[budget] a run that silently spends 200 turns")
    b = Budget(3)
    try:
        for _ in range(10):
            b.spend("coder")
        check("budget guard trips at the limit", False, "(never raised)")
    except BudgetExceeded:
        check("budget guard trips at the limit", True, "(used %d/3)" % b.used)

    # ---------------------------------------------------------- json parse
    print("\n[parsing] free models wrap JSON in prose and fences")
    check("fenced JSON parses", parse_json('```json\n[{"a":1}]\n```') == [{"a": 1}])
    check("JSON with surrounding prose parses",
          parse_json('Sure! [{"a":2}] done') == [{"a": 2}])

    # ------------------------------------------------------ test detection
    print("\n[tests] verifier must never report a green it did not earn")
    check("a repo with tests yields a command", bool(detect_test_command(repo)))
    empty = Path(tempfile.mkdtemp())
    check("a repo with no tests yields None", detect_test_command(empty) is None)

    # -------------------------------------------------------------- control
    print("\n[control] a 20-hour run needs a stop that is not 'kill the window'")
    from freerouter import control
    control.clear_controls(repo)
    check("nothing requested by default",
          not control.stop_requested(repo) and not control.paused(repo))
    control.request_pause(repo)
    check("pause is visible across processes (a file, not a signal)",
          control.paused(repo))
    control.request_stop(repo)
    check("stop is visible", control.stop_requested(repo))
    control.clear_controls(repo)
    check("resume clears both",
          not control.stop_requested(repo) and not control.paused(repo))

    control.write_status(repo, state="running", goal_n=2)
    st = control.read_status(repo)
    check("status is readable while a run is in flight",
          st and st.get("state") == "running" and "updated" in st)

    # KeepAwake must release even when the body raises - leaving it set would
    # keep the machine awake indefinitely.
    ka = control.KeepAwake(True)
    try:
        with ka:
            raise RuntimeError("boom")
    except RuntimeError:
        pass
    check("KeepAwake releases after an exception", not ka.active)

    # ------------------------------------------------------------- autopilot
    print("\n[autopilot] resume must not redo finished work")
    from freerouter import autopilot
    autopilot.record(repo, {"event": "goal", "goal": "already done", "ok": True})
    autopilot.record(repo, {"event": "goal", "goal": "failed one", "ok": False})
    done = autopilot.completed_goals(repo)
    check("a succeeded goal is remembered", "already done" in done)
    check("a failed goal is NOT skipped on resume", "failed one" not in done)

    # ------------------------------------------------------------- research
    print("\n[research] fetch without a key; never scrape for search")
    from freerouter import research
    txt = research.readable("<html><head><style>x{}</style></head>"
                            "<body><p>Hello</p><script>bad()</script></body></html>")
    check("markup is stripped to readable text", "Hello" in txt and "bad()" not in txt)

    saved = {k: os.environ.pop(k, None) for k in ("BRAVE_API_KEY", "TAVILY_API_KEY")}
    try:
        check("search returns nothing without a key", research.search("anything") == [])
        check("and explains why rather than scraping",
              "bot detection" in research.why_no_search())
    finally:
        for k, v in saved.items():
            if v:
                os.environ[k] = v

    # ------------------------------------------------------ vacuous tests
    NL = chr(10)
    print(NL + "[asserts] deleting the assertion is the cheapest way to pass")
    from freerouter.agents.mocks import find_vacuous_tests
    commit(repo, "tests/test_empty.py",
           NL.join(["def test_nothing():",
                    "    x = 1 + 1",
                    "    # assertion removed", ""]), "vacuous test")
    v = find_vacuous_tests(repo)
    check("a test that asserts nothing is flagged",
          any("test_nothing" in f[2] for f in v), "(%d found)" % len(v))

    commit(repo, "tests/test_real.py",
           NL.join(["def test_something():",
                    "    assert 1 + 1 == 2", ""]), "real test")
    check("a test with a bare assert is NOT flagged",
          not any("test_something" in f[2] for f in find_vacuous_tests(repo)))

    commit(repo, "tests/test_raises.py",
           NL.join(["import pytest", "", "",
                    "def test_boom():",
                    "    with pytest.raises(ValueError):",
                    "        int('x')", ""]), "raises test")
    check("pytest.raises counts as an assertion",
          not any("test_boom" in f[2] for f in find_vacuous_tests(repo)))

    # ----------------------------------------------------------------- ideas
    print("\n[ideas] proposes work, never performs it")
    from freerouter import ideas as ideas_mod
    src = Path(ideas_mod.__file__).read_text(encoding="utf-8")
    check("the ideas module never commits, adds or pushes",
          not re.search(r'"(commit|add|push)"|git\(\[', src))
    check("proposals are written where autopilot can read them",
          ideas_mod.ideas_path(repo).name == "ideas.txt")

    # ------------------------------------------------------------- archives
    print(NL + "[archives] a .zip read as text is just compressed noise")
    import io
    import zipfile
    from freerouter.webapi import extract_archive, looks_binary, _hidden

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("proj/app.py", "def main():" + NL + "    return 1" + NL)
        z.writestr("proj/README.md", "# Docs" + NL)
        z.writestr("proj/node_modules/left-pad/index.js", "module.exports = 1")
        z.writestr("proj/__pycache__/app.cpython-312.pyc", "x" * 50)
        z.writestr("proj/logo.png", bytes([137, 80, 78, 71, 13, 10, 26, 10, 0, 0, 0]))
        z.writestr("proj/huge.log", "L" * 300_000)
        z.writestr("proj/.aider.chat.history.md", "chat noise" * 5000)
        z.writestr("proj/.gitignore", "*.pyc" + NL)
        z.writestr("proj/.github/workflows/ci.yml", "on: push" + NL)
    got = extract_archive(buf.getvalue())
    names = [f["name"] for f in got["files"]]
    reasons = dict(got["skipped"])

    check("source files are extracted from the archive",
          "proj/app.py" in names and "proj/README.md" in names)
    check("node_modules and __pycache__ are dropped silently",
          not [n for n in names + list(reasons)
               if "node_modules" in n or "__pycache__" in n])
    check("a binary member is skipped with a reason",
          reasons.get("proj/logo.png") == "binary")
    check("an oversized member is skipped, and says how big",
          "too large" in reasons.get("proj/huge.log", ""))
    check("an AI tool's own chat history is not fed back to the model",
          "proj/.aider.chat.history.md" not in names)
    check("but .gitignore and .github workflows are kept",
          "proj/.gitignore" in names and "proj/.github/workflows/ci.yml" in names)
    err = extract_archive(b"not an archive at all")["error"]
    check("a corrupt archive reports an error, and names what is supported",
          "not a recognised archive" in err and "tar.gz" in err, "(%s)" % err[:46])

    check("a NUL byte means binary", looks_binary(bytes([77, 90, 0, 144])))
    check("plain source does not",
          not looks_binary(("def f():" + NL + "    pass").encode()))
    check("hidden state is filtered, hidden config is not",
          _hidden(".claude/settings.json") and not _hidden(".env"))

    # ------------------------------------------------------------ tarballs
    print(NL + "[tar] the same rules must hold for the tar family")
    import tarfile
    from freerouter.webapi import sniff

    def make_tar(mode, entries):
        b = io.BytesIO()
        with tarfile.open(fileobj=b, mode=mode) as t:
            for nm, payload in entries:
                ti = tarfile.TarInfo(nm)
                ti.size = len(payload)
                t.addfile(ti, io.BytesIO(payload))
        return b.getvalue()

    src = ("def go():" + NL + "    return 42" + NL).encode()
    entries = [("proj/util.py", src),
               ("proj/node_modules/x/i.js", b"1"),
               ("proj/.aider.chat.history.md", b"noise" * 400),
               ("proj/icon.png", bytes([137, 80, 78, 71, 0, 0, 0, 13]) * 8)]

    for mode, label in (("w", "tar"), ("w:gz", "tar.gz"),
                        ("w:bz2", "tar.bz2"), ("w:xz", "tar.xz")):
        got = extract_archive(make_tar(mode, entries))
        names = [f["name"] for f in got["files"]]
        check("a %s unpacks, and filters like a zip" % label,
              names == ["proj/util.py"] and not got["error"],
              "(%s)" % (names or got["error"]))

    check("a tarball is recognised by magic number, not by name",
          sniff(make_tar("w", entries)) == "tar")

    # A lone .gz holding one file is not a tarball, but arrives looking like one.
    import gzip
    lone = gzip.compress(("print('hi')" + NL).encode())
    got = extract_archive(lone, "script.py.gz")
    check("a lone .gz is decompressed and named from the upload",
          [f["name"] for f in got["files"]] == ["script.py"], "(%s)" % got["error"])

    # ----------------------------------------------------- hostile archives
    print(NL + "[tar] an archive is untrusted input")
    bomb = gzip.compress(b"A" * 5_000_000)      # 4 KB on the wire, 5 MB expanded
    got = extract_archive(bomb, "bomb.gz")
    check("a decompression bomb is capped, not expanded",
          not got["files"] and any("too large" in r for _, r in got["skipped"]),
          "(%d file(s), skipped %s)" % (len(got["files"]), got["skipped"]))

    esc = make_tar("w", [("../../etc/passwd", b"root:x:0:0"), ("ok.py", src)])
    got = extract_archive(esc)
    check("a member escaping the archive is refused, not extracted",
          [f["name"] for f in got["files"]] == ["ok.py"]
          and any("escapes" in r for _, r in got["skipped"]))

    link = io.BytesIO()
    with tarfile.open(fileobj=link, mode="w") as t:
        ti = tarfile.TarInfo("evil")
        ti.type, ti.linkname = tarfile.SYMTYPE, "/etc/shadow"
        t.addfile(ti)
        ti2 = tarfile.TarInfo("real.py")
        ti2.size = len(src)
        t.addfile(ti2, io.BytesIO(src))
    got = extract_archive(link.getvalue())
    check("a symlink member is ignored; only regular files are read",
          [f["name"] for f in got["files"]] == ["real.py"])

    for kind, magic in (("7z", bytes([55, 122, 188, 175, 39, 28])),
                        ("rar", b"Rar!" + bytes([26, 7, 0]))):
        got = extract_archive(magic + b"payload")
        check("a %s says to re-save it, not 'unrecognised'" % kind,
              "Re-save" in got["error"], "(%s)" % got["error"][:44])

    # ----------------------------------------------------------- documents
    print(NL + "[documents] .docx is a zip; refusing it was never a real limit")

    def office(parts):
        b = io.BytesIO()
        with zipfile.ZipFile(b, "w") as z:
            for nm, body in parts.items():
                z.writestr(nm, body)
        return b.getvalue()

    docx = office({
        "[Content_Types].xml": "<Types/>",
        "word/document.xml":
            '<w:document xmlns:w="x"><w:body>'
            '<w:p><w:r><w:t>Project brief</w:t></w:r></w:p>'
            '<w:p><w:r><w:t>Cache with </w:t></w:r>'
            '<w:r><w:t>TTL &amp; limits.</w:t></w:r></w:p>'
            '</w:body></w:document>'})
    got = extract_archive(docx, "brief.docx")
    text = got["files"][0]["text"] if got["files"] else ""
    check("a .docx is read, and runs of formatting are joined",
          "Cache with TTL & limits." in text, "(%s)" % repr(text)[:46])
    check("paragraphs become lines, not one run-on blob",
          text.startswith("Project brief" + NL))
    check("it is reported as a document, so it keeps its own name",
          got.get("kind") == "document")

    xlsx = office({
        "[Content_Types].xml": "<Types/>", "xl/workbook.xml": "<workbook/>",
        "xl/sharedStrings.xml": '<sst><si><t>Name</t></si><si><t>Ada</t></si></sst>',
        "xl/worksheets/sheet1.xml":
            '<worksheet><sheetData><row><c t="s"><v>0</v></c></row>'
            '<row><c t="s"><v>1</v></c><c><v>97.5</v></c></row>'
            '</sheetData></worksheet>'})
    got = extract_archive(xlsx, "scores.xlsx")
    check("an .xlsx resolves shared strings against their cells",
          "Ada" + chr(9) + "97.5" in got["files"][0]["text"])

    pptx = office({
        "[Content_Types].xml": "<Types/>", "ppt/presentation.xml": "<p/>",
        "ppt/slides/slide2.xml": '<p><a:p><a:t>Second</a:t></a:p></p>',
        "ppt/slides/slide1.xml": '<p><a:p><a:t>First</a:t></a:p></p>'})
    got = extract_archive(pptx, "deck.pptx")
    t = got["files"][0]["text"]
    check("a .pptx keeps slides in order, not zip order",
          t.index("First") < t.index("Second"))

    # Not "empty" - that name already holds a temp directory the cleanup
    # loop deletes, and bytes are not a path.
    pictures_only = office({"[Content_Types].xml": "<T/>",
                            "word/document.xml": "<w:document><w:body/></w:document>"})
    check("a picture-only .docx says so rather than attaching nothing",
          "no text" in extract_archive(pictures_only, "scan.docx")["error"])

    plain = office({"proj/a.py": "x = 1"})
    got = extract_archive(plain, "proj.zip")
    check("an ordinary zip is still an archive, not a document",
          got.get("kind") != "document" and got["files"][0]["name"] == "proj/a.py")

    check("a PDF with no readable text is refused, not guessed at",
          "could not be read" in extract_archive(b"%PDF-1.4 no streams here",
                                                 "scan.pdf")["error"])

    # A refusal path that always refuses would pass the test above, so read a
    # real one: Flate-compressed stream, Tj and TJ operators, escaped parens.
    import zlib
    body = NL.join([
        "BT /F1 12 Tf 72 720 Td (Quarterly report) Tj ET",
        "BT /F1 12 Tf 72 700 Td [(Kerned) -200 (words) -18 (jo) -18 (ined)] TJ ET",
        "BT /F1 12 Tf 72 680 Td (A " + chr(92) + "(paren" + chr(92) + ") survives) Tj ET",
    ]).encode()
    stream = zlib.compress(body)
    objs = [b"<</Type/Catalog/Pages 2 0 R>>",
            b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
            b"<</Type/Page/Parent 2 0 R/Contents 4 0 R>>",
            b"<</Length %d/Filter/FlateDecode>>stream" % len(stream)
            + NL.encode() + stream + NL.encode() + b"endstream"]
    buf = bytearray(b"%PDF-1.4" + NL.encode())
    for i, o in enumerate(objs, 1):
        buf += (b"%d 0 obj" % i + NL.encode() + o + NL.encode()
                + b"endobj" + NL.encode())
    buf += b"trailer<</Size 5/Root 1 0 R>>" + NL.encode() + b"%%EOF"

    got = extract_archive(bytes(buf), "report.pdf")
    txt = got["files"][0]["text"] if got["files"] else got["error"]
    check("a real PDF's compressed text stream is read",
          "Quarterly report" in txt, "(%s)" % repr(txt[:38]))
    check("a wide kern becomes a space, a narrow one does not",
          "Kerned words" in txt and "joined" in txt)
    check("escaped parentheses survive",
          "A (paren) survives" in txt)

    from freerouter.webapi import _is_readable
    check("prose passes the readability check",
          _is_readable("The quick brown fox jumps over the lazy dog."))
    check("undecoded font output does not",
          not _is_readable(chr(1).join(["\uf0a7"] * 40)))

    for d in (repo, empty):
        shutil.rmtree(d, ignore_errors=True)

    print("=" * 74)
    print("%d passed, %d failed" % (len(PASSED), len(FAILED)))
    if FAILED:
        for f in FAILED:
            print("   FAILED: %s" % f)
    return 1 if FAILED else 0


if __name__ == "__main__":
    raise SystemExit(main())
