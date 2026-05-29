"""
batch/processor.py
------------------
Contains the core single-receipt pipeline function: process_receipt().

WHY THIS MODULE EXISTS (AND WHY IT IS NOT IN main.py):
    main.py is the CLI entry point, its only job is to parse arguments and route to the right function.
    Business logic does not belong there.
    
    process_receipt() is the heart of the application:
    it orchestrates OCR → store detection → parsing → database storage for one receipt.
    Keeping it here means:
      - main.py stays thin (just CLI wiring + a loop for multiple files)
      - process_receipt() can be tested independently without invoking the CLI
      - In V2 (FastAPI), the web endpoint can import and call process_receipt() directly, with zero changes to this file

WHAT "BATCH" MEANS HERE:
    There is no special batch logic in this module.
    "Batch" is simply main.py calling process_receipt() in a loop over multiple paths.
    This module does not know or care whether it is being called once or a hundred times.
    Each call is fully independent.

STORE DETECTION:
    The pipeline must decide which parser to use before parsing begins.
    Strategy: scan the first N lines of the OCR text for known store identifiers (e.g. "CONTINENTE", "PINGO DOCE").
    This is done here rather than in the parsers themselves, because the parsers should not need to know about each other's existence.
"""

import logging
from pathlib import Path
from datetime import datetime

from ocr.vision_client import extract_text_from_image, OCRError, OcrResult
from ocr.pdf_extractor import extract_text_from_pdf, PdfExtractionError
from parsers.continente_parser import ContinenteParser
from parsers.pingo_doce_parser import PingoDoceParser
from parsers.base_parser import BaseParser
from models.schemas import ReceiptCreate, ParsedItem
from database.repository import save_receipt_with_items, DuplicateReceiptError

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Supported file formats.
# WHY A CONSTANT: avoids hardcoding the same list in multiple places.
# If we add HEIC support later, we change it here only.
#
# .pdf is included to support Continente online purchase invoices.
# PDF files bypass the Google Cloud Vision OCR step and use pdfplumber
# direct text extraction instead (see ocr/pdf_extractor.py).
# ---------------------------------------------------------------------------
SUPPORTED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".pdf"}

# ---------------------------------------------------------------------------
# Store identifier strings to look for in the OCR text header.
# WHY A DICT MAPPING STRING → PARSER CLASS:
#   Adding a new store later means adding one entry here and writing one new parser class.
#   Nothing else in the codebase changes.
#   This is the "open/closed principle" (open for extension, closed for modification).
#
# TODO: confirm exact strings after seeing real OCR output.
# The store name as printed on the receipt may differ slightly from what we expect (e.g. "CONTINENTE BOM DIA" or "PINGO DOCE, LDA").
# ---------------------------------------------------------------------------
STORE_IDENTIFIERS: dict[str, type[BaseParser]] = {
    "CONTINENTE": ContinenteParser,
    "PINGO DOCE": PingoDoceParser,
}


# ---------------------------------------------------------------------------
# ProcessingResult: a simple data container for the outcome of one receipt.
#
# WHY NOT A PYDANTIC MODEL:
#   This object never touches the database or crosses a network boundary.
#   It is purely internal. Created here, read in main.py to print the summary.
#   A plain dataclass is the right tool: lightweight, no validation overhead, clear intent.
# ---------------------------------------------------------------------------
from dataclasses import dataclass, field
from typing import Optional

@dataclass
class ProcessingResult:
    """
    Holds the outcome of processing a single receipt image.
    One of these is returned by process_receipt() for every image, whether
    it succeeded or not — including non-error outcomes such as user skips
    and duplicate receipts.

    WHY A FLAT DATACLASS INSTEAD OF A STATUS ENUM:
        In V2 this type will become a FastAPI response body serialised to
        JSON.  At that point, replacing the bool flags with a proper
        ProcessingStatus enum (SAVED / SKIPPED / DUPLICATE / FAILED) is
        the right call.  For now, the bool-flag pattern is consistent with
        the rest of this codebase (Pydantic validators, ORM flags) and
        avoids a breaking change before V2 sets the API contract.

    Attributes:
        image_path:      The image that was processed.
        success:         True if the full pipeline completed and the receipt
                         was saved to the database.
        purchases_saved: Number of purchase rows written. 0 on any non-success
                         outcome.
        error:           Human-readable message when success=False and the
                         outcome is not a user skip or a duplicate. None on
                         success.
        store:           Store identifier string (e.g. 'continente') if
                         detected, else None.
        purchased_at:    Datetime parsed from the receipt, if available.
        skipped:         True when the user explicitly aborted the receipt
                         during the interactive review step. Distinct from
                         both success=True and a genuine pipeline failure so
                         the summary can display them with their own symbol
                         (◉) and counter.
        duplicate:       True when the receipt was not saved because the
                         same (store, purchased_at) already exists in
                         the database. Distinct from both success=True
                         (nothing was saved) and a genuine failure (nothing
                         went wrong — the data is already there). The summary
                         displays these with the ⟳ symbol and counts them
                         separately so an accidental re-run of --batch is
                         not misread as a batch of errors.

                         WHY NOT JUST success=False:
                             A duplicate is not a failure. The pipeline ran
                             correctly; the receipt is already in the DB.
                             Conflating it with OCR errors and parse failures
                             misleads any caller — the CLI summary today, and
                             a V2 API consumer tomorrow — that checks results
                             programmatically to decide whether action is
                             needed.
        ocr_text:        The extracted OCR string, populated on all failure
                         paths that occur after OCR has already succeeded
                         (store not detected, date parse failure, item parse
                         failure, zero items). Lets callers inspect the raw
                         text when diagnosing mid-pipeline errors without
                         re-running OCR.
    """
    image_path: Path
    success: bool
    purchases_saved: int = 0
    error: Optional[str] = None
    store: Optional[str] = None
    purchased_at: Optional[datetime] = None
    skipped: bool = False
    duplicate: bool = False
    ocr_text: Optional[str] = None


@dataclass
class ParsedReceipt:
    """
    Intermediate data container produced by parse_receipt() and consumed by:
      1. review/reviewer.py  — displays items for human inspection.
      2. commit_receipt()    — writes the receipt and items to the database.

    WHY THIS TYPE EXISTS (AND IS SEPARATE FROM ProcessingResult):
        ProcessingResult is the FINAL outcome — a summary of what happened
        after the full pipeline (including DB write) completed.
        ParsedReceipt is the INTERMEDIATE state — parsed items that have not
        yet been persisted.

        Keeping them separate creates a clean seam where any UI (terminal
        Rich table, Textual editor, Streamlit page, FastAPI endpoint) can sit
        between parsing and storage without touching the pipeline on either
        side. Today that UI is the Rich confirm step in review/reviewer.py;
        in Phase 2 it will be an editable table.

    Fields:
        image_path:    Path to the receipt image file.
        store:         Store identifier string (e.g. 'continente').
        purchased_at:  Purchase datetime parsed from the receipt.
        receipt_create: Validated ReceiptCreate ready for the DB insert.
        items:         List of ParsedItem objects produced by the parser.
        receipt_total: Grand total extracted from the receipt via
                       parse_total(), or None if not available. Used by
                       the review step to show a match / mismatch indicator.
    """
    image_path: Path
    store: str
    purchased_at: datetime
    receipt_create: ReceiptCreate
    items: list[ParsedItem]
    receipt_total: Optional[float] = None

    @property
    def computed_total(self) -> float:
        """
        Sum of all parsed item total_prices (PRE-DISCOUNT), rounded to 2 decimal places.

        This is the "full price" basket total — what the items would have cost
        without any promotions. Useful for full-price analysis but NOT suitable
        for comparing against the receipt's printed TOTAL A PAGAR (which is
        post-discount). Use effective_total for that comparison.

        WHY ROUNDED:
            Floating-point addition of many item prices can accumulate tiny
            IEEE 754 errors (e.g. 0.1 + 0.2 ≠ 0.3 exactly). Rounding at
            2 d.p. gives a display-stable number that matches the cent-level
            precision on the receipt without losing meaningful accuracy.
        """
        return round(sum(item.total_price for item in self.items), 2)

    @property
    def effective_total(self) -> float:
        """
        Sum of (total_price − discount) per item, rounded to 2 decimal places.

        This is the net amount the customer actually paid — the pre-discount
        total minus all distributed discounts. This is the correct value to
        compare against the receipt's printed TOTAL A PAGAR because that line
        reflects applied promotions (Desconto Direto, Poupaça Imediata, etc.).

        WHY SEPARATE FROM computed_total:
            computed_total is preserved for full-price basket queries ("how much
            did this basket cost at shelf price?"). effective_total is for
            receipt-level correctness checks and display in the review table.
        """
        return round(sum(item.total_price - item.discount for item in self.items), 2)

    @property
    def total_match_status(self) -> Optional[bool]:
        """
        Whether the effective (post-discount) total matches the receipt's printed total.

        Uses effective_total (sum of total_price - discount per item) rather than
        computed_total because receipt_total is the TOTAL A PAGAR \u2014 the net amount
        charged after promotions. Using the pre-discount computed_total would produce
        false MISMATCH results on every discounted receipt.

        Returns:
            True  — totals agree within \u00b10.02 €.
            False — totals differ by more than the tolerance.
            None  — receipt total could not be extracted (parse_total()
                     returned None); comparison is impossible.

        WHY ±0.02 TOLERANCE:
            NxWG and NU items are split into N rows, each with a per-unit
            price rounded to 4 d.p. Summing N such rows can produce a total
            that differs from the receipt's displayed 2 d.p. total by a small
            fraction of a cent per item. Two cents is generous enough to
            absorb harmless rounding accumulation across a typical receipt
            while still catching real problems (a missing item, a mis-parsed
            price) that would produce differences of 10 cents or more.
        """
        if self.receipt_total is None:
            return None
        return abs(self.effective_total - self.receipt_total) <= 0.02

    @property
    def warned_items(self) -> list[tuple[int, ParsedItem]]:
        """
        Items that carry at least one warning, as (1-based index, item) pairs.

        The 1-based index matches the row number shown in the review table,
        so the reviewer can refer to "Row 3" and the user knows exactly which
        table row to look at.
        """
        return [(i + 1, item) for i, item in enumerate(self.items) if item.warnings]


def detect_store(ocr_text: str) -> Optional[type[BaseParser]]:
    """
    Scan the OCR text to identify which store the receipt is from.

    Two-phase strategy:
      Phase 1 — check the first 20 lines (store branding is normally at the
                 top of every receipt).
      Phase 2 — scan the full text if phase 1 finds nothing (some layouts,
                 e.g. certain Pingo Doce receipts, print the store name at
                 the bottom instead).  Lines are joined with a space so a
                 store name split across two consecutive OCR lines still
                 matches (e.g. "PINGO\nDOCE" → "PINGO DOCE").

    Args:
        ocr_text:  Full text string from OCR (images) or PDF extraction.

    Returns:
        The parser class to use (e.g. ContinenteParser), or None if no known
        store identifier was found in either phase.
    """
    # ── Phase 1: header (first 20 lines) ─────────────────────────────────────
    header_text = " ".join(ocr_text.splitlines()[:20]).upper()
    for identifier, parser_class in STORE_IDENTIFIERS.items():
        if identifier in header_text:
            logger.info("Detected store in header: %s", identifier)
            return parser_class

    # ── Phase 2: full text scan ───────────────────────────────────────────────
    logger.warning(
        "Could not detect store from receipt header — scanning full text."
    )
    full_text = " ".join(ocr_text.upper().splitlines())
    for identifier, parser_class in STORE_IDENTIFIERS.items():
        if identifier in full_text:
            logger.info("Detected store via full scan: %s", identifier)
            return parser_class

    logger.warning("Could not detect store from receipt header.")
    return None


def collect_image_paths(inputs: list[str | Path]) -> list[Path]:
    """
    Resolve a mixed list of file paths and folder paths into a flat list of valid image file paths.

    This is called by main.py before the processing loop, so that process_receipt() always receives a single, validated file path.

    Behaviour:
      - If input is a file: include it if it has a supported extension.
      - If input is a folder: include all supported image files inside it
        (non-recursive — subfolders are ignored).
      - Unsupported file types are skipped with a warning.
      - Duplicate paths (e.g. file listed twice) are deduplicated.

    Args:
        inputs: List of strings or Path objects — any mix of files and folders.

    Returns:
        Deduplicated, sorted list of Path objects pointing to image files.

    Example:
        collect_image_paths(["data/receipts/", "extra/receipt.jpg"])
        → [Path("data/receipts/img1.jpg"), Path("data/receipts/img2.jpg"), Path("extra/receipt.jpg")]
    """
    collected: list[Path] = []

    for raw_input in inputs:
        path = Path(raw_input)

        if not path.exists():
            logger.warning("Path does not exist, skipping: %s", path)
            continue

        if path.is_dir():
            # Collect all supported image files directly inside the folder.
            # WHY NOT RECURSIVE: receipts are a flat collection of files.
            # Recursive search risks pulling in unrelated images from subfolders.
            found = [
                f for f in sorted(path.iterdir())
                if f.is_file() and f.suffix.lower() in SUPPORTED_EXTENSIONS
            ]
            if not found:
                logger.warning("No supported image files found in folder: %s", path)
            collected.extend(found)

        elif path.is_file():
            if path.suffix.lower() not in SUPPORTED_EXTENSIONS:
                logger.warning(
                    "Unsupported file type '%s', skipping: %s",
                    path.suffix, path
                )
            else:
                collected.append(path)

    # Deduplicate while preserving order.
    # WHY: user might pass both a folder and an individual file from that folder.
    seen = set()
    deduped = []
    for p in collected:
        resolved = p.resolve()  # normalise path (handles ./ and symlinks)
        if resolved not in seen:
            seen.add(resolved)
            deduped.append(p)

    logger.info("Collected %d image(s) to process.", len(deduped))
    return deduped


def parse_receipt(
    image_path: str | Path,
) -> tuple[Optional["ParsedReceipt"], Optional[ProcessingResult]]:
    """
    Run OCR → store detection → parsing for a single receipt image.

    This is the FIRST HALF of the two-step pipeline:
        parse_receipt()  → inspect / review ParsedReceipt
        commit_receipt() → write ParsedReceipt to the database

    WHY SPLIT FROM commit_receipt():
        The review step (review/reviewer.py) sits between the two halves.
        A UI, test, or automation layer can inspect the ParsedReceipt
        without touching the database at all. Today that UI is the Rich
        terminal table; in Phase 2 it will be an editable table (Textual
        or Streamlit). Neither phase requires any change to this function
        or commit_receipt() — the seam is already here.

    This function never raises.
    All pipeline failures are caught and returned as a ProcessingResult
    with success=False so the caller's loop is never interrupted.

    Args:
        image_path: Path to the receipt image file.

    Returns:
        On success : (ParsedReceipt, None)
        On failure : (None, ProcessingResult with success=False)
    """
    image_path = Path(image_path)
    logger.info("--- Parsing: %s ---", image_path.name)

    # ------------------------------------------------------------------
    # Step 1: Text extraction — OCR for images, direct extraction for PDFs.
    #
    # WHY BRANCH HERE AND NOT INSIDE extract_text_from_image:
    #   extract_text_from_image is a thin wrapper around the Google Cloud
    #   Vision API and the deskewing + layout-reconstruction pipeline. Making
    #   it aware of PDFs would give it two unrelated responsibilities (image
    #   OCR and PDF parsing), which violates the single-responsibility principle
    #   and would make both code paths harder to test in isolation.
    #
    #   Branching here keeps each extractor focused on one input type and
    #   makes the routing logic visible and explicit in the one place that
    #   knows the file type: the processor.
    # ------------------------------------------------------------------
    is_pdf = image_path.suffix.lower() == ".pdf"

    if is_pdf:
        try:
            ocr_result: OcrResult = extract_text_from_pdf(image_path)
        except PdfExtractionError as exc:
            return None, ProcessingResult(
                image_path=image_path,
                success=False,
                error=f"PDF extraction failed: {exc}",
            )
    else:
        try:
            ocr_result: OcrResult = extract_text_from_image(image_path)
        except OCRError as exc:
            return None, ProcessingResult(
                image_path=image_path,
                success=False,
                error=f"OCR failed: {exc}",
            )

    # ------------------------------------------------------------------
    # Step 2: Store detection.
    # ------------------------------------------------------------------
    parser_class = detect_store(ocr_result.text)

    if parser_class is None:
        return None, ProcessingResult(
            image_path=image_path,
            success=False,
            error="Could not identify store from receipt. Check OCR output.",
            ocr_text=ocr_result.text,
        )

    parser: BaseParser = parser_class(ocr_result.text)

    # ------------------------------------------------------------------
    # Step 3: Parse date
    # ValueError: no recognisable date pattern found in the OCR text — log a warning
    #             and fall back to today's date so the receipt is not lost.
    #             The warning will surface in the review table so the user can
    #             verify or correct the date before confirming the DB write.
    # ------------------------------------------------------------------
    try:
        purchased_at = parser.parse_datetime()
    except ValueError:
        purchased_at = datetime.now().replace(second=0, microsecond=0)
        logger.warning(
            "[%s] No datetime found in receipt text — falling back to now (%s). "
            "Verify the date in the review step before saving.",
            parser.store,
            purchased_at,
        )

    # ------------------------------------------------------------------
    # Step 4: Parse line items
    # ------------------------------------------------------------------
    try:
        purchases: list[ParsedItem] = parser.parse_items()
    except Exception as exc:
        return None, ProcessingResult(
            image_path=image_path,
            success=False,
            store=parser.store,
            purchased_at=purchased_at,
            error=f"Item parsing failed unexpectedly: {exc}",
            ocr_text=ocr_result.text,
        )

    if not purchases:
        return None, ProcessingResult(
            image_path=image_path,
            success=False,
            store=parser.store,
            purchased_at=purchased_at,
            error="Parser returned zero items. Check OCR output and parser logic.",
            ocr_text=ocr_result.text,
        )

    # ------------------------------------------------------------------
    # Step 5: Grand total (non-fatal — failure here does not abort parsing).
    #
    # WHY NON-FATAL:
    #   parse_total() is an enhancement for the review step, not a core
    #   pipeline requirement. If it fails (e.g. OCR garbled the total line),
    #   the review step simply shows "receipt total not available" and the
    #   user can still confirm or abort based on the items table alone.
    # ------------------------------------------------------------------
    receipt_total: Optional[float] = None
    try:
        receipt_total = parser.parse_total()
    except Exception as exc:
        logger.warning(
            "[%s] parse_total() raised unexpectedly — total check disabled. Error: %s",
            parser.store,
            exc,
        )

    # ------------------------------------------------------------------
    # Step 6: Assemble ReceiptCreate.
    #
    # WHY image_path.resolve().as_posix():
    #   resolve() on Windows produces backslash paths that are invalid
    #   when the same database is later read inside a Linux container.
    #   Forward slashes are valid on every OS and keep the stored path
    #   portable across the host ↔ Docker boundary.
    # ------------------------------------------------------------------
    receipt_create = ReceiptCreate(
        store=parser.store,
        purchased_at=purchased_at,
        ocr_text=ocr_result.text,
        image_path=image_path.resolve().as_posix(),
    )

    return ParsedReceipt(
        image_path=image_path,
        store=parser.store,
        purchased_at=purchased_at,
        receipt_create=receipt_create,
        items=purchases,
        receipt_total=receipt_total,
    ), None


def commit_receipt(parsed: "ParsedReceipt") -> ProcessingResult:
    """
    Write a pre-parsed receipt and its items to the database.

    This is the SECOND HALF of the two-step pipeline:
        parse_receipt()  → ParsedReceipt (no DB write)
        commit_receipt() → ProcessingResult (writes to DB)

    WHY SEPARATE FROM parse_receipt():
        See parse_receipt() docstring. The review step sits between the two.
        commit_receipt() only ever sees a ParsedReceipt that the user (or
        auto-confirm logic) has already approved.

    This function never raises.
    All DB failures are caught and returned as ProcessingResult(success=False).

    Args:
        parsed: A ParsedReceipt produced by parse_receipt().

    Returns:
        ProcessingResult with success=True and purchases_saved count on
        success, or success=False with an error message on DB failure.
    """
    # ------------------------------------------------------------------
    # Single atomic transaction: receipt row + all purchase rows.
    #
    # WHY ONE CALL INSTEAD OF TWO:
    #   Splitting the write across save_receipt() + save_purchases() meant
    #   that a failure between them left an orphaned receipt row. The
    #   combined call gives us all-or-nothing semantics — the repository
    #   attaches receipt_id, date, and store internally when assembling
    #   each PurchaseCreate from the ParsedItem list.
    # ------------------------------------------------------------------
    try:
        receipt_id, count = save_receipt_with_items(parsed.receipt_create, parsed.items)
    except DuplicateReceiptError as exc:
        # A duplicate is not an error — it means the receipt was already
        # processed and saved on a previous run.  Log at INFO (not WARNING)
        # because nothing went wrong, and return a result that the summary
        # can display distinctly from genuine pipeline failures.
        logger.info(
            "Receipt already in database — skipping: %s",
            parsed.image_path.name,
        )
        return ProcessingResult(
            image_path=parsed.image_path,
            success=False,
            duplicate=True,
            store=parsed.store,
            purchased_at=parsed.purchased_at,
            error=str(exc),
        )
    except Exception as exc:
        return ProcessingResult(
            image_path=parsed.image_path,
            success=False,
            store=parsed.store,
            purchased_at=parsed.purchased_at,
            error=f"Database save failed: {exc}",
        )

    logger.info(
        "Saved %d purchase(s) from %s receipt dated %s (receipt_id=%d).",
        count, parsed.store, parsed.purchased_at, receipt_id,
    )

    return ProcessingResult(
        image_path=parsed.image_path,
        success=True,
        purchases_saved=count,
        store=parsed.store,
        purchased_at=parsed.purchased_at,
    )


def process_receipt(image_path: str | Path) -> ProcessingResult:
    """
    Run the full pipeline for a single receipt image with no review step.

    This is a convenience wrapper that chains parse_receipt() →
    commit_receipt() with no human-in-the-loop step between them.

    WHY THIS WRAPPER STILL EXISTS:
        1. Backward compatibility — any code that already calls
           process_receipt() continues to work without changes.
        2. Unattended / automated use — when review is disabled (via
           --no-review or RECEIPT_NO_REVIEW=1), main.py calls this directly
           instead of managing the two-step flow itself.

    For interactive use (with the review step), main.py calls
    parse_receipt() and commit_receipt() directly, with review_receipt()
    from review/reviewer.py in between.

    This function never raises.
    All exceptions are caught and returned as ProcessingResult(success=False).

    Args:
        image_path: Path to the receipt image file.

    Returns:
        ProcessingResult describing the full pipeline outcome.
    """
    parsed, failure = parse_receipt(image_path)
    if failure is not None:
        return failure
    return commit_receipt(parsed)
