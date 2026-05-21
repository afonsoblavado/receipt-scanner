"""
database/db.py

Database connection and ORM table definitions for receipt-scanner.

─── WHAT IS THIS FILE? ───────────────────────────────────────────────────────

This file is the BRIDGE between your Python application and the database.
It has two responsibilities:

    1. Create the SQLAlchemy engine and session factory
       (how to connect to the database and how to open/close work units)

    2. Define the database tables as Python classes
       (what the tables look like on disk — columns, types, constraints)

─── PYDANTIC vs SQLALCHEMY — UNDERSTANDING THE DIFFERENCE ────────────────────

Both schemas.py and this file describe the same real-world entities.
This feels repetitive at first but they serve completely different purposes:

    schemas.py  (Pydantic)
        → Lives entirely in Python memory
        → Validates data BEFORE the database is touched
        → Answers: "is this data correct and complete?"
        → Example: catches a negative total_price before any INSERT runs

    db.py  (SQLAlchemy ORM)
        → Translates Python objects into SQL statements
        → Defines what tables and columns exist on disk
        → Answers: "how do I store and retrieve this data?"
        → Example: turns a Purchase object into an INSERT INTO purchases ...

The flow between them is:

    PurchaseCreate (Pydantic)    ← parser produces this, Pydantic validates it
            ↓
       repository.py             ← converts Pydantic model into ORM model
            ↓
    Purchase (SQLAlchemy ORM)    ← SQLAlchemy translates this into SQL
            ↓
      SQLite / PostgreSQL        ← data lands on disk

Pydantic never writes to the database.
SQLAlchemy never validates your business rules.
Each does one thing and does it well (this is the single responsibility principle, one of the most important ideas in professional software design).

─── WHY NOT MERGE THEM INTO ONE FILE? ────────────────────────────────────────

A library called SQLModel (built by the FastAPI author) merges Pydantic and SQLAlchemy into a single class definition.
It is simpler for small projects.

However this project keeps them separate for two reasons:

    1. The Create/Read pattern — PurchaseCreate (no id) and PurchaseRead (with id) have different shapes.
       Expressing this cleanly requires separate models, which is natural with the separated approach and awkward with a merged one.

    2. Learning value — understanding where validation ends and persistence begins is a fundamental skill in backend development.
       Keeping them separate makes that boundary explicit and visible in your code.
       When you reach FastAPI in V2, this separation will feel natural because FastAPI is built on exactly this pattern.

─── PORTABILITY — SQLITE NOW, POSTGRESQL LATER ───────────────────────────────

Switching from SQLite to PostgreSQL in V3 requires changing exactly one line:

    DATABASE_URL=postgresql://user:password@host/dbname    ← in .env file

Nothing in this file changes. Nothing in schemas.py changes. Nothing in repository.py changes.
This is the entire point of using SQLAlchemy, it abstracts the database engine behind a consistent Python interface.

─── KEY CONCEPTS IN THIS FILE ────────────────────────────────────────────────

    Engine        → the actual connection to the database file or server
    SessionLocal  → a factory that produces sessions (units of work)
    Session       → one open conversation with the database: open → read/write
                    → commit → close. If something goes wrong, nothing is saved.
    Base          → the registry SQLAlchemy uses to track all ORM table classes
    init_db()     → creates all tables on first run; safe to call every startup

    Session lifecycle (open / commit / rollback / close) is owned by
    repository.py via its own @contextmanager. Keeping that logic in the
    repository keeps this file focused on "what the database looks like"
    rather than "how to talk to it".
"""


from datetime import datetime, date, timezone
from sqlalchemy import (
    create_engine,
    String, Text, Float, Integer, Date, DateTime,
    ForeignKey, UniqueConstraint
)
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped, mapped_column,
    relationship,
    sessionmaker
)

from config.settings import settings


# ──────────────────────────────────────────────────────────────────────────────
# ENGINE AND SESSION
# ──────────────────────────────────────────────────────────────────────────────

# The engine is the actual connection to the database file.
# connect_args={"check_same_thread": False} is required for SQLite only — it
# allows the same connection to be used across threads. PostgreSQL drivers
# reject unknown connect_args, so we set this conditionally to keep the V3
# PostgreSQL migration a single env-var change (no code edits).
is_sqlite = settings.database_url.startswith("sqlite")
engine = create_engine(
    settings.database_url,
    connect_args={"check_same_thread": False} if is_sqlite else {},
    echo=settings.env == "development",  # Logs all SQL queries in development. It will be silent in production.
)

# SessionLocal is a factory that creates database sessions.
# Each session is one unit of work: open -> read/write -> commit -> close.
# autocommit=False : control when changes are saved (explicit commit)
# autoflush=False  : changes are not sent to the DB until committing or flush manually
SessionLocal = sessionmaker(
    bind=engine,
    autocommit=False,
    autoflush=False,
)


# ──────────────────────────────────────────────────────────────────────────────
# BASE CLASS
# All ORM models inherit from this. SQLAlchemy uses it to track all tables.
# ──────────────────────────────────────────────────────────────────────────────

class Base(DeclarativeBase):
    pass


# ──────────────────────────────────────────────────────────────────────────────
# ORM MODELS
# Each class = one database table.
# Each Mapped[type] attribute = one column.
# ──────────────────────────────────────────────────────────────────────────────

class Receipt(Base):
    """
    Pipeline/consultancy table.
    One row per scanned receipt image.
    Stores raw OCR text and image path — never queried for analysis.
    Used to reprocess receipts if the parser is improved later.

    The (image_path) UNIQUE constraint guards against accidentally processing
    the same receipt twice. Without it, a re-run would silently double every
    purchase row and corrupt downstream spending analytics. The constraint
    surfaces duplicates as an IntegrityError that the repository converts
    into a clean DuplicateReceiptError for the caller.
    """

    __tablename__ = "receipts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    store: Mapped[str] = mapped_column(String, nullable=False)
    date: Mapped[date] = mapped_column(Date, nullable=False)
    # Full OCR text after the complete processing pipeline:
    #
    #   1. Image read from disk as raw bytes.
    #   2. Deskew (ocr/deskew.py)
    #         Detects and corrects tilt / rotation so that Vision receives a
    #         straight, axis-aligned image — improving character recognition
    #         quality on hand-held receipt photos.
    #   3. Google Cloud Vision DOCUMENT_TEXT_DETECTION
    #         Returns full_text_annotation with per-word bounding boxes.
    #         This mode is optimised for dense, structured printed text such
    #         as receipts, invoices, and labels.
    #   4. Coordinate reconstruction (ocr/layout.py)
    #         Re-groups Vision's word tokens by bounding-box Y proximity.
    #         Two-column receipt layouts print the item name on the left and
    #         its price on the right; Vision sometimes emits those as separate
    #         lines.  This step merges them onto the same line so that parser
    #         regexes (which expect "ITEM NAME  PRICE" on one line) work
    #         correctly.
    #
    # Nullable: rows saved before this column was introduced have NULL here.
    # NOTE: SQLite does not auto-add new columns to existing tables via
    # create_all(). If you have an existing database, run:
    #   ALTER TABLE receipts ADD COLUMN ocr_text TEXT;
    ocr_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    image_path: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    # One receipt -> many purchases
    # cascade="all, delete-orphan" means: if a receipt is deleted,
    # all its purchases are deleted automatically
    purchases: Mapped[list["Purchase"]] = relationship(
        "Purchase",
        back_populates="receipt",
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        UniqueConstraint("image_path", name="uq_receipt_image_path"),
    )


class Product(Base):
    """
    Manual enrichment lookup table.
    One row per unique (raw_name, store) combination.

    The pipeline inserts a bare row (raw_name + store only) the first time it encounters a product.
    Later it will be manually filled pretty_name, category, and nutrition via SQL UPDATE.
    A separate script then propagates those values into the purchases table.

    Nutrition values are per 100g (standard Portuguese label format).
    """

    __tablename__ = "products"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    raw_name: Mapped[str] = mapped_column(String, nullable=False)
    store: Mapped[str] = mapped_column(String, nullable=False)
    pretty_name: Mapped[str | None] = mapped_column(String, nullable=True)
    category: Mapped[str | None] = mapped_column(String, nullable=True)
    weight: Mapped[float | None] = mapped_column(Float, nullable=True)    # kg per unit — filled manually; used by --enrich to populate purchase.weight and compute price_unit

    # Nutrition — per 100g
    energy_kcal: Mapped[float | None] = mapped_column(Float, nullable=True)
    fat: Mapped[float | None] = mapped_column(Float, nullable=True)
    saturated_fat: Mapped[float | None] = mapped_column(Float, nullable=True)
    carbohydrate: Mapped[float | None] = mapped_column(Float, nullable=True)
    sugars: Mapped[float | None] = mapped_column(Float, nullable=True)
    fibre: Mapped[float | None] = mapped_column(Float, nullable=True)
    protein: Mapped[float | None] = mapped_column(Float, nullable=True)
    salt: Mapped[float | None] = mapped_column(Float, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    # Composite unique constraint, for the same product from two different stores
    # gets two separate rows, but it can never have two identical (raw_name, store) pairs
    __table_args__ = (
        UniqueConstraint("raw_name", "store", name="uq_product_raw_name_store"),
    )


class Purchase(Base):
    """
    Main analysis table.
    One row per individual item bought, items repeat as rows.

    Pricing logic:
    total_price  = price as it appears on the receipt for an individual unit.
    PS: it can happen that a bundle or pack is listed as one line on the receipt, but we want to split it into individual items for analysis.
        In that case total_price is the price of one unit, i.e. the bundle price divided by quantity.
    weight       = product/unit weight in kg, parsed from the receipt (nullable, can be filled manually later if missing)
    price_unit   = total_price / weight in euros/kg (nullable, only for weighted items)

    Nutrition columns start as NULL and are populated later by running a lookup script against the products table after manual enrichment.
    All nutrition values are per 100g.
    """

    __tablename__ = "purchases"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    # Foreign key to receipts — links each purchase back to its source receipt
    receipt_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("receipts.id", ondelete="CASCADE"),
        nullable=False,
    )

    date: Mapped[date] = mapped_column(Date, nullable=False)
    store: Mapped[str] = mapped_column(String, nullable=False)
    raw_name: Mapped[str] = mapped_column(String, nullable=False)
    pretty_name: Mapped[str | None] = mapped_column(String, nullable=True)
    category: Mapped[str] = mapped_column(String, nullable=False, default="uncategorised")

    # Pricing
    price_unit: Mapped[float | None] = mapped_column(Float, nullable=True)   # euros/kg
    weight: Mapped[float | None] = mapped_column(Float, nullable=True)        # kg
    total_price: Mapped[float] = mapped_column(Float, nullable=False)         # euros (pre-discount, as printed on receipt)
    # Effective per-unit discount in euros. Always non-negative; 0.0 = no discount.
    # When a receipt discount line is detected (e.g. DESCONTO DIRETO, Poupança Imediata),
    # the total discount is distributed evenly across all purchase rows generated for
    # that item (NxWG/NU bundles produce N rows, each carrying 1/N of the discount).
    #
    # NOTE: existing databases require a manual migration before this column is available:
    #   ALTER TABLE purchases ADD COLUMN discount REAL NOT NULL DEFAULT 0.0;
    discount: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)   # euros

    # Nutrition — per 100g, populated later from products table
    energy_kcal: Mapped[float | None] = mapped_column(Float, nullable=True)
    fat: Mapped[float | None] = mapped_column(Float, nullable=True)
    saturated_fat: Mapped[float | None] = mapped_column(Float, nullable=True)
    carbohydrate: Mapped[float | None] = mapped_column(Float, nullable=True)
    sugars: Mapped[float | None] = mapped_column(Float, nullable=True)
    fibre: Mapped[float | None] = mapped_column(Float, nullable=True)
    protein: Mapped[float | None] = mapped_column(Float, nullable=True)
    salt: Mapped[float | None] = mapped_column(Float, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    # Relationship back to the parent receipt
    receipt: Mapped["Receipt"] = relationship("Receipt", back_populates="purchases")


# ──────────────────────────────────────────────────────────────────────────────
# TABLE CREATION
# ──────────────────────────────────────────────────────────────────────────────

def init_db() -> None:
    """
    Creates all tables in the database if they do not already exist.
    Safe to call on every startup — does nothing if tables are already there.

    Called once from main.py at startup.
    Never drops or modifies existing tables, only creates missing ones.
    """
    Base.metadata.create_all(bind=engine)
