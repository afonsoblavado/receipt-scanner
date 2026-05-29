"""
models/schemas.py

Pydantic models for receipt-scanner.

─── WHAT IS THIS FILE? ───────────────────────────────────────────────────────

This file defines the SHAPE and VALIDATION RULES for data as it moves between the layers of the application.
It has nothing to do with the database, it is purely about describing what valid data looks like in Python memory.

Think of it as a CONTRACT: every layer of the app agrees on what a receipt, a product, and a purchase must look like before anything is saved or read.

─── WHERE DOES IT FIT? ───────────────────────────────────────────────────────

    Receipt image
         ↓
       OCR (Google Vision)
         ↓
      Parser                        ← produces raw Python dicts
         ↓
    Pydantic schemas (THIS FILE)    ← validates and structures that data
         ↓
      Repository                    ← passes clean data to the database layer
         ↓
    SQLAlchemy ORM (db.py)          ← translates Python objects into SQL
         ↓
      SQLite / PostgreSQL           ← data is stored on disk

Pydantic runs BEFORE the database is ever touched.
If the parser produces a negative price or an empty product name, Pydantic raises a clear error immediately; the database never sees bad data.

─── PYDANTIC vs SQLALCHEMY ───────────────────────────────────────────────────

These two files describe the same real-world entities (receipts, products, purchases) but serve completely different purposes:
    schemas.py  (Pydantic)     → validates data INSIDE the Python application
    db.py       (SQLAlchemy)   → maps that data TO and FROM the database

They are kept separate because validation and storage are genuinely different responsibilities.
One runs before the database is touched, the other after.
A merged approach (e.g. SQLModel) is possible but less flexible at scale (see db.py for a fuller explanation of this decision).

─── THE CREATE / READ PATTERN ────────────────────────────────────────────────

Two kinds of models exist for each entity:

    Create : data coming IN to be saved
             → no id, no created_at (the database generates these)
             → used by the parser and repository when inserting rows

    Read   : data coming OUT of the database
             → includes id and created_at
             → used when querying, exporting, or displaying data

This separation is intentional.
If id existed on a Create model, nothing would stop a bug from accidentally overwriting an existing row by passing a hardcoded id.
Keeping them separate makes that class of mistake impossible.

Read models inherit from their Create counterpart (validation rules are defined once and apply in both directions automatically).

─── THREE ENTITIES ───────────────────────────────────────────────────────────

    Receipt  — one per scanned image
               stores raw OCR text and image path
               pipeline/consultancy table — never queried for analysis

    Product  — one per unique (raw_name, store) pair
               manual enrichment table (pretty name, category, nutrition) filled manually.
               And then the pipeline looks it up automatically.

    Purchase — one row per individual item bought
               the main analysis table (no joins needed).
"""

from datetime import datetime
from pydantic import BaseModel, field_validator


# ──────────────────────────────────────────────────────────────────────────────
# PARSED ITEM
# Intermediate data structure produced by parsers and consumed by the
# repository. Carries ONLY item-level facts that a parser can know from the
# receipt alone — no receipt_id (DB-generated), no date/store (context filled
# by the repository when assembling the persisted PurchaseCreate).
#
# WHY A SEPARATE TYPE INSTEAD OF PurchaseCreate WITH SENTINEL DEFAULTS:
#   PurchaseCreate.receipt_id is a real foreign key — making it nullable or
#   defaulting it to 0 would weaken the schema's guarantees and let invalid
#   data slip through. Keeping ParsedItem as a separate, narrower contract
#   means: parsers never have to lie about what they know, and the validation
#   on PurchaseCreate stays strict (every field is real and required).
#
# WHY PYDANTIC AND NOT @dataclass:
#   Pydantic gives free type coercion at the parser/repository boundary,
#   catching parser bugs (e.g. a string passed where a float is expected)
#   immediately rather than deep inside the SQL layer. No custom validators
#   are added here on purpose — the persistence-side validation lives on
#   PurchaseCreate, which is the contract that actually reaches the DB.
# ──────────────────────────────────────────────────────────────────────────────

class ParsedItem(BaseModel):
    """
    A single item extracted by a parser, before it is associated with a
    persisted receipt.

    Fields
    ------
    raw_name    : product name exactly as captured by the parser (already cleaned)
    total_price : price for ONE individual unit, in euros (already split for bundles)
    weight           : per-unit weight in kg, if available (else None)
    price_unit       : euros per kg, if available (else None)
    weight_from_name : True when weight was extracted from a token embedded in the
                       product name (e.g. '400G' in 'COGUMELOS LAMINADOS 400G').
                       These are canonical per-unit package weights — fixed per
                       product, not per purchase. The repository uses this flag to
                       auto-populate products.weight at receipt processing time.
                       False when weight came from a till measurement on the receipt
                       qty/price line (e.g. CLEMENTINA 1,015 × 2,49), from a NU-only
                       token (quantity but no weight), or when there is no weight at all.
    """

    raw_name: str
    total_price: float
    weight: float | None = None
    price_unit: float | None = None
    weight_from_name: bool = False
    warnings: list[str] = []
    # WHY list[str] AND NOT A CUSTOM TYPE:
    #   Warnings are human-readable messages produced by the parser and
    #   displayed in the review terminal table. A plain list of strings is
    #   the simplest contract that works for both Phase 1 (terminal display)
    #   and any future Phase 2 UI (Streamlit cell, FastAPI JSON field). No
    #   structured metadata is needed at this stage.
    #
    # WHY DEFAULT [] IS SAFE HERE (no mutable-default-argument trap):
    #   Pydantic models copy default values on each instantiation, so all
    #   ParsedItem instances get their own independent list. This is different
    #   from a plain Python dataclass where a mutable default is shared.

    discount: float = 0.0
    # Effective discount applied to this individual purchase row, in euros.
    #
    # WHY FLOAT = 0.0 AND NOT Optional[float]:
    #   Zero is the natural "no discount" state. Optional would require None
    #   checks in every downstream consumer (repository, review table, export).
    #   A default of 0.0 means "no discount" without changing any existing call
    #   site — all parsers that do not detect a discount leave this field at its
    #   default.
    #
    # VALUE SEMANTICS:
    #   Always non-negative. For bundle items (NxWG, NU, integer-qty), the
    #   receipt-level discount is distributed evenly across all emitted rows
    #   (see BaseParser._distribute_discount). Rounded to 2 decimal places.


# ──────────────────────────────────────────────────────────────────────────────
# RECEIPT
# Pipeline/consultancy table — stores raw OCR output and image metadata.
# Never queried directly for analysis; used to reprocess receipts if needed.
# ──────────────────────────────────────────────────────────────────────────────

class ReceiptCreate(BaseModel):
    """
    Represents a scanned receipt ready to be saved.

    Fields
    ------
    store            : supermarket name (mandatory)
    purchased_at     : purchase datetime extracted from the receipt (mandatory)
    ocr_text   : fully-processed OCR string produced by the pipeline:
                   1. Deskew (ocr/deskew.py)            — corrects tilt/rotation
                   2. Google Cloud Vision API            — word bounding boxes
                      (DOCUMENT_TEXT_DETECTION)
                   3. Coordinate reconstruction          — merges two-column layout
                      (ocr/layout.py)                      onto single lines for parsers
                 None only for receipts scanned before this field was introduced.
    image_path : path to the original receipt image file
    """

    store: str
    purchased_at: datetime
    ocr_text: str | None = None
    image_path: str

    @field_validator("store")
    @classmethod
    def store_must_be_supported(cls, v: str) -> str:
        supported = {"continente", "pingo_doce", "lidl", "elcorteingles"}
        v = v.strip().lower()
        if v not in supported:
            raise ValueError(f"store must be one of {supported}, got '{v}'")
        return v

    @field_validator("image_path")
    @classmethod
    def image_path_must_not_be_empty(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("image_path cannot be empty")
        return v.strip()


class ReceiptRead(ReceiptCreate):
    """
    Represents a receipt as it exists in the database.
    Inherits all fields and validators from ReceiptCreate.
    """

    id: int
    created_at: datetime

    model_config = {"from_attributes": True}  # Allows building from a SQLAlchemy ORM object


# ──────────────────────────────────────────────────────────────────────────────
# PRODUCT
# Manual enrichment lookup table.
# One row per unique (raw_name, store) combination.
# The pipeline auto-inserts a bare row when it sees a new product.
# You later fill pretty_name, category, and nutrition manually via SQL UPDATE.
# A script then propagates those values into the purchases table.
# ──────────────────────────────────────────────────────────────────────────────

class ProductCreate(BaseModel):
    """
    Represents a product entry to be saved to the products table.

    The composite key is (raw_name, store) — this guarantees uniqueness across supermarkets, since the same product may have different raw names depending on which store it was bought from.

    All enrichment fields (pretty_name, category, nutrition) are optional.
    The pipeline only fills raw_name and store on first encounter.
    Everything else is filled manually later.

    Nutrition values are per 100g (standard Portuguese label format).

    Fields
    ------
    raw_name         : exactly as it appears on the receipt
    store            : supermarket
    pretty_name      : human-readable product name (filled manually)
    category         : product category (filled manually)
    energy_kcal      : energy in kcal per 100g (filled manually)
    fat              : total fat in grams per 100g (filled manually)
    saturated_fat    : saturated fat in grams per 100g (filled manually)
    carbohydrate     : total carbohydrate in grams per 100g (filled manually)
    sugars           : sugars in grams per 100g (filled manually)
    fibre            : fibre in grams per 100g (filled manually)
    protein          : protein in grams per 100g (filled manually)
    salt             : salt in grams per 100g (filled manually)
    """

    raw_name: str
    store: str
    pretty_name: str | None = None
    category: str | None = None
    weight: float | None = None     # kg per unit — filled manually; used by --enrich to populate purchase.weight and compute price_unit

    # Nutrition — all optional, per 100g
    energy_kcal: float | None = None
    fat: float | None = None
    saturated_fat: float | None = None
    carbohydrate: float | None = None
    sugars: float | None = None
    fibre: float | None = None
    protein: float | None = None
    salt: float | None = None

    @field_validator("raw_name")
    @classmethod
    def raw_name_must_not_be_empty(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("raw_name cannot be empty")
        return v.strip()

    @field_validator("store")
    @classmethod
    def store_must_be_supported(cls, v: str) -> str:
        supported = {"continente", "pingo_doce", "lidl", "elcorteingles"}
        v = v.strip().lower()
        if v not in supported:
            raise ValueError(f"store must be one of {supported}, got '{v}'")
        return v


class ProductRead(ProductCreate):
    """
    Represents a product as it exists in the database.
    Inherits all fields and validators from ProductCreate.
    """

    id: int
    created_at: datetime

    model_config = {"from_attributes": True}


# ──────────────────────────────────────────────────────────────────────────────
# PURCHASE
# The main analysis table, one row per individual item bought.
# Flat structure: no joins needed for daily analysis queries.
#
# Pricing logic:
#   total_price  = price as it appears on the receipt for an individual unit.
#   PS: it can happen that a bundle or pack is listed as one line on the receipt, but we want to split it into individual items for analysis.
#       In that case total_price is the price of one unit, i.e. the bundle price divided by quantity.
#   weight       = product/unit weight in kg, parsed from the receipt (nullable, can be filled manually later if missing)
#   price_unit   = total_price / weight in euros/kg (nullable, only for weighted items)
#
# Examples:
#   (colocar um exemplo fácil)
#   COGUMELOS 400G x2   -> total price in the receipt = 1.98€ -> total_price=0.99,   weight=0.400, price_unit=2.475
#   IG 000% MOR 4X170G  -> total price in the receipt = 1.59€ -> total_price=0.3975, weight=0.170, price_unit=2.34
#
# Nutrition columns mirror the products table (per 100g).
# They start as NULL and are populated by running a lookup script against the products table after manual enrichment.
# ──────────────────────────────────────────────────────────────────────────────

class PurchaseCreate(BaseModel):
    """
    Represents a single purchased item ready to be saved.

    Fields
    ------
    receipt_id       : foreign key to the receipts table
    purchased_at     : purchase datetime (copied from receipt)
    store            : supermarket name
    raw_name         : exactly as it appears on the receipt
    pretty_name      : looked up from products table at save time (nullable)
    category         : looked up from products table, default 'uncategorised'
    price_unit       : euros/kg — only present for weighted items (nullable)
    weight           : weight in kg parsed from receipt (nullable)
    total_price      : price paid for an individual unit, in euros (mandatory)
    nutrition fields : all nullable, populated later from products table
    """

    receipt_id: int
    purchased_at: datetime
    store: str
    raw_name: str
    pretty_name: str | None = None
    category: str = "uncategorised"

    # Pricing
    price_unit: float | None = None     # euros/kg — nullable, only for weighted items
    weight: float | None = None         # kg       — nullable, only for weighted items
    total_price: float                  # euros    — always required (pre-discount, as printed)
    discount: float = 0.0               # euros    — effective per-unit discount (distributed from receipt line)

    # Nutrition — all nullable, per 100g, populated later from products table
    energy_kcal: float | None = None
    fat: float | None = None
    saturated_fat: float | None = None
    carbohydrate: float | None = None
    sugars: float | None = None
    fibre: float | None = None
    protein: float | None = None
    salt: float | None = None

    @field_validator("raw_name")
    @classmethod
    def raw_name_must_not_be_empty(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("raw_name cannot be empty")
        return v.strip()

    @field_validator("store")
    @classmethod
    def store_must_be_supported(cls, v: str) -> str:
        supported = {"continente", "pingo_doce", "lidl", "elcorteingles"}
        v = v.strip().lower()
        if v not in supported:
            raise ValueError(f"store must be one of {supported}, got '{v}'")
        return v

    @field_validator("total_price")
    @classmethod
    def total_price_must_be_positive(cls, v: float) -> float:
        if v <= 0:
            raise ValueError(f"total_price must be positive, got {v}")
        return v

    @field_validator("discount")
    @classmethod
    def validate_and_round_discount(cls, v: float) -> float:
        """
        Enforce non-negativity and round to 2 decimal places (half-up).

        WHY 2 DECIMAL PLACES:
            Per-unit discounts are derived by dividing a receipt-level discount
            by the number of rows. We store discounts at cent precision because
            the value is user-facing money, shown in the review table and saved
            to the purchases table for downstream analytics. This keeps discount
            storage aligned with euro-cent reporting instead of preserving sub-cent
            shares that cannot be charged or displayed directly.

        WHY NON-NEGATIVE AND NOT STRICTLY POSITIVE:
            0.0 is the valid default state ("no discount applied"). A strictly
            positive constraint would require callers to omit the field for
            non-discounted items, breaking the simple default-to-zero contract.
        """
        if v < 0:
            raise ValueError(f"discount must be non-negative, got {v}")
        from decimal import Decimal, ROUND_HALF_UP
        return float(Decimal(str(v)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

    @field_validator("price_unit")
    @classmethod
    def round_price_unit(cls, v: float | None) -> float | None:
        """
        Normalise price_unit to 2 decimal places using half-up rounding.

        WHY ROUND HERE AND NOT IN THE PARSER:
            price_unit is derived (total_price / weight) and produces
            irrational floats for most weight-based items. Rounding at
            the schema boundary guarantees every parser produces the
            same DB representation without each parser needing to
            remember to round. The schema is the single source of truth
            for how monetary values are stored.

            Two decimal places matches euro cents — the smallest unit
            of currency the receipts ever express.

        WHY HALF-UP AND NOT Python's built-in round():
            Python uses banker's rounding (round-half-to-even), so
            round(1.445, 2) gives 1.44 instead of 1.45. For prices this
            is counterintuitive and inconsistent with what appears on a
            receipt. Half-up (1.445 → 1.45, 1.554 → 1.55) matches the
            conventional rounding used everywhere else in the codebase
            (BaseParser.compute_price_unit uses the same Decimal strategy).
        """
        if v is None:
            return None
        from decimal import Decimal, ROUND_HALF_UP
        return float(Decimal(str(v)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


class PurchaseRead(PurchaseCreate):
    """
    Represents a purchase as it exists in the database.
    Inherits all fields and validators from PurchaseCreate.
    """

    id: int
    created_at: datetime

    model_config = {"from_attributes": True}