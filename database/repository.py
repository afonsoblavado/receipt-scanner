"""
database/repository.py

Database read and write operations for receipt-scanner.

─── WHAT IS THIS FILE? ───────────────────────────────────────────────────────

This file is the ONLY place in the entire codebase that talks to the database.
No other file should import SessionLocal or write SQL-like operations directly.
This is called the REPOSITORY PATTERN, a fundamental concept in professional software design.

─── WHY THE REPOSITORY PATTERN? ─────────────────────────────────────────────

Without this pattern, database logic leaks everywhere:
    main.py         → opens a session, writes a query
    batch/processor → opens another session, writes another query
    some future API → opens yet another session...

This creates three problems:
    1. Duplication — the same query written in five places
    2. Fragility   — change the schema and you hunt down every file that breaks
    3. Untestable  — you can't test main.py without a real database

With the repository pattern:
    → All database logic lives here, in one place
    → Every other layer calls a plain Python function: save_receipt(...)
    → To test, you can swap this file for a fake version with no database at all
    → When moving to PostgreSQL, only this file needs to be reviewed

─── WHERE DOES IT FIT? ───────────────────────────────────────────────────────

    Parser
        ↓
    Pydantic schemas (schemas.py)   ← validates the data
        ↓
    Repository (THIS FILE)          ← converts Pydantic → ORM, reads/writes DB
        ↓
    SQLAlchemy ORM (db.py)          ← translates Python objects into SQL
        ↓
    SQLite / PostgreSQL             ← data lands on disk

─── WHAT IS A SESSION? ───────────────────────────────────────────────────────

A session is one unit of work with the database:
    open session → make changes → commit → close

If anything goes wrong before commit(), the changes are discarded.
This guarantees that the database never ends up in a half-written state,
for example, a receipt saved but its purchases not yet saved.

This guarantee is called ATOMICITY and is one of the core properties of relational databases (part of ACID).

─── FUNCTIONS IN THIS FILE ───────────────────────────────────────────────────

    save_receipt_with_items()       → saves a receipt and all its items in
                                      a SINGLE transaction (all-or-nothing).
                                      The only public write entry point.

    get_all_purchases()             → returns every purchase row (for export)

    propagate_product_enrichment()  → fills NULL values in purchases using
                                      the products table as lookup

─── WHY ONE COMBINED WRITE FUNCTION INSTEAD OF save_receipt + save_purchases ─

A receipt and its items are conceptually one fact: "this shop visit happened".
Splitting the write across two transactions meant that if the second one
failed, the database held an orphaned receipt row with no purchases \u2014
and a re-run created a second orphan. Combining them into one transaction
restores the atomicity guarantee documented above (all-or-nothing) and makes
the code calling the repository simpler: one call, one outcome.
"""

import logging
from contextlib import contextmanager
from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy.orm import Session

from database.db import SessionLocal, Receipt, Product, Purchase
from models.schemas import ReceiptCreate, ParsedItem, PurchaseCreate, PurchaseRead

logger = logging.getLogger(__name__)


# ──────────────────────────────────────────────────────────────────────────────
# CUSTOM EXCEPTIONS
#
# Defining domain-specific exceptions here lets callers (processor.py) catch
# specific failure modes and produce clear user-facing error messages,
# without leaking SQLAlchemy types out of the repository.
# ──────────────────────────────────────────────────────────────────────────────

class DuplicateReceiptError(Exception):
    """Raised when attempting to save a receipt that already exists (same store + datetime)."""
    pass


# ──────────────────────────────────────────────────────────────────────────────
# SESSION CONTEXT MANAGER
# ──────────────────────────────────────────────────────────────────────────────

@contextmanager
def get_session():
    """
    Opens a database session and guarantees it is closed after use.

    Used as a context manager throughout this file:

        with get_session() as session:
            session.add(some_orm_object)
            session.commit()

    The try/except/finally block ensures three things:
        1. If everything works     → changes are committed and session is closed
        2. If an exception occurs  → changes are rolled back (nothing is saved) and the session is closed cleanly
        3. The session is ALWAYS closed (no dangling connections)

    Rolling back on error is critical for data consistency.
    Without it, a crash halfway through saving a receipt could leave partial data in the database with no way to know what was saved and what wasn't.

    @contextmanager is a decorator from Python's standard library that turns this generator function into something usable with the 'with' statement.
    The yield is the point where the code inside the 'with' block runs.
    """
    session: Session = SessionLocal()
    try:
        yield session
        session.commit()

    except Exception as e:
        session.rollback()
        logger.error(f"Database session error — changes rolled back. Error: {e}")
        raise

    finally:
        session.close()


# ──────────────────────────────────────────────────────────────────────────────
# RECEIPTS + PURCHASES (combined transaction)
# ──────────────────────────────────────────────────────────────────────────────

def save_receipt_with_items(
    receipt: ReceiptCreate,
    items: list[ParsedItem],
) -> tuple[int, int]:
    """
    Saves a receipt and all its parsed items in a SINGLE atomic transaction.

    This is the only public write entry point in the repository. It exists
    because a receipt and its items are conceptually one fact and must
    succeed or fail together \u2014 splitting the write would allow orphaned
    receipt rows on partial failure (a real bug in the previous design).

    Pipeline performed inside one session:
        1. Reject the write early if a receipt with the same
           (store, purchased_at) already exists.
        2. Insert the receipt; flush() to obtain its auto-generated id.
        3. For each ParsedItem:
             a. get-or-create the matching Product row (bare entry, no
                enrichment is copied at insert time \u2014 see below).
             b. Build a validated PurchaseCreate (this is where receipt_id,
                date, and store from the receipt context are attached;
                the parser never had to know them).
             c. Convert to a Purchase ORM row.
        4. Bulk-add all purchases; the context manager commits everything.

    WHY ENRICHMENT IS NOT COPIED AT INSERT TIME:
        Earlier, this function copied pretty_name and category from
        already-enriched products at insert time. That meant: a freshly
        inserted purchase could end up with name+category populated but
        all 8 nutrition fields NULL \u2014 a partial enrichment state that no
        explicit code path produces. Removing the copy makes enrichment
        a single, well-defined responsibility of propagate_product_enrichment()
        invoked via `python main.py --enrich`. One source of truth, one rule.

    Parameters
    ----------
    receipt : ReceiptCreate
        Validated receipt metadata (store, date, ocr_text, image_path).
    items : list[ParsedItem]
        Item-level facts produced by the parser \u2014 no receipt_id, no
        store, no date (those come from `receipt`).

    Returns
    -------
    tuple[int, int]
        (receipt_id, number_of_purchases_saved)

    Raises
    ------
    DuplicateReceiptError
        If a receipt with the same (store, purchased_at) already exists.
    ValueError
        Propagated from PurchaseCreate validators if any ParsedItem
        violates the persistence contract (e.g. non-positive total_price).
    """
    with get_session() as session:

        # ----------------------------------------------------------------
        # Duplicate guard: same store + same datetime.
        # Catches the case where the same receipt was submitted twice.
        # The check is intentionally conditional so a receipt without
        # a parsed datetime (edge case: OCR produced no date pattern at all
        # and the fallback datetime.now() was used) still passes through
        # rather than being silently blocked by a spurious collision.
        # ----------------------------------------------------------------
        if receipt.purchased_at is not None:
            existing_dt = (
                session.query(Receipt)
                .filter(
                    Receipt.store == receipt.store,
                    Receipt.purchased_at == receipt.purchased_at,
                )
                .first()
            )
            if existing_dt is not None:
                raise DuplicateReceiptError(
                    f"A receipt for store '{receipt.store}' at "
                    f"{receipt.purchased_at.strftime('%Y-%m-%d %H:%M')} already exists "
                    f"(id={existing_dt.id}, image_path='{existing_dt.image_path}'). "
                    f"This may be the same receipt submitted under a different filename. "
                    f"Delete it first if you want to reprocess."
                )

        # ----------------------------------------------------------------
        # 1. Insert the receipt and flush to obtain its id.
        # ----------------------------------------------------------------
        receipt_row = Receipt(**receipt.model_dump())
        session.add(receipt_row)
        session.flush()

        logger.info(
            f"Receipt saved \u2014 id={receipt_row.id}, "
            f"store={receipt_row.store}, purchased_at={receipt_row.purchased_at}"
        )

        # ----------------------------------------------------------------
        # 2. Build and insert all purchase rows in the same session.
        # ----------------------------------------------------------------
        if not items:
            logger.warning(
                "save_receipt_with_items() called with zero items \u2014 "
                "receipt was saved but no purchases were inserted."
            )
            return receipt_row.id, 0

        purchase_rows: list[Purchase] = []
        for item in items:
            # Ensure the products table has an entry for this (raw_name, store)
            # pair. The Product object is in THIS session, so attribute
            # access remains safe (no DetachedInstanceError trap).
            product = _get_or_create_product(
                session,
                raw_name=item.raw_name,
                store=receipt.store,
            )

            # Auto-populate products.weight from the canonical per-unit weight
            # extracted from the product name (e.g. "400G" in "COGUMELOS CNT LAMINADOS 400G"
            # → 0.4 kg). Only fills if NULL — never overwrites a value already set
            # manually or populated by a previous receipt run (idempotent).
            #
            # Weight from a till measurement (e.g. CLEMENTINA 1.015 kg) is flagged
            # weight_from_name=False by the parser and intentionally excluded here:
            # that weight is per-purchase and variable, not a canonical package attribute
            # that belongs on the product row.
            if item.weight_from_name and item.weight is not None and product.weight is None:
                product.weight = item.weight
                logger.debug(
                    "Auto-populated products.weight for raw_name='%s', store='%s': %.4f kg",
                    item.raw_name,
                    receipt.store,
                    item.weight,
                )

            # Assemble the persisted PurchaseCreate. This is where context
            # fields (receipt_id, date, store) are attached \u2014 they all
            # come from the receipt, never from the parser. PurchaseCreate
            # validators run here, catching any item-level inconsistency.
            purchase = PurchaseCreate(
                receipt_id=receipt_row.id,
                purchased_at=receipt.purchased_at,
                store=receipt.store,
                raw_name=item.raw_name,
                total_price=item.total_price,
                weight=item.weight,
                price_unit=item.price_unit,
                discount=item.discount,
            )
            purchase_rows.append(Purchase(**purchase.model_dump()))

        session.add_all(purchase_rows)
        session.flush()

        logger.info(
            f"{len(purchase_rows)} purchase(s) saved for receipt id={receipt_row.id}."
        )
        return receipt_row.id, len(purchase_rows)


# ──────────────────────────────────────────────────────────────────────────────
# PRODUCTS (private helper)
# ──────────────────────────────────────────────────────────────────────────────

def _get_or_create_product(session: Session, raw_name: str, store: str) -> Product:
    """
    Returns the Product row matching (raw_name, store), inserting a bare row
    if none exists. The bare row carries only the composite key \u2014 enrichment
    fields are filled manually later via SQL UPDATE then propagated by
    propagate_product_enrichment().

    PRIVATE BY DESIGN (leading underscore):
        This helper requires the caller to pass an active session. That
        constraint is what makes it safe \u2014 the previous public version
        opened its own session, which meant the returned Product object
        was DETACHED from any caller's session and triggered
        DetachedInstanceError on attribute access. Forcing the session
        in as a parameter eliminates that entire class of bug.

    Parameters
    ----------
    session  : the active SQLAlchemy session inside which the lookup runs
    raw_name : product name as captured by the parser
    store    : supermarket identifier (lowercase, validated upstream)

    Returns
    -------
    Product
        The existing or newly inserted Product ORM object, attached to
        the caller's session.
    """
    existing = (
        session.query(Product)
        .filter(Product.raw_name == raw_name, Product.store == store)
        .first()
    )
    if existing is not None:
        logger.debug(f"Product found \u2014 raw_name='{raw_name}', store='{store}'")
        return existing

    new_product = Product(raw_name=raw_name, store=store)
    session.add(new_product)
    session.flush()
    logger.info(
        f"New product inserted \u2014 raw_name='{raw_name}', "
        f"store='{store}', id={new_product.id}"
    )
    return new_product


# ──────────────────────────────────────────────────────────────────────────────
# READS
# ──────────────────────────────────────────────────────────────────────────────

def get_all_purchases() -> list[PurchaseRead]:
    """
    Returns every purchase row in the database as a list of PurchaseRead models.

    Used by the CSV export feature in main.py:
        python main.py --export

    Returns a list of Pydantic PurchaseRead objects rather than raw SQLAlchemy ORM objects.
    This is intentional, the rest of the application should never have to deal with SQLAlchemy objects directly outside of this file.

    The conversion from ORM object to Pydantic model uses model_validate(),
    which works because PurchaseRead has model_config = {"from_attributes": True} set in schemas.py
    (this tells Pydantic it can read attributes from an ORM object instead of requiring a plain dictionary).

    Returns
    -------
    list[PurchaseRead]
        All purchase rows, each as a validated Pydantic model.
        Returns an empty list if the table has no rows yet.

    Example
    -------
        purchases = get_all_purchases()
        for p in purchases:
            print(p.date, p.store, p.raw_name, p.total_price)
    """
    with get_session() as session:
        rows = session.query(Purchase).order_by(Purchase.date.desc()).all()

        # Convert each SQLAlchemy ORM row into a Pydantic PurchaseRead model.
        # model_validate() is the Pydantic v2 way to build a model from an object with attributes (like a SQLAlchemy row) rather than a dict.
        result = [PurchaseRead.model_validate(row) for row in rows]

        logger.info(f"get_all_purchases() returned {len(result)} rows.")
        return result


# ──────────────────────────────────────────────────────────────────────────────
# ENRICHMENT PROPAGATION
# ──────────────────────────────────────────────────────────────────────────────

def propagate_product_enrichment() -> int:
    """
    Looks up every row in the products table and fills NULL values in matching purchase rows for: pretty_name, category, and all nutrition columns.

    Run this after you have manually enriched the products table via SQL UPDATE.
    It will find all purchases where those fields are still NULL and fill them using the products table as the source of truth.

    This function is IDEMPOTENT (safe to run multiple times).
    Running it twice produces the same result as running it once. It only fills NULL values, so already-enriched purchases are never overwritten.

    IDEMPOTENT is an important concept in software engineering (i.e., any operation that can be safely repeated without changing the outcome beyond the first run).
    Backups, migrations, and data propagation scripts should always be idempotent.

    The matching is done on (raw_name, store) — the composite key that is defined for the products table.

    Returns
    -------
    int
        The number of purchase rows that were updated.

    Typical workflow
    ----------------
        1. Run the pipeline on a batch of receipts
           → products table now has bare rows (raw_name + store only)

        2. Open your SQLite database in VS Code SQLite Viewer and manually fill in pretty_name, category, nutrition via:
           UPDATE products SET pretty_name='Leite Mimosa 1L', protein=3.4, ...
           WHERE raw_name='LEITE MIMOSA 1L' AND store='continente';

        3. Run:  python main.py --enrich
           → this function fills those values into all matching purchase rows

    Example
    -------
        updated = propagate_product_enrichment()
        print(f"{updated} purchase rows enriched.")
    """
    # Nutrition column names — defined once here so the loop below stays clean.
    # If you add a new nutrition column in the future, add it to this list.
    nutrition_fields = [
        "energy_kcal",
        "fat",
        "saturated_fat",
        "carbohydrate",
        "sugars",
        "fibre",
        "protein",
        "salt",
    ]

    updated_count = 0

    with get_session() as session:

        # Fetch all products that have at least some enrichment data
        # (i.e. at least pretty_name or category or one nutrition field is filled)
        enriched_products = session.query(Product).all()

        for product in enriched_products:

            # Find all purchase rows that match this product and still have at least one NULL enrichment field
            matching_purchases = (
                session.query(Purchase)
                .filter(
                    Purchase.raw_name == product.raw_name,
                    Purchase.store == product.store,
                )
                .all()
            )

            for purchase in matching_purchases:
                changed = False

                # Fill pretty_name if NULL in purchase but available in product
                if purchase.pretty_name is None and product.pretty_name is not None:
                    purchase.pretty_name = product.pretty_name
                    changed = True

                # Fill category if still 'uncategorised' and product has one
                if purchase.category == "uncategorised" and product.category is not None:
                    purchase.category = product.category
                    changed = True

                # Fill weight if NULL in purchase but available in product.
                # Never overwrite a weight that was already parsed from the receipt OCR —
                # the actual weighed amount is more accurate than the canonical package weight
                # for variable-weight items (e.g. fresh produce sold by kg at the till).
                if purchase.weight is None and product.weight is not None:
                    purchase.weight = product.weight
                    changed = True

                # Compute price_unit whenever it is NULL and weight is now available.
                # This is intentionally defensive: it fires whether weight was just filled
                # above from the product table, or was already present from the OCR parser
                # but price_unit was somehow left unset.
                # Uses the same Decimal/ROUND_HALF_UP strategy as PurchaseCreate.round_price_unit()
                # and BaseParser.compute_price_unit() — the three must stay consistent.
                if purchase.price_unit is None and purchase.weight is not None:
                    if purchase.weight != 0:
                        raw = purchase.total_price / purchase.weight
                        purchase.price_unit = float(
                            Decimal(str(raw)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                        )
                        changed = True
                    else:
                        logger.warning(
                            f"Skipping price_unit computation for purchase id={purchase.id}: "
                            f"weight is 0 (would cause division by zero)."
                        )

                # Fill each nutrition field if NULL in purchase but available in product
                for field in nutrition_fields:
                    purchase_value = getattr(purchase, field)
                    product_value = getattr(product, field)
                    if purchase_value is None and product_value is not None:
                        setattr(purchase, field, product_value)
                        changed = True

                if changed:
                    updated_count += 1

        logger.info(f"propagate_product_enrichment() updated {updated_count} purchase row(s).")
        return updated_count