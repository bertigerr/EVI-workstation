"""Zero-dependency stdlib reader for DOCX, XLSX, CSV/TSV, and text documents."""
from __future__ import annotations

import argparse
import csv
import io
import json
import os
import sys
import zipfile
from pathlib import Path
from xml.etree import ElementTree

_MAX_FILE_BYTES = 25 * 1024 * 1024
_MAX_XML_BYTES = 10 * 1024 * 1024


class _NoDTDBuilder(ElementTree.TreeBuilder):
    def doctype(self, name: str, pubid: str | None, system: str | None) -> None:
        raise ValueError("Unexpected DTD in XML archive")


def _read_zip_member(zf: zipfile.ZipFile, name: str) -> bytes:
    info = zf.getinfo(name)
    if info.file_size > _MAX_XML_BYTES:
        raise ValueError(f"XML member {name!r} exceeds 10 MB safety limit")
    with zf.open(info, "r") as fh:
        raw = fh.read(_MAX_XML_BYTES + 1)
    if len(raw) > _MAX_XML_BYTES:
        raise ValueError(f"XML member {name!r} exceeds 10 MB safety limit")
    return raw


def _safe_xml(raw: bytes) -> ElementTree.Element:
    if len(raw) > _MAX_XML_BYTES:
        raise ValueError("XML member exceeds 10 MB safety limit")
    parser = ElementTree.XMLParser(target=_NoDTDBuilder())  # noqa: S314
    parser.feed(raw)
    return parser.close()


def _col_index_from_ref(cell_ref: str) -> int | None:
    letters = "".join(ch for ch in cell_ref if ch.isalpha()).upper()
    if not letters:
        return None
    idx = 0
    for ch in letters:
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _xlsx_sheet_paths(zf: zipfile.ZipFile) -> list[str]:
    names = set(zf.namelist())
    if "xl/workbook.xml" in names and "xl/_rels/workbook.xml.rels" in names:
        try:
            rels_root = _safe_xml(_read_zip_member(zf, "xl/_rels/workbook.xml.rels"))
            rel_map: dict[str, str] = {}
            for rel in rels_root.iter():
                if rel.tag.endswith("}Relationship") or rel.tag == "Relationship":
                    rid = rel.attrib.get("Id", "")
                    target = rel.attrib.get("Target", "").lstrip("/")
                    if rid and target:
                        norm = target if target.startswith("xl/") else f"xl/{target}"
                        rel_map[rid] = norm
            wb_root = _safe_xml(_read_zip_member(zf, "xl/workbook.xml"))
            ordered: list[str] = []
            for sheet in wb_root.iter():
                if sheet.tag.endswith("}sheet") or sheet.tag == "sheet":
                    rid = next((v for k, v in sheet.attrib.items() if k.endswith("}id") or k == "r:id"), "")
                    target = rel_map.get(rid, "")
                    if target in names:
                        ordered.append(target)
            if ordered:
                return ordered
        except (ValueError, KeyError, ElementTree.ParseError):
            pass

    def _sheet_sort_key(path: str) -> tuple[int, str]:
        stem = Path(path).stem.removeprefix("sheet")
        return (int(stem), path) if stem.isdigit() else (10**9, path)

    return sorted(
        (n for n in names if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")),
        key=_sheet_sort_key,
    )


def _read_docx(path: Path) -> str:
    with zipfile.ZipFile(path, "r") as zf:
        if "word/document.xml" not in zf.namelist():
            raise ValueError("Invalid DOCX: missing word/document.xml")
        root = _safe_xml(_read_zip_member(zf, "word/document.xml"))
    ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    lines: list[str] = []
    body = root.find(f"{ns}body")
    if body is None:
        return ""
    for child in body:
        if child.tag == f"{ns}p":
            txt = "".join(t.text or "" for t in child.iter(f"{ns}t")).strip()
            if txt:
                lines.append(txt)
        elif child.tag == f"{ns}tbl":
            for r_idx, row in enumerate(child.findall(f"{ns}tr")):
                cells = [
                    " ".join("".join(t.text or "" for t in tc.iter(f"{ns}t")).split())
                    for tc in row.findall(f"{ns}tc")
                ]
                lines.append("| " + " | ".join(cells) + " |")
                if r_idx == 0 and cells:
                    lines.append("| " + " | ".join("---" for _ in cells) + " |")
    return "\n".join(lines)


_MAX_CELL_CHARS = 2_000
_MAX_TABLE_CHARS = 200_000


def _read_xlsx(path: Path, *, sheet_index: int, max_rows: int) -> tuple[str, bool]:
    with zipfile.ZipFile(path, "r") as zf:
        names = set(zf.namelist())
        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            ss_root = _safe_xml(_read_zip_member(zf, "xl/sharedStrings.xml"))
            for si in ss_root.iter():
                if si.tag.endswith("}si") or si.tag == "si":
                    val_s = "".join(el.text or "" for el in si.iter() if el.tag.endswith("}t") or el.tag == "t")
                    shared.append(val_s[: _MAX_CELL_CHARS + 1])
        sheets = _xlsx_sheet_paths(zf)
        if not sheets:
            raise ValueError("Invalid XLSX: no worksheets found")
        if sheet_index < 1 or sheet_index > len(sheets):
            raise ValueError(f"XLSX sheet index {sheet_index} out of range (1..{len(sheets)})")
        chosen = sheets[sheet_index - 1]
        s_root = _safe_xml(_read_zip_member(zf, chosen))
    rows_out: list[list[str]] = []
    source_truncated = False
    total_chars = 0
    for row in s_root.iter():
        if not (row.tag.endswith("}row") or row.tag == "row"):
            continue
        row_cells: dict[int, str] = {}
        next_col = 0
        for cell in row:
            if not (cell.tag.endswith("}c") or cell.tag == "c"):
                continue
            ref_idx = _col_index_from_ref(cell.attrib.get("r", ""))
            col_idx = ref_idx if ref_idx is not None else next_col
            if col_idx > 256:
                source_truncated = True
                continue
            next_col = col_idx + 1
            ctype = cell.attrib.get("t", "")
            val = ""
            if ctype == "inlineStr":
                val = "".join(el.text or "" for el in cell.iter() if el.tag.endswith("}t") or el.tag == "t")
            else:
                v_el = next((el for el in cell if el.tag.endswith("}v") or el.tag == "v"), None)
                if v_el is not None and v_el.text is not None:
                    raw_v = v_el.text
                    val = (
                        shared[int(raw_v)]
                        if ctype == "s" and raw_v.isdigit() and int(raw_v) < len(shared)
                        else raw_v
                    )
            cleaned = " ".join(val.split())
            if len(cleaned) > _MAX_CELL_CHARS:
                cleaned = cleaned[:_MAX_CELL_CHARS] + "…"
                source_truncated = True
            row_cells[col_idx] = cleaned
        if any(row_cells.values()):
            if len(rows_out) >= max_rows or total_chars >= _MAX_TABLE_CHARS:
                source_truncated = True
                break
            max_col = max(row_cells)
            row_list = [row_cells.get(i, "") for i in range(max_col + 1)]
            total_chars += sum(len(c) + 3 for c in row_list)
            rows_out.append(row_list)
    return _format_table(rows_out, header_note=f"sheet={chosen} rows={len(rows_out)}"), source_truncated


def _format_table(rows: list[list[str]], *, header_note: str = "") -> str:
    if not rows:
        return f"({header_note}: empty)" if header_note else "(empty)"
    width = max(len(r) for r in rows)
    padded = [r + [""] * (width - len(r)) for r in rows]
    lines = [f"<!-- {header_note} -->"] if header_note else []
    lines.append("| " + " | ".join(padded[0]) + " |")
    lines.append("| " + " | ".join("---" for _ in range(width)) + " |")
    for row in padded[1:]:
        lines.append("| " + " | ".join(row) + " |")
    return "\n".join(lines)


def _read_delimited(path: Path, *, delimiter: str, max_rows: int) -> tuple[str, bool]:
    raw = path.read_text(encoding="utf-8", errors="replace")
    reader = csv.reader(io.StringIO(raw), delimiter=delimiter)
    rows: list[list[str]] = []
    source_truncated = False
    for row in reader:
        if len(rows) >= max_rows:
            source_truncated = True
            break
        rows.append([" ".join(cell.split()) for cell in row])
    return _format_table(rows, header_note=f"rows={len(rows)}"), source_truncated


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
    parser = argparse.ArgumentParser(prog="doc-reader", description="Read DOCX/XLSX/CSV/TSV/JSON/text safely")
    parser.add_argument("path", help="Local file path (in target workbench or $EVI_INBOX)")
    parser.add_argument("--sheet", type=int, default=1, help="1-based sheet index for XLSX (default: 1)")
    parser.add_argument("--max-rows", type=int, default=100, help="Max rows for XLSX/CSV/TSV (default: 100)")
    parser.add_argument("--max-chars", type=int, default=12_000, help="Max output characters (<= 15000)")
    parser.add_argument("--out", default="", help="Optional output filename to save extracted Markdown in $EVI_OUTBOX")
    args = parser.parse_args(argv)

    try:
        target = _resolve_input_path(args.path)
    except (OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    if not target.is_file() or target.is_symlink():
        print(f"Error: file not found: {args.path}", file=sys.stderr)
        return 1
    size = target.stat().st_size
    if size > _MAX_FILE_BYTES:
        print(f"Error: file exceeds 25 MB limit ({size} bytes)", file=sys.stderr)
        return 1

    ext = target.suffix.lower()
    max_rows = max(1, min(int(args.max_rows), 500))
    max_chars = max(256, min(int(args.max_chars), 15_000))
    source_truncated = False
    try:
        if ext == ".docx":
            text = _read_docx(target)
        elif ext == ".xlsx":
            text, source_truncated = _read_xlsx(target, sheet_index=args.sheet, max_rows=max_rows)
        elif ext == ".csv":
            text, source_truncated = _read_delimited(target, delimiter=",", max_rows=max_rows)
        elif ext == ".tsv":
            text, source_truncated = _read_delimited(target, delimiter="\t", max_rows=max_rows)
        elif ext == ".json":
            obj = json.loads(target.read_text(encoding="utf-8", errors="replace"))
            text = json.dumps(obj, ensure_ascii=False, indent=2)
        else:
            text = target.read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        print(f"Error: failed reading {target.name}: {exc}", file=sys.stderr)
        return 1

    truncated = source_truncated or (len(text) > max_chars)
    body = text[:max_chars]
    header = f"[doc-reader file={target.name} ext={ext or 'txt'} chars={len(body)}/{len(text)} truncated={truncated}]"
    if args.out.strip():
        try:
            saved = _write_outbox(args.out, text.rstrip() + "\n")
        except (OSError, ValueError) as exc:
            print(f"Error: failed writing outbox file: {exc}", file=sys.stderr)
            return 1
        print(f"{header} outbox={saved.name}\n{body}")
        return 0
    print(f"{header}\n{body}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
