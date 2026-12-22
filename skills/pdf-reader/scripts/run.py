"""Bounded local PDF text extractor (pdftotext primary, pure-stdlib FlateDecode fallback)."""
from __future__ import annotations

import argparse
import contextlib
import os
import re
import shutil
import subprocess
import sys
import zlib
from pathlib import Path

_MAX_PDF_BYTES = 25 * 1024 * 1024
_STREAM_RE = re.compile(rb"stream\r?\n(.*?)\r?\nendstream", re.DOTALL)
_TEXT_LIT_RE = re.compile(rb"\((?:\\.|[^\\()])*\)")
_TJ_BLOCK_RE = re.compile(rb"(\((?:\\.|[^\\()])*\)\s*Tj|\[.*?\]\s*TJ)", re.DOTALL)


def _parse_page_range(raw: str) -> tuple[int | None, int | None]:
    clean = raw.strip()
    if not clean:
        return None, None
    if "-" in clean:
        left, _, right = clean.partition("-")
        start = int(left) if left.strip() else 1
        end = int(right) if right.strip() else None
        if start < 1 or (end is not None and end < start):
            raise ValueError(f"Invalid --pages range: {raw!r}")
        return start, end
    page = int(clean)
    if page < 1:
        raise ValueError(f"Invalid --pages value: {raw!r}")
    return page, page


def _unescape_pdf_string(raw: bytes) -> str:
    out = bytearray()
    i = 0
    while i < len(raw):
        b = raw[i]
        if b == 0x5C and i + 1 < len(raw):  # backslash
            nxt = raw[i + 1]
            mapping = {ord("n"): 10, ord("r"): 13, ord("t"): 9, ord("b"): 8, ord("f"): 12}
            if nxt in mapping:
                out.append(mapping[nxt])
                i += 2
                continue
            if nxt in (ord("("), ord(")"), ord("\\")):
                out.append(nxt)
                i += 2
                continue
            if 0x30 <= nxt <= 0x37:  # octal
                oct_digits = raw[i + 1 : i + 4]
                take = 0
                for ch in oct_digits:
                    if 0x30 <= ch <= 0x37:
                        take += 1
                    else:
                        break
                out.append(int(oct_digits[:take], 8) & 0xFF)
                i += 1 + take
                continue
        out.append(b)
        i += 1
    return out.decode("latin-1", errors="replace")


def _extract_stdlib(data: bytes) -> str:
    chunks: list[str] = []
    total_decompressed = 0
    for match in _STREAM_RE.finditer(data):
        stream = match.group(1)
        payload = stream
        with contextlib.suppress(zlib.error):
            remaining = max(1, _MAX_PDF_BYTES - total_decompressed)
            decomp = zlib.decompressobj()
            out = decomp.decompress(stream, remaining + 1)
            if len(out) > remaining or decomp.unconsumed_tail:
                raise ValueError("PDF stream exceeds safe decompression limit")
            total_decompressed += len(out)
            payload = out
        if b"Tj" not in payload and b"TJ" not in payload:
            continue
        lines: list[str] = []
        for blk in _TJ_BLOCK_RE.finditer(payload):
            parts = [_unescape_pdf_string(m.group(0)[1:-1]) for m in _TEXT_LIT_RE.finditer(blk.group(0))]
            joined = "".join(parts).strip()
            if joined:
                lines.append(joined)
        if lines:
            chunks.append("\n".join(lines))
    return "\n\n".join(chunks).strip()


def _extract_pdftotext(path: Path, start: int | None, end: int | None) -> str | None:
    binary = shutil.which("pdftotext")
    if not binary:
        return None
    cmd = [binary, "-layout"]
    if start is not None:
        cmd.extend(["-f", str(start)])
    if end is not None:
        cmd.extend(["-l", str(end)])
    cmd.extend([str(path), "-"])
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=20, check=False)
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


def _resolve_input_path(raw: str) -> Path:
    inbox_env = os.environ.get("EVI_INBOX", "").strip()
    work_env = os.environ.get("EVI_WORK", "").strip()
    outbox_env = os.environ.get("EVI_OUTBOX", "").strip()
    in_evi_env = bool(work_env or inbox_env or outbox_env)
    work_root = Path(work_env).resolve() if work_env else Path.cwd().resolve()
    inbox_root = Path(inbox_env).resolve() if inbox_env else None
    if raw.startswith("@inbox/"):
        if inbox_root is None:
            raise FileNotFoundError(f"EVI_INBOX is not mounted for {raw}")
        rel = raw.removeprefix("@inbox/")
        raw_cand = inbox_root / rel
        if raw_cand.is_symlink():
            raise ValueError(f"Refusing symlink input: {raw}")
        cand = raw_cand.resolve()
        if not cand.is_relative_to(inbox_root) or cand == inbox_root:
            raise ValueError(f"Invalid inbox path: {raw}")
        return cand
    raw_p = Path(raw)
    if not raw_p.is_absolute():
        lex = work_root / raw_p
        if lex.is_symlink():
            raise ValueError(f"Refusing symlink input: {raw}")
        cand = lex.resolve()
        if (not in_evi_env or cand.is_relative_to(work_root)) and cand.is_file():
            return cand
        if inbox_root is not None:
            in_lex = inbox_root / raw_p
            if in_lex.is_symlink():
                raise ValueError(f"Refusing symlink input: {raw}")
            in_cand = in_lex.resolve()
            if in_cand.is_relative_to(inbox_root) and in_cand.is_file():
                return in_cand
        if in_evi_env and not cand.is_relative_to(work_root):
            raise ValueError(f"Path escapes workbench directory: {raw}")
        return cand
    lex_direct = raw_p.expanduser()
    if lex_direct.is_symlink():
        raise ValueError(f"Refusing symlink input: {raw}")
    direct = lex_direct.resolve()
    if in_evi_env:
        allowed = direct.is_relative_to(work_root) or (
            inbox_root is not None and direct.is_relative_to(inbox_root)
        )
        if not allowed:
            raise ValueError(f"Absolute path outside workbench and EVI_INBOX is not allowed: {raw}")
    return direct


def _write_outbox(filename: str, content: str) -> Path:
    outbox_env = os.environ.get("EVI_OUTBOX", "").strip()
    if not outbox_env:
        raise ValueError("--out requires EVI_OUTBOX to be mounted")
    clean = filename.strip()
    if not clean or "/" in clean or "\\" in clean or ".." in clean or clean.startswith("."):
        raise ValueError(f"Invalid --out filename: {filename!r}")
    outbox_root = Path(outbox_env).resolve()
    target = (outbox_root / clean).resolve()
    if not target.is_relative_to(outbox_root) or target.parent != outbox_root:
        raise ValueError(f"Invalid --out destination: {filename!r}")
    target.write_text(content, encoding="utf-8")
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pdf-reader", description="Extract bounded text from a local PDF")
    parser.add_argument("path", help="Path to local PDF file (in target workbench or $EVI_INBOX)")
    parser.add_argument("--pages", default="", help="Optional page or range, e.g. 1-5")
    parser.add_argument("--max-chars", type=int, default=12_000, help="Maximum output characters (<= 15000)")
    parser.add_argument("--out", default="", help="Optional output filename to save extracted text in $EVI_OUTBOX")
    args = parser.parse_args(argv)

    try:
        target = _resolve_input_path(args.path)
    except (OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    if not target.is_file() or target.is_symlink():
        print(f"Error: PDF file not found: {args.path}", file=sys.stderr)
        return 1
    size = target.stat().st_size
    if size > _MAX_PDF_BYTES:
        print(f"Error: PDF exceeds 25 MB limit ({size} bytes)", file=sys.stderr)
        return 1
    raw = target.read_bytes()
    if not raw.startswith(b"%PDF-"):
        print("Error: file does not have a valid %PDF- header", file=sys.stderr)
        return 1

    start, end = _parse_page_range(args.pages)
    max_chars = max(256, min(int(args.max_chars), 15_000))
    text = _extract_pdftotext(target, start, end)
    engine = "pdftotext"
    if text is None:
        if start is not None or end is not None:
            print(
                "Error: --pages requires 'pdftotext' (poppler-utils); "
                "omit --pages to extract full document via stdlib fallback.",
                file=sys.stderr,
            )
            return 1
        try:
            text = _extract_stdlib(raw)
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        engine = "stdlib-fallback"
    if not text:
        print(f"[pdf-reader engine={engine}] No extractable text layer found (possibly scanned image PDF).")
        return 0
    truncated = len(text) > max_chars
    body = text[:max_chars]
    header = f"[pdf-reader file={target.name} engine={engine} chars={len(body)}/{len(text)} truncated={truncated}]"
    if args.out.strip():
        try:
            saved = _write_outbox(args.out, f"{header}\n{text}\n")
        except (OSError, ValueError) as exc:
            print(f"Error: failed writing outbox file: {exc}", file=sys.stderr)
            return 1
        print(f"{header} outbox={saved.name}\n{body}")
        return 0
    print(f"{header}\n{body}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
