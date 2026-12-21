"""CLI tests against a fake pipeline."""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from rebind import cli, pipeline
from rebind.models import Block, BookMetadata, BookStructure, RawBook, Section
from rebind.pipeline import Analysis


def fake_analysis() -> Analysis:
    raw = RawBook(source_format="pdf", source_name="x.pdf",
                  blocks=[Block(id=0, text="Chapter One"), Block(id=1, text="Once upon a time.")])
    structure = BookStructure(
        sections=[Section(kind="chapter", label="Chapter 1", title="Beginnings",
                          start_block=0, end_block=1, heading_blocks=[0])],
        method="heuristic", notes=["Only one chapter found"])
    meta = BookMetadata(title="A Tale", authors=["Jane Doe"], source="openlibrary",
                        confidence=0.82, cover_source="generated")
    return Analysis(raw, structure, meta, [])


@pytest.fixture
def fake(monkeypatch):
    calls = {}

    def analyze(path, workdir, *, use_ai=True, online=True, progress=None):
        calls["analyze"] = dict(path=path, use_ai=use_ai, online=online)
        progress("ingest", 0.5, "Reading")
        progress("structure", 1.0, "Found 1 sections")
        return fake_analysis()

    def build(analysis, out_path, options=None, progress=None):
        calls["build"] = dict(analysis=analysis, out_path=out_path, options=options)
        progress("build", 1.0, "Done")
        with open(out_path, "wb") as fh:
            fh.write(b"PK")
        return out_path, ["minor: something"]

    monkeypatch.setattr(pipeline, "analyze", analyze)
    monkeypatch.setattr(pipeline, "build", build)
    return calls


@pytest.fixture
def book(tmp_path):
    p = tmp_path / "messy.pdf"
    p.write_bytes(b"%PDF-1.4")
    return p


def test_convert_defaults(fake, book, capsys, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert cli.main(["convert", str(book)]) == 0
    out, err = capsys.readouterr()
    expected = book.parent / "Jane Doe - A Tale.epub"
    assert expected.exists()
    assert fake["build"]["out_path"] == str(expected)
    assert fake["analyze"]["use_ai"] is True and fake["analyze"]["online"] is True
    assert "AI is off" in err
    assert "A Tale" in out and "Jane Doe" in out and "openlibrary" in out and "82%" in out
    assert "Chapter 1: Beginnings" in out and "minor: something" in out
    assert str(expected) in out
    assert fake["build"]["options"].theme == "classic"


def test_convert_options(fake, book, tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    cover = tmp_path / "c.jpg"
    cover.write_bytes(b"\xff\xd8\xff")
    out_path = tmp_path / "out" / "book.epub"
    js = tmp_path / "analysis.json"
    rc = cli.main(["convert", str(book), "-o", str(out_path), "--no-ai", "--offline",
                   "--theme", "modern", "--title", "Real Title", "--author", "A. Author",
                   "--author", "B. Author", "--cover", str(cover), "--json-analysis", str(js)])
    assert rc == 0
    assert out_path.exists()
    assert fake["analyze"]["use_ai"] is False and fake["analyze"]["online"] is False
    meta = fake["build"]["analysis"].metadata
    assert meta.title == "Real Title" and meta.authors == ["A. Author", "B. Author"]
    assert meta.cover_path == str(cover) and meta.cover_source == "user"
    assert fake["build"]["options"].theme == "modern"
    data = json.loads(js.read_text())
    assert data["metadata"]["title"] == "Real Title"
    assert data["structure"]["sections"][0]["title"] == "Beginnings"
    assert "AI is off" not in capsys.readouterr().err


def test_convert_errors(fake, tmp_path, capsys, monkeypatch):
    assert cli.main(["convert", str(tmp_path / "missing.pdf")]) == 2
    txt = tmp_path / "a.txt"
    txt.write_text("x")
    assert cli.main(["convert", str(txt)]) == 2

    def boom(*a, **k):
        raise ValueError("bad pdf")

    monkeypatch.setattr(pipeline, "analyze", boom)
    pdf = tmp_path / "a.pdf"
    pdf.write_bytes(b"%PDF")
    assert cli.main(["convert", str(pdf)]) == 1
    assert "bad pdf" in capsys.readouterr().err


def test_convert_never_overwrites_epub_input(fake, tmp_path, monkeypatch):
    src = tmp_path / "Jane Doe - A Tale.epub"
    src.write_bytes(b"PK-original")
    assert cli.main(["convert", str(src)]) == 0
    assert src.read_bytes() == b"PK-original"
    assert (tmp_path / "Jane Doe - A Tale (Rebind).epub").exists()


class _NowTimer:
    """threading.Timer stand-in that runs immediately."""

    def __init__(self, _delay, fn, args=()):
        self.fn, self.args = fn, args

    def start(self):
        self.fn(*self.args)


def test_serve_invokes_uvicorn_and_opens_browser(monkeypatch, tmp_path):
    import threading
    import uvicorn
    import webbrowser

    seen, opened = {}, []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: seen.update(app=app, **kw))
    monkeypatch.setattr(threading, "Timer", _NowTimer)
    monkeypatch.setattr(webbrowser, "open", opened.append)
    assert cli.main(["serve", "--port", "8123", "--workroot", str(tmp_path)]) == 0
    assert seen["port"] == 8123 and seen["host"] == "127.0.0.1"
    assert opened == ["http://127.0.0.1:8123"]


def test_serve_no_open(monkeypatch, tmp_path):
    import uvicorn
    import webbrowser

    opened = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: None)
    monkeypatch.setattr(webbrowser, "open", opened.append)
    assert cli.main(["serve", "--no-open", "--port", "8124", "--workroot", str(tmp_path)]) == 0
    assert opened == []


def test_help_and_module_entry():
    assert cli.main([]) == 1
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, "-m", "rebind", "--help"], capture_output=True, text=True,
                       cwd=root)
    assert r.returncode == 0 and "convert" in r.stdout and "serve" in r.stdout


def test_serve_reports_busy_port(monkeypatch, tmp_path, capsys):
    import socket
    import uvicorn

    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: pytest.fail("should not start"))
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        port = busy.getsockname()[1]
        rc = cli.main(["serve", "--port", str(port), "--workroot", str(tmp_path)])
    out = capsys.readouterr()
    assert rc == 1 and "cannot listen" in out.err and "is running" not in out.out
