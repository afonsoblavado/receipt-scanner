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
from datetime import date

from ocr.vision_client import extract_text_from_image, OCRError, OcrResult
from parsers.continente_parser import ContinenteParser
from parsers.pingo_doce_parser import PingoDoceParser
from parsers.base_parser import BaseParser
from models.schemas import ReceiptCreate, ParsedItem
from database.repository import save_receipt_with_items, DuplicateReceiptError

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Supported image formats.
# WHY A CONSTANT: avoids hardcoding the same list in multiple places.
# If we add HEIC support later, we change it here only.
# ---------------------------------------------------------------------------
SUPPORTED_EXTENSIONS = {".jpg", ".jpeg", ".png"}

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
    One of these is returned by process_receipt() for every image, whether it succeeded or failed.

    Attributes:
        image_path:     The image that was processed.
        success:        True if the full pipeline completed without error.
        purchases_saved: Number of purchase rows written to the database. 0 on failure.
        error:          Human-readable error message if success is False. None on success.
        store:          Store identifier string if detected, else None.
        receipt_date:   Date parsed from the receipt, if available.
    """
    image_path: Path
    success: bool
    purchases_saved: int = 0
    error: Optional[str] = None
    store: Optional[str] = None
    receipt_date: Optional[date] = None


def detect_store(raw_text: str) -> Optional[type[BaseParser]]:
    """
    Scan the OCR text to identify which store the receipt is from.

    Strategy: check the first 20 lines for any known store identifier string.
    Receipts always print the store name near the top, so limiting the scan avoids false positives from product names lower in the receipt (unlikely, but defensive).

    Args:
        raw_text: Full OCR output string from vision_client.py.

    Returns:
        The parser class to use (e.g. ContinenteParser), or None if no known store identifier was found.

    TODO: confirm identifier strings after seeing real OCR output.
    The store name may appear with extra text on the same line, so  we use 'in' (substring match) rather than exact equality.
    """
    # Only scan the header section of the receipt
    header_lines = raw_text.splitlines()[:20]
    header_text = "\n".join(header_lines).upper()  # normalise case for matching

    for identifier, parser_class in STORE_IDENTIFIERS.items():
        if identifier in header_text:
            logger.info("Detected store: %s", identifier)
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


def process_receipt(image_path: str | Path) -> ProcessingResult:
    """
    Run the full pipeline for a single receipt image.

    Pipeline steps:
        1. OCR       — extract raw text from the image
        2. Detection — identify the store from the text
        3. Parsing   — extract structured line items and date
        4. Storage   — save receipt + purchases to the database

    Each step that can fail is wrapped individually so the error message is as specific as possible (e.g. "OCR failed" vs "date parsing failed").

    This function never raises.
    All exceptions are caught and returned as a ProcessingResult with success=False.
    This is intentional: main.py's loop should never be interrupted by a single bad image.

    Args:
        image_path: Path to the receipt image file.

    Returns:
        ProcessingResult describing what happened.
    """
    image_path = Path(image_path)
    logger.info("--- Processing: %s ---", image_path.name)

    # ------------------------------------------------------------------
    # Step 1: OCR
    # ------------------------------------------------------------------
    try:
        ocr_result: OcrResult = extract_text_from_image(image_path)
    except OCRError as exc:
        return ProcessingResult(
            image_path=image_path,
            success=False,
            error=f"OCR failed: {exc}",
        )

    # ------------------------------------------------------------------
    # Step 2: Store detection
    # WHY ocr_result.text (not .raw_text):
    #     Store identifiers appear near the top of the receipt where Vision's
    #     column merging does not cause problems (no two-column layout in the
    #     header).  Using the reconstructed text is consistent with the rest
    #     of the pipeline and avoids branching on which field to read.
    # ------------------------------------------------------------------
    parser_class = detect_store(ocr_result.text)

    if parser_class is None:
        return ProcessingResult(
            image_path=image_path,
            success=False,
            error="Could not identify store from receipt. Check OCR output.",
        )

    parser: BaseParser = parser_class(ocr_result.text)

    # ------------------------------------------------------------------
    # Step 3: Parse date and line items
    # ------------------------------------------------------------------
    try:
        receipt_date = parser.parse_date()
    except (NotImplementedError, ValueError) as exc:
        return ProcessingResult(
            image_path=image_path,
            success=False,
            store=parser.store,
            error=f"Date parsing failed: {exc}",
        )

    try:
        purchases: list[ParsedItem] = parser.parse_items()
    except NotImplementedError as exc:
        return ProcessingResult(
            image_path=image_path,
            success=False,
            store=parser.store,
            receipt_date=receipt_date,
            error=f"Item parsing not yet implemented: {exc}",
        )
    except Exception as exc:
        return ProcessingResult(
            image_path=image_path,
            success=False,
            store=parser.store,
            receipt_date=receipt_date,
            error=f"Item parsing failed unexpectedly: {exc}",
        )

    if not purchases:
        return ProcessingResult(
            image_path=image_path,
            success=False,
            store=parser.store,
            receipt_date=receipt_date,
            error="Parser returned zero items. Check OCR output and parser logic.",
        )

    # ------------------------------------------------------------------
    # Step 4: Save receipt + purchases in a single atomic transaction.
    #
    # WHY ONE CALL INSTEAD OF TWO:
    #   Splitting the write across save_receipt() + save_purchases() meant
    #   that a failure between them left an orphaned receipt row. The
    #   combined call gives us all-or-nothing semantics and removes the
    #   need to mutate Pydantic objects post-construction — the repository
    #   attaches receipt_id, date, and store internally when assembling
    #   each PurchaseCreate from the parser's ParsedItem output.
    #
    # WHY image_path.as_posix():
    #   resolve() on Windows produces backslash paths that are invalid
    #   when the same database is later read inside a Linux container.
    #   Forward slashes are valid on every OS and keep the stored path
    #   portable across the host ↔ Docker boundary.
    # ------------------------------------------------------------------
    try:
        receipt_create = ReceiptCreate(
            store=parser.store,
            date=receipt_date,
            raw_text=ocr_result.raw_text,
            raw_text_reconstructed=ocr_result.text,
            image_path=image_path.resolve().as_posix(),
        )
        receipt_id, count = save_receipt_with_items(receipt_create, purchases)

    except DuplicateReceiptError as exc:
        return ProcessingResult(
            image_path=image_path,
            success=False,
            store=parser.store,
            receipt_date=receipt_date,
            error=f"Duplicate receipt: {exc}",
        )
    except Exception as exc:
        return ProcessingResult(
            image_path=image_path,
            success=False,
            store=parser.store,
            receipt_date=receipt_date,
            error=f"Database save failed: {exc}",
        )

    logger.info(
        "Saved %d purchase(s) from %s receipt dated %s (receipt_id=%d).",
        count, parser.store, receipt_date, receipt_id,
    )

    return ProcessingResult(
        image_path=image_path,
        success=True,
        purchases_saved=count,
        store=parser.store,
        receipt_date=receipt_date,
    )