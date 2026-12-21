"""Command line: `rebind convert book.pdf` and `rebind serve`."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import sys
import tempfile
import time

from rebind import pipeline
from rebind.ai.client import credentials_available, describe_provider
from rebind.env import load_env
from rebind.models import BuildOptions

NO_KEY = "set GEMINI_API_KEY (free at aistudio.google.com) or ANTHROPIC_API_KEY"

STAGE_NAMES = {
    "ingest": "Reading",
    "structure": "Finding chapters",
    "metadata": "Looking up title & cover",
    "build": "Building",
}


class LineProgress:
    """Prints progress on a single, rewritten terminal line (plain lines when not a TTY)."""

    def __init__(self, stream=None):
        self.stream = stream or sys.stderr
        self.tty = hasattr(self.stream, "isatty") and self.stream.isatty()
        self.width = 0
        self.last = ""

    def __call__(self, stage: str, frac: float, msg: str) -> None:
        name = STAGE_NAMES.get(stage, stage)
        pct = f"{int(round(max(0.0, min(1.0, frac)) * 100)):3d}%"
        line = f"  {name:<26} {pct}  {msg}"
        if self.tty:
            cols = shutil.get_terminal_size((100, 20)).columns - 1
            line = line[:cols]
            pad = max(0, self.width - len(line))
            self.stream.write("\r" + line + " " * pad)
            self.width = len(line)
        elif line != self.last:
            self.stream.write(line + "\n")
        self.last = line
        self.stream.flush()

    def done(self) -> None:
        if self.tty and self.width:
            self.stream.write("\r" + " " * self.width + "\r")
            self.stream.flush()
            self.width = 0


def _default_output(input_path: str, meta) -> str:
    from rebind.web.serial import epub_filename

    folder = os.path.dirname(os.path.abspath(input_path))
    out = os.path.join(folder, epub_filename(meta))
    if os.path.abspath(out) == os.path.abspath(input_path):
        out = out[:-5] + " (Rebind).epub"
    return out


def _apply_overrides(analysis, args) -> None:
    meta = analysis.metadata
    update: dict = {}
    if args.title:
        update["title"] = args.title.strip()
    if args.author:
        update["authors"] = [a.strip() for a in args.author if a.strip()]
    if args.cover:
        update["cover_path"] = os.path.abspath(args.cover)
        update["cover_source"] = "user"
    if args.title or args.author:
        update["source"] = "user"
    if update:
        analysis.metadata = meta.model_copy(update=update)


def _summary(analysis, out: str, problems: list[str], elapsed: float, out_stream) -> None:
    m = analysis.metadata
    s = analysis.structure
    w = out_stream.write
    w("\n")
    w(f"  {m.title}" + (f": {m.subtitle}" if m.subtitle else "") + "\n")
    w(f"  by {', '.join(m.authors) or 'unknown author'}\n")
    extra = [x for x in (m.publisher, m.published_date, f"ISBN {m.isbn}" if m.isbn else None) if x]
    if extra:
        w(f"  {' · '.join(extra)}\n")
    w(f"  metadata: {m.source} (confidence {m.confidence:.0%})"
      f"   cover: {m.cover_source or 'none'}\n")
    w(f"\n  {len(s.sections)} sections (found by {s.method}):\n")
    for i, sec in enumerate(s.sections, 1):
        indent = "  " * (max(sec.level, 1) - 1)
        label = f"{sec.label}: " if sec.label and sec.label != sec.title else ""
        w(f"   {i:3d}. {indent}{label}{sec.title}  [{sec.kind}]\n")
    for note in s.notes:
        w(f"  note: {note}\n")
    for warn in analysis.raw.warnings:
        w(f"  warning: {warn}\n")
    w("\n")
    if problems:
        w(f"  {len(problems)} validation issue(s):\n")
        for p in problems[:20]:
            w(f"   - {p}\n")
        if len(problems) > 20:
            w(f"   … and {len(problems) - 20} more\n")
    else:
        w("  Validation: no problems found\n")
    w(f"\n  Saved {out}  ({elapsed:.1f}s)\n")
    w("  Kindle: email it to your @kindle.com address or use the Send to Kindle app.\n"
      "  Apple Books: just open the file.\n")


def cmd_convert(args) -> int:
    src = os.path.abspath(os.path.expanduser(args.input))
    if not os.path.isfile(src):
        print(f"rebind: no such file: {args.input}", file=sys.stderr)
        return 2
    if os.path.splitext(src)[1].lower() not in (".pdf", ".epub"):
        print("rebind: input must be a .pdf or .epub file", file=sys.stderr)
        return 2
    if args.cover and not os.path.isfile(args.cover):
        print(f"rebind: no such cover image: {args.cover}", file=sys.stderr)
        return 2

    use_ai = not args.no_ai
    if use_ai and not credentials_available():
        print(f"AI is off ({NO_KEY}); finding chapters with heuristics.", file=sys.stderr)
    elif use_ai:
        print(f"AI: {describe_provider()}", file=sys.stderr)
    if args.offline:
        print("Offline: skipping the online title/author/cover lookup.", file=sys.stderr)

    progress = LineProgress()
    started = time.monotonic()
    workdir = tempfile.mkdtemp(prefix="rebind-")
    try:
        try:
            analysis = pipeline.analyze(src, workdir, use_ai=use_ai, online=not args.offline,
                                        progress=progress)
        finally:
            progress.done()
        _apply_overrides(analysis, args)

        if args.json_analysis:
            from rebind.web.serial import analysis_to_dict

            with open(args.json_analysis, "w", encoding="utf-8") as fh:
                json.dump(analysis_to_dict(analysis), fh, ensure_ascii=False, indent=2)

        out = os.path.abspath(os.path.expanduser(args.output)) if args.output \
            else _default_output(src, analysis.metadata)
        if os.path.abspath(out) == src:
            print("rebind: refusing to overwrite the input file; pass a different -o",
                  file=sys.stderr)
            return 2
        os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
        options = BuildOptions(theme=args.theme)
        try:
            out, problems = pipeline.build(analysis, out, options, progress=progress)
        finally:
            progress.done()
    except KeyboardInterrupt:
        print("\nrebind: cancelled", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"\nrebind: failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        if args.debug:
            raise
        return 1
    finally:
        if not args.keep_workdir:
            shutil.rmtree(workdir, ignore_errors=True)
        else:
            print(f"  work files kept in {workdir}", file=sys.stderr)

    _summary(analysis, out, problems, time.monotonic() - started, sys.stdout)
    return 0


def _port_problem(host: str, port: int) -> str | None:
    """Why we cannot listen on host:port (e.g. already in use), or None if we can."""
    try:
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        with socket.socket(family, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)  # as uvicorn does
            s.bind((host, port))
    except OSError as exc:
        return exc.strerror or str(exc)
    return None


def cmd_serve(args) -> int:
    import uvicorn

    from rebind.web.app import create_app

    problem = _port_problem(args.host, args.port)
    if problem:
        print(f"rebind: cannot listen on {args.host}:{args.port} ({problem}); "
              f"try another --port", file=sys.stderr)
        return 1
    app = create_app(args.workroot)
    url = f"http://{args.host}:{args.port}"
    print(f"Rebind is running at {url}  (Ctrl+C to stop)")
    if args.open:
        import threading
        import webbrowser

        threading.Timer(1.0, webbrowser.open, args=(url,)).start()
    if credentials_available():
        print(f"AI: {describe_provider()}")
    else:
        print(f"AI is off ({NO_KEY}); chapters will be found with heuristics.")
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rebind",
        description="Turn messy PDFs and EPUBs into clean, properly structured EPUBs.")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")

    conv = sub.add_parser("convert", help="convert a PDF/EPUB into a clean EPUB",
                          description="Read INPUT, find its chapters and official metadata, "
                                      "and write a clean EPUB.")
    conv.add_argument("input", metavar="INPUT", help="a .pdf or .epub file")
    conv.add_argument("-o", "--output", metavar="OUT.epub",
                      help="output path (default: 'Author - Title.epub' next to INPUT)")
    conv.add_argument("--no-ai", action="store_true", help="find chapters with heuristics only")
    conv.add_argument("--offline", action="store_true",
                      help="do not look up title/author/cover online")
    conv.add_argument("--theme", choices=["classic", "modern", "minimal"], default="classic")
    conv.add_argument("--title", help="override the detected title")
    conv.add_argument("--author", action="append", metavar="NAME",
                      help="override the detected author (repeat for several)")
    conv.add_argument("--cover", metavar="IMAGE", help="use this image as the cover")
    conv.add_argument("--json-analysis", metavar="FILE",
                      help="also write the full analysis (structure + metadata) as JSON")
    conv.add_argument("--keep-workdir", action="store_true", help=argparse.SUPPRESS)
    conv.add_argument("--debug", action="store_true", help=argparse.SUPPRESS)
    conv.set_defaults(func=cmd_convert)

    serve = sub.add_parser("serve", help="run the web app")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument("--workroot", default=None,
                       help="where jobs are stored (default: ~/.cache/rebind/jobs)")
    serve.add_argument("--no-open", dest="open", action="store_false",
                       help="don't open the web app in your browser")
    serve.set_defaults(func=cmd_serve)
    return parser


def main(argv: list[str] | None = None) -> int:
    load_env()
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 1
    return args.func(args)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
