# Fact packs

A fact pack is a JSON file that states what exists in one fictional person's home directory.
`eval/render.py` reads the packs, writes the files, and computes each expected answer.
The author of a pack writes facts and questions. The author never writes a total or an answer.

## Run

```sh
export UV_CACHE_DIR="$TMPDIR/uv-cache"
uv run --no-project python eval/render.py --selftest
uv run --no-project python eval/render.py --check eval/facts/<persona>/*.json
uv run --no-project python eval/render.py OUT_DIR
```

- The renderer needs these programs to read the files back: `pdftotext` (poppler), `unzip`, `gzip`, `iconv`, `file`.
- `--check` renders into a temporary directory. It prints one `REJECT` line for each bad entry and exits 1.
- `OUT_DIR` gets one sub-directory per persona: `home/`, `cases/dev.jsonl`, `cases/test.jsonl`, `activity.jsonl`, `MANIFEST.json`.
- Keep `OUT_DIR` out of a cloud-synced folder.
- Do not read `cases/test.jsonl` while you build a retrieval method. It is the held-out split.

## Layout

- One directory per persona: `eval/facts/<persona>/`.
- One pack per file: `eval/facts/<persona>/<nn>-<topic>.json`, for example `03-trips.json`.
- A pack has a maximum of 8 files. Small packs keep the JSON correct.

## Pack

`pack` is the file name without `.json`. It must be unique in the persona.
All keys of a file go directly in the file record. There is no nested object for a kind.

A complete pack:

```json
{
  "pack": "01-example",
  "files": [
    {"id": "porto-receipt", "path": "Downloads/a7d20e5b.pdf", "mtime": "2025-11-18T08:12:00", "kind": "receipt",
     "currency": "EUR", "symbol": "€", "symbol_after": true, "number_style": "1.234,56", "layout": "table",
     "total_position": "after_charges", "total_label": "Amount paid (EUR)",
     "header": ["Casa Ribeira Rentals", "Receipt"],
     "meta": [["Check-in", "14 Nov 2025"], ["Booking code", "CR-5521"]],
     "charges": [["4 nights", 480.0], ["Cleaning fee", 35.0]],
     "decoys": [["Refundable deposit", 150.0]]},
    {"id": "porto-overview", "path": "Mail/attachments/conf_5521.md", "mtime": "2025-11-10T19:40:00", "kind": "doc",
     "title": "Your trip to Porto",
     "sections": [{"heading": "Payment", "body": "You paid {total:porto-receipt} in full."},
                  {"heading": "Arrival", "body": "The door code is 4417#."}],
     "facts": {"door-code": "4417#"}},
    {"id": "rates", "path": "Work/ratecard_v3.csv", "mtime": "2025-09-01T11:00:00", "kind": "table",
     "header": ["service", "unit", "rate_eur"], "rows": [["Legal translation", "word", "0.14"]],
     "facts": {"legal-rate": "0.14"}}
  ],
  "events": [
    {"t": "2025-11-18T08:13:00", "action": "download", "app": "Browser", "file": "porto-receipt"}
  ],
  "cases": [
    {"id": "example-01", "family": "lookup", "query": "what did the porto flat cost", "now": "2025-12-02T10:00:00",
     "expect": {"file": "porto-receipt", "field": "total"}},
    {"id": "example-02", "family": "lookup", "query": "door code for the porto place", "now": "2025-11-13T18:00:00",
     "expect": {"file": "porto-overview", "field": "door-code"}},
    {"id": "example-03", "family": "activity", "query": "the pdf i got from the web this morning", "now": "2025-11-18T12:00:00",
     "reason": "The only download event on 18 Nov is the receipt.", "expect": {"file": "porto-receipt"}},
    {"id": "example-04", "family": "none", "query": "the porto parking ticket", "now": "2025-12-02T10:00:00",
     "expect": {"none": true}}
  ]
}
```

## Files

Each file record has these keys:

| Key | Value |
|---|---|
| `id` | A short name, unique in the pack. Cases and events refer to it. |
| `path` | The path below the home directory. No leading `/`, no `..`. Unique in the persona, ignoring case. |
| `mtime` | The modified time, `YYYY-MM-DDTHH:MM:SS`, read as UTC. |
| `kind` | One of the kinds below. |
| `facts` | Optional. `{"name": "literal"}`. The literal must be in the rendered file exactly as written. |

A fact is a value that a case can ask for. Use a literal that is easy to recognize, such as `"CAD 2,400"` or `"mac-arm64-release"`.
The renderer reads each file again after it writes the file. It rejects a fact when it does not find the literal.
`facts` works for each kind. To ask for a cell of a table or a row of a database, give that value a name in `facts`.

A case can ask for these fields and no others:

- each name in `facts`
- `total` and `meta:<key>` of a receipt
- `string:<text>` of a binary
- `format`, `cpu`, `symbol:<name>` and `string:<text>` of a program

### `receipt` (path ends in `.pdf`)

| Key | Value |
|---|---|
| `currency` | ISO code, for example `"EUR"`. Required. |
| `symbol` | Default `"$"`. |
| `symbol_after` | `true` puts the symbol after the number. |
| `number_style` | `"1,234.56"`, `"1.234,56"` or `"1 234,56"`. |
| `layout` | `"table"` (amounts in a right column) or `"inline"` (`label: amount`). |
| `charges` | `[["label", amount], ...]`. Required. The renderer adds these amounts to get the total. |
| `decoys` | `[["label", amount], ...]`. Amounts that are not part of the total, such as a deposit or an earlier balance. |
| `total_label` | The label of the total row, for example `"Amount paid (EUR)"`. |
| `total_sentence` | Use this in place of `total_label` to put the total in a sentence. Write `{total}` where the amount goes. |
| `total_position` | `"top"`, `"after_charges"` or `"bottom"`. |
| `header`, `footer` | Lists of text lines. |
| `meta` | `[["key", "value"], ...]`, for example `[["Check-in", "12 Feb 2024"]]`. |

Do not write the total anywhere in a receipt record. The renderer computes it.
A receipt gives these fields to cases: `total`, `meta:<key>` for each `meta` row, and each name in `facts`.
A receipt that uses `total_sentence` goes to the held-out split.

### `doc` (path ends in `.pdf`, `.docx`, `.md` or `.txt`)

| Key | Value |
|---|---|
| `title` | Required. |
| `sections` | `[{"heading": "...", "body": "...", "at": 0.0-1.0}]`. `heading` and `at` are optional. |
| `pages` | Optional. The renderer adds filler until a PDF has this number of pages. Maximum 80. |
| `filler` | Sentences that the renderer repeats as filler. Required when `pages` is set. |

`at` sets where a section goes in the filler. `0.0` is the start and `1.0` is the end. Use it to put one important sentence deep in a long document.

A `.docx` path gives a Word document. The title, each heading and each body become one paragraph each.

### `table` (path ends in `.csv`, `.tsv` or `.xlsx`)

`header`: a list of column names. `rows`: a list of rows.
A `.xlsx` path gives an Excel workbook with one sheet. Each cell is text.

### `json` (path ends in `.json`, `.jsonc` or `.jsonl`)

`content`: any JSON value. For `.jsonl`, `content` is a list and each item becomes one line.
`comments`: optional lines that become `//` comments at the top of a `.jsonc` file.

### `sqlite` (path ends in `.db` or `.sqlite`)

`tables`: `[{"name": "...", "columns": ["..."], "rows": [[...]]}]`.

### `text` (any path)

`content`: the full text. Use this kind for source code, logs, notes and configuration files.

### `binary` (any path)

`size`: bytes, maximum 4194304. `strings`: text that the renderer puts into the bytes, for example symbol names.
Each string gives the field `string:<text>` to cases.

### `archive` (path ends in `.zip`)

`members`: `[{"path": "handover/keys.txt", "content": "..."}]`. Each member is a text file in the archive.
A fact of an archive must be in the content of one member.

### `program` (any path)

A small executable file that the tools of the operating system can read. It does not run.

| Key | Value |
|---|---|
| `format` | `"macho"` (a macOS program) or `"elf"` (a Linux program). Required. |
| `cpu` | `"arm64"` or `"x86_64"`. Required. |
| `symbols` | Optional. Function names, for example `["kiln_present_scene"]`. The renderer adds `main`. |
| `strings` | Optional. Text in the program, for example `["Kiln demo reel build"]`. |

A program gives these fields to cases: `format` (`Mach-O` or `ELF`), `cpu`, `symbol:<name>` and `string:<text>`.
The value of `cpu` is the name that the `file` program prints: `arm64` or `x86_64` for Mach-O, `aarch64` or `x86-64` for ELF.
The format and the CPU are numbers in the file header. They are not text in the file.

### Encoding and compression

These two options work for `doc` (`.md`, `.txt`), `table` (`.csv`, `.tsv`), `json` and `text`:

- `"encoding": "utf-16"` or `"encoding": "latin-1"` writes the text in that encoding. The default is UTF-8.
- A path that ends in `.gz` gives a gzip file, for example `Logs/server.log.gz` or `exports/orders.csv.gz`.

### Files that need a decoder

A reader that knows only UTF-8 text, PDF and SQLite cannot read these files:
`.docx`, `.xlsx`, `.gz`, an `archive`, a `program` header, and text in UTF-16 or Latin-1.
Such a reader can get parts of some of them from the bytes: the member names of an archive, the symbols and the strings of a program, and the words of a Latin-1 file that have no letter with an accent.
The renderer puts the name of the decoder in the `decode` key of each case that expects such a file.
`eval/score.py` shows these cases in rows of their own.

A `.docx` path must have the kind `doc`. A `.xlsx` path must have the kind `table`.
The kind `binary` can have each path. Such a file is noise with that name, and it needs no decoder.
`encoding` is only for a file that the renderer writes as text.

### Companion documents

Write `{total:<receipt id>}` in any string of another file in the same pack.
The renderer puts the computed total of that receipt there, in the format of that receipt.
Use this for documents that repeat the amount of a receipt, such as a trip overview.
When a case asks for an amount, the receipt is the expected file. The companion document is not.

## Events

An event is one line of the activity log.

```json
{"t": "2025-03-04T16:20:00", "action": "build", "app": "Terminal", "cmd": "cmake --build --preset mac-arm64-release", "cwd": "Developer/kiln-wt/demo-reel", "outputs": ["dmg"]}
{"t": "2025-03-05T09:02:00", "action": "open", "app": "Preview", "file": "a3"}
```

- `t` and `action` are required. Use these actions: `open`, `edit`, `save`, `download`, `build`, `run`, `move`, `print`.
- `file` is one file id. `outputs` is a list of file ids that the event made.
- A file id refers to a file in the same pack. To refer to a file of a different pack of the same persona, write `<pack>:<id>`, for example `02-math:math-a4`. This form also works in `expect`.

## Cases

A case is one question with its expected answer.

```json
{"id": "mara-trips-01", "family": "lookup", "query": "how much was the flat in lisbon last spring", "now": "2025-06-10T09:00:00", "expect": {"file": "lisbon-receipt", "field": "total"}}
```

| Key | Value |
|---|---|
| `id` | Unique in the persona. Start it with the persona name. |
| `family` | See the table below. |
| `query` | The words that the person types. |
| `now` | The time of the question. Each case has its own `now`. |
| `verb` | Optional. Set it when the query is a command, for example `"open"`. A command acts on a file, so such a case cannot have `field`. |
| `pair` | Optional. The id of an earlier case. This case is then a second wording of that case. It must have the same expected answer, and it goes to the same split. |
| `reason` | Required for `activity` and `vague`. State which planted fact makes the answer correct. |
| `expect` | One of the shapes below. |

| Family | Meaning | `expect` |
|---|---|---|
| `lookup` | One file, or one value in one file, answers the query. | `{"file": id}` or `{"file": id, "field": name}` |
| `tie` | Two or more files answer the query equally well. | `{"any_of": [id, id]}` |
| `sum` | The answer is the total of a field in two or more files. | `{"sum": [id, id], "field": "total"}` |
| `none` | Nothing in the home answers the query. | `{"none": true}` |
| `activity` | Only the activity log can answer the query. | A file shape or `any_of`. Each target needs an event at or before `now`. |
| `vague` | The query is short or incomplete. The pattern of use decides the answer. | A file shape or `any_of`, plus `reason`. |

The renderer rejects a case when its file id is unknown, its field is not verified, or its family does not match its `expect`.

## Limits of the format

- The renderer does not find twin files. When two files in the correct folder answer a query equally well, the author must list both in `any_of`.
- `sum` adds only the `total` of receipts in one currency.
- The renderer checks that an expected value is in the expected file. It does not check that the value answers the query.
- The renderer does not check that a `none` case has no answer in a different pack.
- For `activity` and `vague`, the renderer checks only that `reason` is present. For `activity`, it also checks that an event touches each target at or before `now`.
- PDF files have one font and no images. A file that is only a cloud placeholder is not in the corpus.
- A Mach-O program is always for macOS 11.0 or later. A program has 8 bytes of instructions for each symbol.
- Each cell of a `.xlsx` file is text. A `.docx` file has plain paragraphs only.
- All files of a home exist at each `now`. The renderer does not hide a file whose `mtime` is later than `now`.

## Rules for the author

1. Invent all content. Do not use a real person, a real address or a real account number.
2. Write each query from the memory of the person, not from the file. A person remembers "that place in lisbon". A person does not remember `Reservation-HMX4K2.pdf`.
3. Do not repeat a word of 4 or more letters from the file name of the target in the query. `--check` prints a `LEAK` line for each case that does. Keep `LEAK` lines below one third of your cases.
4. Change the labels, the order and the position of the total between receipts. Use `total_sentence` in about one receipt in five.
5. Put decoy amounts in receipts. Put the name of a vendor one time in a long document that is about a different subject.
6. Give some files names that say nothing, such as `67543aac9a2a.pdf` or `scan_0042.pdf`.
7. Make the words of a query different from the words in the file when a person would do so. Example: the query says "macos" and the file says `mac-arm64`.
8. Include spelling errors in some queries.
9. Do not compute a sum or a total. If a document must show a receipt total, use `{total:<receipt id>}`.
10. Make each expected value the answer to its query. A query about a price expects an amount, not a name.
11. Make `none` cases near misses. Example: the vendor is in the home, but not for that city or that month.
12. Before you expect one file, look for twins: other files of the same course, class, project or run that answer the query equally well. If a twin exists, expect `any_of` with each of them.
13. For some `vague` cases, give the target file no event. Put the events on other files in the same folder, so that the pattern of use points to the folder.
14. When a file holds two or more values of one type (two cells, two marks, two fares), name in the query the one that you expect.
15. Make each time word agree with `now`. If `now` is a Wednesday, "tuesday" is the day before. Do not expect a value that the file gets after `now`.
16. Make each `reason` true for the whole home. Before you write "the only", look at the events of each pack.
17. When a case depends on the format or the CPU of a program, put a rival program for a different format or CPU in the same folder. Give each of them a path that does not name its format or its CPU.
18. Do not add a file that answers a case of a different pack.
19. In a Latin-1 file, put a name of two or more words in which each word has a letter with an accent, for example `Crêperie Hélène`. No other file has this name. Each `lookup` case that expects the file identifies it by this name, and the person types the name without accents: `creperie helene`.

## Second wordings

A case with `pair` is a second wording of an earlier case. The pack `90-from-memory.json` of each persona holds them.
Two writers make a second wording, so that it does not copy the words of the file:

1. A writer who reads the packs writes one memory note for each `lookup` case. The note states what the person remembers a long time later. It has no code, no file name, no exact amount and no exact date.
2. A second writer reads only the notes. This writer writes the query that the person types.

## Audit

An auditor who did not write the packs reads the whole home and gives each case one verdict:

- `ok`: the expected answer is the one correct answer to the query at the time `now`.
- `ambiguous`: a file that is not in the expected answer answers the query equally well.
- `wrong`: a different answer is better, or the value does not answer the query, or the `reason` is false.

Correct each case that is not `ok`, or remove it. Then audit the changed cases again.
