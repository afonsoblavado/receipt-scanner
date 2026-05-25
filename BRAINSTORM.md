# receipt-scanner — Production Readiness Brainstorm

> **Session date:** 22 May 2026  
> **Purpose:** Document all known gaps between the current V1 CLI and a version that could be considered production-ready (or at minimum, open-sourced / shared with others). This is a living document — update it as decisions are made.

---

## 1. Session Context

This brainstorm was conducted at the natural end of V1 development. The core pipeline is complete and working:

- OCR via Google Cloud Vision (images) or pdfplumber (Continente PDF invoices)
- Deskewing via OpenCV corner detection before OCR
- Coordinate-aware two-column layout reconstruction
- Store detection and routing to store-specific parsers
- Continente parser: physical receipts + online invoice PDFs (Fatura Recibo)
- Pingo Doce parser: full format coverage
- Discount tracking with gross_up semantics (Continente POUPANÇA / DESCONTO DIRETO) and non-gross_up semantics (Pingo Doce Poupança Imediata)
- Terminal review step using Rich (read-only, confirm/abort)
- SQLite database with three-table schema (receipts, products, purchases)
- 239 unit tests passing (+ 5 integration tests guarded behind the `integration` marker)
- Docker container scaffolding (Dockerfile and docker-compose.yml exist but are empty)

---

## 2. Intended Use and Audience

### Current
- Single user (the developer), personal tool
- Used weekly after grocery shopping
- Workflow: take phone photo → transfer to PC → run `python main.py receipt.jpg`

### Near future
- Possibly shared with 1–2 friends
- Available publicly on GitHub

### Longer term
- Open-source project for others to self-host
- Potential small-fee hosted version (offset Google Vision API costs ~$1.50/1000 calls beyond free tier)

---

## 3. What Does "Production Ready" Mean Here?

The three outcomes the developer explicitly selected as defining "done":

1. **It reliably scans every receipt I throw at it without needing manual fixes after the fact.** — This means OCR corrections, price fixes, and name corrections need to be possible before or immediately after the scan, not via raw SQL later.

2. **It has a proper UI so the terminal is not required.** — The target users (the developer on a weekly basis, and eventually friends) should not need to type CLI commands or understand what a virtual environment is.

3. **The data quality is good enough that the analytics can be trusted.** — The product enrichment table (pretty_name, category, nutrition) needs to be fully populated, and corrections to OCR errors must be easy enough that they actually happen rather than being deferred indefinitely.

---

## 4. Gap Analysis — Full Detail

### 4.1 Review Step Is Read-Only (Highest Impact Gap)

**Current state:**  
The review step in `review/reviewer.py` displays a Rich table in the terminal and offers a binary choice: confirm (`y`) or abort (`N`). There is no way to edit any value during the review.

**Pain point:**  
OCR mistakes do happen. When the user accepts a receipt that has a wrong price, wrong name, or wrong weight, the only correction path is opening VS Code's SQLite Viewer and running a raw SQL UPDATE. That is not user-friendly and creates a friction so high that corrections often don't get made — meaning corrupted data accumulates silently in the database.

**Specific examples of things that cannot currently be corrected at review time:**
- A product name misread by OCR (e.g. `FRANG0 PEITO` instead of `FRANGO PEITO` — zero vs letter O)
- A price field where OCR confused digits (e.g. `4,99` read as `4,59`)
- A weight field that was not extracted because the weight token was in an unexpected format
- A product that was incorrectly split into two rows (or merged when it should be two)

**Why this is architecturally solvable without a pipeline rewrite:**  
The Phase 2 migration path is already fully designed and documented in `review/reviewer.py`. The seam is clean. Adding editable review requires changes to exactly three files and nothing else:

- `review/reviewer.py` — change `review_receipt()` return type from `bool` to `tuple[bool, list[ParsedItem]]`; add the editing UI between the display step and the confirm prompt; return the user-modified items alongside the bool.
- `batch/processor.py` — unpack the new return value in `handle_processing()` and forward the modified `items` list to `commit_receipt()` instead of `parsed.items`.
- `main.py` — no public signature changes; `handle_processing()` absorbs the updated return value internally.

The entire OCR pipeline, all parsers, `ParsedReceipt`, `commit_receipt()`, the full database layer, and all 239 existing tests are completely untouched.

**Technology options for the editing UI (to decide later):**
- **Textual TUI** — a terminal-native editable table. No web server, no browser. Works in the same terminal session as the rest of the CLI. The Rich display step could remain; the Textual widget replaces the y/N confirm prompt.
- **Streamlit page** — a temporary local web page that pops up in the browser for each review. More visual, but requires the user to have a browser open and adds the complexity of a web server lifecycle tied to CLI execution.
- **FastAPI endpoint** — overkill for single-user local use, but appropriate if V2 (web UI) is developed first and review becomes just another page in the web app.

**Interim workaround (already available, not always known):**
- `--no-review` flag or `RECEIPT_NO_REVIEW=1` env var to accept everything automatically
- Manual SQL UPDATE via VS Code SQLite Viewer for post-hoc corrections
- Re-processing is blocked by the `UNIQUE CONSTRAINT (image_path)` on receipts — to re-process, the receipt row must be deleted first (CASCADE deletes all purchases), then re-scanned

---

### 4.2 Phone-to-PC Transfer Friction

**Current state:**  
The user must manually transfer the photo from their phone to the PC before running the CLI. No automated watch-folder or ingestion pipeline exists.

**Pain point:**  
This is a weekly task. The photo transfer is the slowest, most mechanical part of the workflow. If it requires opening a cable connection or manually copying from a cloud folder every time, the tool will feel like a chore rather than a utility.

**Options to reduce friction (roughly ordered by implementation effort):**
1. **OneDrive/Google Drive shared folder** — user drops photos into a shared folder on the phone; the PC watches that folder. Zero development required, purely a setup/configuration step. The `--batch data/receipts/` command already supports folder input.
2. **Watch mode** (`--watch data/receipts/`) — use Python's `watchdog` library to monitor a folder and auto-process new files when they land. The user transfers the photo once; processing happens automatically. Very low dev effort on top of the existing `collect_image_paths` + `handle_processing` logic.
3. **Local web upload form** — a minimal FastAPI or Flask endpoint that accepts a file upload and triggers `parse_receipt()`. The user browses to `http://localhost:8000` on any device on the same WiFi network and uploads the photo directly from their phone's browser. This is the cleanest UX but also the highest development effort.
4. **WhatsApp / Telegram bot** — send the photo to a bot; the bot calls the pipeline. Mentioned in the V6 roadmap. Highest effort, requires a hosted server.
5. **QR code pairing** — the CLI generates a QR code pointing to a temporary local upload server. User scans the QR on their phone and uploads directly. Novel UX, medium effort.

**Prerequisite for most options:** The user needs some way to get the photo onto the machine where the pipeline runs. If the tool eventually moves to a hosted server (V3), this problem dissolves — the phone uploads directly to the server.

---

### 4.3 Data Enrichment Is Barely Started

**Current state:**  
The `products` table has columns for `pretty_name`, `category`, `weight`, `energy_kcal`, `fat`, `saturated_fat`, `carbohydrate`, `sugars`, `fibre`, `protein`, and `salt`. These are populated manually via raw SQL UPDATE in VS Code SQLite Viewer, then propagated to purchases via `python main.py --enrich`.

As of the brainstorm session (May 2026), enrichment is **barely started**. Most product rows have `NULL` in all enrichment columns. Category is defaulted to `'uncategorised'` for all purchases until enrichment is run.

**Why this blocks the "trust the analytics" goal:**  
Without category information, the most natural queries ("how much did I spend on meat this month?", "what's my weekly dairy spend?") are impossible. Without pretty names, any export or report shows raw OCR strings like `FRANGO PEITO ATP PD` instead of something readable. Without nutrition data, any health-oriented analysis is impossible.

**The enrichment workflow today is a high-friction loop:**
1. Scan a receipt → new `raw_name` values appear in `products` with all NULL fields
2. Open VS Code SQLite Viewer → find the new rows → type raw SQL UPDATEs for each
3. Run `python main.py --enrich` to propagate to purchases
4. Repeat for every new product seen

**Problems with this loop:**
- Requires knowing SQL UPDATE syntax
- VS Code SQLite Viewer has no inline editing UX (you type in a query panel)
- Easy to make typos in product names
- No way to see all `'uncategorised'` products in a single useful view without writing a SELECT
- No way to copy enrichment from a known similar product (e.g. same product, different weight token)

**What a better enrichment workflow looks like:**
- A terminal-driven enrichment mode: `python main.py --enrich-interactive` shows each unenriched product one by one and prompts for category (with a pick-list), pretty name, and weight
- A web-based product editor where all `NULL`-enrichment products appear in a table and can be inline-edited
- Fuzzy matching suggestions: when a new product looks similar to an already-enriched one (e.g. `FRANGO PEITO ATP PD 0.500G` vs `FRANGO PEITO ATP PD 0.400G`), auto-suggest copying the enrichment

**OCR inconsistency creating duplicate product rows:**  
The same physical product can appear as `400G` or `400 G` (with a space before the unit) depending on the OCR scan quality. Because `(raw_name, store)` is the unique key, these create two separate product rows that both need to be enriched separately, and they will never be merged automatically. This is a documented known limitation that requires manual SQL to fix (`UPDATE products SET raw_name = '...' WHERE ...` followed by deleting the duplicate row).

A product alias / merge mechanism would let the user say "these two raw_names are the same product" without needing SQL.

---

### 4.4 No Analytics Surface

**Current state:**  
The only way to see the data is:
1. `python main.py --export` — writes a timestamped CSV to `data/exports/`
2. Direct SQL queries in VS Code SQLite Viewer
3. The Jupyter notebooks (`main-test.ipynb`, `sandbox-ocr-improvement.ipynb`) — used during development, not polished for use

**What "trusting the analytics" actually requires:**  
At minimum, a user should be able to ask: "How much did I spend last month by category?" without knowing SQL or loading a CSV into a spreadsheet. Even a simple terminal report would make the tool feel useful.

**Possible analytics outputs (ordered by effort):**
1. **`--report` CLI flag** — prints a spending summary to the terminal (this week, this month, all time) broken down by category, using Rich tables. Very low effort on top of the existing infrastructure. Uses `get_all_purchases()` which already returns all rows as Pydantic models.
2. **CSV enrichment** — the export already exists. The blocker is that enrichment is barely started. Once categories and pretty names are populated, the CSV is already useful in Excel or Google Sheets.
3. **Jupyter analysis notebook** — a polished notebook (separate from the dev notebooks) that loads the database and produces charts using pandas/matplotlib. No server required, no deployment.
4. **Streamlit dashboard** — a web page that auto-refreshes from the SQLite file. Good local option; does not require deployment.
5. **Full web app with embedded dashboard** — natural endpoint of V2/V3.

---

### 4.5 Post-Accept Correction Workflow

**Current state:**  
If a user accepts a receipt during review and later notices an error (wrong price, wrong name, wrong weight), the correction path is:
- Open VS Code SQLite Viewer
- Find the row(s) in question
- Type a raw SQL UPDATE

If the error was in the product name (which is the `(raw_name, store)` key), the correction is even harder because the `products` table needs to be updated, the `purchases` rows need to be updated, and any duplicate product rows need to be merged or deleted.

There is no undo. There is no "delete this receipt and rescan it" command (though it can be done manually: delete the receipt row, which CASCADE deletes all purchases; then rescan the image).

**What would help:**
- `python main.py --delete-receipt <image_path>` — removes the receipt and all its purchases from the database; confirms before executing
- `python main.py --rescan <image_path>` — delete + rescan in one command
- A corrections log — somewhere to track what was manually corrected so the same errors can inform future parser improvements

---

### 4.6 Installation Complexity for New Users

**Current state:**  
To run this tool, a new user needs to:
1. Clone the repo
2. Create a Python virtual environment
3. Install all packages from `requirements.txt`
4. Create a Google Cloud project
5. Enable the Cloud Vision API
6. Create a service account and download the JSON key
7. Create a `.env` file with `GOOGLE_APPLICATION_CREDENTIALS`, `DATABASE_URL`, and `ENV`
8. Run `python main.py receipt.jpg`

This is a reasonable setup for a developer, but it is a high barrier for non-technical users (e.g. a friend who wants to use the tool).

**Docker reduces this to steps 4–7 + `docker compose up`**, but Docker is not fully configured yet (Dockerfile and docker-compose.yml are empty placeholders).

**What would reduce friction for others:**
- A complete, working Dockerfile and docker-compose.yml
- A setup wizard (`python main.py --setup-wizard`) that walks through the `.env` file creation step by step
- A detailed SETUP.md (separate from README.md) with screenshots
- For a hosted service model: the user never deals with credentials — they just use an account on the hosted instance

---

### 4.7 Missing Stores

**Lidl:**  
`parsers/lidl_parser.py` exists but is completely empty. The store is in the validator's supported set. The developer shops at Lidl infrequently, so this is not blocking V1 completion. However, if the tool is open-sourced, Lidl is a major Portuguese supermarket chain and users will expect it.

**El Corte Inglés:**  
`parsers/elcorteingles_parser.py` does not exist at all. The store is in the validator's supported set. The developer rarely shops there — not a V1 concern.

**What "adding a new store" requires:**
1. One new parser class inheriting `BaseParser` with `parse_items()`, `parse_date()`, and `parse_total()` implemented
2. One entry in `STORE_IDENTIFIERS` in `batch/processor.py`
3. One OCR fixture file in `tests/fixtures/`
4. Test coverage in `tests/`

Nothing else in the pipeline changes. This is by design (open/closed principle in the architecture).

---

### 4.8 Docker Is Unfinished

**Current state:**  
`Dockerfile` and `docker-compose.yml` are empty files. The architecture documentation mentions Docker as a goal (developer wants to learn Docker properly), but it has not been implemented.

**Why it matters:**  
- Docker is listed as a V1 deliverable in the architecture principles ("Docker used for reproducibility — the app should run identically on any machine")
- For open-source distribution, Docker is the simplest way to let others run the tool without setting up a Python environment
- The `--no-review` flag and `RECEIPT_NO_REVIEW=1` env var already support headless/non-TTY runs that Docker would require

**What a working Dockerfile would need:**
- Python base image (3.11 or 3.12)
- System packages for OpenCV (`libglib2.0`, `libsm6`, `libxrender1`, `libxext6`, `libgl1-mesa-glx`) — OpenCV cannot run headless without these
- Copy and install `requirements.txt`
- Mount points for: the `.env` file, the Google credentials JSON, and the `data/` folder
- The `DATABASE_URL` pointing to a mounted volume so the SQLite file persists between container runs
- The `GOOGLE_APPLICATION_CREDENTIALS` pointing to the mounted credentials JSON

**What docker-compose.yml would add:**
- Named volumes for `data/` and `logs/`
- Environment variable wiring from a host `.env`
- Optionally: `RECEIPT_NO_REVIEW=1` baked in (since Docker runs are headless)

---

### 4.9 Database Is Not Backed Up

**Current state:**  
The SQLite database file is stored in the project directory (path from `DATABASE_URL` in `.env`). There is no backup, export schedule, or migration tooling.

**Risks:**
- If the disk dies or the file is accidentally deleted, all purchase history is gone
- There is no migration framework (Alembic) — schema changes require manual `ALTER TABLE` (one was documented in the CONTEXT.md: `ALTER TABLE purchases ADD COLUMN discount REAL NOT NULL DEFAULT 0.0;`)
- Moving to PostgreSQL (V3 plan) will require a manual data migration

**What would help:**
- A periodic `--backup` command that copies the SQLite file with a timestamp
- Alembic integration for schema migrations (deferred to V2/V3 since SQLite migrations are simple enough to do by hand for now)
- The existing `--export` command already produces a CSV which serves as a lightweight backup of the purchases table

---

### 4.10 Logging Exists But Is Not Monitored

**Current state:**  
A rotating log file is written to `logs/receipt-scanner.log` (5MB cap, 3 backups). Log format includes timestamp, level, and module name. DEBUG level is written to file; INFO and above to terminal.

**Gap:**  
There is no mechanism to alert the user when something went wrong silently. For example:
- A receipt was auto-processed (`--no-review`) and had items flagged with warnings — the warnings appear in the terminal if review runs, but in `--no-review` mode the user never sees them
- A receipt was processed and the total did not match — the mismatch is shown during review but is not persisted anywhere for later inspection
- Parse warnings for individual lines (lines the parser could not understand) are logged at WARNING level — the user would need to read the log file to see them

**What would help:**
- A `--check-last-run` flag that reads the log file and surfaces any warnings from the most recent processing session
- Persisting `total_match_status` and `warn_count` on the receipt row (currently `receipts` table has no such columns) so a query can show "which receipts had problems?"
- A summary email / notification after automated batch processing (for future hosted use)

---

### 4.11 No Way to Audit Parsed OCR Text

**Current state:**  
`receipts.ocr_text` stores the fully processed OCR string (post-deskew, post-Vision, post-layout-reconstruction). This is good. It means receipts can be reprocessed if the parser is improved.

**Gap:**  
There is no CLI command to view the stored `ocr_text` for a specific receipt. If a parsed item looks wrong and the user wants to see the raw OCR text the parser received, they must use SQL. The `--rescan` idea from 4.5 implies re-running OCR (spending an API call), but actually the stored `ocr_text` could be re-parsed without any API call.

**What would help:**
- `python main.py --show-ocr <image_path>` — prints the stored `ocr_text` for that receipt
- `python main.py --reparse <image_path>` — re-runs only the parser step using the stored `ocr_text` (no OCR call, no Vision API cost); useful when the parser is improved and you want to update old receipts

---

## 5. The Official Roadmap (from CONTEXT.md)

This is the roadmap as written in the project context document. Reproduced verbatim.

> Do not implement — future context only.

| Version | Description |
|---|---|
| **V1 (current)** | CLI + SQLite + local Docker |
| **V2** | FastAPI backend + simple web UI (Streamlit or React) for uploading receipts |
| **V3** | PostgreSQL + deployed container (Railway or Render) |
| **V4** | Multi-user support (family sharing) |
| **V5** | Product normalisation, price tracking over time, consumption analytics |
| **V6** | Mobile integration or WhatsApp receipt forwarding |

---

## 6. Known Technical Debt and Deferred Features (from CONTEXT.md)

These are features or decisions that were explicitly deferred during V1 development, documented as "dormant" or "future" in the codebase.

### Dormant: weight stripping from `raw_name`

`_strip_weight_from_name()` in `parsers/base_parser.py` is marked `⚠ DORMANT`. It exists to remove standalone weight tokens (e.g. `400G`) from product names. The decision not to strip them is intentional: if `400G` is stripped, then `COGUMELOS CNT LAMINADOS 400G` and `COGUMELOS CNT LAMINADOS 1KG` would collapse to the same `raw_name`, causing the wrong `products.weight` to be silently inherited. The function exists so that if the product identity model changes in V5, stripping can be re-activated in one place.

### Dormant: NxWG full-token preservation in name

At each NxWG parse site in `continente_parser.py` and `pingo_doce_parser.py`, the original single-line code `clean_name = self.clean_product_name(name_part)` (which did NOT strip the NxWG token from the name) is preserved inside a `⚠ DORMANT ALTERNATIVE` box alongside the active multiplier-stripping code. If the product identity model changes, re-activating this is a one-line change per parser.

### Dormant: NU token preservation in name

Same box pattern in `pingo_doce_parser.py`. Currently NU tokens are stripped; the dormant alternative preserves them.

### Deferred: Lidl parser

`parsers/lidl_parser.py` is an empty stub. Needs: at least one real OCR fixture + parser implementation.

### Deferred: El Corte Inglés parser

File does not exist. Will be added when real OCR samples are collected.

### Deferred: `click` or `typer` for CLI

Currently using `argparse` (stdlib). The module docstring in `main.py` explicitly notes: "If the CLI grows significantly in V2, Click or Typer would be better choices." This is appropriate for V1 scope but becomes relevant the moment a web UI requires a separate command-line entry point or the CLI gains subcommands.

### Deferred: Alembic migrations

All schema changes so far have been done via raw `ALTER TABLE` statements. For V2/V3, Alembic should be introduced to track schema history formally.

### Deferred: PostgreSQL migration

`SQLAlchemy` is used throughout (no raw SQL), so the migration path exists. The `connect_args={"check_same_thread": False}` argument in `db.py` is already guarded behind an `if DATABASE_URL.startswith("sqlite")` check to ensure it is not passed to PostgreSQL. Full migration requires: set up a PostgreSQL instance, point `DATABASE_URL` at it, run `init_db()` to create tables, and migrate data from SQLite via CSV export/import or a direct ETL script.

### Deferred: OCR confidence score

Google Cloud Vision returns per-symbol confidence scores in its response. These are currently ignored. Adding a low-confidence warning (e.g. flag any item whose OCR confidence is below 0.80 on any character) would help the user identify likely misreads before they are saved to the database.

### Deferred: HEIC support

`SUPPORTED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".pdf"}`. iPhone photos are HEIC by default. iOS can be set to save as JPEG, but this is a source of confusion for new users. Adding HEIC support via `Pillow` would eliminate a category of "why doesn't my photo work?" issues.

### Deferred: `--report` command

No spend report exists. The `--export` CSV export is the only output for analysis. A `--report` CLI flag would use `get_all_purchases()` (already available) and render a Rich table summary in the terminal.

---

## 7. The Phase 2 Review Editing Seam — Exact Migration Path

Because this is the highest-impact gap and the migration path is already designed in the codebase, the exact file changes are documented here for future reference.

### Current flow (Phase 1)

```
parse_receipt(image_path)
    → ParsedReceipt (items not yet in DB)
          ↓
review_receipt(parsed, auto_confirm=...) → bool
    (read-only table display → y/N prompt)
          ↓ (if True)
commit_receipt(parsed)
    → uses parsed.items as-is
          ↓
ProcessingResult(success=True)
```

### Target flow (Phase 2)

```
parse_receipt(image_path)
    → ParsedReceipt (items not yet in DB)
          ↓
review_receipt(parsed, auto_confirm=...) → tuple[bool, list[ParsedItem]]
    (editable table → user can change raw_name, price, weight, discount)
    (returns confirmed + MODIFIED items list)
          ↓ (if True)
commit_receipt(parsed, items_override=modified_items)
    → uses the modified items, not parsed.items
          ↓
ProcessingResult(success=True)
```

### Files to change

**`review/reviewer.py`**
- Change `review_receipt()` return type: `bool` → `tuple[bool, list[ParsedItem]]`
- Add editing UI between `display_receipt_table()` and the y/N prompt
- Return `(confirmed, modified_items)` instead of just `confirmed`
- Auto-confirm path returns `(True, parsed.items)` unchanged

**`batch/processor.py`**
- In `handle_processing()`: unpack `(confirmed, modified_items) = review_receipt(...)`
- Pass `modified_items` to `commit_receipt(parsed)` — `commit_receipt` needs a new optional `items_override` parameter
- Or: mutate `parsed.items` in-place before calling `commit_receipt(parsed)`

**`main.py`**
- No changes to the public signature of `handle_processing()`
- The return value unpacking is internal to `handle_processing()`

**Everything else:** unchanged. All parsers, `ParsedReceipt`, the entire database layer, and all 239 tests are unaffected.

---

## 8. Priority Matrix

Based on the brainstorm session, here is a suggested priority order for what to tackle to reach "production ready":

| # | Gap | Impact | Effort | Priority |
|---|---|---|---|---|
| 1 | **Inline review editing** (4.1) | Very High — eliminates the raw SQL correction path | Medium — seam is designed, needs UI choice | **First** |
| 2 | **Docker completion** (4.8) | High — V1 deliverable; needed for open-source distribution | Medium — write Dockerfile + compose; test OpenCV headless | **Second** |
| 3 | **`--report` CLI command** (4.4 partial) | High — makes the tool feel useful day-to-day | Low — use existing `get_all_purchases()` + Rich table | **Third** |
| 4 | **Phone transfer friction** (4.2) | High — weekly friction point | Low–Medium depending on approach (watch folder vs upload form) | **Fourth** |
| 5 | **Better enrichment workflow** (4.3) | High — analytics are blocked without it | Medium — interactive CLI prompt or simple web form | **Fifth** |
| 6 | **`--delete-receipt` / `--reparse`** (4.5 / 4.11) | Medium — quality-of-life for corrections | Low — straightforward CLI additions | **Sixth** |
| 7 | **OCR confidence score surface** (6 deferred) | Medium — helps catch OCR errors before accept | Low–Medium — Vision API already returns confidence | **Seventh** |
| 8 | **HEIC support** (6 deferred) | Medium — relevant for any iPhone user | Low — Pillow conversion | **Eighth** |
| 9 | **Lidl parser** (4.7) | Medium — relevant for open-source audience | High — needs real receipts and a full parser implementation | **Ninth** |
| 10 | **Alembic migrations** (6 deferred) | Low (V3 concern) | Medium | **Later (V3)** |
| 11 | **PostgreSQL migration** (6 deferred) | Low (V3 concern) | Medium | **Later (V3)** |
| 12 | **Multi-user / hosted** (V4) | N/A for personal use | Very High | **V4** |

---

## 9. Open Questions (unresolved as of brainstorm)

1. **Which UI for inline review editing?** Textual TUI (terminal-native, no browser), Streamlit (local web, auto-open browser), or wait until the FastAPI V2 web UI is built and put the editor there?

2. **Watch folder or upload form?** For the phone-to-PC transfer, is `--watch` (auto-process on file arrival) sufficient, or is the overhead of a local web upload server worth it for the UX benefit?

3. **When to tackle Docker?** It is a V1 deliverable per the architecture doc, but the Dockerfile is empty. Is Docker needed before open-sourcing, or can the first public version rely on the manual venv setup with a clear SETUP.md?

4. **Enrichment first, or analytics first?** There is a chicken-and-egg: analytics are not useful until enrichment is done, but enrichment tooling is needed to make enrichment achievable. Which to build first?

5. **Near-duplicate product handling strategy for open-source.** OCR inconsistencies like `400G` vs `400 G` will affect every user differently. Should this be solved with an alias/merge feature, or by making the parser more robust at normalising weight-token spacing before constructing `raw_name`?

6. **API cost model for hosted / multi-user.** Google Vision charges ~$1.50 per 1000 images beyond the 1000 free/month tier. For a hosted service, this needs either a per-user billing model, a prepay credit system, or a move to a different OCR backend (Tesseract for offline, though accuracy would be lower on Portuguese receipt text).

---

## 10. Architecture Invariants That Must Be Preserved Through Future Changes

These principles are documented throughout the codebase and must not be violated as new features are added:

1. **`main.py` stays thin.** No business logic in the CLI entry point. All operations delegated to modules.
2. **`repository.py` is the only file that touches the database.** No other file imports `SessionLocal` or opens sessions.
3. **Parsers return `list[ParsedItem]`, not `list[PurchaseCreate]`.** Parsers must not need `receipt_id`, `date`, or `store`. The repository assembles `PurchaseCreate` internally.
4. **`parse_receipt()` and `commit_receipt()` remain separate.** The parse → review → commit seam must be preserved for any UI to sit in the middle.
5. **`OcrResult` is the OCR layer's public output type.** Both `vision_client.py` (image path) and `pdf_extractor.py` (PDF path) return `OcrResult(text=...)`. All downstream layers are input-source agnostic.
6. **Adding a new store parser requires only two things:** one new class + one entry in `STORE_IDENTIFIERS`. Nothing else changes.
7. **`raw_name` is always uppercase.** OCR inconsistency requires this for consistent `(raw_name, store)` key matching.
8. **Monetary rounding uses `Decimal` + `ROUND_HALF_UP`, never Python's built-in `round()`.** Banker's rounding (round-half-to-even) gives counterintuitive results for currency values at the 0.5-cent boundary.
9. **`image_path` stored in POSIX format.** Cross-platform compatibility between Windows host and Linux Docker container requires `image_path.resolve().as_posix()`.
10. **`weight_from_name` flag drives automatic `products.weight` population.** Only weights that come from a token embedded in the product name (package weights) are stored in the products table automatically. Till weights (decimal kg from quantity lines) are purchase-specific and must not be auto-stored as canonical package weights.

---

*End of brainstorm document. Created 22 May 2026.*
