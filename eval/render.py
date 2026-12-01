#!/usr/bin/env python3
"""Render fact packs into synthetic home directories whose answers are true by construction.

    uv run --no-project python eval/render.py OUT_DIR                   # one home per eval/facts/<persona>/
    uv run --no-project python eval/render.py OUT_DIR PACK.json ...     # one home from the given packs
    uv run --no-project python eval/render.py --check PACK.json ...     # temp dir, exit 1 on any reject
    uv run --no-project python eval/render.py --selftest

A pack states what exists (see eval/SCHEMA.md). This file computes every total and
every expected answer, then reads each rendered file back with an independent reader
(pdftotext, sqlite3, unzip, gzip, iconv, file) before it accepts a fact or a case.
Rejects are counted and printed; nothing is dropped silently.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import html
import io
import json
import os
import random
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import textwrap
import zipfile
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

WIDTH, LINES_PER_PAGE, AMOUNT_COL = 84, 48, 60  # Courier 10pt, US Letter, 54pt margins
MAX_PAGES, MAX_BINARY = 80, 4 << 20
KINDS = {"receipt", "doc", "table", "json", "sqlite", "text", "binary", "archive", "program"}
READERS = ("pdftotext", "unzip", "gzip", "iconv", "file")  # the independent readers, one program each
ENCODINGS = {"utf-8": "UTF-8", "utf-16": "UTF-16", "latin-1": "ISO-8859-1"}  # Python name -> iconv name
PROGRAMS = {  # (format, cpu) -> the names that the `file` program prints for them
    ("macho", "arm64"): ("Mach-O", "arm64"), ("macho", "x86_64"): ("Mach-O", "x86_64"),
    ("elf", "arm64"): ("ELF", "aarch64"), ("elf", "x86_64"): ("ELF", "x86-64"),
}
FAMILIES = {"lookup", "tie", "sum", "none", "activity", "vague"}
NEEDS_REASON = {"activity", "vague"}
EXPECT_KEY = {"lookup": "file", "tie": "any_of", "sum": "sum", "none": "none"}  # families tied to one shape
NUMBER_STYLES = {"1,234.56": (",", "."), "1.234,56": (".", ","), "1 234,56": (" ", ",")}
TOTAL_POSITIONS = {"top", "after_charges", "bottom"}
# Shape errors in a pack are the pack's fault and become rejects, not crashes.
BAD_INPUT = (KeyError, TypeError, ValueError, AttributeError, IndexError, OSError, sqlite3.Error)


class Reject(ValueError):
    """A record or case that cannot be rendered or verified."""


def parse_time(text: str) -> float:
    """Pack times are naive ISO strings read as UTC, so both machines agree."""
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc).timestamp()


def money(amount: float, rec: dict) -> str:
    style = rec.get("number_style", "1,234.56")
    if style not in NUMBER_STYLES:
        raise Reject(f"unknown number_style {style!r}")
    thousands, decimal = NUMBER_STYLES[style]
    whole, cents = f"{amount:,.2f}".split(".")
    number = whole.replace(",", thousands) + decimal + cents
    symbol = rec.get("symbol", "$")
    return f"{number} {symbol}" if rec.get("symbol_after") else f"{symbol}{number}"


def label(entry, field: str) -> str:
    """Name a pack entry in a reject line, even when the entry is not an object."""
    return str(entry.get(field)) if isinstance(entry, dict) else repr(entry)


def file_key(pack: str, file_id: str) -> str:
    """A file id is local to its pack. "<pack>:<id>" names a file of a different pack in the same home."""
    return file_id if ":" in file_id else f"{pack}:{file_id}"


def wrap(text: str) -> list[str]:
    # A break at a hyphen would split a literal such as "CR-5521" over two lines, and its fact would fail read-back.
    return textwrap.wrap(text, WIDTH, break_on_hyphens=False) or [""]


def receipt_total(rec: dict) -> float:
    return round(sum(float(amount) for _, amount in rec["charges"]), 2)


def fill(value, totals: dict[str, str]):
    """Replace {total:<receipt id>} in any string, so companion documents quote the computed total."""
    if isinstance(value, str):
        return re.sub(r"\{total:([^}]+)\}", lambda match: totals[match[1]], value)
    if isinstance(value, list):
        return [fill(item, totals) for item in value]
    if isinstance(value, dict):
        return {key: fill(item, totals) for key, item in value.items()}
    return value


def pdf_bytes(lines: list[str]) -> bytes:
    """One-font PDF with no timestamps, so the bytes are the same on every machine.

    ponytail: Courier and cp1252 only; switch to a real PDF writer when layout models need fonts.
    """
    def literal(text: str) -> bytes:
        raw = text.encode("cp1252", "replace")
        return raw.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")

    pages = [lines[i:i + LINES_PER_PAGE] for i in range(0, len(lines), LINES_PER_PAGE)] or [[]]
    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"",  # page tree, filled in once the page object numbers are known
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Courier /Encoding /WinAnsiEncoding >>",
    ]
    kids = []
    for page in pages:
        stream = b"BT /F1 10 Tf 14 TL 54 738 Td\n" + b"".join(b"(%s) Tj T*\n" % literal(l) for l in page) + b"ET"
        objects.append(b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream))
        objects.append(b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                       b"/Resources << /Font << /F1 3 0 R >> >> /Contents %d 0 R >>" % len(objects))
        kids.append(b"%d 0 R" % len(objects))
    objects[1] = b"<< /Type /Pages /Kids [%s] /Count %d >>" % (b" ".join(kids), len(kids))

    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    return bytes(out)


def receipt_lines(rec: dict) -> tuple[list[str], float]:
    """Lay out a receipt. The total is summed here, never taken from the pack."""
    position = rec.get("total_position", "after_charges")
    if position not in TOTAL_POSITIONS:
        raise Reject(f"unknown total_position {position!r}")
    if not rec["charges"]:
        raise Reject("receipt has no charges")
    total = receipt_total(rec)

    def row(label: str, amount: float) -> str:
        if rec.get("layout", "table") == "table":
            return f"{label[:AMOUNT_COL - 1]:<{AMOUNT_COL}}{money(float(amount), rec):>{WIDTH - AMOUNT_COL}}"
        return f"{label}: {money(float(amount), rec)}"

    if "total_sentence" in rec:
        total_block = wrap(rec["total_sentence"].replace("{total}", money(total, rec)))
    else:
        total_block = [row(rec["total_label"], total)]
    header = [line for text in rec.get("header", []) for line in wrap(text)]
    meta = [f"{key}: {value}" for key, value in rec.get("meta", [])]
    charges = [row(label, amount) for label, amount in rec["charges"]]
    decoys = [row(label, amount) for label, amount in rec.get("decoys", [])]
    footer = [line for text in rec.get("footer", []) for line in wrap(text)]
    order = {
        "top": [header, total_block, meta, charges, decoys, footer],
        "after_charges": [header, meta, charges, total_block, decoys, footer],
        "bottom": [header, meta, charges, decoys, footer, total_block],
    }[position]
    return [line for block in order if block for line in (*block, "")], total


def doc_blocks(rec: dict) -> list[tuple[str | None, str]]:
    """Sections in order, padded with numbered filler when the doc asks for a page count."""
    sections = [(section.get("heading"), section["body"], float(section.get("at", 1.0)))
                for section in rec["sections"]]
    filler, pages = rec.get("filler", []), min(int(rec.get("pages", 0)), MAX_PAGES)
    blocks: list[tuple[str | None, str]] = []
    if filler and pages:
        budget = (pages * LINES_PER_PAGE - len(wrap(rec["title"])) - 1
                  - sum(len(wrap(body)) + 3 for _, body, _ in sections))
        while budget > 0:
            text = f"{len(blocks) + 1}. {filler[len(blocks) % len(filler)]}"
            blocks.append((None, text))
            budget -= len(wrap(text)) + 1
    padded = len(blocks)
    for heading, body, at in sorted(sections, key=lambda s: s[2], reverse=True):
        blocks.insert(round(min(max(at, 0.0), 1.0) * padded), (heading, body))  # later slots first keeps indexes valid
    return blocks


def quote(identifier: str) -> str:
    return '"' + str(identifier).replace('"', '""') + '"'


def zipped(parts: dict[str, str]) -> bytes:
    """A deflated zip archive with fixed entry times."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, text in parts.items():
            archive.writestr(zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0)), text.encode(), zipfile.ZIP_DEFLATED)
    return buffer.getvalue()


OOXML = "http://schemas.openxmlformats.org"
XML = '<?xml version="1.0" encoding="UTF-8"?>'
RELS = f'{XML}<Relationships xmlns="{OOXML}/package/2006/relationships">'


def content_types(parts: dict[str, str]) -> str:
    overrides = "".join(f'<Override PartName="{part}" ContentType="application/vnd.openxmlformats-officedocument.{kind}+xml"/>'
                        for part, kind in parts.items())
    return (f'{XML}<Types xmlns="{OOXML}/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            f'<Default Extension="xml" ContentType="application/xml"/>{overrides}</Types>')


def docx(paragraphs: list[str]) -> bytes:
    """A Word document of plain paragraphs. textutil and the Spotlight importer of macOS read it."""
    body = "".join(f'<w:p><w:r><w:t xml:space="preserve">{html.escape(p, quote=False)}</w:t></w:r></w:p>' for p in paragraphs)
    relations = f"{OOXML}/officeDocument/2006/relationships"
    return zipped({
        "[Content_Types].xml": content_types({"/word/document.xml": "wordprocessingml.document.main"}),
        "_rels/.rels": f'{RELS}<Relationship Id="rId1" Type="{relations}/officeDocument" Target="word/document.xml"/></Relationships>',
        "word/document.xml": f'{XML}<w:document xmlns:w="{OOXML}/wordprocessingml/2006/main"><w:body>{body}</w:body></w:document>',
    })


def xlsx(rows: list[list]) -> bytes:
    """An Excel workbook with one sheet. The Spotlight importer of macOS reads it.

    ponytail: each cell is a shared string, as Excel stores text; add number cells when a case needs a formula or a type.
    """
    cells = [[html.escape(str(cell), quote=False) for cell in row] for row in rows]
    strings = sorted({cell for row in cells for cell in row})
    index = {text: n for n, text in enumerate(strings)}
    sheet = "".join("<row>" + "".join(f'<c t="s"><v>{index[cell]}</v></c>' for cell in row) + "</row>" for row in cells)
    shared = "".join(f'<si><t xml:space="preserve">{text}</t></si>' for text in strings)
    main, relations = f'xmlns="{OOXML}/spreadsheetml/2006/main"', f"{OOXML}/officeDocument/2006/relationships"
    return zipped({
        "[Content_Types].xml": content_types({"/xl/workbook.xml": "spreadsheetml.sheet.main",
                                              "/xl/worksheets/sheet1.xml": "spreadsheetml.worksheet",
                                              "/xl/sharedStrings.xml": "spreadsheetml.sharedStrings"}),
        "_rels/.rels": f'{RELS}<Relationship Id="rId1" Type="{relations}/officeDocument" Target="xl/workbook.xml"/></Relationships>',
        "xl/workbook.xml": f'{XML}<workbook {main} xmlns:r="{relations}"><sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels": f'{RELS}<Relationship Id="rId1" Type="{relations}/worksheet" Target="worksheets/sheet1.xml"/>'
                                      f'<Relationship Id="rId2" Type="{relations}/sharedStrings" Target="sharedStrings.xml"/></Relationships>',
        "xl/worksheets/sheet1.xml": f"{XML}<worksheet {main}><sheetData>{sheet}</sheetData></worksheet>",
        "xl/sharedStrings.xml": f'{XML}<sst {main} count="{len(strings)}" uniqueCount="{len(strings)}">{shared}</sst>',
    })


def machine_code(cpu: str, count: int) -> bytes:
    """One function of 8 bytes for each symbol. Function n returns n."""
    if cpu == "arm64":
        return b"".join(struct.pack("<II", 0x52800000 | n << 5, 0xD65F03C0) for n in range(count))  # mov w0, #n; ret
    return b"".join(b"\xb8" + struct.pack("<I", n) + b"\xc3\x90\x90" for n in range(count))  # mov eax, n; ret; nop; nop


def c_strings(strings: list[str]) -> bytes:
    data = b"".join(text.encode() + b"\0" for text in strings)
    return data + bytes(-len(data) % 8)


def macho(cpu: str, symbols: list[str], strings: list[str]) -> bytes:
    """A Mach-O executable for macOS, written with no compiler so that the bytes are the same on every machine.

    otool, nm, lipo and `file` read it. It does not run: it has no entry point and no signature.
    """
    def name(text: str) -> bytes:
        return text.encode().ljust(16, b"\0")

    cputype, subtype = {"arm64": (0x0100000C, 0), "x86_64": (0x01000007, 3)}[cpu]
    base, head = 0x100000000, 32 + 232 + 24 + 24  # header, __TEXT with two sections, build version, symbol table
    text, cstring = machine_code(cpu, len(symbols)), c_strings(strings)
    strtab, nlist = b"\0", b""
    for n, symbol in enumerate(symbols):
        nlist += struct.pack("<IBBHQ", len(strtab), 0x0F, 1, 0, base + head + 8 * n)  # external, defined in section 1
        strtab += b"_" + symbol.encode() + b"\0"
    end = head + len(text) + len(cstring)
    commands = (
        struct.pack("<II16sQQQQiiII", 0x19, 232, name("__TEXT"), base, 0x4000, 0, end, 5, 5, 2, 0)
        + struct.pack("<16s16sQQIIIIIIII", name("__text"), name("__TEXT"), base + head, len(text), head, 2, 0, 0,
                      0x80000400, 0, 0, 0)
        + struct.pack("<16s16sQQIIIIIIII", name("__cstring"), name("__TEXT"), base + head + len(text), len(cstring),
                      head + len(text), 0, 0, 0, 2, 0, 0, 0)
        + struct.pack("<IIIIII", 0x32, 24, 1, 11 << 16, 14 << 16, 0)  # platform macOS, minimum 11.0, SDK 14.0
        + struct.pack("<IIIIII", 0x02, 24, end, len(symbols), end + len(nlist), len(strtab))
    )
    return struct.pack("<IIIIIIII", 0xFEEDFACF, cputype, subtype, 2, 3, len(commands), 1, 0) + commands + text + cstring + nlist + strtab


def elf(cpu: str, symbols: list[str], strings: list[str]) -> bytes:
    """A static ELF executable, written with no compiler. objdump and `file` read it. It does not run."""
    base, head = 0x400000, 64 + 56  # file header, one program header
    text, rodata = machine_code(cpu, len(symbols)), c_strings(strings)
    strtab, symtab = b"\0", bytes(24)
    for n, symbol in enumerate(symbols):
        symtab += struct.pack("<IBBHQQ", len(strtab), 0x12, 0, 1, base + head + 8 * n, 8)  # global function in .text
        strtab += symbol.encode() + b"\0"
    labels = b"\0.text\0.rodata\0.symtab\0.strtab\0.shstrtab\0"
    body, sections = b"", [bytes(64)]
    for tag, kind, flags, data, link, info, align, entry in (
            (b".text", 1, 6, text, 0, 0, 4, 0), (b".rodata", 1, 2, rodata, 0, 0, 1, 0),
            (b".symtab", 2, 0, symtab, 4, 1, 8, 24), (b".strtab", 3, 0, strtab + bytes(-len(strtab) % 8), 0, 0, 1, 0),
            (b".shstrtab", 3, 0, labels + bytes(-len(labels) % 8), 0, 0, 1, 0)):
        offset = head + len(body)
        sections.append(struct.pack("<IIQQQQIIQQ", labels.index(b"\0" + tag + b"\0") + 1, kind, flags,
                                    base + offset if flags else 0, offset, len(data), link, info, align, entry))
        body += data
    loaded = head + len(text) + len(rodata)
    header = struct.pack("<16sHHIQQQIHHHHHH", b"\x7fELF\x02\x01\x01" + bytes(9), 2, {"arm64": 183, "x86_64": 62}[cpu],
                         1, base + head, 64, head + len(body), 0, 64, 56, 1, 64, len(sections), len(sections) - 1)
    return header + struct.pack("<IIQQQQQQ", 1, 5, 0, base, base, loaded, loaded, 0x1000) + body + b"".join(sections)


def write(rec: dict, dest: Path) -> dict[str, dict]:
    """Write one file. Returns its answerable fields as {name: {"text": literal, ...}}."""
    kind = rec["kind"]
    gzipped = dest.suffix.lower() == ".gz"  # "server.log.gz" is a .log file that is compressed
    suffix = (Path(dest.stem) if gzipped else dest).suffix.lower()
    fields = {name: {"text": str(text)} for name, text in rec.get("facts", {}).items()}
    data: str | bytes
    if kind == "receipt":
        lines, total = receipt_lines(rec)
        data = pdf_bytes(lines)
        fields.update({f"meta:{key}": {"text": str(value)} for key, value in rec.get("meta", [])})
        fields["total"] = {"text": money(total, rec), "value": total, "currency": rec["currency"]}
    elif kind == "doc":
        blocks = doc_blocks(rec)
        if suffix == ".pdf":
            lines = [*wrap(rec["title"]), ""]
            for heading, body in blocks:
                lines += ([heading, ""] if heading else []) + wrap(body) + [""]
            data = pdf_bytes(lines)
        elif suffix == ".docx":
            data = docx([rec["title"], *(part for block in blocks for part in block if part)])
        else:
            parts = [f"# {rec['title']}"] + [(f"## {h}\n\n" if h else "") + body for h, body in blocks]
            data = "\n\n".join(parts) + "\n"
    elif kind == "table":
        if suffix == ".xlsx":
            data = xlsx([rec["header"], *rec["rows"]])
        else:
            buffer = io.StringIO()
            writer = csv.writer(buffer, delimiter="\t" if suffix == ".tsv" else ",", lineterminator="\n")
            writer.writerows([rec["header"], *rec["rows"]])
            data = buffer.getvalue()
    elif kind == "json":
        if suffix == ".jsonl":
            data = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rec["content"])
        else:
            comments = "".join(f"// {line}\n" for line in rec.get("comments", []))
            data = comments + json.dumps(rec["content"], indent=2, ensure_ascii=False) + "\n"
    elif kind == "sqlite":
        dest.unlink(missing_ok=True)
        db = sqlite3.connect(dest)
        try:
            for table in rec["tables"]:
                columns = ", ".join(quote(c) for c in table["columns"])
                db.execute(f"CREATE TABLE {quote(table['name'])} ({columns})")
                slots = ", ".join("?" * len(table["columns"]))
                db.executemany(f"INSERT INTO {quote(table['name'])} VALUES ({slots})", table["rows"])
            db.commit()
        finally:
            db.close()
        return fields
    elif kind == "text":
        data = rec["content"]
    elif kind == "archive":
        data = zipped({str(member["path"]): str(member["content"]) for member in rec["members"]})
    elif kind == "program":
        symbols, strings = ["main", *map(str, rec.get("symbols", []))], [str(text) for text in rec.get("strings", [])]
        if (rec["format"], rec["cpu"]) not in PROGRAMS:
            raise Reject(f"a program needs one of these (format, cpu) pairs: {sorted(PROGRAMS)}")
        data = (macho if rec["format"] == "macho" else elf)(rec["cpu"], symbols, strings)
        fields.update(zip(("format", "cpu"), ({"text": text} for text in PROGRAMS[rec["format"], rec["cpu"]])))
        fields.update({f"symbol:{text}": {"text": text} for text in symbols[1:]})
        fields.update({f"string:{text}": {"text": text} for text in strings})
    else:  # binary: seeded noise with the given strings planted in it
        size = int(rec["size"])
        if not 0 < size <= MAX_BINARY:
            raise Reject(f"binary size must be 1..{MAX_BINARY} bytes")
        blob, offset = bytearray(random.Random(rec["path"]).randbytes(size)), 64
        for text in rec.get("strings", []):
            raw = str(text).encode() + b"\0"
            if offset + len(raw) > size:
                raise Reject("strings do not fit in size")
            blob[offset:offset + len(raw)] = raw
            offset += len(raw) + 32
        fields.update({f"string:{text}": {"text": str(text)} for text in rec.get("strings", [])})
        data = bytes(blob)
    if isinstance(data, str):
        data = data.encode(rec.get("encoding", "utf-8"))
        if rec.get("encoding", "utf-8") != "utf-8" and data.isascii():
            raise Reject("this text is plain ASCII, so it does not need its encoding: add a letter with an accent")
    dest.write_bytes(gzip.compress(data, mtime=0) if gzipped else data)
    return fields


def read_back(dest: Path, rec: dict) -> list[str]:
    """Page texts as an independent reader sees them. No reader is the library that wrote the file."""
    def tool(*command: str, data: bytes | None = None) -> bytes:
        return subprocess.run(command, input=data, capture_output=True, check=True).stdout

    def xml_text(part: str) -> str:
        return html.unescape(re.sub(r"<[^>]+>", " ", tool("unzip", "-p", str(dest), part).decode("utf-8")))

    kind, suffix, need = rec["kind"], dest.suffix.lower(), decoder(rec, PurePosixPath(dest.name))
    if suffix == ".pdf":
        return tool("pdftotext", "-layout", str(dest), "-").decode("utf-8", "replace").split("\f")
    if kind == "sqlite":
        db = sqlite3.connect(dest)
        try:
            names = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
            return ["\n".join(" ".join(map(str, row)) for name in names
                              for row in db.execute(f"SELECT * FROM {quote(name)}"))]
        finally:
            db.close()
    if need in ("docx", "xlsx"):
        return [xml_text("word/document.xml" if need == "docx" else "xl/sharedStrings.xml")]
    if kind == "archive":
        return [tool("unzip", "-p", str(dest)).decode("utf-8", "replace")]
    data = tool("gzip", "-dc", str(dest)) if suffix == ".gz" else dest.read_bytes()
    if kind == "program":  # the header facts as `file` names them, then the bytes for the symbols and the strings
        data = tool("file", "-b", str(dest)) + data
    elif rec.get("encoding", "utf-8") != "utf-8":
        data = tool("iconv", "-f", ENCODINGS[rec["encoding"]], "-t", "UTF-8", data=data)
    return [data.decode("utf-8", "replace")]


def decoder(rec: dict, rel: PurePosixPath) -> str:
    """The decoder that this file needs and that a plain reader of UTF-8 bytes, PDF and SQLite does not have."""
    kind, suffix = rec["kind"], rel.suffix.lower()
    if suffix == ".gz" or (kind, suffix) in (("doc", ".docx"), ("table", ".xlsx")):  # a binary with such a name is noise
        return suffix[1:]
    if kind in ("archive", "program"):
        return kind
    return rec.get("encoding", "utf-8").replace("utf-8", "")


def page_of(pages: list[str], literal: str) -> int | None:
    needle = " ".join(literal.split())
    return next((n for n, page in enumerate(pages, 1) if needle and needle in " ".join(page.split())), None)


def render_file(home: Path, rec: dict, seen: set[str], rejects: list, key: str) -> dict:
    rel = PurePosixPath(rec["path"])
    if rel.is_absolute() or ".." in rel.parts or not rel.parts:
        raise Reject("path must stay inside the home")
    if str(rel).lower() in seen:  # macOS volumes are case-insensitive by default
        raise Reject("duplicate path")
    kind = rec["kind"]
    if kind not in KINDS:
        raise Reject(f"unknown kind {kind!r}")
    if kind == "receipt" and rel.suffix.lower() != ".pdf":
        raise Reject("a receipt must be a .pdf")
    if rel.suffix.lower() == ".gz" and (kind == "sqlite" or Path(rel.stem).suffix.lower() in (".pdf", ".docx", ".xlsx")):
        raise Reject("a .gz file must hold text, a table, JSON, an archive, a program or a binary")
    if kind != "binary" and {".docx": "doc", ".xlsx": "table"}.get(rel.suffix.lower(), kind) != kind:
        raise Reject("a .docx file must be a doc and a .xlsx file must be a table (a binary can have each name)")
    if rec.get("encoding", "utf-8") not in ENCODINGS:
        raise Reject(f"encoding must be one of {sorted(ENCODINGS)}")
    if "encoding" in rec and (kind not in ("doc", "table", "json", "text") or rel.suffix.lower() in (".pdf", ".docx", ".xlsx")):
        raise Reject("encoding applies only to a file that is written as text")
    stamp = parse_time(rec["mtime"])

    dest = home.joinpath(*rel.parts)
    dest.parent.mkdir(parents=True, exist_ok=True)
    fields = write(rec, dest)
    pages = read_back(dest, rec)
    for name in list(fields):
        page = page_of(pages, fields[name]["text"])
        if page is None:
            if name == "total":
                dest.unlink()
                raise Reject("total not found when the PDF was read back")
            rejects.append(("fact", f"{key}.{name}", "literal not found when the file was read back"))
            del fields[name]
        else:
            fields[name]["page"] = page
    os.utime(dest, (stamp, stamp))
    seen.add(str(rel).lower())
    # The bytes of an SQLite file and of deflated data differ by library version, so the digest covers the facts instead.
    need = decoder(rec, rel)
    if kind == "sqlite":
        payload = json.dumps(rec["tables"], sort_keys=True).encode()
    elif need in ("archive", "docx", "xlsx", "gz"):
        payload = json.dumps(rec, sort_keys=True).encode()
    else:
        payload = dest.read_bytes()
    return {"path": str(rel), "kind": kind, "fields": fields, "held_out": "total_sentence" in rec,
            "decode": need, "digest": hashlib.sha256(payload).hexdigest()}


def words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]{4,}", text.lower()))


def resolve_case(case: dict, pack: str, files: dict, first_seen: dict[str, float]) -> dict:
    """Turn a case's symbolic expectation into the concrete answer."""
    def ref(file_id: str) -> dict:
        if file_key(pack, file_id) not in files:
            raise Reject(f"unknown or rejected file id {file_id!r}")
        return files[file_key(pack, file_id)]

    def field(target: dict, name: str) -> dict:
        if name not in target["fields"]:
            raise Reject(f"field {name!r} is not verified in {target['path']}")
        return target["fields"][name]

    family, expect = case["family"], case["expect"]
    if family not in FAMILIES:
        raise Reject(f"unknown family {family!r}")
    if family in EXPECT_KEY and EXPECT_KEY[family] not in expect:
        raise Reject(f"a {family} case must expect {EXPECT_KEY[family]!r}")
    now = parse_time(case["now"])
    if family in NEEDS_REASON and not str(case.get("reason", "")).strip():
        raise Reject(f"a {family} case must state the planted reason")
    if not str(case["query"]).strip():
        raise Reject("empty query")
    if case.get("verb") and "field" in expect:
        raise Reject("a command acts on a file, so a case with `verb` cannot expect a field")

    if expect.get("none"):
        targets, answer = [], {"kind": "none"}
    elif "any_of" in expect:
        targets = [ref(i) for i in expect["any_of"]]
        if len(targets) < 2:
            raise Reject("any_of needs at least two files")
        answer = {"kind": "any_of", "paths": [t["path"] for t in targets]}
    elif "sum" in expect:
        targets = [ref(i) for i in expect["sum"]]
        parts = [field(t, expect["field"]) for t in targets]
        if len(targets) < 2 or any("value" not in p for p in parts) or len({p["currency"] for p in parts}) != 1:
            raise Reject("sum needs two or more numeric fields in one currency")
        answer = {"kind": "sum", "value": round(sum(p["value"] for p in parts), 2),
                  "currency": parts[0]["currency"], "paths": [t["path"] for t in targets]}
    else:
        targets = [ref(expect["file"])]
        answer = {"kind": "file", "path": targets[0]["path"]}
        if "field" in expect:
            answer = {"kind": "value", "path": targets[0]["path"], **field(targets[0], expect["field"])}

    if family == "activity" and not (targets and all(first_seen.get(t["path"], now + 1) <= now for t in targets)):
        raise Reject("every activity target needs an event at or before the case's now")
    held_out = any(t["held_out"] for t in targets)
    # A paired case is a second wording of its original, so the two must be in the same split.
    bucket = int(hashlib.sha1(str(case.get("pair", case["id"])).encode()).hexdigest(), 16) % 5
    return {
        "id": case["id"], "pair": case.get("pair", ""), "family": family, "query": case["query"], "now": case["now"],
        "verb": case.get("verb", ""), "reason": case.get("reason", ""), "answer": answer,
        "decode": sorted({t["decode"] for t in targets} - {""}),
        "split": "test" if held_out or bucket == 0 else "dev",
        # A query that repeats a word from the target's file name tests nothing about retrieval.
        "name_leak": any(words(case["query"]) & words(PurePosixPath(t["path"]).stem) for t in targets),
    }


def build(out: Path, pack_paths: list[Path]) -> tuple[dict, list[tuple[str, str, str]]]:
    """Render one home from the given packs. Returns its manifest and every reject."""
    if missing := [name for name in READERS if not shutil.which(name)]:
        sys.exit(f"these programs are required to read rendered files back: {', '.join(missing)} (pdftotext is in poppler)")
    home = out / "home"
    if home.exists() and not (out / "MANIFEST.json").exists():
        sys.exit(f"refusing to replace {home}: no MANIFEST.json beside it, so it was not made by this tool")
    shutil.rmtree(home, ignore_errors=True)

    files: dict[str, dict] = {}
    rejects: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    first_seen: dict[str, float] = {}  # path -> time of its earliest event
    events, cases, case_ids = [], [], set()
    packs: dict[str, dict] = {}
    for path in pack_paths:
        try:
            pack = json.loads(path.read_text(encoding="utf-8"))
            if str(pack["pack"]) in packs:
                raise Reject("duplicate pack name")
            packs[str(pack["pack"])] = pack
        except (Reject, *BAD_INPUT) as error:  # a JSON syntax error is a ValueError
            rejects.append(("pack", path.name, repr(error)))

    for name, pack in packs.items():  # every file first, so cases and events can refer to any file in their pack
        records = pack.get("files", [])
        totals = {}
        for rec in records:
            try:
                if rec["kind"] == "receipt":
                    totals[rec["id"]] = money(receipt_total(rec), rec)
            except (Reject, *BAD_INPUT):
                pass  # the same record is rejected with its reason when it is rendered below
        for rec in records:
            key = f"{name}:{label(rec, 'id')}"
            try:
                if key in files:
                    raise Reject("duplicate file id")
                files[key] = render_file(home, fill(rec, totals), seen, rejects, key)
            except (Reject, *BAD_INPUT) as error:
                rejects.append(("file", key, repr(error)))
    for name, pack in packs.items():
        for event in pack.get("events", []):
            try:
                when = parse_time(event["t"])
                row = {k: event[k] for k in ("t", "action", "app", "cmd", "cwd") if k in event}
                if event.get("file"):
                    row["path"] = files[file_key(name, event["file"])]["path"]
                if event.get("outputs"):
                    row["outputs"] = [files[file_key(name, i)]["path"] for i in event["outputs"]]
                for touched in (*([row["path"]] if "path" in row else []), *row.get("outputs", [])):
                    first_seen[touched] = min(when, first_seen.get(touched, when))
                events.append(row)
            except (Reject, *BAD_INPUT) as error:
                rejects.append(("event", f"{name}:{label(event, 't')}", repr(error)))
    for name, pack in packs.items():  # after every event, so a case can rest on an event from another pack
        for case in pack.get("cases", []):
            try:
                if case["id"] in case_ids:
                    raise Reject("duplicate case id")
                resolved = resolve_case(case, name, files, first_seen)
                if resolved["pair"]:
                    original = next((c for c in cases if c["id"] == resolved["pair"]), None)
                    if original is None or original["answer"] != resolved["answer"]:
                        raise Reject("a paired case needs an earlier case with that id and the same answer")
                cases.append(resolved)
                case_ids.add(case["id"])
            except (Reject, *BAD_INPUT) as error:
                rejects.append(("case", label(case, "id"), repr(error)))

    (out / "cases").mkdir(parents=True, exist_ok=True)
    for split in ("dev", "test"):
        rows = [c for c in cases if c["split"] == split]
        (out / "cases" / f"{split}.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))
    events.sort(key=lambda e: e["t"])
    (out / "activity.jsonl").write_text("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in events))

    listing = sorted(f"{f['path']}\t{f['digest']}" for f in files.values())
    targeted = [c for c in cases if c["answer"]["kind"] != "none"]
    manifest = {
        "digest": hashlib.sha256("\n".join(listing).encode()).hexdigest(),
        "files": dict(Counter(f["kind"] for f in files.values())),
        "cases": dict(Counter(f"{c['split']}/{c['family']}" for c in cases)),
        "events": len(events),
        "name_leak_share": round(sum(c["name_leak"] for c in targeted) / len(targeted), 3) if targeted else 0.0,
        "rejects": dict(Counter(kind for kind, _, _ in rejects)),
    }
    (out / "MANIFEST.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    print(json.dumps(manifest, indent=2, sort_keys=True))
    for kind, key, reason in rejects:
        print(f"REJECT {kind} {key}: {reason}", file=sys.stderr)
    for case in cases:
        if case["name_leak"]:
            print(f"LEAK {case['id']}: the query repeats a word from the target's file name", file=sys.stderr)
    return manifest, rejects


SELFTEST_PACK = {
    "pack": "selftest",
    "files": [
        {"id": "stay", "path": "Documents/Travel/Receipt.pdf", "mtime": "2024-02-19T10:22:00", "kind": "receipt",
         "layout": "table", "currency": "EUR", "symbol": "€", "symbol_after": True, "number_style": "1.234,56",
         "total_position": "top", "total_label": "Total (EUR)", "header": ["Stayhaven", "Receipt"],
         "meta": [["Check-in", "12 Feb 2024"]], "charges": [["5 nights", 1390.0], ["Cleaning fee", 45.5]],
         "decoys": [["Security deposit (refundable)", 200.0]]},
        {"id": "trip", "path": "Documents/Travel/Trip overview.md", "mtime": "2024-02-19T10:23:00", "kind": "doc",
         "title": "Trip overview", "sections": [{"body": "You paid {total:stay} for five nights."}],
         "facts": {"paid": "{total:stay}"}},
        {"id": "lease", "path": "Documents/Home/lease.pdf", "mtime": "2023-09-01T09:00:00", "kind": "doc",
         "title": "Residential Lease", "pages": 3, "filler": ["The tenant shall keep the premises in good order."],
         "sections": [{"heading": "Deposit", "body": "The deposit is CAD 2,400 payable on signing.", "at": 0.9}],
         "facts": {"deposit": "CAD 2,400", "absent": "this string is not in the file"}},
        {"id": "cache", "path": "Developer/app/cache.db", "mtime": "2025-01-01T00:00:00", "kind": "sqlite",
         "tables": [{"name": "runs", "columns": ["id", "preset"], "rows": [[1, "mac-arm64-release"]]}],
         "facts": {"preset": "mac-arm64-release"}},
        {"id": "obj", "path": "Developer/app/build/main.o", "mtime": "2025-01-02T00:00:00", "kind": "binary",
         "size": 2048, "strings": ["_fieldkit_open_scene"]},
        {"id": "escape", "path": "../outside.txt", "mtime": "2025-01-02T00:00:00", "kind": "text", "content": "x"},
        # Files that need a decoder. Each fact must survive its independent reader.
        {"id": "memo", "path": "Documents/Work/memo.docx", "mtime": "2025-01-03T00:00:00", "kind": "doc",
         "title": "Fees & terms", "sections": [{"heading": "Rate", "body": "The day rate is 640 EUR <net>."}],
         "facts": {"rate": "640 EUR <net>"}},
        {"id": "sheet", "path": "Documents/Work/rates.xlsx", "mtime": "2025-01-03T00:00:00", "kind": "table",
         "header": ["service", "rate"], "rows": [["Legal & sworn", "0.14"]], "facts": {"legal": "Legal & sworn"}},
        {"id": "export", "path": "Documents/Work/export.txt", "mtime": "2025-01-03T00:00:00", "kind": "text",
         "encoding": "utf-16", "content": "Señor Íñigo owes 300 EUR.\n", "facts": {"debtor": "Señor Íñigo"}},
        {"id": "log", "path": "Developer/app/server.log.gz", "mtime": "2025-01-03T00:00:00", "kind": "text",
         "content": "09:14 worker 7 lost the swapchain\n", "facts": {"fault": "lost the swapchain"}},
        {"id": "bundle", "path": "Downloads/handover.zip", "mtime": "2025-01-03T00:00:00", "kind": "archive",
         "members": [{"path": "handover/keys.txt", "content": "The alarm code is 7731.\n"}], "facts": {"alarm": "7731"}},
        {"id": "mac", "path": "Developer/app/out/a91c", "mtime": "2025-01-03T00:00:00", "kind": "program",
         "format": "macho", "cpu": "arm64", "symbols": ["fieldkit_open_scene"], "strings": ["FieldKit demo build"]},
        {"id": "linux", "path": "Developer/app/out/77e0", "mtime": "2025-01-03T00:00:00", "kind": "program",
         "format": "elf", "cpu": "x86_64", "symbols": ["fieldkit_open_scene"], "strings": ["FieldKit demo build"]},
        {"id": "badzip", "path": "Developer/app/cache.db.gz", "mtime": "2025-01-03T00:00:00", "kind": "sqlite", "tables": []},
        # A name does not make a file kind: noise that is named .xlsx needs no decoder, and text cannot be named .docx.
        {"id": "junk", "path": "Downloads/k3.xlsx", "mtime": "2025-01-03T00:00:00", "kind": "binary",
         "size": 256, "strings": ["planted"]},
        {"id": "fake", "path": "Documents/Work/fake.docx", "mtime": "2025-01-03T00:00:00", "kind": "text", "content": "x"},
        {"id": "noise16", "path": "Downloads/k4.bin", "mtime": "2025-01-03T00:00:00", "kind": "binary",
         "size": 256, "encoding": "utf-16"},
        {"id": "plain", "path": "Documents/Work/plain.txt", "mtime": "2025-01-03T00:00:00", "kind": "text",
         "encoding": "latin-1", "content": "no accent here\n"},
    ],
    "events": [{"t": "2025-01-02T00:00:00", "action": "build", "cmd": "cmake --build .", "outputs": ["obj"]}],
    "cases": [
        {"id": "s1", "family": "lookup", "query": "what did that place in spain cost", "now": "2025-02-01T00:00:00",
         "expect": {"file": "stay", "field": "total"}},
        {"id": "s2", "family": "lookup", "query": "how big was the deposit", "now": "2025-02-01T00:00:00",
         "expect": {"file": "lease", "field": "deposit"}},
        {"id": "s3", "family": "none", "query": "hotel in oslo", "now": "2025-02-01T00:00:00", "expect": {"none": True}},
        {"id": "s4", "family": "vague", "query": "the build", "now": "2025-02-01T00:00:00", "expect": {"file": "obj"}},
        {"id": "s5", "family": "lookup", "query": "x", "now": "2025-02-01T00:00:00",
         "expect": {"file": "lease", "field": "absent"}},
        {"id": "s6", "family": "activity", "query": "open what i compiled", "now": "2025-01-03T00:00:00",
         "verb": "open", "reason": "the only build event before now wrote main.o", "expect": {"file": "obj"}},
        {"id": "s7", "family": "activity", "query": "the lease i opened", "now": "2025-01-03T00:00:00",
         "reason": "no event touches the lease, so this case must be rejected", "expect": {"file": "lease"}},
        {"id": "s8", "family": "lookup", "query": "what did the overview say i paid", "now": "2025-02-01T00:00:00",
         "expect": {"file": "selftest:trip", "field": "paid"}},  # the "<pack>:<id>" form
        {"id": "s9", "pair": "s1", "family": "lookup", "query": "cost of the flat we rented that winter",
         "now": "2025-02-01T00:00:00", "expect": {"file": "stay", "field": "total"}},
        {"id": "s10", "pair": "s2", "family": "lookup", "query": "a second wording with a different answer",
         "now": "2025-02-01T00:00:00", "expect": {"file": "stay", "field": "total"}},
        {"id": "s11", "family": "lookup", "query": "open the lease", "now": "2025-02-01T00:00:00", "verb": "open",
         "expect": {"file": "lease", "field": "deposit"}},  # a command cannot expect a value
        *({"id": f"d-{file}-{field}", "family": "lookup", "query": "x", "now": "2025-02-01T00:00:00",
           "expect": {"file": file, "field": field}}
          for file, field in (("memo", "rate"), ("sheet", "legal"), ("export", "debtor"), ("log", "fault"),
                              ("bundle", "alarm"), ("mac", "cpu"), ("mac", "symbol:fieldkit_open_scene"),
                              ("linux", "format"), ("linux", "string:FieldKit demo build"),
                              ("junk", "string:planted"))),
    ],
}


def selftest() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp)
        (out / "pack.json").write_text(json.dumps(SELFTEST_PACK))
        manifest, rejects = build(out, [out / "pack.json"])
        cases = {c["id"]: c for split in ("dev", "test")
                 for c in map(json.loads, (out / "cases" / f"{split}.jsonl").read_text().splitlines())}
        assert cases["s1"]["answer"] == {"kind": "value", "path": "Documents/Travel/Receipt.pdf", "text": "1.435,50 €",
                                         "value": 1435.5, "currency": "EUR", "page": 1}, cases["s1"]
        assert cases["s2"]["answer"]["page"] == 3, cases["s2"]  # the fact sits at 0.9 of a three-page lease
        assert cases["s3"]["answer"] == {"kind": "none"}
        assert cases["s6"]["answer"] == {"kind": "file", "path": "Developer/app/build/main.o"}, cases["s6"]
        assert cases["s8"]["answer"]["text"] == "1.435,50 €", cases["s8"]  # the companion quotes the computed total
        assert (cases["s9"]["pair"], cases["s9"]["split"]) == ("s1", cases["s1"]["split"]), cases["s9"]
        assert {key for _, key, _ in rejects} == {"selftest:escape", "selftest:badzip", "selftest:fake", "selftest:noise16",
                                                   "selftest:plain", "selftest:lease.absent", "s4", "s5", "s7", "s10",
                                                   "s11"}, rejects
        assert manifest["rejects"] == {"file": 5, "fact": 1, "case": 5}, manifest
        decoded = {case_id.split("-")[1]: (case["decode"], case["answer"]["text"])
                   for case_id, case in cases.items() if case_id.startswith("d-")}
        assert decoded == {"memo": (["docx"], "640 EUR <net>"), "sheet": (["xlsx"], "Legal & sworn"),
                           "export": (["utf-16"], "Señor Íñigo"), "log": (["gz"], "lost the swapchain"),
                           "bundle": (["archive"], "7731"), "mac": (["program"], "fieldkit_open_scene"),
                           "linux": (["program"], "FieldKit demo build"), "junk": ([], "planted")}, decoded
        assert cases["d-mac-cpu"]["answer"]["text"] == "arm64" and cases["d-linux-format"]["answer"]["text"] == "ELF"
        assert cases["s1"]["decode"] == []
        assert not (out / "outside.txt").exists()
        assert (out / "home/Documents/Travel/Receipt.pdf").stat().st_mtime == parse_time("2024-02-19T10:22:00")
    print("selftest ok")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="render to a temp dir and exit 1 on any reject")
    parser.add_argument("--selftest", action="store_true")
    parser.add_argument("paths", nargs="*", type=Path, help="OUT_DIR then packs, or only packs with --check")
    args = parser.parse_args()
    if args.selftest:
        return selftest()
    if args.check:
        with tempfile.TemporaryDirectory() as tmp:
            sys.exit(1 if build(Path(tmp), args.paths)[1] else 0)
    if not args.paths:
        parser.error("OUT_DIR is required")
    out, packs = args.paths[0], args.paths[1:]
    if packs:
        build(out, packs)
        return
    personas = sorted(folder for folder in (Path(__file__).parent / "facts").iterdir() if folder.is_dir())
    digests = {folder.name: build(out / folder.name, sorted(folder.glob("*.json")))[0]["digest"] for folder in personas}
    print("corpus digest", hashlib.sha256(json.dumps(digests, sort_keys=True).encode()).hexdigest())


if __name__ == "__main__":
    main()
