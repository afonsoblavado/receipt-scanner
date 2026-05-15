# receipt-scanner — Project Context

> **Source of truth:** This document reflects the actual state of the codebase as of May 2026. It is intended as a prompt-context document for AI-assisted development sessions. Before making changes, always verify against the real files.

---

## PROJECT OVERVIEW

A Python CLI tool that:

- Accepts a supermarket receipt image (JPG/PNG)
- Extracts raw text using Google Cloud Vision OCR
- Applies coordinate-aware line reconstruction to fix two-column layout failures
- Parses the reconstructed text into structured line items
- Stores everything in a SQLite database
- Can export the database to CSV

This is both a useful personal tool and a learning project. Every technology choice is industry-relevant and future-proof. Code must be clean, readable, and heavily commented with docstrings that explain not just WHAT the code does but WHY each decision was made. This is a core requirement, not optional.

---

## BUSINESS CONTEXT

Receipts come from Portuguese supermarkets. Currently supported: **Continente** and **Pingo Doce**. Planned but deliberately deferred: **Lidl**, **El Corte Inglés**.

All receipt text is in Portuguese.

**raw_name is always stored in uppercase** — OCR occasionally introduces mixed case; normalising to uppercase ensures consistent product table lookups since the unique key is `(raw_name, store)`.

No product name normalisation or categorisation at parse time — categories are filled manually later via `--enrich`.

---

## TECH STACK

| Tool | Purpose | Why chosen |
|---|---|---|
| Python 3.11+ | Core language | Industry standard |
| Google Cloud Vision | OCR | Best accuracy for Portuguese receipts, 1000 free/mo |
| SQLAlchemy 2.0 | ORM / database layer | Works with SQLite now, PostgreSQL later, zero rewrite |
| Pydantic 2.x | Data validation & schemas | Industry standard, used in FastAPI etc. |
| pydantic-settings | Settings management | Replaces python-dotenv, type-safe config loading |
| pytest | Testing | Standard Python testing framework |
| pandas | CSV export utility | Simple and powerful |
| Docker + Compose | Containerisation | Developer wants to learn Docker properly |
| SQLite | Database (MVP) | Simple, file-based, easy to migrate later |

---

## ENVIRONMENT

- OS: Windows 11
- Editor: VS Code with extensions: Python, Pylance, Docker, SQLite Viewer, GitLens, DotENV
- Terminal: PowerShell (primary — virtual environment activated via `Activate.ps1`)
- Project path: `receipt-scanner`
- Virtual environment: named `rs`, activated via: `rs\Scripts\Activate.ps1`
- Docker Desktop: v29.4.0 working
- Docker Compose: v5.1.1
- All pip packages installed and frozen into `requirements.txt`

Key packages (from `requirements.txt`):
```
google-cloud-vision==3.13.0
SQLAlchemy==2.0.49
pydantic==2.13.3
pydantic-settings==2.14.0
pandas==3.0.2
pytest==9.0.3
```

---

## PROJECT STRUCTURE

```
receipt-scanner/
├── CONTEXT.md
├── Dockerfile
├── docker-compose.yml
├── main.py
├── requirements.txt
├── .env                        (not committed — secrets)
├── .gitignore
├── batch/
│   ├── __init__.py
│   └── processor.py
├── config/
│   ├── google_vision_key.json  (not committed — secrets)
│   └── settings.py
├── data/
│   └── receipts/               (input images go here)
├── database/
│   ├── __init__.py
│   ├── db.py
│   └── repository.py
├── models/
│   ├── __init__.py
│   └── schemas.py
├── ocr/
│   ├── __init__.py
│   ├── layout.py               (coordinate-aware line reconstruction — NEW)
│   └── vision_client.py
├── parsers/
│   ├── __init__.py
│   ├── base_parser.py
│   ├── continente_parser.py
│   ├── lidl_parser.py          (empty stub — deliberately deferred)
│   └── pingo_doce_parser.py
├── rs/                         (virtual environment — not committed)
└── tests/
    ├── __init__.py
    ├── test_layout.py          (13 tests — NEW)
    ├── test_parsers.py         (75 tests — complete, all passing)
    └── fixtures/
        ├── continente_column_layout.txt   (NEW)
        ├── continente_example.txt
        └── pingo_doce_example.txt
```

Total tests: **88** (all passing). Run with: `rs\Scripts\python.exe -m pytest tests/ -v`

---

## DATABASE SCHEMA

Three tables.

### TABLE: receipts

Pipeline/consultancy table only. Stores raw OCR output and image metadata. Never queried for analysis. Used to reprocess receipts if the parser is improved later.

| Column | Type | Notes |
|---|---|---|
| id | INTEGER | PRIMARY KEY, AUTOINCREMENT |
| store | TEXT | NOT NULL (lowercase: `'continente'` or `'pingo_doce'`) |
| date | DATE | NOT NULL (extracted from receipt) |
| raw_text | TEXT | NOT NULL (original Vision full_text_annotation.text, stored verbatim for debugging) |
| raw_text_reconstructed | TEXT | NULL (coordinate-reconstructed text produced by ocr/layout.py; always stored when reconstruction ran; NULL only if geometry was unavailable and Vision fell back to its auto-merge) |
| image_path | TEXT | NOT NULL (POSIX-format absolute path to original image file) |
| created_at | TIMESTAMP | NOT NULL (timezone-aware UTC, auto-set on insert) |

UNIQUE CONSTRAINT: `(image_path)` — prevents reprocessing the same receipt twice.

**Existing databases:** when upgrading from before the layout feature, add the new column manually:
```sql
ALTER TABLE receipts ADD COLUMN raw_text_reconstructed TEXT;
```

### TABLE: products

Manual enrichment lookup table. One row per unique `(raw_name, store)` combination. The pipeline auto-inserts a bare row the first time it encounters a product. The developer fills `pretty_name`, `category`, and nutrition manually via SQL UPDATE in VS Code SQLite Viewer. `propagate_product_enrichment()` then copies those values into matching purchase rows.

| Column | Type | Notes |
|---|---|---|
| id | INTEGER | PRIMARY KEY, AUTOINCREMENT |
| raw_name | TEXT | NOT NULL (uppercase, as stored in purchases) |
| store | TEXT | NOT NULL (lowercase) |
| pretty_name | TEXT | NULL |
| category | TEXT | NULL |
| energy_kcal | REAL | NULL (per 100g) |
| fat | REAL | NULL (per 100g) |
| saturated_fat | REAL | NULL (per 100g) |
| carbohydrate | REAL | NULL (per 100g) |
| sugars | REAL | NULL (per 100g) |
| fibre | REAL | NULL (per 100g) |
| protein | REAL | NULL (per 100g) |
| salt | REAL | NULL (per 100g) |
| created_at | TIMESTAMP | NOT NULL |

UNIQUE CONSTRAINT: `(raw_name, store)`

### TABLE: purchases

The main analysis table. One row per individual item bought. Flat structure — no joins needed for daily analysis queries. No quantity column — if 6 units of the same item are bought, 6 identical rows are inserted. Nutrition columns are denormalised here from products for fast flat querying.

| Column | Type | Notes |
|---|---|---|
| id | INTEGER | PRIMARY KEY, AUTOINCREMENT |
| receipt_id | INTEGER | NOT NULL, FOREIGN KEY → receipts.id (CASCADE DELETE) |
| date | DATE | NOT NULL (copied from receipt) |
| store | TEXT | NOT NULL (lowercase) |
| raw_name | TEXT | NOT NULL (uppercase, exactly as cleaned by the parser) |
| pretty_name | TEXT | NULL (copied from products by `propagate_product_enrichment()`) |
| category | TEXT | NOT NULL, DEFAULT `'uncategorised'` |
| price_unit | REAL | NULL (€/kg — rounded to 2dp at schema level — only for weighted items) |
| weight | REAL | NULL (kg per unit — only for weighted items) |
| total_price | REAL | NOT NULL (price for this individual unit in euros) |
| energy_kcal | REAL | NULL (per 100g) |
| fat | REAL | NULL (per 100g) |
| saturated_fat | REAL | NULL (per 100g) |
| carbohydrate | REAL | NULL (per 100g) |
| sugars | REAL | NULL (per 100g) |
| fibre | REAL | NULL (per 100g) |
| protein | REAL | NULL (per 100g) |
| salt | REAL | NULL (per 100g) |
| created_at | TIMESTAMP | NOT NULL |

### PRICING LOGIC

Rounding is enforced at the `PurchaseCreate.price_unit` schema level via `@field_validator` using half-up rounding (`Decimal` + `ROUND_HALF_UP`):
- 14.555 → 14.56
- 14.554 → 14.55

This is consistent with `BaseParser.compute_price_unit()` which uses the same `Decimal` strategy. Both use Python's `decimal.ROUND_HALF_UP` — not Python's built-in `round()`, which uses banker's rounding (round-half-to-even) and would give counterintuitive results for monetary values.

When the receipt explicitly states a unit price (e.g. `1,015 X 2,49  2,53`), the calculated value is compared against the stated value. If the difference exceeds 10%, a WARNING is logged.

**Warning business rule:** if a parser emits a warning for an item, that item is **not written to the database**. It is flagged in the logs for manual review. The developer manually inserts a corrected row if the item is valid. This prevents corrupt price-per-kg values from entering the analysis table silently.

Discount lines (`POUPANCA`, `DESCONTO DIRETO`) are skipped. The adjacent item price is stored as printed. Discounts are not tracked per item.

---

## CLI INTERFACE

```
python main.py receipt.jpg
python main.py img1.jpg img2.jpg img3.jpg
python main.py --batch data/receipts/
python main.py --batch data/receipts/ img1.jpg
python main.py --export
python main.py --enrich
```

---

## ARCHITECTURE PRINCIPLES

- **Modular and layered** — each module has one responsibility (single responsibility principle)
- **Deterministic parsing** — no AI/LLM in parsing logic, only in OCR
- **Fail gracefully** — bad OCR or unrecognised format must not crash the pipeline; each image failure is reported individually and the batch continues
- **Easy to extend** — adding a new store parser requires: one entry in `STORE_IDENTIFIERS` (processor.py) + one new parser class; nothing else changes
- **SQLAlchemy ORM used throughout** — never raw SQL — so the database engine can be swapped later
- **Pydantic models used for all data validation** between layers
- **Config centralised in settings.py** — no hardcoded values anywhere
- **Docker used for reproducibility** — the app should run identically on any machine
- **Repository pattern** — all database operations in `repository.py` only; no other file opens sessions or writes queries directly
- **Image paths stored in POSIX format** (`image_path.resolve().as_posix()`) for cross-platform compatibility between Windows host and Linux Docker container

---

## ARCHITECTURE LAYERS

```
Receipt image
     ↓
OCR (Google Vision)          ocr/vision_client.py
     ↓  OcrResult(text, raw_text)
Layout reconstruction        ocr/layout.py
     ↓  OcrResult.text (reconstructed) / OcrResult.raw_text (original)
Store detection              batch/processor.py
     ↓
Parser                       parsers/<store>_parser.py
     ↓  list[ParsedItem]
Repository                   database/repository.py
     ↓  PurchaseCreate (assembled internally)
SQLAlchemy ORM               database/db.py
     ↓
SQLite / PostgreSQL
```

**Key architectural decision — `OcrResult` as OCR output:**

`extract_text_from_image()` returns an `OcrResult` dataclass instead of a bare `str`. This gives callers two distinct text representations from a single API call:

- `OcrResult.text` — coordinate-reconstructed text produced by `ocr/layout.py`. Passed to parsers. This is what the parsers always receive.
- `OcrResult.raw_text` — the original `full_text_annotation.text` from Vision, stored verbatim in the DB as `receipts.raw_text`. Never passed to parsers — used for debugging and reprocessing only.

When reconstruction falls back (no word geometry), `text == raw_text` and the interface is consistent.

**Key architectural decision — `ParsedItem` as parser output:**

Parsers return `list[ParsedItem]`, not `list[PurchaseCreate]`. `PurchaseCreate` requires `receipt_id` (DB-generated) and `date`/`store` (receipt-level context the parser cannot know). `ParsedItem` carries only what the parser genuinely knows: `raw_name`, `total_price`, `weight`, `price_unit`. The repository assembles `PurchaseCreate` objects internally after the receipt row is saved and its id is available. This keeps the parser contract honest and `PurchaseCreate` validation strict.

---

## GROWTH ROADMAP

> Do not implement — future context only.

- **V1 (current):** CLI + SQLite + local Docker
- **V2:** FastAPI backend + simple web UI (Streamlit or React) for uploading receipts
- **V3:** PostgreSQL + deployed container (Railway or Render)
- **V4:** Multi-user support (family sharing)
- **V5:** Product normalisation, price tracking over time, consumption analytics
- **V6:** Mobile integration or WhatsApp receipt forwarding

---

## FILES — STATUS AND DESCRIPTION

### `config/settings.py` — COMPLETE

Uses `pydantic-settings BaseSettings`. Reads from `.env` automatically using `PROJECT_ROOT`-relative path (works from any working directory). No default fallback values — missing keys raise a clear error on startup. Singleton pattern: `settings = Settings()` instantiated once at import, used everywhere. Fields: `google_application_credentials`, `database_url`, `env`.

---

### `models/schemas.py` — COMPLETE

Seven Pydantic models:

**`ParsedItem`** — Intermediate type produced by parsers and consumed by the repository. Contains only item-level facts: `raw_name`, `total_price`, `weight`, `price_unit`. No `receipt_id`, `date`, or `store`. This is the parser-to-repository contract.

**`ReceiptCreate` / `ReceiptRead`** — Receipt metadata. `store` validator normalises to lowercase and enforces the supported set: `{"continente", "pingo_doce", "lidl", "elcorteingles"}`. `image_path` validator rejects empty strings. `raw_text_reconstructed: str | None = None` — stores the coordinate-reconstructed text; `None` when geometry was unavailable (rare).

**`ProductCreate` / `ProductRead`** — Product enrichment model. `raw_name` validated non-empty. `store` validated against the same supported set.

**`PurchaseCreate` / `PurchaseRead`** — Persistence-side purchase model. `receipt_id: int` is required (no default — construction must wait until the receipt is saved). `@field_validator` on `price_unit` rounds to 2 decimal places using half-up rounding (`Decimal` + `ROUND_HALF_UP`) — consistent with `BaseParser.compute_price_unit()`. `total_price` must be positive. `store` validated lowercase. `category` defaults to `"uncategorised"`.

Create models: no `id`, no `created_at`. Read models: inherit from Create, add `id` and `created_at`, with `model_config = {"from_attributes": True}`.

---

### `database/db.py` — COMPLETE

SQLAlchemy 2.0 engine using `Mapped[]` / `mapped_column()` syntax. Engine created conditionally: `connect_args={"check_same_thread": False}` only when `DATABASE_URL` starts with `"sqlite"` — PostgreSQL-safe. `echo=True` in development. All `created_at` columns use `default=lambda: datetime.now(timezone.utc)` (timezone-aware, Python 3.12+ compliant).

Three ORM models: `Receipt`, `Product`, `Purchase`.

- **`Receipt`:** `UniqueConstraint("image_path")` — prevents duplicate receipt processing. `cascade="all, delete-orphan"` on purchases relationship. Now includes `raw_text_reconstructed: Mapped[str | None]` (nullable — see DB schema section for migration note).
- **`Product`:** `UniqueConstraint("raw_name", "store")`.
- **`Purchase`:** `ForeignKey("receipts.id", ondelete="CASCADE")`. Relationship back to `Receipt`.

**`init_db()`:** creates all tables if they do not exist; safe to call on every startup.

No `get_session()` in this file — session lifecycle is owned entirely by `repository.py`.

---

### `database/repository.py` — COMPLETE

All database operations live here. No other file touches the database directly.

**`DuplicateReceiptError`** — domain exception raised when `image_path` already exists. Callers handle this explicitly without needing to know about `IntegrityError`.

**`get_session()`** — `@contextmanager`. Commits on success, rolls back on exception, always closes. Private to this module.

**`save_receipt_with_items(receipt: ReceiptCreate, items: list[ParsedItem]) → tuple[int, int]`** — the only public write entry point. Single atomic transaction: duplicate guard → insert receipt (flush for id) → for each `ParsedItem`, get-or-create product, assemble `PurchaseCreate`, build ORM row → bulk insert all purchases → commit. Returns `(receipt_id, purchases_saved)`. Enrichment fields are never copied at insert time — all enrichment is the exclusive responsibility of `propagate_product_enrichment()`.

**`_get_or_create_product(session, raw_name, store) → Product`** — private helper. Accepts the active session (no nested sessions, no `DetachedInstanceError`). Inserts bare product row on first encounter.

**`get_all_purchases() → list[PurchaseRead]`** — returns all rows ordered by date DESC as Pydantic models.

**`propagate_product_enrichment() → int`** — idempotent. For every product row, fills NULL fields (`pretty_name`, `category`, 8 nutrition columns) in all matching purchase rows. `category` is only updated when the purchase still has the default `'uncategorised'` value. Returns count of purchase rows updated.

---

### `ocr/vision_client.py` — COMPLETE

Wraps Google Cloud Vision API. `extract_text_from_image(image_path) → OcrResult`. Uses `DOCUMENT_TEXT_DETECTION` (optimised for dense structured text). Raises `OCRError` (custom exception) for: file not found, API error, response-embedded error, empty OCR output. Google credentials loaded automatically via `GOOGLE_APPLICATION_CREDENTIALS` env var (Application Default Credentials pattern). Client initialised inside the function, not at module level — no credentials check on import.

**`OcrResult` dataclass** (defined in this module):
```python
@dataclass
class OcrResult:
    text: str      # coordinate-reconstructed text → fed to parsers
    raw_text: str  # original full_text_annotation.text → stored in DB
```
`extract_text_from_image` calls `ocr/layout.py` after the API response and returns both representations. When reconstruction fails (no geometry), `text` falls back to `raw_text` and a WARNING is logged — the interface is always consistent.

---

### `ocr/layout.py` — COMPLETE (NEW)

Coordinate-aware line reconstruction for Google Cloud Vision output.

**WHY IT EXISTS:**
Google Vision's `full_text_annotation.text` auto-merges words into lines optimised for prose. On receipts with a two-column layout (item name left, total price right), Vision places the right-column total on its own separate line instead of the same line as the quantity expression. This breaks all existing parser regexes, which expect `"1,015 X 2,49  2,53"` on one line but receive `"1,015 X 2,49"` and `"2,53"` on two different lines.

The fix belongs here (not in the parsers) because it is an OCR-layer concern — every current and future parser benefits automatically.

**ALGORITHM (`reconstruct_lines_from_annotation`):**
1. Walk the annotation tree (`pages → blocks → paragraphs → words`) and collect each word as `(y_mid, x_left, height, word_text)`. Skip all-zero vertices (missing geometry).
2. Compute a dynamic Y-proximity threshold: `median_height × _Y_THRESHOLD_FACTOR`. Using the median (not mean) makes it resistant to outliers like a large-font store logo. Using a factor (not fixed pixels) makes it scale-invariant across different camera zoom levels.
3. Sort all words by `(y_mid, x_left)`.
4. Group into lines: consecutive words whose Y midpoints differ by less than the threshold belong to the same receipt line.
5. Within each group, sort by X (left→right) to restore reading order. Right-column prices land next to their quantity expressions.
6. Return `"\n".join(" ".join(words) for each group)`.
7. Return `None` if no geometry was found (caller falls back to `full_text_annotation.text`).

**Tuning constant:**
```python
_Y_THRESHOLD_FACTOR: float = 0.2
```
**Known limitation:** If this value is set too high (e.g. 0.6), the algorithm over-merges lines on receipts with tight line spacing (observed on some Pingo Doce thermal receipts). The current value of 0.2 was found to work correctly for both Continente two-column layouts and Pingo Doce tightly-spaced layouts. If you add a new receipt format and observe unexpected line merges, lower this value. If column prices are still appearing on separate lines, raise it.

**Fallback:** when `reconstruct_lines_from_annotation` returns `None`, `vision_client.py` logs a `WARNING` and uses `full_text_annotation.text` directly. Parsers receive a consistent string interface either way.

---

### `parsers/base_parser.py` — COMPLETE

Abstract base class. `store: str = ""` class attribute. `__init__` splits `raw_text` into `self.lines`.

**Abstract methods** (subclasses must implement):
- `parse_items() → list[ParsedItem]`
- `parse_date() → date`

**Shared utility methods** (concrete; subclasses inherit):

- **`normalise_price(price_str) → float | None`** — converts Portuguese comma-decimal strings (`"1,89"`) to Python floats. Returns `None` on failure (lets the caller decide if a missing price is fatal).

- **`round_half_up(value, decimals=2) → float`** — rounds using conventional half-up rounding via `Decimal` + `ROUND_HALF_UP`. Used instead of Python's built-in `round()` which uses banker's rounding (round-half-to-even) and gives counterintuitive results for monetary values.

- **`compute_price_unit(total_price, weight) → float`** — computes `€/kg` using exact `Decimal` arithmetic (both operands converted via `str()` before dividing), then rounds half-up to 2 d.p. Avoids IEEE 754 float precision loss before rounding (e.g. `0.99 / 0.4` gives `2.475` exactly via Decimal, not `2.4749...` via float).

- **`normalise_weight(weight_str) → float | None`** — converts weight strings (`"400G"`, `"1,320KG"`, `"250ML"`, `"800 GR"`) to kilograms as a float. Returns `None` if unparseable.

- **`extract_weight_from_name(name) → float | None`** — searches for a standalone weight token anywhere in a product name string and returns the weight in kg. Does not handle `NxWG` tokens (quantity × weight) — those are resolved upstream in `parse_items()`.

- **`_strip_weight_from_name(name) → str`** — removes a standalone weight token from a product name and collapses excess whitespace. Separate from `clean_product_name()` because removing a weight token changes the semantic content of the name (opt-in step).

- **`clean_product_name(name) → str`** — lightly cleans an OCR product name: uppercases, collapses whitespace, strips trailing punctuation artefacts (`()[]-, .`). Intentionally non-destructive — raw_name stays close to what appears on the receipt.

- **`is_section_header(line) → bool`** — returns `True` for empty lines, separator lines (dashes/equals), and lines containing only digits and punctuation (totals, codes). Subclasses can override and call `super()` to add store-specific patterns.

- **`log_parse_warning(line, reason) → None`** — logs a consistently formatted warning for lines that could not be parsed. Consistent format makes systematic failures easy to grep in logs.

---

### `parsers/continente_parser.py` — COMPLETE

Inherits `BaseParser`. `store = "continente"`.

**CONTINENTE RECEIPT FORMAT:**

- Items section delimited by:
  - START: line containing `"IVA DESCRICAO"` — parser scans forward to find the first VAT-prefix line (robust against variable number of sub-headers)
  - END: first line starting with `"TOTAL A PAGAR"`
- Every item line starts with a VAT prefix: `(A)`, `(B)`, `(C)`, or `<C>` — stripped immediately
- Category headers (e.g. `"Mercearia Doce:"`, `"Padaria:"`) end with `:` and are skipped
- Discount lines (`POUPANCA`, `DESCONTO DIRETO`) are skipped — retail prices stored as printed

**Three item patterns:**

| Pattern | Example | Behaviour |
|---|---|---|
| 1 — integer qty × unit price (2 lines) | `(A) CARCACA PORTUGUESA 70G` / `5 X 0,20   1,00` | Emits 5 rows. Weight from name (`70G` → 0.07 kg). `total_price = 0.20` (unit price). |
| 2 — decimal weight × €/kg (2 lines) | `(A) CLEMENTINA` / `1,015 X 2,49   2,53` | Emits 1 row. `weight = 1.015 kg`. `price_unit` computed from `total/weight`. Stated rate used only as sanity check (>10% deviation → warning). |
| 3 — NxWG embedded in name (1 line) | `(A) IOG LIQ 00% CNT MOR 4X160G   1,39` | Emits 4 rows. Strips `4X160G` from name. `weight = 0.16 kg`. `total_price = round_half_up(1.39 / 4, 4)`. |

The short form of Pattern 1 (`5 X 0,20` with total on a third line) is also handled. Pattern 1 vs Pattern 2 is distinguished by the presence of a comma in the `qty_or_weight` field — a comma signals a Portuguese decimal number (weight in kg).

**Date format:** `DD/MM/YYYY` pattern searched across all lines (appears on the `"Nro:FS ..."` invoice line).

**Private helpers:**
- `_find_items_section() → tuple[int|None, int|None]`
- `_should_skip_line(line) → bool`
- `_parse_with_qty_line(name_raw, qty_match, total_override) → list[ParsedItem] | None`
- `_parse_single_line_item(name_raw) → list[ParsedItem] | None`
- `_strip_weight_from_name(name) → str` — local override of the base class method using `_RE_WEIGHT_IN_NAME` compiled regex

**Regex constants (compiled at class level):**
- `_RE_VAT_PREFIX` — matches `(A)`, `(B)`, `(C)`, `<C>` prefixes
- `_RE_QTY_LINE_FULL` — full 3-field qty/price line: `qty X unit total`
- `_RE_QTY_LINE_SHORT` — short 2-field qty line: `qty X unit`
- `_RE_PRICE_ONLY` — standalone price line (`^\d+[,\.]\d+$`)
- `_RE_WEIGHT_IN_NAME` — weight token inside a name (`400G`, `1KG`, etc.)
- `_RE_NxWG_IN_NAME` — `NxWG` embedded qty+weight token (`4X160G`, `3*90G`)
- `_RE_DATE` — `DD/MM/YYYY`
- `_RE_SKIP_LINE` — discount/savings lines

---

### `parsers/pingo_doce_parser.py` — COMPLETE

Inherits `BaseParser`. `store = "pingo_doce"`.

**PINGO DOCE RECEIPT FORMAT:**

- Items section delimited by:
  - START: line containing `"Artigos"` (case-insensitive) — parser scans forward to first VAT-prefix line to skip any intervening category header
  - END: first line containing `"Resumo"` (case-insensitive)
- Every item line starts with a VAT prefix: `E` (exempt) or `C` (standard rate), optionally followed by a period (`C.` — OCR noise) — stripped immediately
- Non-prefixed lines (category headers, `Poupança Imediata`, discount value lines, blank lines) are all skipped by the single VAT-prefix rule
- Discounts (`Poupança Imediata`) have no VAT prefix → automatically skipped — retail prices stored as printed

**Two name tokens:**

- **NxWG** — e.g. `4X170G`, `3*90G`: N units each weighing W grams. Emits N rows. Strips token from `raw_name`. Pingo Doce's `_RE_NxWG_IN_NAME` uses `(?<!\d)` as a leading boundary (not `\b`) and omits the trailing `\b` — both are needed because brand suffixes are sometimes glued to the weight token with no space (e.g. `4X170GPD`).
- **NU** — e.g. `10U`, `6U`: N units per pack, no individual weight. Emits N rows. Combines with an integer qty line: `6U 3 X 2,09` → 3 packs × 6 units = 18 rows.

**Four item formats:**

| Format | Example | Resolution path |
|---|---|---|
| A — inline qty+price block | `C FRANGO PEITO ATP PD 0,746 X 6,59 4,92` | PATH 1: `_RE_QTY_LINE_FULL.search()` on the full line |
| B — inline price only | `E MOUSSE CHOC.PD 150G 1.29` | PATH 2: last token is a decimal number |
| C — price on next line | `E CAPS BUONDI DESC.10U` / `4,69` | PATH 3: next line matches `_RE_PRICE_ONLY` |
| D — qty+price block on next line(s) | `C MANGA MATURADA` / `1,005 X 2,99` / `3,00` | PATH 3: next line matches qty regex |

Both comma (`1,29`) and period (`1.29`) decimal separators are accepted in price positions (OCR misread tolerance).

**Date format:** `DD/MM/YYYY` or `YYYY-MM-DD` — both patterns are scanned across all lines. `DD/MM/YYYY` appears on most printed receipt layouts (the `"Registo Produtor:"` header line). `YYYY-MM-DD` (ISO format) can appear in the POS terminal footer line (e.g. `"051050 2026-03-22 13:00 0762 ..."`). Vision's coordinate reconstruction occasionally surfaces this ISO date when the header date is absent or over-merged. Both formats are accepted without preference; the first match wins.

**Private helpers:**
- `_find_items_section() → tuple[int|None, int|None]`
- `_parse_with_qty_match(name_raw, qty_match, total_override) → list[ParsedItem] | None`
- `_parse_name_with_price(name_part, total_price) → list[ParsedItem] | None` — handles NxWG (sub-case 1), NU (sub-case 2), and single/weighted units (sub-case 3) in priority order
- `is_section_header(line) → bool` — overrides base class; adds Pingo Doce-specific header keywords (`"PINGO DOCE"`, `"NIF:"`, `"ARTIGOS"`, `"RESUMO"`, `"TOTAL"`, etc.)

**Regex constants (compiled at class level):**
- `_RE_VAT_PREFIX` — matches `E`, `C`, `C.` prefixes
- `_RE_QTY_LINE_FULL` — anchored to end of string (`$`); used as both `.search()` (inline) and `.match()` (standalone)
- `_RE_QTY_LINE_SHORT` — short 2-field qty line
- `_RE_PRICE_ONLY` — standalone price line
- `_RE_NxWG_IN_NAME` — modified NxWG regex without trailing `\b` and with `(?<!\d)` leading boundary
- `_RE_NU_IN_NAME` — `NU` unit-count token (`10U`, `6U`)
- `_RE_DATE` — named-group alternation: `(?P<dmy>\d{2}/\d{2}/\d{4})|(?P<iso>\d{4}-\d{2}-\d{2})` — matches either `DD/MM/YYYY` or `YYYY-MM-DD`

---

### `parsers/lidl_parser.py` — EMPTY STUB (deliberately deferred)

File exists but is entirely empty. Lidl is in the validator's supported store set (`"lidl"`) but has no implementation. The store will be added in a future iteration once real OCR samples are available.

---

### `parsers/elcorteingles_parser.py` — NOT YET CREATED (deliberately deferred)

El Corte Inglés is in the validator's supported store set (`"elcorteingles"`) and in `STORE_IDENTIFIERS` planning but has no parser file and no implementation. Will be added in a future iteration once real OCR samples are available.

---

### `batch/processor.py` — COMPLETE

**`SUPPORTED_EXTENSIONS`** = `{".jpg", ".jpeg", ".png"}`

**`STORE_IDENTIFIERS: dict[str, type[BaseParser]]`** — maps OCR header strings to parser classes. Currently: `"CONTINENTE"` → `ContinenteParser`, `"PINGO DOCE"` → `PingoDoceParser`. Adding a new store: one entry here + one new parser class; nothing else changes (open/closed principle).

**`ProcessingResult`** — `@dataclass`. Fields: `image_path`, `success`, `purchases_saved`, `error`, `store`, `receipt_date`. Returned by every `process_receipt()` call whether success or failure.

**`detect_store(raw_text) → type[BaseParser] | None`** — scans first 20 lines (uppercased) for any key in `STORE_IDENTIFIERS`. Uses substring match (`in`) not exact equality — store name may appear with extra text on the same line. Returns parser class or `None`.

**`collect_image_paths(inputs) → list[Path]`** — resolves mixed file/folder inputs, filters by `SUPPORTED_EXTENSIONS`, deduplicates via `p.resolve()`. Non-recursive folder scan — receipts are a flat collection.

**`process_receipt(image_path) → ProcessingResult`** — orchestrates the full pipeline. Never raises. All exceptions caught and returned as `ProcessingResult(success=False)`. Steps:
1. OCR via `extract_text_from_image()` → `OcrResult`
2. Store detection: `detect_store(ocr_result.text)` — uses the reconstructed text; store identifiers appear in the header where column layout issues don't occur
3. Parse: `parser_class(ocr_result.text)` — parser always receives `ocr_result.text` (reconstructed). If the date is not found, the pipeline returns `ProcessingResult(success=False)` — there is no fallback date in production.
4. Assemble `ReceiptCreate` with both `raw_text=ocr_result.raw_text` and `raw_text_reconstructed=ocr_result.text`
5. Call `save_receipt_with_items()`.

Handles `DuplicateReceiptError` as a named failure mode. Stores `image_path.resolve().as_posix()` for cross-platform path safety.

---

### `main.py` — COMPLETE

Imports: `init_db`, `get_all_purchases`, `propagate_product_enrichment`, `process_receipt`, `collect_image_paths`, `ProcessingResult`. No direct repository or schema imports beyond what's needed.

**`setup_logging()`** — called once in `main()` before any other code runs. Two handlers: `StreamHandler` (INFO → terminal), `RotatingFileHandler` (DEBUG → `logs/receipt-scanner.log`, 5 MB cap, 3 backups).

**`build_arg_parser()`** — returns configured `ArgumentParser`. Positional `inputs` (`nargs="*"`), `--batch FOLDER`, `--export`, `--enrich`.

**`handle_processing()`**, **`handle_export()`**, **`handle_enrich()`** — one handler per CLI mode. `handle_export()` uses pandas to write a timestamped CSV to `data/exports/` (filename includes datetime, prevents overwrites). `handle_enrich()` calls `propagate_product_enrichment()` and prints the updated count.

**`_print_processing_summary()`** — terminal summary table after batch processing. Shows per-file status (✓/✗), store, date, item count, and a totals line.

**`main()`** — `setup_logging()` → `init_db()` → parse args → route to handler. `--export` and `--enrich` are standalone (return early). Processing inputs are merged from both positional args and `--batch` before passing to `collect_image_paths()`.

---

### `tests/test_parsers.py` — COMPLETE

75 tests across 4 classes. All passing. Run with: `pytest tests/test_parsers.py -v`

**Test strategy:**
- Store-specific parsers tested exclusively through their two public methods (`parse_date()`, `parse_items()`). Private helpers not called directly — covered implicitly.
- `BaseParser` utility methods tested in isolation so failures point clearly at `base_parser.py`.
- Expected values derived by running real parsers against real OCR output and recording actual output — not derived by hand.

**`_MinimalParser`** — minimal concrete subclass of `BaseParser` defined inside the test file. Used solely to exercise shared utility methods. Lets `BaseParser` tests remain independent of any store-specific parser.

**Fixture helpers:**
- `_read_fixture(filename)` — reads from `tests/fixtures/`
- `_by_name(items, raw_name)` — filters by `raw_name`; avoids index-based assertions that break if item ordering changes
- `_unique_names(items)` — returns `set[str]` of distinct `raw_name` values

**`TestBaseParserUtilities`** (29 tests): `normalise_price` (5), `normalise_weight` (6), `round_half_up` (4), `compute_price_unit` (3, includes Decimal vs float precision proof), `extract_weight_from_name` (4), `_strip_weight_from_name` (3), `clean_product_name` (4).

**`TestContinenteParser`** (18 tests): Date extraction (2), item count (1), Pattern 3 NxWG with `*` separator (5), single unit inline price+weight (2), single unit price on next line (1), single unit no weight (1), POUPANCA skip (1), category header skip (1), Pattern 2 full form (1), Pattern 2 short form + third-line total (1), uppercase guarantee (1), empty section → `[]` (1).

**`TestPingoDoceParser`** (22 tests): Date extraction — `DD/MM/YYYY` (1) + `YYYY-MM-DD` ISO format (1) + no-date ValueError (1), item count (1), Format B inline price+weight (1), Format B no weight (1), Format B weight glued to brand code (1), Format C NU token (3), Format A inline qty block (1), Format D short qty + third-line total (1), Format C no weight (1), NxWG no trailing boundary (2), Format C weight in name (1), NU × integer qty (2), discount skip (1), category skip (1), uppercase guarantee (1), empty section → `[]` (1).

**`TestContinenteColumnLayout`** (6 tests): Tests the post-reconstruction text produced for a two-column Continente receipt. Uses `continente_column_layout.txt` fixture — a receipt where right-column prices have been correctly placed on the same line as their quantity expressions (as reconstruction produces). Covers: item count (1), price on same line as qty (1), weighted item with price_unit (1), DESCONTO skip (1), full `parse_items()` list (1), date extraction (1).

---

### `tests/test_layout.py` — COMPLETE (NEW)

13 tests for `ocr/layout.py`. All passing.

Uses `SimpleNamespace` mock objects to simulate Vision API word bounding boxes without touching the real API. Mocks mirror only the parts of the Vision proto that `reconstruct_lines_from_annotation` reads: `pages[*].blocks[*].paragraphs[*].words[*].bounding_box.vertices` and `.symbols`.

**`TestReconstructLinesEdgeCases`** (3 tests): empty annotation → `None`, all-zero vertices → `None`, single word → that word as one line.

**`TestReconstructLinesSingleLine`** (3 tests): two words at the same Y → one line; words at same Y but shuffled X → X-sorted output; words spanning a small Y range within threshold → merged to one line.

**`TestReconstructLinesMultipleLines`** (2 tests): words on clearly separate Y levels → separate lines in correct order; zero-height bounding boxes (geometry noise) are excluded from threshold computation but still placed on a line.

**`TestReconstructLinesColumnSplit`** (5 tests): the key regression scenario — a left-column quantity expression and a right-column total at the same Y midpoint merge onto one line, while the next item at a clearly different Y stays separate. Key test: `test_column_split_total_lands_on_qty_line` — verifies that `"2,53"` lands on the same line as `"1,015 X 2,49"` when their Y midpoints are within the threshold.

---

### `tests/fixtures/continente_example.txt` — COMPLETE

Real OCR fixture for Continente parser tests. Date: 26/03/2026. Source: `Nro:FS AAI303/101892`.

Covers: NxWG token `3*90G` (with `*` OCR variant), single unit inline price+weight, single unit price on next line, single unit no weight, POUPANCA discount skip, category headers ending in `:`, Pattern 2 full form (`0,270 X 3,49 0,94`), Pattern 2 short form (`0,550 X 2,49` / total on third line).

Parser output: 8 individual units across 6 distinct products.

---

### `tests/fixtures/continente_column_layout.txt` — COMPLETE (NEW)

Fixture representing the **post-reconstruction** form of a two-column Continente receipt. This is the text that `ocr/layout.py` would produce — right-column prices already placed on the same line as their quantity expressions.

Key line: `(A) CLEMENTINA  1,015 X 2,49  2,53` — demonstrates that the weighted qty+price block is on the same line, which is what the parser expects.

Used exclusively by `TestContinenteColumnLayout` in `test_parsers.py`.

---

### `tests/fixtures/pingo_doce_example.txt` — COMPLETE

Real OCR fixture for Pingo Doce parser tests. Date: 28/03/2026.

Covers: Format B inline price with period decimal (`1.29`), Format B no weight (plain integer `750` in name), Format B weight glued to brand code (`PD400G`), Format C price on next line + NU token (`10U`), Format C no weight, Format C weight in name, Format A inline qty+price block, Format D short qty line + third-line total, NxWG glued brand suffix (`4X170GPD`), NU × integer qty (`6U 2 X 2,09` → 12 rows), VAT prefix `C.` (OCR noise period), Poupança Imediata skip.

Parser output: 33 individual units across 10 distinct products.

---

## WHAT IS NOT YET BUILT

| Item | Status |
|---|---|
| `parsers/lidl_parser.py` | Deliberately deferred — file exists but empty |
| `parsers/elcorteingles_parser.py` | Deliberately deferred — file does not exist yet |
| Any other test files | Not created |
