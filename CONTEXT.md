# receipt-scanner — Project Context

> **Source of truth:** This document reflects the actual state of the codebase as of May 2026. It is intended as a prompt-context document for AI-assisted development sessions. Before making changes, always verify against the real files.

---

## PROJECT OVERVIEW

A Python CLI tool that:

- Accepts a supermarket receipt image (JPG/PNG) or a digital PDF invoice (Continente online orders)
- Extracts raw text using Google Cloud Vision OCR (images) or pdfplumber direct extraction (PDFs)
- Applies coordinate-aware line reconstruction to fix two-column layout failures
- Parses the reconstructed text into structured line items
- Stores everything in a SQLite database
- Can export the database to CSV

This is both a useful personal tool and a learning project. Every technology choice is industry-relevant and future-proof. Code must be clean, readable, and heavily commented with docstrings that explain not just WHAT the code does but WHY each decision was made. This is a core requirement.

---

## BUSINESS CONTEXT

Receipts come from Portuguese supermarkets. Currently supported: **Continente** and **Pingo Doce**. Planned but deliberately deferred: **Lidl**, **El Corte Inglés**.

All receipt text is in Portuguese.

**raw_name is always stored in uppercase** — OCR occasionally introduces mixed case; normalising to uppercase ensures consistent product table lookups since the unique key is `(raw_name, store)`.

### raw_name token-preservation policy

**Standalone weight tokens** (e.g. `400G`, `1KG`, `170ML`) are **preserved** in `raw_name` exactly as OCR produces them. They are never stripped before storage.

**Rationale:** If standalone weight tokens were stripped, `"COGUMELOS CNT LAMINADOS 400G"` and `"COGUMELOS CNT LAMINADOS 1KG"` would collapse to the same `raw_name`. Because `(raw_name, store)` is the products-table unique key, the first scanned size would silently "win" the `product.weight` field — no error, permanently wrong data. With weight tokens preserved, each package size is a distinct row and the key remains a valid SKU identifier.

**NxWG tokens** (e.g. `3*90G`, `4X160G`): only the **multiplier prefix** (e.g. `3*`, `4X`) is stripped from `raw_name`; the **per-unit weight** (e.g. `90G`, `160G`) is preserved. The quantity is encoded by emitting N separate `ParsedItem` rows — the same pattern as buying the same item N times. Different package weights (e.g. `90G` vs `120G`) still resolve to distinct products-table rows.

**NU tokens** (e.g. `10U`, `6U`): **stripped entirely** from `raw_name`. The count is encoded by emitting N separate `ParsedItem` rows. Any preceding separator character (e.g. the `.` in `DESC.10U`) is intentionally preserved — it is part of the abbreviation, not an OCR artefact.

**OCR format inconsistency:** The same physical weight may appear as `400G` or `400 G` across different scans. These create separate product rows. This is accepted as a known limitation and corrected manually via SQL UPDATE.

**Dormant switching infrastructure:**
- Standalone weight stripping: `_strip_weight_from_name()` in `parsers/base_parser.py` — marked `⚠ DORMANT` with re-activation instructions. The `ContinenteParser`-specific override was removed on 2026-05-19; it was the only consumer of the also-removed `_RE_WEIGHT_IN_NAME` class-level constant. `BaseParser`'s implementation is sufficient if the feature is re-activated.
- NxWG full-token preservation (the 2026-05 original design): at each NxWG code site in `continente_parser.py` and `pingo_doce_parser.py`, the old single-line `clean_name = self.clean_product_name(name_part)` is preserved inside a `⚠ DORMANT ALTERNATIVE` box alongside the active multiplier-stripping code.
- NU token preservation: same box pattern in `pingo_doce_parser.py`.
- `clean_product_name` does **not** strip trailing dots (removed 2026-05-19); NU tokens are stripped upstream before the method is called, so no artefact trailing dots reach it.

No product name normalisation or categorisation at parse time — categories are filled manually later via `--enrich`.

---

## TECH STACK

| Tool | Purpose | Why chosen |
|---|---|---|
| Python 3.11+ | Core language | Industry standard |
| Google Cloud Vision | OCR | Best accuracy for Portuguese receipts, 1000 free/mo |
| opencv-python | Image preprocessing (deskewing) | Industry standard CV library; corner detection + affine rotation |
| SQLAlchemy 2.0 | ORM / database layer | Works with SQLite now, PostgreSQL later, zero rewrite |
| Pydantic 2.x | Data validation & schemas | Industry standard, used in FastAPI etc. |
| pydantic-settings | Settings management | Replaces python-dotenv, type-safe config loading |
| pytest | Testing | Standard Python testing framework |
| pandas | CSV export utility | Simple and powerful |
| Rich 14.0.0 | Terminal UI (review step) | Renders formatted tables and panels; auto-detects colour/Jupyter support |
| pdfplumber==0.11.9 | PDF text extraction | Zero-config; native Python; preserves text positions; no OCR needed for machine-readable PDFs |
| pdfminer.six==20251230 | PDF parsing utilities | Dependency of pdfplumber |
| pypdfium2==5.8.0 | PDF rendering support | Dependency of pdfplumber |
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
opencv-python==4.13.0
numpy==2.4.4
SQLAlchemy==2.0.49
pydantic==2.13.3
pydantic-settings==2.14.0
pandas==3.0.2
rich==14.0.0
pytest==9.0.3
pdfminer.six==20251230
pdfplumber==0.11.9
pypdfium2==5.8.0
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
├── conftest.py                 (root-level pytest config — registers custom markers)
├── batch/
│   ├── __init__.py
│   └── processor.py
├── config/
│   ├── google_vision_key.json  (not committed — secrets)
│   ├── settings.py
│   └── deskew_settings.py      (deskew tuning parameters; DESKEW_* env-var overrides)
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
│   ├── deskew.py               (corner-detection deskewing; see IMAGE PREPROCESSING section)
│   ├── layout.py               (coordinate-aware line reconstruction)
│   ├── pdf_extractor.py        (pdfplumber-based text extraction for digital PDF invoices)
│   └── vision_client.py
├── parsers/
│   ├── __init__.py
│   ├── base_parser.py
│   ├── continente_parser.py    (handles both physical receipts and online PDF invoices)
│   ├── lidl_parser.py          (empty stub — deliberately deferred)
│   └── pingo_doce_parser.py
├── review/
│   ├── __init__.py
│   └── reviewer.py             (Rich terminal review step; display_receipt_table + review_receipt)
├── rs/                         (virtual environment — not committed)
└── tests/
    ├── __init__.py
│   ├── test_continente_invoice_online_parser.py  (34 tests — all passing)
│   ├── test_deskew.py              (26 tests — all passing)
│   ├── test_deskew_integration.py  (5 tests — guarded with @pytest.mark.integration)
│   ├── test_layout.py              (13 tests — all passing)
│   ├── test_parse_total.py         (29 tests — all passing)
│   ├── test_parsers.py             (90 tests — all passing)
│   ├── test_reviewer.py            (47 tests — all passing)
    └── fixtures/
        ├── continente_column_layout.txt
        ├── continente_example.txt
        ├── continente_invoice_online_example.txt
        └── pingo_doce_example.txt
```

Total unit tests: **239** (all passing). Run with: `rs\Scripts\python.exe -m pytest tests/ -m "not integration" -v`

5 integration tests guarded with `@pytest.mark.integration` — skipped automatically unless `GOOGLE_APPLICATION_CREDENTIALS` is set, safe for offline CI. Run with: `pytest -m integration -v`

---

## DATABASE SCHEMA

Three tables.

### TABLE: receipts

Pipeline/consultancy table only. Stores raw OCR output and image metadata. Never queried for analysis. Used to reprocess receipts if the parser is improved later.

| Column | Type | Notes |
|---|---|---|
| id | INTEGER | PRIMARY KEY, AUTOINCREMENT |
| store | TEXT | NOT NULL (lowercase: `'continente'` or `'pingo_doce'`) |
| purchased_at | DATETIME | NOT NULL (minute-precision datetime extracted from receipt) |
| ocr_text | TEXT | NULL (fully-processed OCR string: deskewed + Vision + coordinate-reconstructed; NULL only for receipts scanned before this column was introduced) |
| image_path | TEXT | NOT NULL (POSIX-format absolute path to original image file) |
| created_at | TIMESTAMP | NOT NULL (timezone-aware UTC, auto-set on insert) |

UNIQUE CONSTRAINT: `(store, purchased_at)` — the only duplicate guard. See `database/repository.py` for reasoning on why `image_path` is intentionally **not** constrained.

### TABLE: products

Manual enrichment lookup table. One row per unique `(raw_name, store)` combination. The pipeline auto-inserts a bare row the first time it encounters a product. The developer fills `pretty_name`, `category`, and nutrition manually via SQL UPDATE in VS Code SQLite Viewer. `propagate_product_enrichment()` then copies those values into matching purchase rows.

| Column | Type | Notes |
|---|---|---|
| id | INTEGER | PRIMARY KEY, AUTOINCREMENT |
| raw_name | TEXT | NOT NULL (uppercase, as stored in purchases) |
| store | TEXT | NOT NULL (lowercase) |
| pretty_name | TEXT | NULL |
| category | TEXT | NULL |
| weight | REAL | NULL (kg per unit — auto-populated at receipt processing time when the weight token is embedded in the product name, e.g. `400G`; fillable manually otherwise. Used by `propagate_product_enrichment()` to derive `purchases.weight` and `purchases.price_unit` for purchases where the weight was absent at parse time) |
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
| purchased_at | DATETIME | NOT NULL (minute-precision datetime, copied from receipt) |
| store | TEXT | NOT NULL (lowercase) |
| raw_name | TEXT | NOT NULL (uppercase, exactly as cleaned by the parser) |
| pretty_name | TEXT | NULL (copied from products by `propagate_product_enrichment()`) |
| category | TEXT | NOT NULL, DEFAULT `'uncategorised'` |
| price_unit | REAL | NULL (€/kg — rounded to 2dp at schema level — only for weighted items) |
| weight | REAL | NULL (kg per unit — only for weighted items) |
| total_price | REAL | NOT NULL (shelf/gross price in euros — for Continente with POUPANCA/DESCONTO DIRETO, this is the receipt-printed price PLUS the discount, restoring the pre-promotion shelf price; for Pingo Doce and items with no discount, this equals the printed price) |
| discount | REAL | NOT NULL, DEFAULT 0.0 (per-unit discount in euros; 0.0 = no discount; for bundles, the receipt discount divided equally across all emitted rows, rounded to 2 d.p.) |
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

**Warning business rule:** the 10% sanity check on unit price calls `flag_item_warning()` which logs the concern AND attaches the reason string to `ParsedItem.warnings`. The item is still saved to the database. In the review step, items with non-empty `warnings` are highlighted in yellow in the terminal table, and a warnings panel shows the full message below the table. Lines that cannot be parsed at all produce no `ParsedItem` (they are silently skipped); `log_parse_warning()` is called for those.

**Discount tracking:**

Discount lines are detected, parsed, and stored per purchase row. The behaviour differs by store:

- **Continente (`POUPANCA`, `DESCONTO DIRETO`) — `gross_up=True`:** The receipt prints the NET (already-discounted) price. The parser detects the discount line that follows the item, adds it back to restore the shelf (gross) price in `total_price`, and records the per-unit discount in `discount`.
What was actually charged = `total_price − discount` = receipt-printed price.
  - Example: item shows `5,49 €`, `POUPANCA 2,50` follows → `total_price = 7,99`, `discount = 2,50`, effective charge = `5,49`.
- **Pingo Doce (`Poupança Imediata`) — `gross_up=False`:** The receipt prints the GROSS (full shelf) price. The discount is subtracted at the till. `total_price` is stored as printed; `discount` records the per-unit savings. What was charged = `total_price − discount`.
  - Example: item shows `4,59 €`, `Poupança Imediata (0,20)` follows → `total_price = 4,59`, `discount = 0,20`, effective charge = `4,39`.

For bundle items (NxWG, NU, integer-qty), the receipt-level discount is distributed evenly across all emitted rows via `BaseParser._distribute_discount()` (rounded to 2 d.p. per row).

The review table shows a `Discount €` column and a `(saved €X.XX)` annotation in the summary line. `ParsedReceipt.effective_total` (sum of `total_price − discount` per item) is used for the receipt total match check instead of `computed_total`, since `TOTAL A PAGAR` is the post-discount net.

---

## CLI INTERFACE

```
python main.py receipt.jpg
python main.py img1.jpg img2.jpg img3.jpg
python main.py --batch data/receipts/
python main.py --batch data/receipts/ img1.jpg
python main.py --no-review receipt.jpg
python main.py --export
python main.py --enrich
```

`--no-review` skips the interactive confirm step and writes all successfully parsed receipts directly to the database. Equivalent to setting `RECEIPT_NO_REVIEW=1` in the environment. Useful for scripted or automated runs.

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
Receipt image (JPG/PNG)                     PDF invoice
     ↓                                           ↓
Image deskewing              ocr/deskew.py   pdfplumber extraction   ocr/pdf_extractor.py
     ↓  deskewed JPEG bytes                      ↓
OCR (Google Vision)          ocr/vision_client.py
     ↓  OcrResult(text)                      OcrResult(text)
Layout reconstruction        ocr/layout.py   (already structured — no reconstruction needed)
     ↓  OcrResult.text  ←──────────────────────────────────────────────┘
Store detection              batch/processor.py
     ↓
Parser                       parsers/<store>_parser.py
     ↓  ParsedReceipt (items + grand total + receipt metadata — no DB write)
Review step                  review/reviewer.py  (display_receipt_table → confirm/abort prompt)
     ↓  bool (confirmed=True / aborted=False)
Repository                   database/repository.py  (only reached on confirmed)
     ↓  PurchaseCreate (assembled internally)
SQLAlchemy ORM               database/db.py
     ↓
SQLite / PostgreSQL
```

**Key architectural decision — parse → review → commit split:**

The pipeline is split into two functions with the review step sitting between them:
- `parse_receipt()` — OCR + store detection + parsing → `ParsedReceipt` (no DB write)
- `commit_receipt()` — writes `ParsedReceipt` to the database

This creates a clean seam where any UI (terminal Rich table today; Textual TUI or Streamlit page in the future) can inspect and optionally edit the parsed data before anything is persisted. `process_receipt()` is kept as a thin backward-compatible wrapper that calls both in sequence with no review.

**Deskewing integration point:** `extract_text_from_image()` in `vision_client.py` reads the image from disk, deskews it in memory, and sends the corrected JPEG bytes to the Vision API. The public signature of `extract_text_from_image()` is unchanged. `OcrResult` is **not** extended with `DeskewResult` — deskewing is a preprocessing detail fully contained inside `vision_client.py`; tilt measurements are logged at `DEBUG` level via the `ocr.deskew` logger and do not need to cross a layer boundary.

**Key architectural decision — `OcrResult` as OCR output:**

`extract_text_from_image()` returns an `OcrResult` dataclass instead of a bare `str`. Using a dataclass rather than a plain string keeps the return type self-documenting and easy to extend (e.g. add confidence metadata, language hints, or page count) without breaking callers.

- `OcrResult.text` — the single, fully-processed OCR string: deskewed, Vision-extracted, and coordinate-reconstructed. Passed to parsers and stored in `receipts.ocr_text`.

When reconstruction falls back (no word geometry), `text` falls back to the raw Vision string and the interface is consistent.

**Key architectural decision — deskewing before OCR, not after:**

Deskewing runs on the raw image bytes before sending to the Vision API. This is intentional: the Vision API's bounding-box geometry (used by `ocr/layout.py`) is more accurate when the receipt is straight. Applying deskewing post-OCR (on the reconstructed text) would not improve bounding-box positions and would require a second API call. Pre-OCR deskewing gives layout reconstruction a better starting point with zero extra API calls.

**Key architectural decision — `ParsedItem` as parser output:**

Parsers return `list[ParsedItem]`, not `list[PurchaseCreate]`. `PurchaseCreate` requires `receipt_id` (DB-generated) and `purchased_at`/`store` (receipt-level context the parser cannot know). `ParsedItem` carries only what the parser genuinely knows: `raw_name`, `total_price`, `weight`, `price_unit`, and `warnings` (structured concerns for the review step). The repository assembles `PurchaseCreate` objects internally after the receipt row is saved and its id is available. This keeps the parser contract honest and `PurchaseCreate` validation strict.

---

---

## IMAGE PREPROCESSING — DESKEWING

### Problem

Receipt photos are rarely taken perfectly straight. Even a small clockwise tilt (e.g. +1.7°) misaligns the two-column layout so that item names (left column) and prices (right column) land on slightly different Y pixel rows. This defeats `ocr/layout.py`'s Y-proximity grouping: prices that should land on the same line as their quantity expressions instead end up on a separate line, reducing reconstruction accuracy.

### Strategy: TARGET_TILT

Rather than straightening to exactly 0°, all receipts are rotated to a small **negative** target tilt (`TARGET_TILT = -1.5°`). A small negative tilt means item names (left column) sit **slightly above** their prices (right column) in pixel space. This makes their Y midpoints fall reliably within the `_Y_THRESHOLD_FACTOR = 0.2` grouping window, improving reconstruction without requiring any change to `layout.py` itself.

`TARGET_TILT = -1.5°` is the production default. It is a configurable parameter — override via environment variable (`DESKEW_TARGET_TILT`).

### cv2 Sign Convention — Critical

`cv2.getRotationMatrix2D(center, angle, scale)` uses **image coordinates** (Y-axis points DOWN). A **positive** cv2 angle produces a **clockwise** visual rotation. This is the **opposite** of mathematical convention.

**Formula:**
```python
cv2_angle = target_tilt - measured_tilt
```

This handles all four scenarios with a single expression:

| measured_tilt | Example | cv2_angle | Effect |
|---|---|---|---|
| Positive (CW lean) | +1.684° | −3.684° | Large CCW correction |
| Zero | 0° | −2.0° | Apply full target directly |
| Small negative, above target | −0.9° | −1.1° | Small additional CCW |
| Below target | −2.5° | +0.5° | Small CW correction back to target |

### Algorithm

**Input:** JPEG/PNG bytes (passed directly by `vision_client.py`; never a file path)  
**Output:** `DeskewResult` dataclass with corrected JPEG bytes (memory-only, never written to disk)

```
1. cv2.imdecode → BGR array (memory-only; accepts bytes, no disk access required)
2. cv2.cvtColor BGR→GREY → cv2.GaussianBlur(5×5)
3. cv2.threshold(Otsu) → binary mask
4. cv2.morphologyEx(CLOSE, kernel=25×25) → fill receipt interior gaps
5. cv2.morphologyEx(OPEN,  kernel=25×25) → remove background noise
6. cv2.findContours(RETR_EXTERNAL) → largest contour by area
7. cv2.approxPolyDP(epsilon=0.02 × arcLength)
   → if 4 vertices: use directly
   → else: fallback to cv2.minAreaRect + cv2.boxPoints
8. Order 4 corners as [TL, TR, BR, BL]:
     TL = argmin(x + y)
     BR = argmax(x + y)
     TR = argmin(x - y) [or argmin(y - x)]
     BL = argmax(x - y)
9. left_angle  = degrees(arctan2(BL.x − TL.x,  BL.y − TL.y))   # TL→BL
   right_angle = degrees(arctan2(BR.x − TR.x,  BR.y − TR.y))   # TR→BR
   measured_tilt = (left_angle + right_angle) / 2.0
10. cv2_angle = target_tilt - measured_tilt
    if abs(cv2_angle) < min_rotation_deg (default 0.05°): no-op, return original
11. cv2.getRotationMatrix2D(center=(w/2, h/2), angle=cv2_angle, scale=1.0)
    cv2.warpAffine(INTER_CUBIC, BORDER_CONSTANT, borderValue=(255,255,255))
12. cv2.imencode(".jpg", corrected_array, [IMWRITE_JPEG_QUALITY, 95]) → bytes
```

**Graceful fallback:** if step 6 finds no contours, log a `WARNING` and return the original image bytes unchanged (`corners_found = False` in `DeskewResult`). The pipeline continues normally.

### DeskewResult Dataclass

```python
@dataclass
class DeskewResult:
    image_bytes: bytes        # JPEG bytes ready for Vision API; equals input if no-op
    measured_tilt: float      # degrees; positive = clockwise lean; 0.0 if corners not found
    cv2_angle_applied: float  # degrees applied; 0.0 if below threshold or corners not found
    target_tilt: float        # the TARGET_TILT value that was used
    corners_found: bool       # False triggers graceful fallback to original image
```

### Configuration (`config/deskew_settings.py`)

```python
class DeskewSettings(BaseSettings):
    target_tilt: float = -1.5       # degrees; negative = item name slightly above price
    morph_kernel_size: int = 25     # morphological close/open kernel side length
    poly_epsilon: float = 0.02      # approxPolyDP epsilon as fraction of arc length
    min_rotation_deg: float = 0.05  # skip rotation if |cv2_angle| < this
    jpeg_quality: int = 95          # JPEG re-encoding quality for the corrected image
```

All parameters overridable via environment variables. Each parameter must be documented with its valid range and the consequences of setting it too high or too low.

### Logging

All deskewing log output at `DEBUG` level using `logging.getLogger(__name__)`. Required log lines:

```
[deskew] image=...  measured_tilt=+X.XXX°  cv2_angle=+X.XXX°  target=+X.XXX°
[deskew] Corner detection failed for '...' — using original image  (WARNING)
```

### Module Location

`ocr/deskew.py` (Option A). Deskewing is an OCR pre-processing concern whose sole consumer is `vision_client.py`. The YAGNI principle applies to the alternative `preprocessing/` package — no non-OCR consumers exist or are planned. Placing it alongside `ocr/layout.py` keeps all steps that turn an image into reliable text self-contained within the `ocr/` package. Full reasoning is documented in the module docstring.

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

### `conftest.py` — ROOT-LEVEL PYTEST CONFIGURATION

Registers custom pytest markers via `pytest_configure()`. Lives at the project root (not inside `tests/`) so every test directory inherits the configuration automatically, including future subdirectories (`tests/e2e/`, `tests/batch/`, etc.). Chosen over `pytest.ini` / `setup.cfg` because `conftest.py` can also hold shared fixtures as the suite grows — one file handles both concerns.

Currently registers one marker:
- `integration` — marks tests that require external services (Vision API, real receipt images). Deselect with `pytest -m "not integration"`.

---

### `config/settings.py`

Uses `pydantic-settings BaseSettings`. Reads from `.env` automatically using `PROJECT_ROOT`-relative path (works from any working directory). No default fallback values — missing keys raise a clear error on startup. Singleton pattern: `settings = Settings()` instantiated once at import, used everywhere. Fields: `google_application_credentials`, `database_url`, `env`.

---

### `config/deskew_settings.py`

Dedicated `pydantic-settings` configuration for the deskewing algorithm. Kept separate from `config/settings.py` (single-responsibility: database/credential settings and image-processing tuning knobs are unrelated concerns). All parameters overridable via `DESKEW_*` environment variables in `.env`.

Singleton: `deskew_settings = DeskewSettings()` instantiated once at module level; imported by `ocr/deskew.py` and `ocr/vision_client.py`.

Fields (all have documented valid ranges in the source):

| Parameter | Default | Purpose |
|---|---|---|
| `target_tilt` | `-1.5` | Desired final tilt in degrees; negative biases item names slightly above prices |
| `morph_kernel_size` | `25` | Morphological close/open kernel side length (pixels) |
| `poly_epsilon` | `0.02` | `approxPolyDP` epsilon as fraction of contour arc length |
| `min_rotation_deg` | `0.05` | Skip rotation if `|cv2_angle|` is below this threshold |
| `jpeg_quality` | `95` | JPEG quality for the re-encoded corrected image |

---

### `models/schemas.py`

Seven Pydantic models:

**`ParsedItem`** — Intermediate type produced by parsers and consumed by the repository and review step. Contains only item-level facts: `raw_name`, `total_price`, `weight`, `price_unit`, `weight_from_name`, `warnings`, `discount`. No `receipt_id`, `purchased_at`, or `store`. This is the parser-to-repository contract.

`discount: float = 0.0` — per-unit discount in euros (non-negative). Zero is the natural "no discount" state. For Continente items, `total_price` has already been gross-upped to the shelf price; for Pingo Doce items, `total_price` is the printed gross price. In both cases the net charged amount = `total_price − discount`.

`weight_from_name: bool` — `True` when `weight` was extracted from a token embedded in the product name (e.g. `400G`, `1KG`, NxWG `4X160G`). These are canonical per-unit package weights. The repository uses this flag to auto-populate `products.weight` at receipt processing time (only if currently `NULL`). `False` for till measurements (decimal kg from the receipt qty/price line, e.g. CLEMENTINA 1.015 kg), NU-only tokens, or items with no weight.

`warnings: list[str] = []` — Human-readable messages attached by the parser when a parsed item looks suspicious (e.g. computed €/kg deviates >10% from the receipt's stated rate). Pydantic copies the default on each instantiation, so all `ParsedItem` instances get their own independent list. The review step surfaces these in the terminal table as yellow-highlighted rows and a warnings panel. An item with warnings is still saved to the database.

**`ReceiptCreate` / `ReceiptRead`** — Receipt metadata. `store` validator normalises to lowercase and enforces the supported set: `{"continente", "pingo_doce", "lidl", "elcorteingles"}`. `image_path` validator rejects empty strings. `ocr_text: str | None = None` — stores the fully-processed OCR string (deskewed + Vision + coordinate-reconstructed); `None` only for receipts scanned before this field was introduced.

**`ProductCreate` / `ProductRead`** — Product enrichment model. `raw_name` validated non-empty. `store` validated against the same supported set.

**`PurchaseCreate` / `PurchaseRead`** — Persistence-side purchase model. `receipt_id: int` is required (no default — construction must wait until the receipt is saved). `@field_validator` on `price_unit` rounds to 2 decimal places using half-up rounding (`Decimal` + `ROUND_HALF_UP`) — consistent with `BaseParser.compute_price_unit()`. `total_price` must be positive. `store` validated lowercase. `category` defaults to `"uncategorised"`. `discount: float = 0.0` — validated non-negative and rounded to 2 decimal places (half-up) via `@field_validator("discount")`; matches the 2 d.p. storage precision for euro-denominated discounts.

Create models: no `id`, no `created_at`. Read models: inherit from Create, add `id` and `created_at`, with `model_config = {"from_attributes": True}`.

---

### `database/db.py`

SQLAlchemy 2.0 engine using `Mapped[]` / `mapped_column()` syntax. Engine created conditionally: `connect_args={"check_same_thread": False}` only when `DATABASE_URL` starts with `"sqlite"` — PostgreSQL-safe. `echo=True` in development. All `created_at` columns use `default=lambda: datetime.now(timezone.utc)` (timezone-aware, Python 3.12+ compliant).

Three ORM models: `Receipt`, `Product`, `Purchase`.

- **`Receipt`:** `cascade="all, delete-orphan"` on purchases relationship. `ocr_text: Mapped[str | None]` (nullable — see DB schema section for migration note). No UNIQUE constraint on `image_path` — see `database/repository.py` for the reasoning.
- **`Product`:** `UniqueConstraint("raw_name", "store")`.
- **`Purchase`:** `ForeignKey("receipts.id", ondelete="CASCADE")`. Relationship back to `Receipt`. `discount: Mapped[float]` — `NOT NULL DEFAULT 0.0`; added 2026-05 (migration: `ALTER TABLE purchases ADD COLUMN discount REAL NOT NULL DEFAULT 0.0;`).

**`init_db()`:** creates all tables if they do not exist; safe to call on every startup.

No `get_session()` in this file — session lifecycle is owned entirely by `repository.py`.

---

### `database/repository.py`

All database operations live here. No other file touches the database directly.

**`DuplicateReceiptError`** — domain exception raised when a receipt with the same `(store, purchased_at)` already exists. Callers handle this explicitly without needing to know about underlying DB exceptions.

**`get_session()`** — `@contextmanager`. Commits on success, rolls back on exception, always closes. Private to this module.

**`save_receipt_with_items(receipt: ReceiptCreate, items: list[ParsedItem]) → tuple[int, int]`** — the only public write entry point. Single atomic transaction: `(store, purchased_at)` duplicate guard → insert receipt (flush for id) → for each `ParsedItem`, get-or-create product, assemble `PurchaseCreate` (including `discount=item.discount`), build ORM row → bulk insert all purchases → commit. Returns `(receipt_id, purchases_saved)`. At insert time, `products.weight` is auto-populated if `item.weight_from_name=True` and the product's weight is currently `NULL` (weight embedded in product name, e.g. `400G` → canonical package weight). All other enrichment fields remain the exclusive responsibility of `propagate_product_enrichment()`.

**⚠ WHY `image_path` IS NOT USED AS A DUPLICATE GUARD:** Filenames are not reliable receipt identifiers. The same filename (e.g. `receipt.jpg`) can legitimately refer to completely different receipts taken at different points in time — a user clearing their camera roll and photographing a new receipt would reuse the name. Using `image_path` as a uniqueness constraint would silently block valid new receipts that happen to share a name with an older one. The `(store, purchased_at)` pair is the semantically meaningful identifier: two receipts from the same store at the same minute are almost certainly the same physical receipt. `image_path` is stored solely for reprocessing purposes and carries no uniqueness guarantee.

**`_get_or_create_product(session, raw_name, store) → Product`** — private helper. Accepts the active session (no nested sessions, no `DetachedInstanceError`). Inserts bare product row on first encounter.

**`get_all_purchases() → list[PurchaseRead]`** — returns all rows ordered by date DESC as Pydantic models.

**`propagate_product_enrichment() → int`** — idempotent. For every product row, fills NULL fields (`pretty_name`, `category`, 8 nutrition columns) in all matching purchase rows. `category` is only updated when the purchase still has the default `'uncategorised'` value. Returns count of purchase rows updated.

---

### `ocr/vision_client.py`

Wraps Google Cloud Vision API. `extract_text_from_image(image_path) → OcrResult`. Uses `DOCUMENT_TEXT_DETECTION` (optimised for dense structured text). Raises `OCRError` (custom exception) for: file not found, API error, response-embedded error, empty OCR output. Google credentials loaded automatically via `GOOGLE_APPLICATION_CREDENTIALS` env var (Application Default Credentials pattern). Client initialised inside the function, not at module level — no credentials check on import.

Deskewing is Step 3 of `extract_text_from_image()`: after reading image bytes from disk and before building the Vision API request, `deskew_image()` is called with the global `deskew_settings` singleton and the corrected bytes replace the original. `DeskewResult` is not part of the return value — tilt metadata is logged at `DEBUG` level only. If `deskew_image()` fails for any reason, it returns the original bytes unchanged and logs a `WARNING`; the Vision API call proceeds normally.

**`OcrResult` dataclass** (defined in this module):
```python
@dataclass
class OcrResult:
    text: str  # fully-processed OCR text: deskewed + Vision + coordinate-reconstructed
```
`extract_text_from_image` calls `ocr/layout.py` after the API response. When reconstruction fails (no geometry), `text` falls back to `full_text_annotation.text` directly and a WARNING is logged — the interface is always consistent.

---

### `ocr/pdf_extractor.py`

Extracts machine-readable text from digital PDF invoices (Continente online orders) via `pdfplumber`. Returns an `OcrResult` — the same type returned by `vision_client.py` — so all downstream layers (store detection, parsers, repository) are completely unaware of the input source.

**WHY THIS MODULE EXISTS:**
Continente online purchases produce a "Fatura Recibo" PDF sent by email. This PDF has machine-readable embedded text — no OCR is needed. Calling the Vision API on a rendered PDF page would add latency, cost, and accuracy loss (font rendering artefacts). `pdfplumber` extracts the text directly and losslessly.

**`PdfExtractionError`** — domain exception raised when:
- The file does not exist or cannot be opened by pdfplumber
- All pages produce empty text (image-only or encrypted PDF not supported)

**`extract_text_from_pdf(pdf_path: str | Path) → OcrResult`** — the only public function.
1. Opens the PDF with `pdfplumber.open()`.
2. Calls `page.extract_text()` on every page, collecting non-empty strings.
3. Joins all page texts with `"\n"` and strips leading/trailing whitespace.
4. Raises `PdfExtractionError` if the combined text is empty.
5. Returns `OcrResult(text=combined_text)`.

The `import pdfplumber` statement is deferred inside the function body (not at module level). This keeps startup time fast when running image-only workflows — pdfplumber is not imported unless a PDF is actually being processed.

**Integration point:** `batch/processor.py` checks `image_path.suffix.lower() == ".pdf"` and routes to this function instead of `extract_text_from_image()`.

---

### `ocr/layout.py`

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

### `ocr/deskew.py`

Single responsibility: given JPEG/PNG bytes, rotate the receipt to `target_tilt` and return corrected bytes. Knows nothing about the Vision API, parsers, or database. Public interface is one function plus the `DeskewResult` dataclass.

**`DeskewResult` dataclass:**

| Field | Type | Notes |
|---|---|---|
| `image_bytes` | `bytes` | Corrected JPEG bytes; equals input if no-op or fallback |
| `measured_tilt` | `float` | Degrees; positive = clockwise lean; `0.0` if corners not found |
| `cv2_angle_applied` | `float` | Degrees applied by `warpAffine`; `0.0` if below threshold or fallback |
| `target_tilt` | `float` | The `target_tilt` setting that was active |
| `corners_found` | `bool` | `False` triggers graceful fallback to original bytes |

**`deskew_image(image_bytes, settings, *, source_label="") → DeskewResult`** — the only public function. Never raises. All exceptions caught internally; on failure a `WARNING` is logged and the original bytes are returned unchanged.

**Private helpers:** `_preprocess()`, `_find_receipt_corners()`, `_measure_tilt()`.

**Sign convention:** `cv2_angle = target_tilt − measured_tilt`. A positive cv2 angle rotates clockwise (Y-axis down in image coordinates). Documented and validated in `sandbox-ocr-improvement.ipynb`; its absence was the root bug in the original prototype.

---

### `parsers/base_parser.py`

Abstract base class. `store: str = ""` class attribute. `__init__` takes `ocr_text: str`, stores it as `self.ocr_text`, and splits it into `self.lines`.

**Abstract methods** (subclasses must implement):
- `parse_items() → list[ParsedItem]`
- `parse_datetime() → datetime`
- `parse_total() → Optional[float]` — extract the receipt grand total (the final amount charged to the customer, e.g. from `"TOTAL A PAGAR"` line). Returns the value as a float, or `None` if the total line cannot be found or parsed. Made abstract (not a base-class default) so every store parser explicitly addresses total extraction — a `None` return is a valid, intentional signal rather than a silent omission.

**Shared regex constants** (class-level; inherited by all subclasses):

- **`_RE_PRICE_ONLY`** — `r"^\d+[,\.]\d+$"` — matches a standalone price token on its own line. Centralised here because both `ContinenteParser` and `PingoDoceParser` use an identical pattern; keeping them in sync in one place prevents silent divergence.

- **`_RE_QTY_LINE_SHORT`** — matches the short 2-field quantity block `qty X unit_price` (without a trailing total). Also identical across both current store parsers. Shared here for the same divergence-prevention reason. Store-specific `_RE_QTY_LINE_FULL` variants remain in each subclass because their anchoring strategies differ (Continente uses a `^` anchor; Pingo Doce does not, to support inline search).

- **`_RE_DATETIME`** — matches datetime patterns found on Portuguese supermarket receipts. Four variants: `DD/MM/YYYY HH:MM[:SS]` (Continente and Pingo Doce POS receipts), `YYYY-MM-DD HH:MM[:SS]` (ISO format from Vision coordinate reconstruction), `DD/MM/YYYY` (date only), `YYYY-MM-DD` (date only). Named groups (`dmy`, `dmy_time`, `iso`, `iso_time`) allow `_parse_datetime_from_lines()` to select the correct format without a second regex pass.

**Shared utility methods** (concrete; subclasses inherit):

- **`_parse_datetime_from_lines() → datetime | None`** — concrete method shared by all parsers. Scans all OCR lines and returns the first datetime found using `_RE_DATETIME`. Handles all four input variants (DD/MM/YYYY or ISO, with or without HH:MM). When a time component is present, only HH:MM is kept (seconds discarded — minute-level granularity is sufficient for duplicate detection). Returns `None` if no pattern matches. Called by every store parser's `parse_datetime()` implementation.

- **`_distribute_discount(items, total_discount, gross_up=False) → list[ParsedItem]`** — distributes a receipt-level discount evenly across a list of `ParsedItem` objects (one item or multiple rows from a bundle). `per_row = round_half_up(total_discount / len(items), decimals=2)`. When `gross_up=False` (Pingo Doce): only `discount` is set; `total_price` is unchanged. When `gross_up=True` (Continente): `total_price += per_row` (shelf price restored), `price_unit` recomputed if weight is present, `discount = per_row`. Returns a new list of `ParsedItem` copies (does not mutate the originals).

- **`normalise_price(price_str) → float | None`** — converts Portuguese comma-decimal strings (`"1,89"`) to Python floats. Returns `None` on failure (lets the caller decide if a missing price is fatal).

- **`round_half_up(value, decimals=2) → float`** — rounds using conventional half-up rounding via `Decimal` + `ROUND_HALF_UP`. Used instead of Python's built-in `round()` which uses banker's rounding (round-half-to-even) and gives counterintuitive results for monetary values.

- **`compute_price_unit(total_price, weight) → float`** — computes `€/kg` using exact `Decimal` arithmetic (both operands converted via `str()` before dividing), then rounds half-up to 2 d.p. Avoids IEEE 754 float precision loss before rounding (e.g. `0.99 / 0.4` gives `2.475` exactly via Decimal, not `2.4749...` via float).

- **`normalise_weight(weight_str) → float | None`** — converts weight strings (`"400G"`, `"1,320KG"`, `"250ML"`, `"800 GR"`) to kilograms as a float. Returns `None` if unparseable.

- **`extract_weight_from_name(name) → float | None`** — searches for a standalone weight token anywhere in a product name string and returns the weight in kg. Does not handle `NxWG` tokens (quantity × weight) — those are resolved upstream in `parse_items()`.

- **`_strip_weight_from_name(name) → str`** ⚠ DORMANT — removes a standalone weight token from a product name and collapses excess whitespace. Separate from `clean_product_name()` because removing a weight token changes the semantic content of the name (opt-in step). Not called anywhere in the current parse pipeline; kept for easy re-activation.

- **`clean_product_name(name) → str`** — lightly cleans an OCR product name: uppercases, collapses whitespace, strips trailing punctuation artefacts (`()[]-,`). Trailing dots are intentionally preserved — a trailing period is often part of an abbreviation (e.g. `"DESC."`) and must not be stripped. Intentionally non-destructive — raw_name stays close to what appears on the receipt.

- **`is_section_header(line) → bool`** — returns `True` for empty lines, separator lines (dashes/equals), and lines containing only digits and punctuation (totals, codes). Subclasses can override and call `super()` to add store-specific patterns.

- **`log_parse_warning(line, reason) → None`** — logs a consistently formatted warning for lines that could not be parsed. Used for DROPPED lines — lines where no `ParsedItem` is produced.

- **`flag_item_warning(line, reason) → str`** — logs a concern about a PARSED item and **returns the reason string** so the caller can attach it to `ParsedItem.warnings`. Different from `log_parse_warning()` in two ways: (1) the item is still emitted, not dropped; (2) the return value is needed to surface the concern in the review table. Pattern of use:
  ```python
  item_warnings: list[str] = []
  if <suspicion check>:
      item_warnings.append(self.flag_item_warning(qty_line, reason))
  return [ParsedItem(..., warnings=item_warnings)]
  ```

---

### `parsers/continente_parser.py`

Inherits `BaseParser`. `store = "continente"`.

**CONTINENTE RECEIPT FORMAT:**

- Items section delimited by:
  - START: line containing `"IVA DESCRICAO"` — parser scans forward to find the first VAT-prefix line (robust against variable number of sub-headers)
  - END: first line starting with `"TOTAL A PAGAR"`
- Every item line starts with a VAT prefix: `(A)`, `(B)`, `(C)`, or `<C>` — stripped immediately
- Category headers (e.g. `"Mercearia Doce:"`, `"Padaria:"`) end with `:` and are skipped
- Discount lines (`POUPANCA`, `DESCONTO DIRETO`) are consumed as look-aheads and applied with `gross_up=True` (see PRICING LOGIC section)

**Three item patterns:**

| Pattern | Example | Behaviour |
|---|---|---|
| 1 — integer qty × unit price (2 lines) | `(A) CARCACA PORTUGUESA 70G` / `5 X 0,20   1,00` | Emits 5 rows. Weight from name (`70G` → 0.07 kg). `total_price = 0.20` (unit price). |
| 2 — decimal weight × €/kg (2 lines) | `(A) CLEMENTINA` / `1,015 X 2,49   2,53` | Emits 1 row. `weight = 1.015 kg`. `price_unit` computed from `total/weight`. Stated rate used only as sanity check (>10% deviation → warning). |
| 3 — NxWG embedded in name (1 line) | `(A) IOG LIQ 00% CNT MOR 4X160G   1,39` | Emits 4 rows. Strips `4X160G` from name. `weight = 0.16 kg`. `total_price = round_half_up(1.39 / 4, 4)`. |

The short form of Pattern 1 (`5 X 0,20` with total on a third line) is also handled. Pattern 1 vs Pattern 2 is distinguished by the presence of a comma in the `qty_or_weight` field — a comma signals a Portuguese decimal number (weight in kg).

**Datetime format:** `DD/MM/YYYY HH:MM` on the `"Nro:FS ..."` / `"Nro:FR ..."` invoice line, or ISO `YYYY-MM-DD HH:MM` from Vision reconstruction. `parse_datetime()` delegates to `BaseParser._parse_datetime_from_lines()`. Raises `ValueError` if no pattern is found.

**Private helpers:**
- `_find_items_section() → tuple[int|None, int|None]`
- `_should_skip_line(line) → bool`
- `_parse_with_qty_line(name_raw, qty_match, total_override) → list[ParsedItem] | None`
- `_parse_single_line_item(name_raw) → list[ParsedItem] | None`
- `_peek_discount_line(section_lines, idx) → tuple[float|None, int]`
  1. `Desconto/Poupanca <amount>` (online invoice PDF) — amount always inline; checked first
  2. `DESCONTO DIRETO [amount]` (physical receipt) — inline amount or next-line fallback
  3. `POUPANCA [amount]` (physical receipt) — same two-layout strategy
  Returns `(None, 0)` if the line matches none of these patterns.

**Regex constants (compiled at class level):**

*Inherited from `BaseParser` (do not redefine here):*
- `_RE_PRICE_ONLY` — standalone price line (`^\d+[,\.]\d+$`) — see `base_parser.py` for pattern and rationale
- `_RE_QTY_LINE_SHORT` — short 2-field qty block: `qty X unit_price`

*Continente-specific (defined here):*
- `_RE_VAT_PREFIX` — matches `(A)`, `(B)`, `(C)`, `<C>` prefixes
- `_RE_QTY_LINE_FULL` — full 3-field qty/price line: `qty X unit total`; uses `^` anchor because Continente always places the qty block on its own dedicated line, never inline with the product name
- `_RE_NxWG_IN_NAME` — `NxWG` embedded qty+weight token (`4X160G`, `3*90G`); uses `\b` word boundaries (Continente weight tokens are always cleanly delimited)
- `_RE_SKIP_LINE` — currently a no-op (`^$`); POUPANCA and DESCONTO DIRETO were removed from this skip list and are now handled by `_peek_discount_line()`
- `_RE_DESCONTO_DIRETO` — matches `DESCONTO DIRETO` with optional inline amount (physical receipts)
- `_RE_POUPANCA` — matches `POUPAN[CÇ]A` with optional inline amount; handles both cedilla spellings (physical receipts)
- `_RE_DESCONTO_POUPANCA_INVOICE` — matches `Desconto/Poupan[çc]a <amount>` from Continente online invoice PDFs; amount is always on the same line (no two-line variant observed); both cedilla spellings accepted; case-insensitive

**`parse_total()` — grand total extraction:**

Scans all lines for the first that starts with `"TOTAL A PAGAR"` (case-insensitive). Handles two OCR layouts:
- Single-line: `"TOTAL A PAGAR  71,15"` — last token on the label line is the price.
- Two-line: `"TOTAL A PAGAR"` / `"71,15"` — price is on the next line (observed in real OCR output).

Tries the same-line token first, then falls back to the first token of the next line. Returns `None` if neither yields a parseable price.

---

### `parsers/pingo_doce_parser.py`

Inherits `BaseParser`. `store = "pingo_doce"`.

**PINGO DOCE RECEIPT FORMAT:**

- Items section delimited by:
  - START: line containing `"Artigos"` (case-insensitive) — parser scans forward to first VAT-prefix line to skip any intervening category header
  - END: first line containing `"Resumo"` (case-insensitive)
- Every item line starts with a VAT prefix: `E` (exempt) or `C` (standard rate), optionally followed by a period (`C.` — OCR noise) — stripped immediately
- Non-prefixed lines (category headers, blank lines) are skipped by the single VAT-prefix rule
- Discounts (`Poupança Imediata`) have no VAT prefix so are not matched as item lines. The parser explicitly detects them via `_peek_poupanca_imediata()` as a look-ahead after each item, and applies the discount with `gross_up=False` (receipt prints gross/shelf price; effective charge = printed − discount)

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

**Datetime format:** `DD/MM/YYYY HH:MM` on most printed layouts (the `"Registo Produtor:"` header line) or `YYYY-MM-DD HH:MM` ISO format from Vision coordinate reconstruction (POS terminal footer line). `parse_datetime()` delegates to `BaseParser._parse_datetime_from_lines()`. Raises `ValueError` if no pattern is found.

**Private helpers:**
- `_find_items_section() → tuple[int|None, int|None]`
- `_parse_with_qty_match(name_raw, qty_match, total_override) → list[ParsedItem] | None`
- `_parse_name_with_price(name_part, total_price) → list[ParsedItem] | None` — handles NxWG (sub-case 1), NU (sub-case 2), and single/weighted units (sub-case 3) in priority order
- `is_section_header(line) → bool` — overrides base class; adds Pingo Doce-specific header keywords (`"PINGO DOCE"`, `"NIF:"`, `"ARTIGOS"`, `"RESUMO"`, `"TOTAL"`, etc.)
- `_peek_poupanca_imediata(section_lines, idx) → tuple[float|None, int]` — checks whether `section_lines[idx]` is a `Poupança Imediata` line and returns `(amount, lines_consumed)`. Handles same-line `"Poupança Imediata ( 1,50 )"` (lines_consumed=1) and two-line layout with amount on next line (lines_consumed=2). Returns `(None, 0)` if not a discount line.

**Regex constants (compiled at class level):**

*Inherited from `BaseParser` (do not redefine here):*
- `_RE_PRICE_ONLY` — standalone price line (`^\d+[,\.]\d+$`) — see `base_parser.py` for pattern and rationale
- `_RE_QTY_LINE_SHORT` — short 2-field qty block: `qty X unit_price`

*Pingo Doce-specific (defined here):*
- `_RE_VAT_PREFIX` — matches `E`, `C`, `C.` prefixes
- `_RE_QTY_LINE_FULL` — anchored to end of string (`$`); used as both `.search()` (inline) and `.match()` (standalone); no leading `^` anchor because the qty block can appear inline after the product name
- `_RE_NxWG_IN_NAME` — modified NxWG regex without trailing `\b` and with `(?<!\d)` leading boundary (needed because brand suffixes are glued to weight tokens: e.g. `4X170GPD`)
- `_RE_NU_IN_NAME` — `NU` unit-count token (`10U`, `6U`)
- `_RE_TOTAL_A_PAGAR` — `^TOTAL\s+A\s+PAGAR\b` (case-insensitive). Targets only the final charged amount (not the pre-discount `TOTAL` or `TOTAL POUPANÇA` lines also present in the Resumo section).
- `_RE_POUPANCA_IMEDIATA` — `^Poupan[çc]a\s+Imediata` (case-insensitive + Unicode). Matches both cedilla spellings.
- `_RE_POUPANCA_AMOUNT` — `\(\s*(?P<amount>[\d,\.]+)\s*\)$`. Matches a parenthesised amount at the end of a line. No `^` anchor — uses `.search()` so it finds the amount inline on the Poupança header line. `$` anchor prevents matching trailing content.

**`parse_total()` — grand total extraction:**

Scans for the first line matching `_RE_TOTAL_A_PAGAR`. Handles two OCR layouts:
- Single-line: `"TOTAL A PAGAR  48,90"` — 4th+ token is the price.
- Two-line: `"TOTAL A PAGAR"` / `"48,90"` — price is on the next line (observed in real OCR output).

Tries the same-line token first (only considered a price if there are ≥4 tokens, since the label alone is 3 tokens), then falls back to the first token of the next line. Returns `None` if neither yields a parseable price.

---

### `parsers/lidl_parser.py` — EMPTY STUB

File exists but is entirely empty. Lidl is in the validator's supported store set (`"lidl"`) but has no implementation. The store will be added in a future iteration once real OCR samples are available.

---

### `parsers/elcorteingles_parser.py` — NOT YET CREATED

El Corte Inglés is in the validator's supported store set (`"elcorteingles"`) and in `STORE_IDENTIFIERS` planning but has no parser file and no implementation. Will be added in a future iteration once real OCR samples are available.

---


### `review/reviewer.py`

Interactive terminal review step — the human-in-the-loop gate between parsing and the database write.

**WHY THIS MODULE EXISTS:**
Two classes of silent errors are caught here before they corrupt the database:
1. **OCR cross-contamination** — a price from one item lands on the name line of the next item. The parser accepts the composite line. A human scanning the table catches it immediately.
2. **Parser-level concerns** — e.g. a computed €/kg deviates >10% from the receipt's stated rate. These are attached to `ParsedItem.warnings` and highlighted in the table.

**Phase 1 scope (current):** read-only. The user sees the table and either confirms (save) or aborts (skip). No per-item editing.

**Phase 2 migration path (future — per-item editing):** the seam is already defined; adding an editable review UI requires changes to exactly **three files** and nothing else in the pipeline:
- `review/reviewer.py` — change `review_receipt()` return type from `bool` to `tuple[bool, list[ParsedItem]]`; add the editing UI (Textual TUI, Streamlit page, or FastAPI endpoint) between the display step and the confirm prompt; return the user-modified items list alongside the bool.
- `batch/processor.py` — update `handle_processing()` to unpack the new return value and forward the modified `items` list to `commit_receipt()` instead of `parsed.items`.
- `main.py` — no public signature changes; `handle_processing()` absorbs the updated return value internally.

The OCR pipeline, all parsers, `ParsedReceipt`, `commit_receipt()`, the entire database layer, and all existing tests of those layers are untouched.

**`_console = Console()`** — module-level Rich singleton. One instance avoids interleaved/garbled output from multiple `Console()` calls in the same process.

**`display_receipt_table(parsed: ParsedReceipt) → None`** — display-only half of the review step. Renders in order:
1. **Header panel** — store name, purchase date, image filename.
2. **Items table** — one row per `ParsedItem`: `#`, raw name, weight (kg), total (€), **discount (€)** (green text; `—` when zero), €/kg, `⚠` indicator. Yellow row style for items with warnings.
3. **Summary line** — item count · warning count · total check (`MATCH ✓` / `MISMATCH ✗` / `not available`) using `effective_total`; `(saved €X.XX)` annotation when total savings > 0, colour-coded.
4. **Warnings panel** — full warning messages for all flagged items; only rendered when at least one warning exists.

Extracted from `review_receipt()` as a standalone public function so Jupyter notebook cells can call the display logic without triggering the blocking `console.input()` prompt.

**`review_receipt(parsed, *, auto_confirm=False) → bool`** — full review step: calls `_should_auto_confirm()`, then `display_receipt_table()`, then `_console.input()` prompt. Returns `True` (confirmed / auto-confirmed) or `False` (aborted / `KeyboardInterrupt` / `EOFError`).

**`_should_auto_confirm(cli_flag: bool) → bool`** — review bypass is **already fully implemented** via three independent mechanisms. Any single one is sufficient; they are evaluated in priority order (first truthy wins):

| Mechanism | How to use | Best for |
|---|---|---|
| Env variable | `RECEIPT_NO_REVIEW=1` in `.env` or Docker Compose | Persistent toggle baked into the deployment config — no command-line change needed across runs |
| CLI flag | `python main.py --no-review receipt.jpg` | One-off automated or scripted runs where you control the invocation |
| Auto-detection | stdout is not a TTY (piped output, CI, log redirect) | Safety net — engages automatically; prevents a blocking prompt from hanging a non-interactive process |

The three layers exist because each addresses a different deployment context: env var suits Docker/CI where the command is fixed; the CLI flag suits shell scripts; TTY detection catches the case where neither was explicitly set.

Returns `True` if review should be bypassed. When `True`, `review_receipt()` logs the decision at `INFO` level and returns `True` without rendering anything.

---

### `batch/processor.py`

**`SUPPORTED_EXTENSIONS`** = `{".jpg", ".jpeg", ".png", ".pdf"}`

**`STORE_IDENTIFIERS: dict[str, type[BaseParser]]`** — maps OCR header strings to parser classes. Currently: `"CONTINENTE"` → `ContinenteParser`, `"PINGO DOCE"` → `PingoDoceParser`. Adding a new store: one entry here + one new parser class; nothing else changes (open/closed principle).

**`ProcessingResult`** — `@dataclass`. Fields: `image_path`, `success`, `purchases_saved`, `error`, `store`, `purchased_at`, `skipped`, `duplicate`, `ocr_text`.

- `skipped=True` — user aborted during the interactive review step. Distinct from `success=False` (genuine pipeline failure). Summary symbol: `◉`.
- `duplicate=True` — receipt was not saved because the same `(store, purchased_at)` already exists in the database. Not an error; the data is already there. Distinct from both `success=True` and a genuine failure so the summary does not misrepresent accidental re-runs as batch errors. Summary symbol: `⟳`.
- `ocr_text: Optional[str] = None` — populated on all failure paths that occur **after** OCR has already succeeded (store not detected, date parse failure, item parse failure, zero items), so callers can inspect the extracted text when diagnosing mid-pipeline errors.

**WHY BOOL FLAGS INSTEAD OF A STATUS ENUM:** In V2 `ProcessingResult` becomes a FastAPI response body. At that point, replacing the bool flags with a `ProcessingStatus` enum (`SAVED / SKIPPED / DUPLICATE / FAILED`) is the right move. For now, the bool-flag pattern is consistent with the existing codebase and avoids a breaking change before V2 sets the API contract.

**`ParsedReceipt`** — `@dataclass`. Intermediate container produced by `parse_receipt()` and consumed by the review step and `commit_receipt()`. Fields: `image_path`, `store`, `purchased_at`, `receipt_create`, `items`, `receipt_total`. Computed properties:
- `computed_total` — `round(sum(item.total_price for item in items), 2)`. Sum of gross/shelf prices (pre-discount). Useful for full-price analytics; NOT suitable for comparing against the receipt's `TOTAL A PAGAR` because that is post-discount.
- `effective_total` — `round(sum(item.total_price - item.discount for item in items), 2)`. Net amount actually charged. Used by `total_match_status` and displayed in the review table summary.
- `total_match_status → True | False | None` — `True` when `|effective_total − receipt_total| ≤ 0.02€`, `False` when the gap is larger, `None` when `receipt_total` is `None`. Uses `effective_total` (not `computed_total`) because `TOTAL A PAGAR` is the post-discount amount. The ±0.02€ tolerance absorbs harmless rounding from NxWG/NU per-unit splits without masking real mis-parses (≥10₢ gap).
- `warned_items → list[tuple[int, ParsedItem]]` — items that carry at least one warning, as (1-based row index, item) pairs. The row index matches the review table display so users can reference `"Row 3"`.

**`detect_store(ocr_text: str) → type[BaseParser] | None`** — two-phase scan for the store identifier. **Phase 1** joins the first 20 lines with a space and searches uppercased (store branding is normally at the top). **Phase 2** joins the full text with a space and repeats the scan if phase 1 finds nothing — handles layouts where the store name is printed at the bottom of the receipt (e.g. certain Pingo Doce formats). Both phases use substring match (`in`) so a store name appearing with extra text on the same line still matches. Lines are joined with a space so a store name split across two consecutive OCR lines (e.g. `"PINGO\nDOCE"`) collapses to a single-space string before matching. Returns parser class or `None`. Single parameter — no `identifiers` override — because `ContinenteParser` now handles all Continente input (both images and PDFs); no separate PDF-routing dict is needed.

**`collect_image_paths(inputs) → list[Path]`** — resolves mixed file/folder inputs, filters by `SUPPORTED_EXTENSIONS`, deduplicates via `p.resolve()`. Non-recursive folder scan — receipts are a flat collection.

**`parse_receipt(image_path) → tuple[ParsedReceipt | None, ProcessingResult | None]`** — first half of the two-step pipeline. Never raises; all failures returned as `ProcessingResult(success=False)`. Steps:
1. **Extraction** — branches on file extension: `.pdf` → `extract_text_from_pdf()` (pdfplumber); everything else → `extract_text_from_image()` (Vision API + deskew + layout reconstruction). Both paths return `OcrResult`.
2. Store detection → parser class
3. Datetime parsing → `purchased_at`. `ValueError` (no recognisable datetime pattern in the OCR text) logs a WARNING and falls back to `datetime.now().replace(second=0, microsecond=0)` so the receipt is not discarded — the warning surfaces in the review table for the user to verify before confirming. `parse_datetime()` and `parse_items()` are `@abstractmethod` so a parser subclass that omits either cannot be instantiated at all — no `NotImplementedError` guard is needed.
4. Item parsing → `list[ParsedItem]`
5. Grand total extraction via `parse_total()` → `receipt_total` (non-fatal; `None` on failure)
6. Assemble `ReceiptCreate` and `ParsedReceipt`

Returns `(ParsedReceipt, None)` on success or `(None, ProcessingResult(success=False))` on failure.

**`commit_receipt(parsed: ParsedReceipt) → ProcessingResult`** — second half of the pipeline. Calls `save_receipt_with_items()` in a single atomic transaction. Never raises. Returns:
- `ProcessingResult(success=True)` with `purchases_saved` count on success.
- `ProcessingResult(success=False, duplicate=True)` when the same `(store, purchased_at)` already exists in the database (logged at INFO, not WARNING — not an error).
- `ProcessingResult(success=False)` with `error` message on any other DB failure.

**`process_receipt(image_path) → ProcessingResult`** — thin backward-compatible wrapper: calls `parse_receipt()` then `commit_receipt()` with no review step. Kept so external callers and tests that import this function do not need to change.

---

### `main.py`

Imports: `init_db`, `get_all_purchases`, `propagate_product_enrichment`, `parse_receipt`, `commit_receipt`, `process_receipt`, `collect_image_paths`, `ProcessingResult`, `ParsedReceipt` from `batch.processor`; `review_receipt` from `review.reviewer`. No direct repository or schema imports beyond what's needed.

**`setup_logging()`** — called once in `main()` before any other code runs. Two handlers: `StreamHandler` (INFO → terminal), `RotatingFileHandler` (DEBUG → `logs/receipt-scanner.log`, 5 MB cap, 3 backups).

**`build_arg_parser()`** — returns configured `ArgumentParser`. Positional `inputs` (`nargs="*"`), `--batch FOLDER`, `--no-review`, `--export`, `--enrich`. `--no-review` sets `dest="no_review"`, `action="store_true"` — forwarded to `review_receipt()` as `auto_confirm=no_review`.

**`handle_processing(inputs, no_review=False)`** — three-step loop:
1. `parse_receipt(image_path)` — OCR + store detection + parsing (no DB write).
2. `review_receipt(parsed, auto_confirm=no_review)` — shows Rich table; returns `True` (confirmed) or `False` (aborted). Returns `True` immediately without displaying anything when auto-confirm is active.
3. `commit_receipt(parsed)` — writes to DB only if confirmed. Aborted receipts are recorded as `ProcessingResult(skipped=True, error="Aborted by user during review")`.

**`handle_export()`**, **`handle_enrich()`** — unchanged. `handle_export()` writes a timestamped CSV to `data/exports/`. `handle_enrich()` calls `propagate_product_enrichment()` and prints the updated count.

**`_print_processing_summary(results)`** — terminal summary table. Per-file status symbols: `✓` (saved), `⟳` (already in database — not an error), `◉` (skipped during review), `✗` (genuine pipeline failure). All four counters always appear in the totals line: `N processed — N saved, N already in database, N skipped, N failed, N purchases saved`.

**`main()`** — `setup_logging()` → `init_db()` → parse args → route to handler. `--export` and `--enrich` are standalone (return early). Processing inputs merged from both positional args and `--batch`; `args.no_review` forwarded to `handle_processing()`.

---

### `tests/test_parsers.py`

90 tests across 5 classes. All passing. Run with: `pytest tests/test_parsers.py -v`

**Test strategy:**
- Store-specific parsers tested exclusively through their two public methods (`parse_datetime()`, `parse_items()`). Private helpers not called directly — covered implicitly.
- `BaseParser` utility methods tested in isolation so failures point clearly at `base_parser.py`.
- Expected values derived by running real parsers against real OCR output and recording actual output — not derived by hand.

**`_MinimalParser`** — minimal concrete subclass of `BaseParser` defined inside the test file. Used solely to exercise shared utility methods. Implements all three abstract methods (`parse_items()`, `parse_datetime()`, `parse_total()`) as stubs that return empty/None. Lets `BaseParser` tests remain independent of any store-specific parser.

**Fixture helpers:**
- `_read_fixture(filename)` — reads from `tests/fixtures/`
- `_by_name(items, raw_name)` — filters by `raw_name`; avoids index-based assertions that break if item ordering changes
- `_unique_names(items)` — returns `set[str]` of distinct `raw_name` values

**`TestBaseParserUtilities`** (29 tests): `normalise_price` (5), `normalise_weight` (6), `round_half_up` (4), `compute_price_unit` (3, includes Decimal vs float precision proof), `extract_weight_from_name` (4), `_strip_weight_from_name` (3), `clean_product_name` (4).

**`TestContinenteParser`** (18 tests): Datetime extraction (2), item count (1), Pattern 3 NxWG with `*` separator (5), single unit inline price+weight (2), single unit price on next line (1), single unit no weight + POUPANCA gross_up (`total_price` = printed + discount, `discount` field set) (1), POUPANCA not in output as ParsedItem (1), category header skip (1), Pattern 2 full form (1), Pattern 2 short form + third-line total (1), uppercase guarantee (1), empty section → `[]` (1).

**`TestPingoDoceParser`** (23 tests): Datetime extraction — `DD/MM/YYYY HH:MM` (1) + `YYYY-MM-DD HH:MM` ISO format with time (1) + `YYYY-MM-DD` ISO format date-only defaults to 00:00 (1) + no-date ValueError (1), item count (1), Format B inline price+weight (1), Format B no weight (1), Format B weight glued to brand code (1), Format C NU token (3), Format A inline qty block (1), Format D short qty + third-line total (1), Format C no weight (1), NxWG no trailing boundary (2), Format C weight in name (1), NU × integer qty (2), Poupança Imediata not in output as ParsedItem (1), category skip (1), uppercase guarantee (1), empty section → `[]` (1).

**`TestContinenteColumnLayout`** (6 tests): Tests the post-reconstruction text produced for a two-column Continente receipt. Uses `continente_column_layout.txt` fixture — a receipt where right-column prices have been correctly placed on the same line as their quantity expressions (as reconstruction produces). Covers: item count (1), price on same line as qty (1), weighted item with price_unit (1), DESCONTO DIRETO consumed as discount look-ahead for MANGA (gross_up=True: `total_price = 2,21 + 0,45 = 2,66`, `discount = 0,45`) (1), full `parse_items()` list (1), date extraction (1).

**`TestWeightFromName`** (15 tests): Verifies that `ParsedItem.weight_from_name` is `True` exactly when weight was extracted from a token in the product name, and `False` in all other cases. Continente cases (6): NxWG token `3*90G` (1), standalone `50G` in name (1), `1KG` in name with price on next line (1), Pattern 2 full form till weight (1), Pattern 2 short form till weight (1), no weight at all (1). Pingo Doce cases (9): standalone `150G` (1), weight glued to brand code `PD400G` (1), NxWG `4X170GPD` (1), standalone `170G` with next-line price (1), inline till weight (1), short-form till weight (1), NU-only no weight (1), no weight (1), NU × integer qty no weight (1).

---

### `tests/test_parse_total.py`

29 tests for `ContinenteParser.parse_total()` and `PingoDoceParser.parse_total()`. All passing. Run with: `pytest tests/test_parse_total.py -v`

**Test strategy:** Uses synthetic OCR text snippets rather than relying solely on the fixture files. Synthetic texts are minimal and document precisely which layout each test exercises. Both fixture files produce `None` from `parse_total()` due to their specific layout — this is expected and documented with dedicated test classes; real receipts with `"TOTAL A PAGAR"` immediately followed by the price on the next line are handled correctly by the two-line fallback.

**One-gap limitation documented:** The two-line fallback checks only `lines[i+1]`. If a non-price line (e.g. `"Cartao Credito"`) sits between the label and the price, `parse_total()` returns `None`. This is the actual behaviour for `continente_example.txt` and is explicitly tested and explained in `TestContinenteParseTotalFixture`.

**`TestContinenteParseTotalInlineLayout`** (6 tests): Inline layout `"TOTAL A PAGAR  71,15"` — comma decimal, case-insensitive label, leading whitespace on label line, surrounding item context.

**`TestContinenteParseTotalTwoLineLayout`** (4 tests): Two-line layout `"TOTAL A PAGAR"` / `"71,15"` — different values, whole euros, item lines preceding the label.

**`TestContinenteParseTotalNotFound`** (6 tests): No label, partial label (`"TOTAL"` alone), `"TOTAL POUPANCA"`, price on third line (documents the one-gap limit), label as last line, empty text.

**`TestContinenteParseTotalFixture`** (1 test): Real `continente_example.txt` → `None` because `"Cartao Credito"` sits between the label and the price — one-gap limitation in action.

**`TestPingoDoceParseTotalTwoLineLayout`** (3 tests): Two-line layout with surrounding `"TOTAL"` and `"TOTAL POUPANÇA"` lines that must be skipped; verifies only `"TOTAL A PAGAR"` is matched.

**`TestPingoDoceParseTotalInlineLayout`** (3 tests): Inline ≥4-token layout; also confirms that a 3-token-only label line correctly falls back to the next line rather than misreading `"PAGAR"` as a price.

**`TestPingoDoceParseTotalNotFound`** (5 tests): No label, `"TOTAL"` alone, `"TOTAL POUPANÇA"`, label as last line, empty text.

**`TestPingoDoceParseTotalFixture`** (1 test): Real `pingo_doce_example.txt` → `None` because the fixture has no `"TOTAL A PAGAR"` line at all.

---

### `tests/test_reviewer.py`

47 tests for `ParsedReceipt` computed properties (`computed_total`, `total_match_status`, `warned_items`), `_should_auto_confirm()`, and `review_receipt()`. All passing. Run with: `pytest tests/test_reviewer.py -v`

**Test strategy:**
- `ParsedReceipt` properties are pure computed logic — minimal instances built directly from `_make_receipt()` / `_make_item()` helpers; no OCR or parser involved.
- `_should_auto_confirm()` is tested by controlling env vars with `monkeypatch` and patching `review.reviewer.sys` (the `sys` module reference inside `reviewer.py`) so each test controls `sys.stdout.isatty()` independently of pytest's own stdout capture.
- `review_receipt()` is tested in two groups: auto-confirm paths (no user input) and interactive paths (full mock stack: `review.reviewer.sys`, `display_receipt_table`, `_console.input`, `_console.print`).
- Uses `unittest.mock.patch` / `patch.object` throughout — no `pytest-mock` dependency.

**Test helpers (module-level):**
- `_make_item(raw_name, total_price, warnings)` — minimal `ParsedItem` factory.
- `_make_receipt(items, receipt_total, store)` — minimal `ParsedReceipt` factory using a fixed fake path (`test_receipt.jpg`) and purchased_at `datetime(2026, 3, 26, 19, 39)`.

**`TestParsedReceiptComputedTotal`** (6 tests): Single item, multiple items summed correctly, empty list → `0.0`, floating-point accumulation rounded correctly (`0.1 + 0.2 → 0.30`), result rounded to 2 d.p., 10-item basket sum.

**`TestParsedReceiptTotalMatchStatus`** (8 tests): `None` when `receipt_total` is `None`; `True` for exact match, positive tolerance (+0.01), negative tolerance (−0.02), exact boundary (0.02); `False` just over tolerance (0.03), large mismatch, reversed mismatch (computed > receipt).

**`TestParsedReceiptWarnedItems`** (7 tests): Empty result when no warnings; 1-based index correct; clean items skipped; non-contiguous positions preserve correct list-position indices; item with multiple warnings appears once in `warned_items`; all items warned returns full list; identity check (returns the same `ParsedItem` object, not a copy).

**`TestShouldAutoConfirm`** (12 tests): Env var `"1"` triggers; `"0"` does not; whitespace around `"1"` stripped correctly; absent env var does not trigger; empty string does not trigger; CLI flag `True` triggers; CLI flag `False` alone does not trigger; non-TTY stdout triggers; is-TTY stdout does not trigger alone; env var takes priority over TTY; all three conditions active; only TTY condition active.

**`TestReviewReceiptAutoConfirmPaths`** (3 tests): `auto_confirm=True` returns `True` and `display_receipt_table` not called; env var `RECEIPT_NO_REVIEW=1` same result; non-TTY stdout same result.

**`TestReviewReceiptInteractivePaths`** (11 tests): Lowercase `"y"` confirms; uppercase `"Y"` confirms (`.strip().lower()` normalisation documented); `"n"` aborts; empty input aborts; `"yes"` aborts (only single letter accepted); non-`y` strings abort; `"  y  "` with surrounding whitespace confirms; `EOFError` caught → `False`; `KeyboardInterrupt` caught → `False`; `display_receipt_table` called exactly once on the interactive path; `display_receipt_table` not called on auto-confirm path.

---

### `tests/test_layout.py`

13 tests for `ocr/layout.py`. All passing. Run with: `pytest tests/test_layout.py -v`

Uses `SimpleNamespace` mock objects to simulate Vision API word bounding boxes without touching the real API. Mocks mirror only the parts of the Vision proto that `reconstruct_lines_from_annotation` reads: `pages[*].blocks[*].paragraphs[*].words[*].bounding_box.vertices` and `.symbols`.

**`TestReconstructLinesEdgeCases`** (3 tests): empty annotation → `None`, all-zero vertices → `None`, single word → that word as one line.

**`TestReconstructLinesSingleLine`** (3 tests): two words at the same Y → one line; words at same Y but shuffled X → X-sorted output; words spanning a small Y range within threshold → merged to one line.

**`TestReconstructLinesMultipleLines`** (2 tests): words on clearly separate Y levels → separate lines in correct order; zero-height bounding boxes (geometry noise) are excluded from threshold computation but still placed on a line.

**`TestReconstructLinesColumnSplit`** (5 tests): the key regression scenario — a left-column quantity expression and a right-column total at the same Y midpoint merge onto one line, while the next item at a clearly different Y stays separate. Key test: `test_column_split_total_lands_on_qty_line` — verifies that `"2,53"` lands on the same line as `"1,015 X 2,49"` when their Y midpoints are within the threshold.

---

### `tests/test_deskew.py`

26 unit tests for `ocr/deskew.py`. All passing. Run with: `pytest tests/test_deskew.py -v`

Uses synthetic images generated with `numpy` + `cv2.imencode` — no real receipt photographs required. A rotating helper (`_make_rect_image_bytes(tilt_deg)`) creates a white rectangle on a dark background at a controlled angle, giving deterministic inputs for angle assertion.

**Test classes:**

**`TestDeskewSignConventionAndFormula`** (9 tests): straight receipt (`measured ≈ 0°`), CW-leaning receipt (`measured ≈ +1.684°` → negative cv2 angle), CCW-leaning receipt (`measured ≈ −0.9°`), custom `target_tilt`. Key invariant verified with floating-point equality: `cv2_angle_applied == target_tilt − measured_tilt`.

**`TestDeskewNoOp`** (3 tests): uses `min_rotation_deg=5.0°` to make the no-op threshold trigger reliably; verifies `cv2_angle_applied == 0.0` and output bytes are identical to input.

**`TestDeskewGracefulDegradation`** (6 tests): solid-black image (no contours → `corners_found=False`), `caplog` assertion for `WARNING` log line, corrupted bytes (`NameError` on imdecode). Verifies no exception is raised in all cases.

**`TestDeskewContourFallback`** (3 tests): `poly_epsilon=0.001` on a JPEG-compressed rectangle forces `approxPolyDP` to produce many vertices → `minAreaRect` fallback; verifies no exception and plausible tilt measurement.

**`TestDeskewResultMetadata`** (5 tests): `target_tilt` field in result, `corners_found` semantics, `cv2_angle_applied` non-zero when rotation executed.

**Test infrastructure:** `_make_rect_image_bytes(tilt_deg)`, `_make_solid_image_bytes(intensity)`, `_test_settings(**overrides)` helpers. `morph_kernel_size=7` used in tests (smaller kernel for clean synthetic images vs. production value of 25).

---

### `tests/test_deskew_integration.py`

5 integration tests using real receipt images and the live Vision API. All guarded with `@pytest.mark.integration` and skipped automatically when `GOOGLE_APPLICATION_CREDENTIALS` is not set.

**`TestDeskewResultOnRealReceipts`** (3 tests): `corners_found=True` and `|measured_tilt| ≤ 10°` for `pingo-doce-receipt-example.jpg` and `continente-receipt-example.jpg`.

**`TestDeskewOCRQuality`** (2 tests): for each receipt, sends both original bytes and deskewed bytes directly to the Vision API (bypassing the pipeline), scores both against known-good reference text using `SequenceMatcher` (same metric as `sandbox-ocr-improvement.ipynb`), asserts `deskewed_score >= original_score`.

Reference texts (`_EXPECTED_PINGO_DOCE_1`, `_EXPECTED_CONTINENTE_1`) are copied verbatim from the sandbox notebook Cell 3.

---

### `tests/test_continente_invoice_online_parser.py`

34 tests for `ContinenteParser` exercised with the online invoice fixture. All passing. Run with: `pytest tests/test_continente_invoice_online_parser.py -v`

Imports `ContinenteParser` aliased as `ContinenteInvoiceOnlineParser` — a deliberate alias so the test names remain meaningful (they describe invoice-specific behaviour) without requiring a dedicated subclass in the production code.

**Test strategy:** parser tested exclusively through its public interface. Expected values derived by manually tracing the parser logic against the fixture — NOT by recording live output. Fixture represents pdfplumber-extracted text from a real Continente "Fatura Recibo" PDF (order 10/05/2026, 17 receipt lines → 43 purchase rows).

**`TestContinenteInvoiceOnlineParserDate`** (2 tests): `parse_datetime()` returns `datetime(2026, 5, 10, 18, 49)` from the `Nro:FR ...` header line; raises `ValueError` when no date is present.

**`TestContinenteInvoiceOnlineParserTotal`** (2 tests): `parse_total()` returns `54.93` from `TOTAL A PAGAR 54,93`; returns `None` when total line is absent.

**`TestContinenteInvoiceOnlineParserItems`** (26 tests): Full item coverage:
- Total count = 43 purchase rows
- Effective total = `€54.93` (gross − discounts, rounded to 2 d.p.)
- SERVICO DE ENTREGA: `total_price=6.99`, `discount=6.99` (free-delivery promotion via gross_up: `0.00 + 6.99`)
- NxWG: `IOG LIQ SKYR MOR 4X160G CNT EQ` → 4 rows, multiplier stripped, `160G` preserved in `raw_name`, `weight=0.16`
- Weighted item: `MANGA 0.535kg × 2.60€/kg` → 1 row, discount applied with gross_up
- Integer-qty: `BEB VEG SOJA CNT EQ 1L 12 X 0,79 9,48` → 12 rows
- Items without discount: `total_price` equals printed price, `discount=0.0`
- Items with discount: `effective_price = total_price − discount` = receipt-printed price

**`TestContinenteInvoiceOnlineParserDiscount`** (4 tests): `_RE_DESCONTO_POUPANCA_INVOICE` regex directly — matches standard line, matches cedilla variant, does not match `POUPANCA` (physical receipt format), does not match `DESCONTO DIRETO`.

---

### `tests/fixtures/continente_example.txt`

Real OCR fixture for Continente parser tests. Date: 26/03/2026. Source: `Nro:FS AAI303/101892`.

Covers: NxWG token `3*90G` (with `*` OCR variant), single unit inline price+weight, single unit price on next line, single unit no weight + POUPANCA gross_up (discount look-ahead consumed; `total_price` restored to shelf price), category headers ending in `:`, Pattern 2 full form (`0,270 X 3,49 0,94`), Pattern 2 short form (`0,550 X 2,49` / total on third line).

Parser output: 8 individual units across 6 distinct products.

---

### `tests/fixtures/continente_column_layout.txt`

Fixture representing the **post-reconstruction** form of a two-column Continente receipt. This is the text that `ocr/layout.py` would produce — right-column prices already placed on the same line as their quantity expressions.

Key line: `(A) CLEMENTINA  1,015 X 2,49  2,53` — demonstrates that the weighted qty+price block is on the same line, which is what the parser expects.

Used exclusively by `TestContinenteColumnLayout` in `test_parsers.py`.

---

### `tests/fixtures/continente_invoice_online_example.txt`

Fixture representing the text that `pdfplumber.extract_text()` produces from a real Continente "Fatura Recibo" PDF invoice (online order delivered 10/05/2026). Used exclusively by `test_continente_invoice_online_parser.py`.

17 item lines → 43 individual purchase rows. Receipt total: `€54.93`.

Covers all Continente item patterns in invoice context:
- Pattern 1 integer qty: `(A) ATUM POSTA NATURAL CNTEQ 85G` / `2 X 0,89  1,78` with `Desconto/Poupanca 0,20` (consumed as look-ahead, gross_up applied)
- Pattern 1 with qty 12: `(A) BEB VEG SOJA CNT EQ 1L` / `12 X 0,79  9,48` (no discount)
- Pattern 2 decimal weight: `(A) MANGA` / `0,535 X 2,60  1,39` with `Desconto/Poupanca 0,21`
- Pattern 3 NxWG: `(A) IOG LIQ SKYR MOR 4X160G CNT EQ  2,09` (4 rows, no discount)
- Single-line with inline price (no qty line): `(C) PTN CHAMPO LISO E SEDOSO 500ML  5,59` with `Desconto/Poupanca 2,40`
- SERVICO DE ENTREGA delivery item: `(C) SERVICO DE ENTREGA  0,00` with `Desconto/Poupanca 6,99` (free delivery; gross_up stores `total_price=6.99, discount=6.99`)
- Category headers ending with `:` (e.g. `Higiene:`, `Laticinios/Beb. Veg.:`) — skipped correctly
- Date line: `Nro:FR AAB897/110208 10/05/2026 18:49`

---

### `tests/fixtures/pingo_doce_example.txt`

Real OCR fixture for Pingo Doce parser tests. Date: 28/03/2026.

Covers: Format B inline price with period decimal (`1.29`), Format B no weight (plain integer `750` in name), Format B weight glued to brand code (`PD400G`), Format C price on next line + NU token (`10U`), Format C no weight, Format C weight in name, Format A inline qty+price block, Format D short qty line + third-line total, NxWG glued brand suffix (`4X170GPD`), NU × integer qty (`6U 2 X 2,09` → 12 rows), VAT prefix `C.` (OCR noise period), Poupança Imediata skip.

Parser output: 33 individual units across 10 distinct products.

---
