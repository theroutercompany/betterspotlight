#!/usr/bin/env python3
"""Score a search method on the rendered corpus (see SCHEMA.md).

    uv run --no-project python eval/score.py build-eval fts
    uv run --no-project python eval/score.py build-eval mdfind     # macOS only; mdfind fails inside a sandbox
    uv run --no-project python eval/score.py build-eval fts --misses 20
    uv run --no-project python eval/score.py --selftest

A method gets one home directory and one query. It returns paths relative to that home, best first.
It never gets cases/ or activity.jsonl. Scores are per family and there is no overall number,
because a method that returns nothing is correct on each `none` case and wrong on each other case.
Lookup cases are also shown in bands by the share of the query's words that are in the expected file.
The questions were written by a model that saw the files, so the high bands flatter keyword matching.
A case with `pair` is a second wording, written by a model that saw only a short memory note.
It is not in the family rows or the bands. Two rows compare the two wordings of the same cases.
A case with `decode` expects a file that needs a decoder (see SCHEMA.md). It is only in the row of each decoder.

Methods
  fts     Keyword baseline. All of this was fixed before its first run:
          SQLite FTS5 with the tokenizer and the column weights of src/core/index/schema.h
          (porter unicode61 remove_diacritics 2; name 10, path 5, content 0.5).
          Text of a file: pdftotext for a PDF; table names, column names and rows for an SQLite file;
          the bytes as UTF-8 when they decode; otherwise each run of 6 or more printable bytes.
          Query: each word of the typed query, joined with OR. The first 50 results.
  mdfind  The Spotlight index through Apple's mdfind command, with the query as typed.
          This is not the Spotlight window. mdfind documents no result order, so only the
          "anywhere" column has a meaning for it.
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import subprocess
import sys
import tempfile
from collections import defaultdict
from functools import lru_cache
from pathlib import Path
from typing import Callable

Search = Callable[[str], list[str]]
CUTS = {"top1": 1, "top5": 5, "top10": 10, "anywhere": None}
BANDS = ((0.25, "words 0-25%"), (0.5, "words 26-50%"), (0.75, "words 51-75%"), (1.0, "words 76-100%"))
PAIR = ("first wording", "from memory")  # a case that other cases name in `pair`, and those other cases
LIMIT = 50


@lru_cache(maxsize=None)
def file_text(path: Path) -> str:
    """The text that a keyword index can get from a file."""
    if path.suffix.lower() == ".pdf":
        return subprocess.run(["pdftotext", str(path), "-"], capture_output=True).stdout.decode("utf-8", "replace")
    data = path.read_bytes()
    if data.startswith(b"SQLite format 3\0"):
        db = sqlite3.connect(path)
        try:
            lines = []
            for (table,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
                rows = db.execute('SELECT * FROM "{}"'.format(table.replace('"', '""')))
                lines.append(" ".join([table, *(column[0] for column in rows.description)]))
                lines += (" ".join(map(str, row)) for row in rows)
            return "\n".join(lines)
        finally:
            db.close()
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return "\n".join(run.decode("ascii") for run in re.findall(rb"[\x20-\x7e]{6,}", data))


def fts(home: Path) -> Search:
    db = sqlite3.connect(":memory:")
    db.execute("CREATE VIRTUAL TABLE docs USING fts5(name, path, content,"
               " tokenize = 'porter unicode61 remove_diacritics 2')")
    for path in sorted(p for p in home.rglob("*") if p.is_file()):
        db.execute("INSERT INTO docs VALUES (?, ?, ?)", (path.name, path.relative_to(home).as_posix(), file_text(path)))

    def search(query: str) -> list[str]:
        words = re.findall(r"\w+", query.lower())
        if not words:
            return []
        rows = db.execute("SELECT path FROM docs WHERE docs MATCH ? ORDER BY bm25(docs, 10.0, 5.0, 0.5), path LIMIT ?",
                          (" OR ".join(f'"{word}"' for word in words), LIMIT))
        return [path for (path,) in rows]

    return search


def mdfind(home: Path) -> Search:
    def run(query: str) -> list[str]:
        found = subprocess.run(["mdfind", "-onlyin", str(home), query], capture_output=True, text=True).stdout
        return [line for line in found.splitlines() if line]

    if not run("kMDItemFSSize >= 0"):
        sys.exit(f"mdfind lists nothing below {home}: Spotlight did not index it, or a sandbox blocks mdfind")
    # relative_to raises if Spotlight returns a path outside the home, and that must stop the run.
    return lambda query: [Path(p).relative_to(home).as_posix() for p in run(query) if Path(p).is_file()]


METHODS: dict[str, tuple[Callable[[Path], Search], bool]] = {"fts": (fts, True), "mdfind": (mdfind, False)}  # ranked?


def judge(answer: dict, results: list[str]) -> dict[str, bool]:
    """Is the expected answer in the first 1, 5, 10 and in all results?"""
    targets = set(answer.get("paths") or ([answer["path"]] if "path" in answer else []))

    def correct(cut: int | None) -> bool:
        if answer["kind"] == "none":
            return not results
        if answer["kind"] == "sum":  # each part must be there, so the window is never smaller than the parts
            return targets <= set(results[:None if cut is None else max(cut, len(targets))])
        return bool(targets & set(results[:cut]))

    return {name: correct(cut) for name, cut in CUTS.items()}


def shared_words(query: str, home: Path, path: str) -> float:
    """The share of the query's words of 4 or more letters that are in the expected file or in its path."""
    words = set(re.findall(r"[a-z0-9]{4,}", query.lower()))
    text = f"{path} {file_text(home / path)}".lower()
    return sum(word in text for word in words) / len(words) if words else 0.0


def rows_of(case: dict, share: float, reworded: set[str]) -> list[str]:
    """The rows of the table that count a case."""
    if case["pair"]:  # a second wording has its own row, so that the rows of the first wordings do not move
        return [PAIR[1]]
    if case["decode"]:  # these files need a decoder that the keyword baseline does not have, so they have their own rows
        return [f"decode/{label}" for label in case["decode"]]
    rows = [f"lookup/{case['answer']['kind']}" if case["family"] == "lookup" else case["family"]]
    if case["family"] == "lookup":
        rows.append(next(label for limit, label in BANDS if share <= limit))
    if case["id"] in reworded:
        rows.append(PAIR[0])
    return rows


def first_rows(groups: dict[str, list[str]]) -> dict[str, str]:
    """The heading of each group that has rows, keyed by the first row of the group."""
    return {rows[0]: heading for heading, rows in groups.items() if rows}


def score(corpus: Path, build: Callable[[Path], Search], ranked: bool, split: str, misses: int) -> None:
    tally: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(int))
    need_number = homes = 0
    for persona in sorted(p for p in corpus.iterdir() if (p / "home").is_dir()):
        home = (persona / "home").resolve()
        search = build(home)
        homes += 1
        lines = (persona / "cases" / f"{split}.jsonl").read_text(encoding="utf-8").splitlines()
        cases = [json.loads(line) for line in lines]
        reworded = {case["pair"] for case in cases} - {""}
        for case in cases:
            answer = case["answer"]
            results = search(case["query"])
            verdict = judge(answer, results)
            share = shared_words(case["query"], home, answer["path"]) if "path" in answer else 0.0
            need_number += not case["pair"] and answer["kind"] in ("value", "sum")
            for name in rows_of(case, share, reworded):
                row = tally[name]
                row["n"] += 1
                row["results"] += len(results)
                row["share"] += share
                for cut, hit in verdict.items():
                    row[cut] += hit
            if misses > 0 and not verdict["top5" if ranked else "anywhere"]:
                misses -= 1
                expected = answer.get("paths") or answer.get("path") or "nothing"
                print(f"MISS {case['id']} [{case['family']}] {case['query']!r}\n     expected {expected}\n     got {results[:3]}")

    columns = list(CUTS) if ranked else ["anywhere"]
    print(f"split {split}, {homes} homes")
    print(f"{'family':<14}{'n':>5}" + "".join(f"{name:>10}" for name in columns) + f"{'results':>9}")
    bands = [label for _, label in BANDS if label in tally]
    pairs = [label for label in PAIR if label in tally]
    decoders = sorted(label for label in tally if label.startswith("decode/"))
    headings = first_rows({
        "cases of all families whose expected file needs a decoder, by decoder (they are in no row above;"
        " program: only the format and the CPU need it, symbols and strings are plain bytes;"
        " latin-1: only the words with an accent need it):": decoders,
        "lookup cases in their first wording, by the share of the query's words that are in the expected file:": bands,
        "the same cases in two wordings (mean share of the query's words in the expected file: "
        + " and ".join(f"{100 * tally[name]['share'] / tally[name]['n']:.0f}%" for name in pairs) + "):": pairs,
    })
    for family in [*sorted(set(tally) - set(bands) - set(pairs) - set(decoders)), *bands, *pairs, *decoders]:
        if family in headings:
            print(headings[family])
        row = tally[family]
        cells = "".join(f"{100 * row[name] / row['n']:>9.0f}%" for name in columns)
        print(f"{family:<14}{row['n']:>5}{cells}{row['results'] / row['n']:>9.1f}")
    print("none: correct means that the method returned nothing. results: mean number of results per query.")
    print(f"lookup/value and sum: the percentages are for the file only. {need_number} cases expect an amount"
          " or a value, and this method returns files only.")


def selftest() -> None:
    answers = [{"kind": "file", "path": "a"}, {"kind": "value", "path": "a", "text": "1"},
               {"kind": "any_of", "paths": ["a", "b"]}, {"kind": "sum", "paths": ["a", "b"], "value": 2.0}]
    for answer in answers:
        oracle = answer.get("paths") or [answer["path"]]
        assert all(judge(answer, oracle).values()), answer  # a method that returns the targets is always right
        assert not any(judge(answer, []).values()), answer  # a method that returns nothing is always wrong
        assert not any(judge(answer, ["z"] * 20).values()), answer
    assert all(judge({"kind": "none"}, []).values()) and not any(judge({"kind": "none"}, ["a"]).values())
    assert judge({"kind": "file", "path": "a"}, ["z", "a"]) == {"top1": False, "top5": True, "top10": True, "anywhere": True}
    assert not judge({"kind": "sum", "paths": ["a", "b"]}, ["a", "z", "y", "x", "w", "v", "u", "t", "s", "r", "b"])["top10"]

    case = {"id": "c", "family": "lookup", "pair": "", "decode": [], "answer": {"kind": "file"}}
    assert rows_of(case, 0.3, {"c"}) == ["lookup/file", "words 26-50%", "first wording"]
    assert rows_of({**case, "decode": ["docx", "gz"]}, 0.3, {"c"}) == ["decode/docx", "decode/gz"]
    assert rows_of({**case, "pair": "c", "decode": ["docx"]}, 0.3, set()) == ["from memory"]
    assert first_rows({"no rows": [], "two rows": ["a", "b"]}) == {"a": "two rows"}  # a corpus can have no decoder cases

    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)
        (home / "Docs").mkdir()
        (home / "Docs/r1.txt").write_text("Receipt for four nights in Lisbon. Cleaning fee included.")
        (home / "Docs/notes.txt").write_text("Remember to buy stamps.")
        db = sqlite3.connect(home / "cache.db")
        db.execute("CREATE TABLE stop_times (stop TEXT)")
        db.execute("INSERT INTO stop_times VALUES ('Harbour Street')")
        db.commit()
        db.close()
        search = fts(home)
        assert search("what did the nights in lisbon cost")[0] == "Docs/r1.txt"
        assert search("harbour street stop") == ["cache.db"] and search("zebra") == []
        assert shared_words("nights in lisbon zebra", home, "Docs/r1.txt") == 2 / 3
    print("selftest ok")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--selftest", action="store_true")
    parser.add_argument("--split", choices=["dev", "test"], default="dev")
    parser.add_argument("--misses", type=int, default=0, help="print this many missed dev cases")
    parser.add_argument("corpus", nargs="?", type=Path)
    parser.add_argument("method", nargs="?", choices=sorted(METHODS))
    args = parser.parse_args()
    if args.selftest:
        return selftest()
    if not (args.corpus and args.method):
        parser.error("CORPUS and METHOD are required")
    if args.misses and args.split == "test":
        parser.error("--misses prints queries, and the test split must stay unread")
    score(args.corpus, *METHODS[args.method], args.split, args.misses)


if __name__ == "__main__":
    main()
