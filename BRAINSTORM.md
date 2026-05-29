# receipt-scanner — Production Readiness Brainstorm

> **Sessions:** 22 May 2026 (initial brainstorm) · 25 May 2026 (OCR correction feature design and architecture)  
> **Purpose:** Document all known gaps between the current V1 CLI and a version that could be considered production-ready (or at minimum, open-sourced / shared with others), and serve as the handoff specification for the highest-priority feature. This is a living document — update it as decisions are made.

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

### 4.1 No OCR Correction Step Before Parsing (Highest Impact Gap)

**Current state:**  
After OCR extracts text from a receipt image (or PDF), the pipeline goes directly to store detection and parsing. The user never sees the raw OCR text before the parser processes it. The first human checkpoint is the read-only Rich review table, which shows *parsed items* — the already-derived output — not the source text that produced them.

**Why editing parsed items after parsing is the wrong abstraction:**  
The intuitive fix is to let the user edit `raw_name`, `price`, `weight`, and `discount` in the review table after parsing. This solves simple corrections (a misread letter in a product name, a wrong digit in a standalone price). But it cannot solve the structural errors that matter most:

- **Misread quantity multiplier:** `3*90G` read as `8*90G` → the parser emits 8 rows instead of 3. There is no `ParsedItem` field to edit — you would have to delete 5 rows and the review table cannot do that.
- **Completely garbled line:** the parser silently drops the item. There is no row to edit because the item was never produced.
- **Corrupted quantity/price line:** `1,015 X 2,49  2,53` read as `1,015 X 249  2,53` → the parser computes wrong weight, price_unit, and total_price from corrupt input. Editing three derived `ParsedItem` fields one-by-one is fragile compared to fixing the single source character.

**The correct solution: edit the OCR text before the parser runs.**  
If the user can see and correct the raw extracted text before parsing begins, all three classes of structural error above are solved at the source:
- Fix `8*90G` → `3*90G` in the text → parser emits 3 rows, correctly
- Add a line the OCR missed → parser picks it up as a new item
- Fix `249` → `2,49` in the qty line → parser computes correct weight and price_unit

After the user submits the corrected text, the **full existing pipeline runs unchanged**: store detection → parser → Rich review table → confirm/abort → database commit. The correction step is inserted before the parser, not after.

**Decision: FastAPI ephemeral server.**  
A local FastAPI server starts, opens a browser tab with a text editor pre-filled with the OCR output, waits for the user to submit, and shuts down. Critically, this is not a dead-end implementation: the same FastAPI server is the foundation of V2 (full web UI). No code is thrown away — it compounds forward. See **Section 7** for the complete architecture, module map, impediments, and testing strategy.

**Workaround until this is implemented:**
- `--no-review` / `RECEIPT_NO_REVIEW=1` bypasses all interactive steps (the OCR editor will also respect this flag once implemented)
- Manual SQL UPDATE in VS Code SQLite Viewer for post-hoc corrections
- Re-processing: delete the receipt row (CASCADE deletes all purchases) → re-scan the image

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

### 4.12 Duplicate Receipt Handling

**Context:**  
The database has a `UNIQUE CONSTRAINT` on `receipts.image_path`. `save_receipt_with_items()` in `repository.py` performs a pre-check SELECT before INSERT; if the row already exists it raises `DuplicateReceiptError` with a human-readable message including the existing receipt's `id` and `date`. A race-condition fallback also catches SQLAlchemy `IntegrityError` and re-raises as `DuplicateReceiptError`. This means duplicate protection is already airtight at the data layer.
---

**Options 2 and 3 — deferred to future iterations.**  
The two sections below document the analysis and design decisions needed before a team can implement them. They are written at spec-level detail so that a developer picking them up has enough context to begin without a separate architecture session.

---

#### Option 2 — `--replace` Flag (Force Reprocessing)

**What it is:**  
A new CLI flag `--replace` that, when combined with a batch or single-image invocation, deletes the existing receipt from the database and re-inserts it after re-running the full pipeline (OCR → parse → review → commit). The user workflow is: `python main.py --replace path/to/receipt.jpg`.

**Why it is needed:**  
There are three legitimate reasons to reprocess a receipt that is already in the database:

1. **Parser improvement:** A parser bug was fixed (e.g., a malformed discount line was previously producing a zero-value item). The stored `ocr_text` could be re-parsed, but currently there is no mechanism to trigger that without touching SQL directly.  
2. **OCR deskew improvement:** The deskew algorithm was tuned; the stored text from a tilted receipt is wrong. The user wants to re-run OCR on the original image with the improved algorithm.  
3. **Manual correction via OCR editor (Section 7):** Once the FastAPI OCR editor is live, a user may want to go back to a receipt they submitted months ago, correct a mis-parsed line, and resubmit — which means replacing the stored data.

**Design: What files change**

| File | Change |
|---|---|
| `main.py` | Add `--replace` flag to `build_arg_parser()`. Forward it as `replace: bool` to `handle_processing()`. |
| `batch/processor.py` | Add `replace: bool = False` parameter to `handle_processing()` and `commit_receipt()`. When `replace=True` and a `DuplicateReceiptError` is caught, call `delete_receipt(image_path)` before retrying `save_receipt_with_items()`. The retry is NOT a loop — it is a single atomic delete-then-insert. |
| `database/repository.py` | Add `delete_receipt(image_path: str) -> bool` — DELETE the `receipts` row whose `image_path` matches. Returns `True` if a row was deleted, `False` if not found. With `ON DELETE CASCADE` on `purchases.receipt_id`, all purchases are deleted automatically. Product rows are NOT deleted — products are shared across receipts. |
| `database/db.py` | Verify that `purchases.receipt_id` has `ON DELETE CASCADE` (it should already, but confirm). |

**Design: Transaction semantics**  
The delete-then-insert must happen inside a single database transaction, or a crash between the two leaves the receipt deleted without a replacement. The cleanest approach is to extend `save_receipt_with_items()` to accept an optional `replace: bool` parameter. When `True`, the function issues a DELETE inside the same `Session` context before the INSERT, so both operations commit together or both roll back.

Alternative: two calls — `delete_receipt()` followed by `save_receipt_with_items()` — but this introduces a time window where the receipt does not exist. That is acceptable for a single-user SQLite deployment but is not safe for V3+ (PostgreSQL, multi-user). Wrapping in a single transaction is the correct choice for V3-forward compatibility.

**Design: `--replace` scope**  
An ambiguity that must be resolved before implementation:

- Does `--replace` apply to all images in a batch invocation, or only to images that happen to be duplicates?  
- Can `--replace` be used with a folder (`--batch`), or only with individual image files?  
- If the user specifies `--replace` but the receipt is NOT in the database, does it just proceed normally (replace → not found → insert) or raise an error?

The recommended default answers (to be confirmed by the product owner):
1. `--replace` applies to any image in the batch that happens to be a duplicate. Non-duplicate images in the same batch are processed normally.  
2. `--replace` works with both individual files and `--batch`.  
3. If the receipt is not in the database, `--replace` is a no-op for that file; the receipt is simply inserted.

**Design: Enrichment after replace**  
When a receipt is deleted and re-inserted, the `purchases` rows for that receipt are recreated. Any enrichment data (`products.canonical_name`, `products.category`) that was applied to the products of that receipt may or may not still be valid after re-parsing. The current enrichment model applies enrichment at the product level (keyed on `products.raw_name`), so enrichment is inherited automatically on re-insert if the `raw_name` did not change. If re-parsing produces a different `raw_name` (e.g., a fix to the item parser changes how a product name is cleaned), the product row will be a new, unenriched row.

This means the user should run `--enrich` after `--replace` if they suspect raw names have changed. This should be documented in the CLI help text for `--replace`.

**Impediments and challenges:**

1. **Transaction design in `repository.py`:** `save_receipt_with_items()` currently opens a SQLAlchemy `Session` internally. Adding `replace=True` logic means the delete must happen inside that same session. This requires restructuring the function signature but does not break the repository pattern.  
2. **CASCADE constraint:** `ON DELETE CASCADE` on `purchases.receipt_id` must be verified. SQLite and SQLAlchemy have known quirks with CASCADE: it must be declared in the ORM model AND `PRAGMA foreign_keys = ON` must be set at connection time. The current codebase may or may not have the PRAGMA set — this must be checked before implementation.  
3. **Enrichment propagation:** Described above. The user must know to run `--enrich` after `--replace`.  
4. **Audit trail:** After `--replace`, there is no way to recover the previously stored data. If the re-parse produces worse results than the original, the user has lost the original parse. A future "receipt history" table (out of scope for V3) would address this. For now, this risk should be documented in the CLI help text.  
5. **Interaction with OCR editor (Section 7):** Once the FastAPI OCR editor is live, `--replace` should optionally open the editor for the existing `ocr_text` before re-parsing, not re-run OCR. This requires a new code path: `--replace` without `--force-reocr` uses stored `ocr_text`; `--replace --force-reocr` runs the Vision API again. These flags do not need to be implemented simultaneously — they can be added in order.  
6. **Batch confirmation:** Running `--replace --batch data/receipts/` on a folder with 200 receipts that are all already in the database would delete and re-insert all 200 rows. This is a destructive operation and should require explicit confirmation (`--yes` or `--force`) unless `--no-review` is also set.  
7. **Testing:** The `DuplicateReceiptError` path in `commit_receipt()` is currently not covered by unit tests. Before implementing `--replace`, the duplicate path should be unit-tested with a mock `save_receipt_with_items()` that raises `DuplicateReceiptError` on first call and succeeds on second call.

---

#### Option 3 — Interactive Prompt at Review Time

**What it is:**  
Instead of silently skipping duplicates after the commit attempt (current behaviour), the pipeline detects duplicates BEFORE the review step and presents the user with an interactive choice:  

```
⚠  This receipt (continente_001.jpg) was already processed.
   Existing entry: continente · 2026-03-10 · 12 items (receipt_id=42)

   [s] Skip — do nothing, keep existing data
   [r] Replace — delete existing and reprocess
   [a] Abort batch — stop processing all remaining images

   Your choice [s/r/a]:
```

The user sees the conflict while the review table is still on screen, with full context about what was already saved. They can then decide whether to replace or skip, without having to re-run the batch with `--replace`.

**Why it is needed:**  
Option 2 (`--replace`) is a blunt instrument — it applies to all duplicates in a batch, uniformly. Option 3 gives the user per-receipt control. For a user who is running `--batch` on a folder that contains a mix of already-processed and new receipts, Option 3 is the ergonomically correct solution: they see each duplicate at review time and decide on the spot.

This also fits naturally with the broader vision described in Section 7: the FastAPI OCR editor and the review step are both interactive moments in the pipeline. Consolidating all per-receipt decisions into a single review interaction (rather than split across review time + a second re-run with `--replace`) is a better user experience.

**Design: The fundamental problem — duplicate detection happens too late**  
The current pipeline order is:

```
OCR  →  parse  →  review  →  commit (duplicate detected HERE)
```

To surface the conflict at review time, duplicate detection must move to BEFORE the review step:

```
OCR  →  parse  →  [NEW] duplicate check  →  review (duplicate surfaced HERE)  →  commit
```

This means `handle_processing()` in `batch/processor.py` must query the database BEFORE calling `review_receipt()`. That query is: "does a receipt row with this `image_path` already exist?"

**Design: The repository principle tension**  
The repository pattern mandates that only `repository.py` touches the database. A new function `receipt_exists(image_path: str) -> Optional[ReceiptRead]` should be added to `repository.py`. It returns the existing receipt's full data (id, date, store, purchase count) so the review step can show it in the conflict prompt — or `None` if no duplicate exists.

This does not break the repository pattern; it extends it. `handle_processing()` calls `receipt_exists()` the same way it calls `save_receipt_with_items()` — through the repository interface, not via raw SQL.

**Design: What files change**

| File | Change |
|---|---|
| `database/repository.py` | Add `receipt_exists(image_path: str) -> Optional[ReceiptRead]` — SELECT the `receipts` row; return `ReceiptRead` if found, `None` if not. |
| `database/repository.py` | Add optional `replace: bool` parameter to `save_receipt_with_items()` (same as Option 2, they share this change). |
| `batch/processor.py` | In `handle_processing()`, call `receipt_exists(image_path)` after `parse_receipt()` and before `review_receipt()`. If a duplicate is found, pass the existing receipt data into the review step as context. |
| `review/reviewer.py` | Extend `review_receipt()` (or add `review_duplicate()`) to display the conflict prompt. Return a new enum: `ReviewDecision.CONFIRM / SKIP / REPLACE`. |
| `main.py` | `handle_processing()` in `main.py` must handle the new `ReviewDecision.REPLACE` return value from `review_receipt()` and pass `replace=True` to `commit_receipt()`. |

**Design: The `ReviewDecision` enum**  
Currently `review_receipt()` returns `True` (confirmed) or `False` (aborted/skipped). This is a binary that does not accommodate `REPLACE`. The return type needs to change to a `ReviewDecision` enum or a named tuple. Since `review_receipt()` is called from `handle_processing()` in `main.py`, this is a breaking change to one internal API.

The recommended approach is to define:

```python
from enum import Enum

class ReviewDecision(Enum):
    CONFIRM  = "confirm"   # Save normally
    SKIP     = "skip"      # User aborted; do not save
    REPLACE  = "replace"   # Delete existing and save new
```

`review_receipt()` returns `ReviewDecision`. `handle_processing()` branches on it. This is a clean, closed extension: adding a fourth state in the future (e.g. `DEFER`) does not require changing the boolean logic scattered across callers.

**Design: Non-TTY / auto-confirm behaviour**  
When `--no-review` is active or stdout is not a TTY, `review_receipt()` currently auto-confirms. What should happen with a duplicate in auto-confirm mode?

The safest default: **skip** (i.e., `ReviewDecision.SKIP`) — do not replace existing data without explicit user input. This means `--batch --no-review` on a folder with duplicates leaves the duplicates untouched and shows `⟳` in the summary. To replace in non-interactive mode, the user must also pass `--replace` (Option 2). The two options complement each other.

**Interaction with Section 7 (FastAPI OCR editor):**  
The V2 web UI processes one receipt at a time and already has a full review page. The conflict prompt in Option 3 maps cleanly to an additional step in that page: "This receipt was already saved. What would you like to do?" with three buttons. No redesign of the review flow is needed in V2 — Option 3 is the V1 CLI prototype of a feature that will appear naturally in V2.

**Impediments and challenges:**

1. **Breaking change to `review_receipt()` return type:** Changing from `bool` to `ReviewDecision` requires updating every call site. Currently there is only one call site (`handle_processing()` in `main.py`) plus the tests in `tests/test_reviewer.py`. The tests must be updated to assert on the enum values instead of `True`/`False`.  
2. **Duplicate detection costs an extra DB query per receipt:** For a batch of N receipts, this adds N SELECTs before any review begins. On SQLite with a small database this is negligible (< 1 ms each). On PostgreSQL over a network it is still fast for normal batch sizes (< 200 receipts). This is not a scalability concern at V1–V3 scale.  
3. **`receipt_exists()` must use the same `image_path` normalisation as `save_receipt_with_items()`:** Currently `image_path` is stored in POSIX format (`str(path.as_posix())`). The `receipt_exists()` query must apply the same normalisation — otherwise a Windows path stored as `data/receipts/continente_001.jpg` would not match a lookup using `data\receipts\continente_001.jpg`. This is a subtle bug that is easy to introduce.  
4. **The conflict prompt must be styled consistently with the existing Rich terminal UI:** `review_receipt()` uses Rich `Table` and `Panel`. The duplicate prompt should also use Rich — a `Panel` with `[warning]` style and a `Prompt.ask()` call. Do not use plain `input()` — it bypasses Rich's output buffering and produces garbled output when Rich is active.  
5. **`ReviewDecision.REPLACE` still relies on `save_receipt_with_items(replace=True)`:** Option 3 is a user-interface enhancement on top of Option 2's data-layer logic. Option 2 (or at least the `delete_receipt()` + transaction-safe replace path in `save_receipt_with_items()`) must be implemented first before Option 3 is meaningful. The dependency order is: **Option 2 data layer → Option 3 UI layer.**  
6. **State machine in `handle_processing()` grows more complex:** Currently the loop body is: `parse → review → commit (or skip)`. With Option 3 it becomes: `parse → duplicate check → review (with optional conflict context) → commit (or skip or replace)`. This is still manageable in a single function, but if further states are added (e.g. defer, merge, archive) the loop will benefit from a proper state machine pattern. Consider extracting a `ReceiptPipelineState` dataclass that carries `parsed`, `duplicate_info`, `decision`, and `result` through the loop body.  
7. **Option 3 is not compatible with fully non-interactive pipelines:** A CI/CD pipeline that runs `--batch --no-review` to import a folder of receipts cannot present an interactive prompt. The `SKIP` default for duplicates in non-interactive mode (described above) is the correct safe fallback, but developers integrating this pipeline must be aware of it.

---

#### Comparison Table

| Criterion | Option 1 (DONE) | Option 2 (`--replace`) | Option 3 (interactive) |
|---|---|---|---|
| User effort to reprocess | Re-run with `--replace` | Single flag | Zero — prompt appears inline |
| Granularity | None (all-or-nothing) | Per-invocation flag | Per-receipt decision |
| Destructive operation risk | None | Yes (delete without confirmation) | Lower (user sees context) |
| Implementation complexity | Low (done) | Medium | High (depends on Option 2) |
| Non-interactive pipeline safe | Yes | Yes (with `--force`) | Yes (skip by default) |
| V2 web UI alignment | N/A | Good (API param) | Best (native UI interaction) |
| Priority | Done | High (needed before V3) | Medium (nice-to-have in V1, natural in V2) |

**Recommendation:**  
Implement Option 2 next. The data-layer logic (`delete_receipt()`, transaction-safe replace in `save_receipt_with_items()`) is a prerequisite for Option 3. Once Option 2 is in place, Option 3 can be layered on top as a UI enhancement without touching the repository layer again.

---

### 4.13 Content-Based Duplicate Detection

**Context:**  
The duplicate protection implemented in Section 4.12 (Options 1–3) is entirely **path-identity based**: the UNIQUE constraint is on `receipts.image_path`. This means:

- Re-running `--batch` on the same folder → duplicates correctly detected (`⟳`).
- Renaming the file (`continente_001.jpg` → `scan_2026-05-25.jpg`) → duplicate **not** detected → second row inserted → two receipts for the same physical document.
- Moving the file to a different folder → same gap.
- Downloading the same receipt image from a cloud backup to a new machine → same gap.
- Re-scanning the same physical receipt to a new image file → same gap (different bytes, so even a hash would not help here).

Path-based deduplication is correct and necessary, but it is not sufficient. This section explores every approach to content-based deduplication, their tradeoffs, and the full dependency chain for the datetime-as-unique-key proposal raised during the May 2026 architecture session.

---

#### Option A — Image Content Hash (SHA-256)

**What it is:**  
Compute a SHA-256 hash of the image bytes at submission time. Store the hash in a new `receipts.image_hash TEXT` column with a `UNIQUE` constraint. Before inserting a new receipt, check whether the hash already exists.

**How it works in the pipeline:**  
- In `parse_receipt()` (or `collect_image_paths()`), read the image bytes and compute `hashlib.sha256(image_bytes).hexdigest()`.  
- Pass the hash through `ParsedReceipt` → `ReceiptCreate` → `save_receipt_with_items()`.  
- `save_receipt_with_items()` checks for both `image_path` and `image_hash` collisions and raises `DuplicateReceiptError` with a message that distinguishes which constraint was hit ("same path" vs "same content, different filename: existing file was `continente_001.jpg`").  

**Files that change:**

| File | Change |
|---|---|
| `database/db.py` | Add `image_hash: Mapped[Optional[str]]` with `UniqueConstraint("image_hash")` |
| `models/schemas.py` | Add `image_hash: Optional[str] = None` to `ReceiptCreate` |
| `batch/processor.py` | Compute hash in `parse_receipt()` after reading image bytes; attach to `ReceiptCreate` |
| `database/repository.py` | Add hash collision check alongside existing path check; update error message to name the conflicting file |
| `ocr/pdf_extractor.py` | PDF path also needs to be hashed — `pdf_path.read_bytes()` is already available |

**Wins:**
- Solves the renamed-file problem completely and cleanly.
- No parser changes required — hashing happens before OCR.
- Low implementation effort: `hashlib` is stdlib, no new dependencies.
- Backward-compatible: `image_hash` can be `NULLABLE` for existing rows (existing rows have no hash; newly processed receipts get one). The column being NULL does not trigger the UNIQUE constraint in SQLite or PostgreSQL (NULLs are considered distinct).
- Does not break the review flow or any existing test.
- No migration framework needed — `ALTER TABLE receipts ADD COLUMN image_hash TEXT` or a `create_all()` call after updating the ORM model handles it cleanly on next startup (SQLite: yes; PostgreSQL: no, needs Alembic).

**Losses and limitations:**
- Does not detect duplicates when the same physical receipt is **re-photographed** (new photo, different bytes, different hash). This is a real scenario: camera angle changes, lighting changes, the user photographs it again after the first photo was blurry.
- Does not detect duplicates when the same receipt is scanned at a higher DPI or with a different scanner (different bytes).
- If the image is edited (rotated, cropped, colour-corrected) before submission, the hash changes → duplicate not detected.
- Deskewing is applied **inside `extract_text_from_image()`** — after the hash is computed on the original bytes. This is the correct order: hash the original, not the deskewed version, so that submitting the original twice is always caught even if deskewing produces slightly different output bytes across runs.

**Ambiguities:**
- Should PDFs be hashed? Yes — a Continente invoice downloaded twice and resubmitted should be caught. Same hash logic applies.
- Should the hash be computed before or after deskewing? **Before** — hash the raw bytes from disk. Deskewing is a lossy transform that may produce slightly different output on each run depending on corner detection. Hashing pre-deskew is deterministic.
- What happens if the hash is NULL for an existing row and a new receipt with that same image is submitted? The new receipt has a hash; the existing row does not. The `image_path` check catches this (same path → duplicate). If the path also changed (rename + re-submit after migration), the NULL in the old row means the hash check does not fire → the receipt is inserted again. This is a known limitation of backfilling: old rows without hashes have weaker duplicate protection than new rows.

**Recommended backfill strategy:**  
Add a CLI command `python main.py --rehash` that iterates over all receipts, reads the image from `image_path`, computes the hash, and updates the row. Receipts whose image file no longer exists on disk → hash remains NULL, logged as a warning.

**Priority:** High. Low effort, high value, no breaking changes. Should be implemented before Option 2 and Option 3, because it solves the most common real-world gap (renamed/moved files) with the least risk.

---

#### Option B — (Store, DateTime) Composite Unique Key

**What it is:**  
Change `receipts.receipt_date DATE` to `receipts.receipt_datetime DATETIME`, make it mandatory, and add a `UNIQUE(store, receipt_datetime)` constraint. The combination of store + transaction timestamp is treated as a business-level unique identifier for a physical receipt.

**The core intuition:**  
A checkout transaction happens at a specific moment in time on a specific store's POS terminal. No two distinct receipts can share an identical store + timestamp — if the store and minute are identical, it must be the same transaction, therefore a duplicate.

**Why this is appealing:**  
- It is semantically meaningful. Unlike a file hash (which is an artefact of how you store the file), the store + transaction time is an intrinsic property of the receipt itself.
- It survives every form of file manipulation: rename, move, re-scan, re-download, re-photograph — the printed timestamp does not change.
- It enables time-range queries and analytics naturally (V5).
- It provides a human-readable "primary business identity" for a receipt that can be displayed in the UI.

---

**Blocker 1: Do all receipt types actually print a time?**

This is the foundational empirical question that must be answered before any code is written.

| Receipt type | Date printed | Time printed | Confidence |
|---|---|---|---|
| Continente POS image | Yes | Almost certainly — most supermarket POS systems print `HH:MM` or `HH:MM:SS` | High — needs verification on real receipts |
| Pingo Doce POS image | Yes | Almost certainly | High — needs verification |
| Continente online invoice (PDF) | Yes (`Data:`) | Unknown — legal invoices (`faturas`) are not required to include a time by Portuguese law | **Must be verified** |
| Future store X | Unknown | Unknown | Cannot be assumed |

If the Continente PDF invoice has no time field, Option B creates a permanent two-tier system: image receipts can be processed automatically, PDF invoices always require manual datetime input. This is a UX cliff that compounds for every new receipt type that lacks a time field.

---

**Blocker 2: OCR time extraction is harder than date extraction**

The current parsers implement `parse_date()` → `date`. Extending to `parse_datetime()` → `datetime` is not a drop-in change.

Problems specific to time parsing from receipt OCR:

- **Price collision:** `14:37` and `14.37` are visually identical in many receipt fonts. A naive time regex (`\d{2}[:.]\d{2}`) would match product prices throughout the receipt. The regex must be anchored to known line patterns (`HORA: 14:37`, `Data: 25/05/2026 14:37`) or restricted to specific line positions in the OCR output.
- **Single-digit hours:** `9:05` vs `09:05` — both valid, both must be handled. OCR may misread leading `0` as `O`.
- **AM/PM ambiguity:** Portuguese receipts use 24-hour format, but this is an assumption that must be verified; it cannot be treated as universal.
- **Seconds field:** Some POS systems print `HH:MM:SS`, some print `HH:MM`. If seconds are present, they should be captured for maximum uniqueness. If absent, store as `HH:MM:00`. The parser must handle both formats.
- **Separate date and time lines:** The OCR text may have:
  ```
  DATA: 25/05/2026
  HORA: 14:37:22
  ```
  `parse_datetime()` must join two separate regex matches from two different lines. This is more complex than the current single-line `parse_date()` implementation.
- **One-line combined format:** `25/05/2026 14:37` — both parsers must handle this too.
- **OCR noise on the time field:** A smudged `7` becomes `1` or `T` → `14:3T` (invalid). The parser would fail and block the receipt. Under the current date-only approach, the same smudge on the date field triggers a fallback to `date.today()`. Under Option B, a failed time parse blocks the pipeline entirely.

---

**Blocker 3: It is a breaking change across the entire codebase**

Every layer that touches `receipt_date` must change:

| File | Change |
|---|---|
| `models/schemas.py` | `ReceiptCreate.receipt_date: date` → `receipt_datetime: datetime`. All Pydantic validators that coerce `date` inputs change. |
| `parsers/base_parser.py` | `parse_date()` abstract method → `parse_datetime()`. All subclasses must implement the new signature. |
| `parsers/continente_parser.py` | Implement time extraction. Handle both combined and split date/time line formats. |
| `parsers/pingo_doce_parser.py` | Same. |
| `database/db.py` | `Receipt.receipt_date: Mapped[date]` → `receipt_datetime: Mapped[datetime]`. Add `UniqueConstraint("store", "receipt_datetime")`. |
| `database/repository.py` | Pre-check SELECT changes from `receipt.image_path` to both `image_path` and `(store, receipt_datetime)`. Error messages must specify which constraint was hit. |
| `batch/processor.py` | `ParsedReceipt.receipt_date: date` → `receipt_datetime: datetime`. Date fallback logic (`date.today()`) must be removed or replaced. |
| `review/reviewer.py` | Review table column `receipt_date` → `receipt_datetime`. Display format needs timezone context (see Blocker 6). |
| `main.py` | Summary line changes. |
| `tests/test_parsers.py` | 90 tests — all that create `ReceiptCreate` or assert on `parse_date()` output break. |
| `tests/test_continente_invoice_online_parser.py` | Changes. |
| `tests/test_parse_total.py` | May change depending on fixture structure. |
| All fixtures in `tests/fixtures/` | Date-only fixture data remains valid for text content; datetime assertions in tests change. |

This is the largest single refactor the codebase has seen. It should be treated as a dedicated sprint, not an incremental PR.

---

**Blocker 4: The existing database has no migration framework**

The project uses `SQLAlchemy create_all()` which creates missing tables but does not alter existing columns. Changing `receipt_date DATE` to `receipt_datetime DATETIME` on an existing database requires:

1. A migration framework (Alembic — new dependency, new folder structure, `env.py`, `alembic.ini`, baseline revision).
2. A migration script that:
   - Adds the new `receipt_datetime DATETIME` column.
   - Backfills existing rows: `UPDATE receipts SET receipt_datetime = receipt_date || ' 00:00:00'` — which sets all existing receipts to midnight.
   - **Danger:** If any two existing receipts share the same store and the same date (which is likely if a household shops at Continente twice in one week), the midnight backfill would produce `(store="continente", receipt_datetime="2026-03-10 00:00:00")` for both → migration fails on the UNIQUE constraint.
   - Resolution: the UNIQUE constraint on `(store, receipt_datetime)` cannot be added until all existing rows have a real time component. The migration must add the column as nullable, backfill, then add the constraint only after verifying no collisions exist.

Introducing Alembic is unavoidable for V3 (PostgreSQL). Pulling it forward now for this change is reasonable if the team is ready for it, but it adds a non-trivial operational step to every future schema change.

---

**Blocker 5: Mandatory datetime removes the fallback path before Section 7 exists**

Currently: `parse_date()` fails → fallback to `date.today()` → warning shown in review table → user confirms and proceeds. The receipt is saved with an approximate date. The user can correct it later (via future edit UI).

Under Option B with mandatory datetime: `parse_datetime()` fails → the pipeline must stop. There is no "approximate datetime" concept — `(store, datetime)` as a unique key requires a precise datetime, not an estimate. Two receipts with `store="continente"` and `receipt_datetime="2026-05-25 00:00:00"` (both fallbacks) would collide.

This means the manual input path (Section 7 OCR editor with a datetime picker field) must be **live before Option B is deployed**. Section 7 is not yet implemented. The dependency chain is:

```
Section 7 (OCR editor, FastAPI) → datetime picker input field → Option B safe to deploy
```

Deploying Option B before Section 7 means receipts with missing or garbled time fields have no recovery path other than raw SQL. This is a regression from the current experience.

---

**Blocker 6: Timezone ambiguity**

Portuguese receipts are printed in local time (WET: UTC+0 in winter, WEST: UTC+1 in summer — DST applies from the last Sunday of March to the last Sunday of October).

The extracted datetime is a **naive local time** — the receipt does not print a timezone. If the database stores naive datetimes:

- Summer receipt at `14:37` and winter receipt at `14:37` are stored identically. Correct for duplicate detection (they are different transactions regardless of UTC offset). No problem here.
- If V3 introduces a hosted PostgreSQL instance in a different timezone (e.g., UTC server), and the application stores `14:37` as `14:37` without timezone annotation, queries that sort by datetime across DST boundaries produce wrong ordering (a receipt from a summer evening at 23:00 WEST appears earlier than a winter morning receipt at 00:30 WET when sorted by naive datetime).
- The correct approach is: store as `TIMESTAMP WITH TIME ZONE` in PostgreSQL, always convert to UTC before storing, always convert back to local time for display.
- SQLite has no native timezone type. Naive datetimes in SQLite work fine for single-user local deployments but are fragile when migrating to PostgreSQL.

**Recommendation for Option B:** store as UTC from the start. Attach the Portuguese timezone offset at parse time (`datetime + timedelta(hours=1)` in WEST, `hours=0` in WET). This requires knowing which DST period applies at the receipt's date — a `zoneinfo` lookup, not a hardcoded offset. `zoneinfo` is stdlib from Python 3.9+.

---

**Blocker 7: SQL NULL behaviour in UNIQUE constraints**

In both SQLite and PostgreSQL, `NULL` values in a UNIQUE index are **distinct from each other**. This means:

- A receipt where store detection fails (`store=NULL`) cannot collide with any other receipt on the `(store, receipt_datetime)` constraint, regardless of datetime.  
- Two receipts with `store=NULL` and the same datetime are treated as different rows by the UNIQUE constraint — both are inserted. The constraint provides zero protection when store detection fails.

This is not a new problem introduced by Option B — it also applies to the `image_path` constraint if `image_path` were ever NULL — but it is a meaningful gap in the uniqueness guarantee. The "impossible to have duplicates" claim requires store detection to succeed on every receipt.

---

**Blocker 8: Minute granularity still permits collisions**

The claim "same store + same minute = same transaction" is almost always true in practice, but not mathematically guaranteed:

- A Continente hypermarket has 20–30 checkout tills operating simultaneously. Two family members checking out at adjacent tills at `14:37` on the same day → two receipts, same store, same minute, different transactions. The UNIQUE constraint blocks the second one.
- Smaller stores with one till: this case is impossible in practice (one till cannot complete two transactions in the same minute). But it depends on store type, not something the codebase can verify.

**With second granularity** (`HH:MM:SS`): the collision probability drops to near-zero for real-world transactions. Two tills completing in the exact same second is physically possible but extremely unlikely. This is the better choice if seconds are reliably printed and parseable.

**The tradeoff:** second granularity requires extracting three fields from the OCR (`HH`, `MM`, `SS`) with high accuracy. Misreading one digit makes the receipt appear unique when it is a duplicate, or makes a valid receipt appear to collide with another. Minute granularity is safer for OCR reliability but weaker for uniqueness.

---

**Blocker 9: Semantic ambiguity — which datetime?**

A receipt or invoice can contain several datetime-like values. The implementation must define exactly which one is "the datetime of a receipt":

| Field | Where it appears | Uniqueness value |
|---|---|---|
| **Transaction time** | POS receipt (`HORA:`) | High — this is the moment the payment was processed |
| **Invoice issue date** | Continente PDF invoice (`Data:`) | Medium — date only, no time, not a transaction timestamp |
| **Order placement time** | Online order confirmation | May differ from invoice issue date |
| **Delivery date** | Online grocery delivery | Completely different from transaction time |
| **EXIF datetime** | Image metadata (not the receipt text) | Reflects when the photo was taken, not when the purchase occurred |

**Decision:** the canonical datetime for this system is the **transaction time as printed on the receipt**. This must be documented as a constraint, not an assumption. Parsers that cannot extract a transaction time (PDF invoices) must either be updated to extract it or be flagged as a special case.

---

**Option B outcome matrix:**

| Scenario | Option A (hash) result | Option B (datetime) result |
|---|---|---|
| Re-run `--batch` on same folder | Caught by `image_path` (and hash if backfilled) | Caught by `(store, datetime)` |
| File renamed, re-submitted | Caught by `image_hash` | Caught by `(store, datetime)` |
| File moved to new folder | Caught by `image_hash` | Caught by `(store, datetime)` |
| Re-downloaded from backup, re-submitted | Caught by `image_hash` | Caught by `(store, datetime)` |
| Re-photographed (different bytes) | **NOT caught** | Caught by `(store, datetime)` |
| Store detection fails | Hash still catches path-identity duplicates | **NOT caught** (`NULL ≠ NULL` in UNIQUE) |
| Time not parseable (PDF invoice, blurry) | No impact | **Blocks pipeline** until manual input |
| Two visits to same store, same minute | Distinct hashes → both saved correctly | **Second one blocked** (false positive duplicate) |
| Existing DB, date-only rows, migration | `image_hash` nullable → no conflict | Midnight backfill → migration fails on collision |
| Receipt where time field is absent | No impact | Permanent manual input requirement |

---

**Option B — recommended implementation order (if pursued)**

This cannot be done in a single PR. The correct sequence:

1. **Empirical verification** — inspect real Continente POS receipts, Pingo Doce POS receipts, and the Continente PDF invoice for time fields. Document the exact OCR line format for each. This is a research task, not a coding task.
2. **Deploy Option A (image hash) first** — solve the immediate renamed-file gap with minimal risk while Option B is being designed.
3. **Add Alembic** — introduce the migration framework as a standalone PR with no schema changes, just the infrastructure. Establish the baseline revision against the current schema.
4. **Extend parsers to extract time** — add `parse_time()` to `BaseParser` as an optional abstract method (returns `Optional[time]`, not mandatory yet). Implement for Continente and Pingo Doce. Ship as a non-breaking change: the result is stored in a new `receipt_time TIME` column (nullable) alongside the existing `receipt_date DATE` column.
5. **Ship Section 7 (OCR editor)** with the structured datetime input field as a recovery path for missing times.
6. **Combine into `receipt_datetime`** — write the Alembic migration that merges `receipt_date + receipt_time` into `receipt_datetime DATETIME`. Backfill rows that have both fields. For rows with only `receipt_date` (no time), set time to `NULL` initially.
7. **Add the UNIQUE constraint** — only after all rows with NULL time have been resolved (via manual input in Section 7 or by policy — e.g., treat them as `00:00` and accept the residual collision risk for old data).
8. **Remove the `date.today()` fallback** — only at this step, once the manual input path is live.

Total: 7 steps across multiple sprints. Steps 1–3 are prerequisites for everything else.

---

#### Option C — Receipt Document Number (Número de Documento)

**What it is:**  
Portuguese fiscal receipts are legally required to include a unique document number assigned by the store's POS system. This number, combined with the store's NIF (tax ID), uniquely identifies any receipt in Portugal. Parse and store both fields; use `(store_nif, document_number)` as the unique key.

**Why this is the most semantically correct approach:**  
The document number is printed precisely for the purpose of uniquely identifying a transaction. It is immune to all the problems of Option B:
- No time parsing required.
- Completely immune to two-till collisions.
- Defined by law — every compliant receipt must have it.
- Survives re-photography, renaming, moving, re-downloading.

**Wins:**
- 100% unique by definition for compliant receipts.
- No datetime complexity or timezone issues.
- Stable identifier suitable for cross-referencing with external systems (e.g., e-fatura portal, tax returns).

**Losses and challenges:**
- **High OCR noise risk:** document numbers are often long alphanumeric strings (`A2026/0000042`, `FT 2026/00001234`). A single OCR misread character produces a "new" document number → duplicate not detected. No fuzzy matching is viable for a unique key.
- **No standardised format across stores:** Continente, Pingo Doce, and every other store may print document numbers in completely different formats, positions, and label names (`Nº DOC`, `Factura Nº`, `Nº Fatura`, `Doc. Nº`, etc.).
- **Parser changes for every store** — more complex than time extraction because the format is completely store-specific.
- **Not all receipts are "faturas simplificadas"**: a receipt for a very small amount may be a "talão" (till receipt) rather than a simplified invoice, and the legal numbering requirements may differ.
- **PDF invoices:** Continente online invoices do have invoice numbers (they are proper `faturas`). These could be parsed relatively easily from the PDF since the text is structured.

**Priority:** Long-term (V5+). High semantic value but high implementation complexity. Not a near-term solution.

---

#### Option D — (Store, Date, Total Amount) Soft Fingerprint

**What it is:**  
No new unique constraint. Instead, at review time, compute a fingerprint `(store, receipt_date, receipt_total)` and query the database for existing receipts matching all three. If a match is found, show a warning at review time: "⚠ A receipt from Continente on 2026-05-25 totalling €47.82 was already processed (id=42). This may be a duplicate."

The user decides whether to proceed. This is advisory, not blocking.

**Wins:**
- Survives all file manipulation scenarios (re-photograph, rename, move, re-download).
- No schema change required (the three fields already exist).
- No breaking changes.
- Does not block the pipeline — it informs the user and lets them decide.
- Works today, with the existing data.

**Losses:**
- Not a hard guarantee. If the user shops at Continente twice on the same day and spends exactly the same amount (which can happen — same weekly grocery list), the second legitimate receipt triggers a false positive warning.
- `receipt_total` is `Optional[str] = None` for receipts where total parsing failed → fingerprint degrades to `(store, date)` which is weaker.
- The warning appears at review time, which means it requires the interactive review step to be active (not `--no-review`). In automated/non-interactive pipelines, it is silently bypassed.
- The query adds one DB call per receipt at review time (see Section 4.12, Option 3 discussion for the repository principle implications).

**Priority:** Medium. A low-cost safety net that complements Option A. Can be implemented in a single PR with no schema changes. Should be implemented alongside or after Option A.

---

#### Current State and Recommended Sequencing

| Step | Action | Gap closed | Risk |
|---|---|---|---|
| **Done** | `image_path` UNIQUE constraint + `DuplicateReceiptError` | Re-run same file/folder | None |
| **Done** | `ProcessingResult.duplicate=True`, `⟳` symbol | User-visible distinction from failures | None |
| **Next** | Option A: `image_hash` SHA-256 column | Renamed/moved/re-downloaded files | Very low |
| **Near-term** | Option D: `(store, date, total)` soft warning at review | Re-photographed receipts (advisory) | Very low |
| **V2 / Section 7** | Option B step 1–4: Alembic + parser time extraction + nullable `receipt_time` | Foundation for datetime uniqueness | Medium |
| **V2 post-Section 7** | Option B step 5–8: mandatory datetime + UNIQUE constraint | Re-photographed receipts (hard block) | High if Section 7 not live |
| **V5+** | Option C: document number parsing | Semantically perfect uniqueness | High parser complexity |

**The key insight:** Options A and D can be implemented independently and immediately, with almost no risk, and they close the most common real-world gaps. Options B and C are architecturally more complete but have dependency chains that make them multi-sprint efforts. Do not skip A and D in pursuit of B — they solve 90% of the problem with 10% of the effort.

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

## 7. Feature Specification: OCR Correction Step — Full Architecture

> **Status:** Designed and approved. Not yet implemented. This section is the complete handoff document for the team building this feature.  
> **Supersedes:** The earlier idea of editing `ParsedItem` fields after parsing. That approach was rejected — see Section 4.1 for the full rationale.

---

### 7.1 Functional Requirement

After OCR extracts text from a receipt image (or PDF), the user must be able to view the raw extracted text in a browser-based editor, correct any OCR errors, and submit the corrected text back to the pipeline — **before the parser runs**.

The corrected text then flows through the complete existing pipeline without any further changes: store detection → parser → Rich review table → confirm/abort → database commit.

**What the user can edit:** anything in the raw OCR text. The editor is a plain text editor — the user sees the extracted lines and can change any character, fix any line, delete garbled content, or restore a missing line. There is no field-level validation at this step.

**What is explicitly out of scope for this feature:**
- Editing parsed items after parsing (a separate future enhancement if ever needed)
- Changes to parser logic, database schema, or any other existing module
- Syntax highlighting or real-time validation of the OCR text while editing

---

### 7.2 New Pipeline — One Step Added

The pipeline gains exactly one new step, inserted between OCR extraction and store detection. Every other step is unchanged.

```
[EXISTING]  extract_text_from_image()        image path → OcrResult(text)
            or extract_text_from_pdf()        PDF path  → OcrResult(text)
                        │
                        │  raw OCR text
                        ▼
[NEW]       OCR Correction Step               FastAPI ephemeral server
            (only when interactive)           opens browser tab automatically
            review/ocr_editor.py              user edits text in <textarea>
                                              POST /submit → corrected text
                        │
                        │  corrected OCR text  (unchanged if user skipped)
                        ▼
[EXISTING]  detect_store()                    ← unchanged
[EXISTING]  parser.parse_date()               ← unchanged, now on corrected text
[EXISTING]  parser.parse_items()              ← unchanged, now on corrected text
[EXISTING]  parser.parse_total()              ← unchanged, now on corrected text
                        │
                        ▼
[EXISTING]  ParsedReceipt                     ← unchanged
                        │
                        ▼
[EXISTING]  display_receipt_table()           ← unchanged (Rich terminal)
[EXISTING]  confirm / abort prompt            ← unchanged (y / N)
                        │  confirmed=True
                        ▼
[EXISTING]  commit_receipt()                  ← unchanged
                        │
                        ▼
[EXISTING]  ProcessingResult                  ← unchanged
```

When `--no-review` is active or stdout is not a TTY, the OCR correction step is skipped entirely — the pipeline behaves exactly as it does today.

---

### 7.3 Where the Changes Live

#### New file: `review/ocr_editor.py`

Why `review/`? The `review/` package already owns all human-in-the-loop steps in this project (`review/reviewer.py`). The OCR editor is a new human-in-the-loop step and belongs alongside it. Creating a new `web/` or `api/` package would be premature; those packages should only appear when the server becomes a permanent daemon in V2.

This file contains:
- `start_ocr_editor(raw_text, *, source_label="") → str` — the **only public function**
- `OcrSubmission` — Pydantic model for the `POST /submit` request body
- FastAPI app and its three routes (internal)
- Server thread management (internal)
- `_build_review_html()` — generates the HTML editor page (internal)

#### Changed file: `batch/processor.py`

One new optional parameter on `parse_receipt()`:

```python
def parse_receipt(
    image_path: Path,
    *,
    ocr_review_fn: Optional[Callable[[str], str]] = None,
) -> tuple[ParsedReceipt | None, ProcessingResult | None]:
```

Inside `parse_receipt()`, after OCR extraction and before store detection:

```python
# OCR correction step — only runs when a review function is provided.
# On --no-review / non-TTY runs, ocr_review_fn is None and this block is skipped.
if ocr_review_fn is not None:
    corrected_text = ocr_review_fn(ocr_result.text)
    ocr_result = OcrResult(text=corrected_text)
```

The `ocr_review_fn` is a `Callable[[str], str]` — takes raw OCR text, returns corrected text. The default is `None`. All existing callers (`process_receipt()`, tests, the Jupyter notebook) pass no argument, so the default kicks in and the pipeline is completely unchanged for them. Zero breakage.

#### Changed file: `main.py`

In `handle_processing()`, wire the review function into the call:

```python
from review.ocr_editor import start_ocr_editor

# Activate the OCR editor only on interactive runs.
# --no-review and non-TTY environments (CI, Docker, piped output) bypass it.
# The same logic that governs the Rich review step governs this step.
ocr_review_fn = None
if not _should_skip_interactive_steps(no_review):
    ocr_review_fn = lambda text: start_ocr_editor(
        text, source_label=image_path.name
    )

parsed, failure = parse_receipt(image_path, ocr_review_fn=ocr_review_fn)
```

The `_should_skip_interactive_steps()` helper encodes the same three-condition logic already used by `_should_auto_confirm()` in `review/reviewer.py` (env var check, CLI flag, TTY detection). The implementing team must decide whether to extract this shared logic to a common utility or duplicate it — either is acceptable, but duplication must be justified with a comment explaining why.

#### Unchanged — everything else

`review/reviewer.py`, all parsers, all schemas, `database/`, `ocr/`, `config/`, `main.py`'s public interface, and all 239 existing tests continue to work without modification.

---

### 7.4 `review/ocr_editor.py` — Internal Design

#### Public interface

```python
def start_ocr_editor(raw_text: str, *, source_label: str = "") -> str:
    """
    Start an ephemeral local FastAPI server, open the OCR text in a browser
    editor, block until the user submits corrections, shut down the server,
    and return the (possibly modified) text.

    Never raises. If the server fails to start, the browser fails to open,
    or the user closes the tab without submitting, returns raw_text unchanged
    and logs a WARNING. The pipeline continues with the original OCR text —
    consistent with the graceful-fallback principle used throughout this
    project (see ocr/deskew.py for the established pattern).

    Parameters
    ----------
    raw_text     : The OCR-extracted text to display for editing.
    source_label : Filename or label shown in the browser header. Display only.

    Returns
    -------
    str  The text as submitted by the user. If the user clicked
         "Skip — use as-is", returns raw_text unchanged.
    """
```

#### Pydantic model for the POST body

```python
class OcrSubmission(BaseModel):
    corrected_text: str
    skipped: bool = False  # True when user clicked "Skip — use as-is"
```

`corrected_text` is the full textarea content on submit. When `skipped=True`, `start_ocr_editor` returns the original `raw_text` and ignores `corrected_text`. This is consistent with how `review_receipt()` handles an abort.

#### FastAPI routes

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/review` | Serves the HTML editor page (with OCR text pre-filled) |
| `POST` | `/submit` | Accepts `OcrSubmission`; signals the waiting CLI thread; returns `{"status": "ok"}` |
| `GET` | `/health` | Returns `{"status": "ready"}` — used to confirm the server is up before opening the browser |

Only three routes. No authentication (localhost only). In V2, these routes are kept and extended — they are never deleted.

#### Server lifecycle

```
start_ocr_editor(raw_text) is called from handle_processing()
    │
    ├─ result = {}  ;  done_event = threading.Event()
    ├─ build FastAPI app with the three routes
    ├─ start uvicorn.Server in a daemon thread
    │   └─ thread must call asyncio.set_event_loop(asyncio.new_event_loop())
    │      before starting uvicorn (Windows event loop safety — see 7.7)
    ├─ poll GET /health until 200 (server is confirmed ready)
    ├─ print URL to terminal (always, regardless of auto-open success)
    ├─ webbrowser.open("http://127.0.0.1:<port>/review")
    │
    ├─ done_event.wait()          ← CLI thread blocks here
    │       user edits text in browser
    │       user clicks Submit
    │       POST /submit → result["text"] = body.corrected_text
    │                    → done_event.set()
    │
    ├─ server.should_exit = True
    ├─ server_thread.join(timeout=5.0)   ← 5s timeout; log WARNING if exceeded
    └─ return result["text"]
```

#### The HTML editor page

V1.5 scope: pure HTML + minimal inline CSS. No JavaScript frameworks. The page contains:
- A header with the `source_label` filename and one-line instructions
- A `<textarea>` pre-filled with the raw OCR text, monospace font, full width, ~40 rows, resizable
- Two buttons: **"Submit corrections"** (primary) and **"Skip — use as-is"** (secondary)
- On submit: the form POSTs `corrected_text` from the textarea and `skipped=false`
- On skip: `skipped=true` is sent (via a hidden input toggled by the button or minimal JS)
- After the POST succeeds, the page shows: *"Submitted — you may close this tab."*

In V2, this template is replaced by a React or Svelte component. The route structure (`GET /review`, `POST /submit`) stays identical — only the HTML response body changes.

---

### 7.5 V2 Evolution Path — Why This Is Not Throwaway Work

The ephemeral server (spin up for one request, shut down) is the V1.5 deployment model. In V2 it becomes a permanent daemon. The routes, models, and HTML templates carry forward intact.

| Stage | Deployment model | What changes |
|---|---|---|
| **V1.5 (this feature)** | CLI starts an ephemeral server per review session | `start_ocr_editor()` manages the full server lifecycle |
| **V2 — local daemon** | FastAPI app runs persistently on localhost | Same routes promoted to a permanent `uvicorn` process; CLI hits `POST /upload` on the running server instead of starting its own |
| **V2 — web upload** | Same daemon gains `POST /upload` | User uploads receipt photo from phone browser on the same WiFi network; no file transfer step needed |
| **V3 — deployed** | App deployed to Railway or Render | `DATABASE_URL` → PostgreSQL; `review/ocr_editor.py` is unchanged; the same FastAPI app runs in production |

Every hour invested in `review/ocr_editor.py` in V1.5 compounds forward. The only thing that changes between stages is the server lifecycle management — the application logic does not change.

---

### 7.6 New Dependencies

Add to `requirements.txt`:

```
fastapi>=0.110.0
uvicorn[standard]>=0.29.0
```

Both are industry-standard. FastAPI is among the most-downloaded Python web frameworks. Uvicorn is its reference ASGI server. Both are required for V2 regardless of V1.5 decisions — adding them now has no downside.

---

### 7.7 Known Impediments

The team should be aware of the following before starting:

**1. Port conflicts**  
A hardcoded port (e.g. 8765) may already be in use by another process, a stuck previous server instance, or a well-known service. The port must be configurable via a `RECEIPT_EDITOR_PORT` env var (wired through `config/settings.py`). As a runtime fallback, try the configured port first; if bind fails, iterate through a small range (e.g. +1, +2, +3) or bind to port 0 and extract the OS-assigned port. Always open the browser with the actual bound URL, not a hardcoded one.

**2. Browser auto-open**  
`webbrowser.open()` works on Windows with a default browser configured. It will not work in WSL, headless servers, or Docker containers. Always print the full URL to the terminal — this is the fallback for every environment where auto-open fails or is irrelevant. The URL printed must be the actual bound address, not a placeholder.

**3. uvicorn threading and Windows event loops**  
Running `uvicorn.Server` in a background `threading.Thread` can hit Windows-specific asyncio issues when an event loop already exists on the main thread (Jupyter kernels create their own loops). The server thread must explicitly call `asyncio.set_event_loop(asyncio.new_event_loop())` before starting uvicorn. This is a known pattern and must be explicitly implemented — do not assume it works without it.

**4. Server shutdown after submission**  
After `done_event.set()` is called inside the `POST /submit` route, `start_ocr_editor` wakes up and sets `server.should_exit = True`. There is a brief window (milliseconds) between the signal and the server stopping. Use `server_thread.join(timeout=5.0)` with an explicit timeout. If the join exceeds the timeout, log a WARNING and continue — do not hang the pipeline waiting for a stuck server thread.

**5. `receipts.ocr_text` stores the corrected text, not the original**  
The `Receipt.ocr_text` column stores the text that was actually fed to the parser. After this feature ships, that means the user-corrected text. This is correct — the purpose of `ocr_text` is to allow receipts to be reparsed later if the parser is improved, and reparsing must use the same input the original parse used. The pre-correction text (raw Vision API output) is intentionally discarded once the user submits. **This behaviour must be documented clearly in the module docstring and in `CONTEXT.md`.**

**6. `--no-review` and `RECEIPT_NO_REVIEW=1` must also bypass the OCR editor**  
The OCR editor is an interactive step in the same family as the Rich review table. The `--no-review` flag and `RECEIPT_NO_REVIEW=1` env var must suppress it. This is already handled structurally by the `ocr_review_fn=None` injection: when `handle_processing()` detects a non-interactive run, it simply does not pass a review function. This must be explicitly tested — not assumed.

**7. Parser failure after user-edited text**  
If the user makes an editing mistake (removes a delimiter line, introduces a format the parser cannot handle), `parse_receipt()` will return a failure `ProcessingResult`. The existing error handling in `handle_processing()` already covers this gracefully. No special handling is needed, but a useful error message — suggesting the user re-run with `--no-review` if the OCR text editing caused the failure — would improve debuggability.

**8. Large OCR outputs**  
Single-page receipts produce 40–100 lines. This is manageable in a textarea. Multi-page PDFs can produce 200+ lines. For V1.5, all supported receipts are single-page — this is not a concern. For V2, a side-by-side diff view (original vs. edited) would be more appropriate than a raw textarea.

---

### 7.8 Testing Strategy

The `ocr_review_fn` injection point makes this feature fully testable without a browser or a running HTTP server.

**Existing tests: zero changes required.**  
All 239 tests call `parse_receipt()` without an `ocr_review_fn` argument (default `None`). The new parameter is invisible to them. They continue to pass as-is.

**New tests for `review/ocr_editor.py`:**  
Use `fastapi.testclient.TestClient` — a synchronous in-process test client that calls FastAPI routes without starting a real socket server or opening a browser. This is the standard FastAPI testing pattern and requires no additional test dependencies.

```python
# tests/test_ocr_editor.py  (sketch — not final)
from fastapi.testclient import TestClient
from review.ocr_editor import _app  # the internal FastAPI app instance

client = TestClient(_app)

def test_review_page_returns_html_with_textarea():
    response = client.get("/review")
    assert response.status_code == 200
    assert "textarea" in response.text

def test_health_returns_ready():
    assert client.get("/health").json() == {"status": "ready"}

def test_submit_accepted():
    response = client.post("/submit", json={"corrected_text": "fixed", "skipped": False})
    assert response.status_code == 200

def test_skip_accepted():
    response = client.post("/submit", json={"corrected_text": "", "skipped": True})
    assert response.status_code == 200
```

**New tests for the injection point in `parse_receipt()`:**  
Mock `extract_text_from_image` to return a known `OcrResult`, then verify that corrections made by the `ocr_review_fn` are reflected in the parsed output.

```python
# Verify the review function is called with the extracted text
def test_ocr_review_fn_receives_extracted_text(monkeypatch):
    received = []
    monkeypatch.setattr("batch.processor.extract_text_from_image",
                        lambda _: OcrResult(text="CONTINENTE\nFRANG0 PEITO 2,99"))
    parse_receipt(Path("fake.jpg"),
                  ocr_review_fn=lambda t: received.append(t) or t)
    assert "FRANG0 PEITO" in received[0]

# Verify a correction is fed to the parser
def test_corrected_text_is_parsed(monkeypatch):
    monkeypatch.setattr("batch.processor.extract_text_from_image",
                        lambda _: OcrResult(text=RAW_CONTINENTE_FIXTURE))
    corrector = lambda text: text.replace("FRANG0", "FRANGO")
    parsed, _ = parse_receipt(Path("fake.jpg"), ocr_review_fn=corrector)
    names = [item.raw_name for item in parsed.items]
    assert any("FRANGO" in n for n in names)
    assert not any("FRANG0" in n for n in names)

# Verify that ocr_review_fn=None (default) leaves behaviour unchanged
def test_no_review_fn_unchanged(monkeypatch):
    monkeypatch.setattr("batch.processor.extract_text_from_image",
                        lambda _: OcrResult(text=RAW_CONTINENTE_FIXTURE))
    parsed_without, _ = parse_receipt(Path("fake.jpg"))
    parsed_identity, _ = parse_receipt(Path("fake.jpg"),
                                        ocr_review_fn=lambda t: t)
    assert parsed_without.items == parsed_identity.items
```

---

### 7.9 Good Practices — Project Conventions for This Feature

This project has non-negotiable conventions. Every new file and every change must follow them:

**Module docstring explains WHY.**  
The docstring in `review/ocr_editor.py` must explain: why the ephemeral server approach was chosen (not Textual TUI, not Streamlit — and why those are dead-ends), why the correction happens before parsing rather than after, and why the module lives in `review/` rather than a new `api/` or `web/` package. This is a core project requirement stated in `CONTEXT.md`.

**`main.py` stays thin.**  
The import of `start_ocr_editor` and the lambda wrapper in `handle_processing()` is the maximum footprint this feature should have in `main.py`. The FastAPI app, routes, server management, and HTML template live entirely in `review/ocr_editor.py`.

**No database access in `review/ocr_editor.py`.**  
The repository pattern is non-negotiable. This module is in the UI/review layer — it handles text input and output only. It must not import `SessionLocal`, `repository.py`, or any ORM model.

**`start_ocr_editor` never raises.**  
Consistent with the graceful-fallback principle used throughout the project (deskew never raises; OCR errors are wrapped in `OCRError`). If anything fails internally, log a WARNING and return the original text. The pipeline must never be blocked by a UI failure.

**Config values in settings.**  
The server port must not be hardcoded inside `review/ocr_editor.py`. Add `receipt_editor_port: int = 8765` to `Settings` in `config/settings.py`, or create `config/web_settings.py` following the precedent of `config/deskew_settings.py`. Override via `RECEIPT_EDITOR_PORT` env var.

**Log the lifecycle at INFO level.**  
The user should see in the terminal:
```
[ocr_editor] OCR editor open at http://127.0.0.1:8765/review — waiting for submission...
[ocr_editor] Submission received (N chars). Shutting down editor.
```
Server startup/shutdown details at DEBUG level only.

**`OcrSubmission` is a Pydantic model, not a plain dict.**  
Consistent with the rest of the codebase, which uses Pydantic at every data boundary.

**Full docstrings on all new functions, including private helpers.**  
This is a core project requirement. Comments explain WHY, not just WHAT.

---

## 8. Priority Matrix

Based on the brainstorm session, here is a suggested priority order for what to tackle to reach "production ready":

| # | Gap | Impact | Effort | Priority |
|---|---|---|---|---|
| 1 | **OCR correction step** (4.1 + Section 7) | Very High — eliminates structural OCR errors at source; paves V2 foundation; phone transfer gap partially solved by same server | Medium — new `review/ocr_editor.py` + one injection point in `parse_receipt()` | **First** |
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

1. ~~Which UI for inline review editing?~~ **RESOLVED (25 May 2026).** The editing step targets the raw OCR text before parsing, not parsed item fields after parsing. The implementation is a FastAPI ephemeral server in `review/ocr_editor.py`. Full specification in Section 7. Textual TUI and Streamlit were both rejected because they produce throwaway code replaced entirely by V2. FastAPI is the only approach where V1.5 work compounds into V2.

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

*Created 22 May 2026. Section 7 (OCR correction feature specification) added 25 May 2026.*
