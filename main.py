"""
main.py
-------
CLI entry point for the receipt-scanner application.

WHY THIS FILE SHOULD STAY THIN:
    main.py has one job: read what the user asked for, call the right function, and print the result.
    No business logic lives here.
    Every meaningful operation is delegated to the appropriate module:
        - process_receipt()  → batch/processor.py
        - get_all_purchases() → database/repository.py
        - propagate_product_enrichment() → database/repository.py

    This separation means every function in the app can be imported and
    tested independently without invoking the CLI at all.

CLI DESIGN:
    The tool accepts positional arguments (image files or a folder) and optional flags (--batch, --export, --enrich).
    argparse is used because it is part of the Python standard library — no extra dependency needed for a CLI this simple.
    If the CLI grows significantly in V2, Click or Typer would be better choices.

    Supported usage:
        python main.py receipt.jpg
        python main.py img1.jpg img2.jpg img3.jpg
        python main.py --batch data/receipts/
        python main.py --batch data/receipts/ img1.jpg
        python main.py --export
        python main.py --enrich

LOGGING SETUP:
    Logging is configured once here at startup, before anything else runs.
    All other modules use logging.getLogger(__name__) and inherit this configuration automatically (they never configure logging themselves).
    Output goes to both the terminal (INFO level) and a rotating log file (DEBUG level) so nothing is lost between sessions.

    WHY ROTATING LOG FILE:
        A plain file handler would grow forever.
        RotatingFileHandler caps the log file at 5MB and keeps 3 backups, which is plenty for a personal tool without any manual cleanup needed.
"""

import sys
import logging
import argparse
from logging.handlers import RotatingFileHandler
from pathlib import Path
from datetime import datetime

import pandas as pd

from database.db import init_db
from database.repository import get_all_purchases, propagate_product_enrichment
from batch.processor import (
    parse_receipt,
    commit_receipt,
    process_receipt,
    collect_image_paths,
    ProcessingResult,
    ParsedReceipt,
)
from review.reviewer import review_receipt


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Where CSV exports are saved.
EXPORT_DIR = Path("data/exports")

# Where the log file is written.
LOG_DIR = Path("logs")
LOG_FILE = LOG_DIR / "receipt-scanner.log"

# Maximum log file size before rotation (5 MB).
LOG_MAX_BYTES = 5 * 1024 * 1024

# Number of rotated log backups to keep.
LOG_BACKUP_COUNT = 3


# ---------------------------------------------------------------------------
# Logging setup
# ---------------------------------------------------------------------------

def setup_logging() -> None:
    """
    Configure logging for the entire application.

    Sets up two handlers:
      1. StreamHandler  → terminal, INFO level and above
      2. RotatingFileHandler → log file, DEBUG level and above

    WHY TWO LEVELS:
        The terminal shows INFO and above (clean, human-readable progress messages).
        The log file captures DEBUG and above (verbose detail useful when diagnosing a parsing failure after the fact).

    WHY CALLED ONCE IN main():
        All modules use logging.getLogger(__name__).
        Python's logging system is hierarchical (all loggers inherit from the root logger unless explicitly configured otherwise).
        Configuring the root logger here once means every module in the app automatically writes to the same handlers without any extra setup.
    """
    LOG_DIR.mkdir(parents=True, exist_ok=True)

    # Format includes timestamp, level, and module name.
    # The module name (from __name__) makes it easy to trace which part of the app produced each log line.
    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    # --- Terminal handler ---
    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setLevel(logging.INFO)
    stream_handler.setFormatter(formatter)

    # --- Rotating file handler ---
    file_handler = RotatingFileHandler(
        LOG_FILE,
        maxBytes=LOG_MAX_BYTES,
        backupCount=LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(formatter)

    # --- Root logger ---
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.DEBUG)  # capture everything; handlers filter
    root_logger.addHandler(stream_handler)
    root_logger.addHandler(file_handler)

    # Suppress DEBUG output from third-party libraries that produce no useful
    # information for receipt processing.  pdfminer (used internally by
    # pdfplumber) emits hundreds of low-level parser trace lines per PDF page.
    # WARNING level still surfaces any genuine extraction problems.
    logging.getLogger("pdfminer").setLevel(logging.WARNING)


logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# CLI argument parser
# ---------------------------------------------------------------------------

def build_arg_parser() -> argparse.ArgumentParser:
    """
    Define and return the CLI argument parser.

    Kept in its own function so it can be tested independently (you can call build_arg_parser().parse_args([...]) in tests without running main()).

    Returns:
        Configured ArgumentParser instance.
    """
    parser = argparse.ArgumentParser(
        prog="receipt-scanner",
        description=(
            "Scan supermarket receipt images, extract items via OCR, "
            "and store them in a local database."
        ),
        epilog=(
            "Examples:\n"
            "  python main.py receipt.jpg\n"
            "  python main.py img1.jpg img2.jpg\n"
            "  python main.py --batch data/receipts/\n"
            "  python main.py --batch data/receipts/ img1.jpg\n"
            "  python main.py --export\n"
            "  python main.py --enrich\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    # Positional: zero or more image files or folder paths.
    # nargs="*" means this argument is optional (the user may omit it entirely when using --export or --enrich).
    parser.add_argument(
        "inputs",
        nargs="*",
        metavar="FILE_OR_FOLDER",
        help=(
            "One or more receipt files (JPG/PNG) or PDF invoices, or a folder "
            "containing receipts. Can be combined with --batch."
        ),
    )

    parser.add_argument(
        "--batch",
        metavar="FOLDER",
        help=(
            "Process all receipt images inside FOLDER. "
            "Can be combined with individual FILE arguments."
        ),
    )

    parser.add_argument(
        "--no-review",
        action="store_true",
        default=False,
        dest="no_review",
        help=(
            "Skip the interactive review step and save all successfully "
            "parsed receipts directly to the database without asking for "
            "confirmation. Equivalent to setting RECEIPT_NO_REVIEW=1 in "
            "the environment. Useful for scripted or automated runs."
        ),
    )

    parser.add_argument(
        "--export",
        action="store_true",
        help=(
            "Export all purchases from the database to a timestamped CSV "
            f"file in {EXPORT_DIR}/."
        ),
    )

    parser.add_argument(
        "--enrich",
        action="store_true",
        help=(
            "Propagate manually entered product data (pretty_name, category, "
            "nutrition) from the products table into matching purchase rows."
        ),
    )

    return parser


# ---------------------------------------------------------------------------
# Command handlers
# ---------------------------------------------------------------------------

def handle_processing(inputs: list[str], no_review: bool = False) -> None:
    """
    Handle receipt processing for one or more files or folders.

    Collects all image paths from the given inputs, then for each image:
      1. parse_receipt()  — OCR + store detection + parsing (no DB write).
      2. review_receipt() — Rich terminal table for human inspection.
                            Skipped when no_review=True, RECEIPT_NO_REVIEW=1
                            env var is set, or stdout is not a TTY.
      3. commit_receipt() — writes to DB only if the user confirmed (or
                            auto-confirm is active).

    Results (saved / skipped / failed) are printed as a summary table at
    the end.

    Args:
        inputs:    List of file path strings and/or folder path strings,
                   exactly as received from argparse.
        no_review: True when --no-review was passed on the command line.
                   Forwarded to review_receipt() which combines it with
                   env-var and TTY detection to decide whether to show
                   the review table.
    """
    image_paths = collect_image_paths(inputs)

    if not image_paths:
        logger.error(
            "No valid image files found in the provided inputs. "
            "Check that the paths exist and files are JPG or PNG."
        )
        sys.exit(1)

    logger.info("Starting processing of %d image(s)...", len(image_paths))

    results: list[ProcessingResult] = []
    for image_path in image_paths:

        # ------------------------------------------------------------------
        # Step 1: Parse (OCR + detection + items — no DB write).
        # ------------------------------------------------------------------
        parsed, failure = parse_receipt(image_path)
        if failure is not None:
            results.append(failure)
            continue

        # ------------------------------------------------------------------
        # Step 2: Review — show Rich table and ask for confirmation.
        #
        # review_receipt() returns True (confirm) or False (abort).
        # When auto-confirm is active it returns True immediately without
        # displaying anything.
        # ------------------------------------------------------------------
        confirmed = review_receipt(parsed, auto_confirm=no_review)

        if not confirmed:
            results.append(ProcessingResult(
                image_path=image_path,
                success=False,
                store=parsed.store,
                purchased_at=parsed.purchased_at,
                skipped=True,
                error="Aborted by user during review",
            ))
            continue

        # ------------------------------------------------------------------
        # Step 3: Commit — write to DB only after the user confirmed.
        # ------------------------------------------------------------------
        result = commit_receipt(parsed)
        results.append(result)

    _print_processing_summary(results)


def handle_export() -> None:
    """
    Export all purchases from the database to a timestamped CSV file.

    The file is saved to data/exports/ with a filename that includes
    the current datetime, e.g.:
        data/exports/purchases_2026-03-15_14-32-00.csv

    WHY TIMESTAMP IN FILENAME:
        Prevents overwriting previous exports.
        Each export is a snapshot in time, keeping them all costs almost nothing (CSV files are small) and makes it easy to compare exports before and after enrichment.
    """
    EXPORT_DIR.mkdir(parents=True, exist_ok=True)

    logger.info("Fetching all purchases from database...")
    purchases = get_all_purchases()

    if not purchases:
        logger.warning("No purchases found in the database. Nothing to export.")
        return

    # Convert Pydantic models to dicts for pandas.
    # model_dump() is the Pydantic v2 method (replaces .dict() from v1).
    records = [p.model_dump() for p in purchases]
    df = pd.DataFrame(records)

    timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    export_path = EXPORT_DIR / f"purchases_{timestamp}.csv"

    # index=False: don't write the pandas row index (0, 1, 2...) as a column.
    # It adds no value and clutters the CSV.
    df.to_csv(export_path, index=False, encoding="utf-8")

    logger.info(
        "Exported %d purchases to: %s",
        len(purchases),
        export_path,
    )
    print(f"\n✓ Exported {len(purchases)} purchases to {export_path}")


def handle_enrich() -> None:
    """
    Propagate product enrichment data into matching purchase rows.

    Scans every row in the products table and, for each non-NULL enrichment
    field (pretty_name, category, or any of the 8 nutrition columns), copies
    that value into matching purchase rows where the field is still NULL.
    Products with no enrichment data are silently skipped (no-op).

    WHY THIS DESIGN:
        Enrichment is a deliberate two-step workflow:
          1. After running the pipeline, the products table has bare rows
             (raw_name + store only).
          2. You manually fill pretty_name, category, and nutrition via SQL
             UPDATE in VS Code SQLite Viewer.
          3. Running `--enrich` propagates those values into all matching
             purchase rows without requiring a full reprocess of the images.

    This is safe to run multiple times — propagate_product_enrichment() is
    idempotent (it only fills NULL fields, so already-enriched purchases are
    never overwritten).
    """
    logger.info("Propagating product enrichment into purchases...")
    count = propagate_product_enrichment()
    logger.info("Enrichment complete. Updated %d purchase row(s).", count)
    print(f"\n✓ Updated {count} purchase row(s) with product enrichment data.")


# ---------------------------------------------------------------------------
# Summary printer
# ---------------------------------------------------------------------------

def _print_processing_summary(results: list[ProcessingResult]) -> None:
    """
    Print a detailed per-file summary to the terminal after processing.

    Each result is rendered on one line with a status symbol:
        ✓  — saved to the database successfully.
        ⟳  — already in the database; nothing was changed. Not an error.
        ◉  — user chose to skip during the interactive review step.
        ✗  — genuine pipeline failure (OCR error, parse error, DB error).

    WHY FOUR SYMBOLS INSTEAD OF TWO (success / failure):
        A duplicate and a user skip are both non-error, non-success outcomes.
        Rendering them as ✗ would misrepresent the batch result to the user
        and \u2014 more importantly \u2014 to any programmatic consumer of this output
        (scripts, future API clients) that scans for error indicators.
        Each distinct outcome gets its own symbol and its own totals counter.

    Example output:
        ───────────────────────────────────────────────────────
          PROCESSING SUMMARY — 5 image(s)
        ───────────────────────────────────────────────────────
          ✓  continente_001.jpg             continente    2026-03-10    12 items
          ✓  continente_002.jpg             continente    2026-03-14     8 items
          ✗  blurry_scan.jpg                OCR failed: No text detected in image
          ⟳  pingo_doce_old.jpg             pingo_doce    2026-01-05    already in database
          ◉  continente_003.jpg             continente    skipped during review
        ───────────────────────────────────────────────────────
          Total: 5 processed — 2 saved, 1 already in database, 1 skipped, 1 failed, 20 purchases saved.
        ───────────────────────────────────────────────────────

    Args:
        results: List of ProcessingResult objects from handle_processing().
    """
    total = len(results)

    # Partition results into four mutually exclusive buckets.
    # Order of checks matters: duplicate and skipped are tested before the
    # generic failure check so they are never accidentally counted as failed.
    succeeded  = [r for r in results if r.success]
    duplicates = [r for r in results if r.duplicate]
    skipped    = [r for r in results if r.skipped]
    failed     = [r for r in results if not r.success and not r.skipped and not r.duplicate]

    total_purchases = sum(r.purchases_saved for r in succeeded)

    divider = "─" * 55
    print(f"\n{divider}")
    print(f"  PROCESSING SUMMARY — {total} image(s)")
    print(divider)

    for r in results:
        filename = r.image_path.name
        if r.success:
            print(
                f"  ✓  {filename:<30}  "
                f"{r.store:<12}  "
                f"{r.purchased_at.strftime('%Y-%m-%d %H:%M') if r.purchased_at else '':<16}  "
                f"{r.purchases_saved} items"
            )
        elif r.duplicate:
            # Show store and date so the user can confirm which previous entry
            # this file corresponds to without opening the database.
            store_str = r.store or ""
            date_str  = r.purchased_at.strftime('%Y-%m-%d %H:%M') if r.purchased_at else ""
            print(
                f"  \u27f3  {filename:<30}  "
                f"{store_str:<12}  "
                f"{date_str:<12}  "
                "already in database"
            )
        elif r.skipped:
            store_str = r.store or ""
            print(f"  \u25c9  {filename:<30}  {store_str:<12}  skipped during review")
        else:
            print(f"  \u2717  {filename:<30}  {r.error}")

    print(divider)
    print(
        f"  Total: {total} processed \u2014 "
        f"{len(succeeded)} saved, "
        f"{len(duplicates)} already in database, "
        f"{len(skipped)} skipped, "
        f"{len(failed)} failed, "
        f"{total_purchases} purchases saved."
    )
    print(f"{divider}\n")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    """
    Main entry point. Sets up logging, initialises the database, parses CLI arguments, and routes to the correct handler.
    """
    setup_logging()

    # Initialise database tables on every startup.
    # WHY ON EVERY STARTUP:
    #   init_db() calls SQLAlchemy's create_all(), which is a no-op if tables already exist.
    #   It only creates missing tables.
    #   This means the first run creates everything, and all subsequent runs cost nothing, no need to run a separate "setup" command.
    init_db()

    arg_parser = build_arg_parser()
    args = arg_parser.parse_args()

    # ------------------------------------------------------------------
    # Route to the correct handler based on flags.
    # ------------------------------------------------------------------

    # --export and --enrich are standalone, they don't process images.
    if args.export:
        handle_export()
        return

    if args.enrich:
        handle_enrich()
        return

    # Build the full list of inputs from both positional args and --batch.
    # WHY COMBINE THEM:
    #   The user can mix both: python main.py img1.jpg --batch data/receipts/
    #   collect_image_paths() handles deduplication, so no image is processed twice.
    all_inputs: list[str] = list(args.inputs or [])
    if args.batch:
        all_inputs.append(args.batch)

    if not all_inputs:
        arg_parser.print_help()
        sys.exit(0)

    handle_processing(all_inputs, no_review=args.no_review)


if __name__ == "__main__":
    main()