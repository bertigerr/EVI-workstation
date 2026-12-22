"""Tests for built-in stdlib offline document skills (pdf-reader and doc-reader)."""
from __future__ import annotations

import subprocess
import sys
import zipfile
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _run_tool(slug: str, args: list[str]) -> subprocess.CompletedProcess[str]:
    script = ROOT / "skills" / slug / "scripts" / "run.py"
    return subprocess.run(
        [sys.executable, "-I", str(script), *args],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )


def test_pdf_reader_stdlib_fallback_extracts_flate_stream(tmp_path: Path) -> None:
    stream = zlib.compress(b"BT /F1 12 Tf (Hello EVI PDF) Tj ET")
    pdf = (
        b"%PDF-1.4\n1 0 obj\n<< /Length "
        + str(len(stream)).encode()
        + b" >>\nstream\n"
        + stream
        + b"\nendstream\nendobj\n%%EOF\n"
    )
    pdf_path = tmp_path / "sample.pdf"
    pdf_path.write_bytes(pdf)
    proc = _run_tool("pdf-reader", [str(pdf_path)])
    assert proc.returncode == 0
    assert "Hello EVI PDF" in proc.stdout

    bad = tmp_path / "not.pdf"
    bad.write_text("plain text", encoding="utf-8")
    assert _run_tool("pdf-reader", [str(bad)]).returncode == 1


def test_doc_reader_handles_docx_xlsx_and_csv(tmp_path: Path) -> None:
    docx = tmp_path / "brief.docx"
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body><w:p><w:r><w:t>Quarterly Roadmap</w:t></w:r></w:p></w:body></w:document>"
    )
    with zipfile.ZipFile(docx, "w") as zf:
        zf.writestr("word/document.xml", doc_xml)
    p_docx = _run_tool("doc-reader", [str(docx)])
    assert p_docx.returncode == 0
    assert "Quarterly Roadmap" in p_docx.stdout

    xlsx = tmp_path / "metrics.xlsx"
    ss_xml = '<?xml version="1.0"?><sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><si><t>SKU</t></si><si><t>Margin</t></si></sst>'
    sheet_xml = (
        '<?xml version="1.0"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheetData><row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c></row>'
        '<row r="2"><c r="A2" t="inlineStr"><is><t>TILE-1</t></is></c><c r="B2"><v>42</v></c></row>'
        "</sheetData></worksheet>"
    )
    with zipfile.ZipFile(xlsx, "w") as zf:
        zf.writestr("xl/sharedStrings.xml", ss_xml)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    p_xlsx = _run_tool("doc-reader", [str(xlsx)])
    assert p_xlsx.returncode == 0
    assert "| SKU | Margin |" in p_xlsx.stdout
    assert "| TILE-1 | 42 |" in p_xlsx.stdout

    csv_path = tmp_path / "orders.csv"
    csv_path.write_text("id,total\n101,55.5\n", encoding="utf-8")
    p_csv = _run_tool("doc-reader", [str(csv_path)])
    assert p_csv.returncode == 0
    assert "| id | total |" in p_csv.stdout and "| 101 | 55.5 |" in p_csv.stdout


def test_doc_and_pdf_skills_support_inbox_outbox_and_valid_skill_tomls(tmp_path: Path) -> None:
    import os
    import tomllib

    # Verify workbench role and every skill.toml parses cleanly.
    wb_cfg = tomllib.loads((ROOT / "workbench.toml").read_text(encoding="utf-8"))
    assert wb_cfg["workbench"]["role"] == "toolbox"
    for slug in ("workstation", "tracker", "wiki", "chat", "mail", "code", "pdf-reader", "doc-reader"):
        mf = tomllib.loads((ROOT / "skills" / slug / "skill.toml").read_text(encoding="utf-8"))
        assert mf["skill"]["title"] and mf["skill"]["summary"]

    inbox = tmp_path / "inbox"
    outbox = tmp_path / "outbox"
    inbox.mkdir()
    outbox.mkdir()
    (inbox / "sales.csv").write_text("sku,eur\nA1,12.5\n", encoding="utf-8")
    env = {**os.environ, "EVI_INBOX": str(inbox), "EVI_OUTBOX": str(outbox)}

    script = ROOT / "skills" / "doc-reader" / "scripts" / "run.py"
    proc = subprocess.run(
        [sys.executable, "-I", str(script), "@inbox/sales.csv", "--out", "sales.md"],
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "| sku | eur |" in proc.stdout
    assert (outbox / "sales.md").is_file()
    assert "| A1 | 12.5 |" in (outbox / "sales.md").read_text(encoding="utf-8")

    # Reject path traversal in --out
    bad = subprocess.run(
        [sys.executable, "-I", str(script), "sales.csv", "--out", "../escape.md"],
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
        check=False,
    )
    assert bad.returncode == 1

    # Verify pdf-reader reads from EVI_INBOX and writes to EVI_OUTBOX
    stream = zlib.compress(b"BT /F1 12 Tf (Inbox PDF OK) Tj ET")
    pdf = (
        b"%PDF-1.4\n1 0 obj\n<< /Length "
        + str(len(stream)).encode()
        + b" >>\nstream\n"
        + stream
        + b"\nendstream\nendobj\n%%EOF\n"
    )
    (inbox / "memo.pdf").write_bytes(pdf)
    pdf_script = ROOT / "skills" / "pdf-reader" / "scripts" / "run.py"
    p_pdf = subprocess.run(
        [sys.executable, "-I", str(pdf_script), "memo.pdf", "--out", "memo.txt"],
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
        check=False,
    )
    assert p_pdf.returncode == 0, p_pdf.stderr
    assert "Inbox PDF OK" in (outbox / "memo.txt").read_text(encoding="utf-8")


def test_doc_reader_sparse_xlsx_workbook_order_bounds_and_path_confinement(tmp_path: Path) -> None:
    import os

    # 1. Sparse XLSX preserves column positions (empty column B must not shift C left)
    #    and follows xl/workbook.xml sheet order rather than lexicographic sheet10 < sheet2
    xlsx = tmp_path / "sparse.xlsx"
    wb_xml = (
        '<?xml version="1.0"?><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="SecondFile" sheetId="1" r:id="rId2"/>'
        '<sheet name="FirstFile" sheetId="2" r:id="rId1"/></sheets></workbook>'
    )
    rels_xml = (
        '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Target="worksheets/sheet1.xml"/>'
        '<Relationship Id="rId2" Target="worksheets/sheet2.xml"/>'
        "</Relationships>"
    )
    sheet2_xml = (
        '<?xml version="1.0"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>Product</t></is></c>'
        '<c r="B1" t="inlineStr"><is><t>Qty</t></is></c>'
        '<c r="C1" t="inlineStr"><is><t>Price</t></is></c></row>'
        '<row r="2"><c r="A2" t="inlineStr"><is><t>Tile</t></is></c>'
        '<c r="C2"><v>42</v></c></row></sheetData></worksheet>'
    )
    sheet1_xml = (
        '<?xml version="1.0"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>OtherSheet</t></is></c></row></sheetData></worksheet>'
    )
    with zipfile.ZipFile(xlsx, "w") as zf:
        zf.writestr("xl/workbook.xml", wb_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", rels_xml)
        zf.writestr("xl/worksheets/sheet1.xml", sheet1_xml)
        zf.writestr("xl/worksheets/sheet2.xml", sheet2_xml)

    p1 = _run_tool("doc-reader", [str(xlsx), "--sheet", "1"])
    assert p1.returncode == 0, p1.stderr
    assert "| Product | Qty | Price |" in p1.stdout
    assert "| Tile |  | 42 |" in p1.stdout

    p2 = _run_tool("doc-reader", [str(xlsx), "--sheet", "2"])
    assert p2.returncode == 0 and "OtherSheet" in p2.stdout

    # Out-of-range sheet index MUST fail instead of silently clamping
    p_bad = _run_tool("doc-reader", [str(xlsx), "--sheet", "9"])
    assert p_bad.returncode == 1 and "out of range" in p_bad.stderr.lower()

    # 2. Under EVI_WORK confinement, absolute paths outside EVI_WORK/EVI_INBOX are rejected
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("host secret data", encoding="utf-8")
    env = {**os.environ, "EVI_WORK": str(work_dir)}
    script = ROOT / "skills" / "doc-reader" / "scripts" / "run.py"
    p_esc = subprocess.run(
        [sys.executable, "-I", str(script), str(outside)],
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
        check=False,
    )
    assert p_esc.returncode == 1 and "not allowed" in p_esc.stderr.lower()

    # 3. pdf-reader rejects --pages when pdftotext is absent instead of silently returning all pages
    stream = zlib.compress(b"BT /F1 12 Tf (Page 1 text) Tj ET")
    pdf = (
        b"%PDF-1.4\n1 0 obj\n<< /Length "
        + str(len(stream)).encode()
        + b" >>\nstream\n"
        + stream
        + b"\nendstream\nendobj\n%%EOF\n"
    )
    pdf_path = tmp_path / "pages.pdf"
    pdf_path.write_bytes(pdf)
    pdf_script = ROOT / "skills" / "pdf-reader" / "scripts" / "run.py"
    p_pages = subprocess.run(
        [sys.executable, "-I", str(pdf_script), str(pdf_path), "--pages", "2-3"],
        capture_output=True,
        text=True,
        env={**os.environ, "PATH": "/nonexistent"},
        timeout=15,
        check=False,
    )
    assert p_pages.returncode == 1 and "pdftotext" in p_pages.stderr.lower()


def test_doc_reader_reports_row_truncation_and_rejects_symlinks(tmp_path: Path) -> None:
    script = ROOT / "skills" / "doc-reader" / "scripts" / "run.py"

    # F-23: row cutoff must set truncated=True even when total chars stay below --max-chars
    csv_file = tmp_path / "rows.csv"
    csv_file.write_text("col\n" + "\n".join(f"r{i}" for i in range(12)), encoding="utf-8")
    p_rows = subprocess.run(
        [sys.executable, "-I", str(script), str(csv_file), "--max-rows", "5", "--max-chars", "12000"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert p_rows.returncode == 0
    assert "truncated=True" in p_rows.stdout

    # C-12: symlinks must be rejected before .resolve()
    real_file = tmp_path / "real.txt"
    real_file.write_text("real data", encoding="utf-8")
    link = tmp_path / "link.txt"
    link.symlink_to(real_file)
    p_link = subprocess.run(
        [sys.executable, "-I", str(script), str(link)],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert p_link.returncode == 1 and "symlink" in p_link.stderr.lower()
