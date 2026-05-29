"""
review/reviewer.py
------------------
Interactive terminal review step using Rich (Phase 1).

Displays a parsed receipt as a Rich table in the terminal and asks the user
to confirm or abort before the receipt is written to the database.

WHY THIS MODULE EXISTS:
    The pipeline split (parse_receipt → review → commit_receipt) means the
    user gets a chance to inspect every parsed item before anything is
    persisted. This catches two classes of silent problems:

      1. OCR cross-contamination — the price of item A lands on the name
         line of item B. The parser accepts the composite line without
         raising any warning. A human glancing at the table catches it
         immediately.

      2. Parser-level concerns — e.g. a weight × €/kg item where the
         computed unit price deviates >10% from the receipt's stated rate.
         These are attached to the ParsedItem as structured warnings and
         highlighted in the table.

    Without this step both classes of error silently corrupt the database
    and are very difficult to detect after the fact.

WHAT "REVIEW" MEANS HERE (Phase 1 scope):
    This module is READ-ONLY: the user sees the table and either confirms
    (saves to DB) or aborts (skips this receipt). No per-item editing is
    supported in Phase 1.

    Phase 2 (future) will add in-line cell editing, either via a Textual
    TUI or a Streamlit / FastAPI web page. The seam is already defined:
    review_receipt() takes a ParsedReceipt and returns a (possibly modified)
    list of ParsedItem objects — today it returns the items unchanged.

AUTO-CONFIRM LOGIC (for unattended runs):
    Review is bypassed and auto-confirmed when ANY of these conditions hold,
    evaluated in priority order:

      1. RECEIPT_NO_REVIEW=1 environment variable — for Docker / CI
         environments where changing the command line is inconvenient.
      2. --no-review CLI flag — for scripted, automated runs.
      3. stdout is not a TTY — safety net for piped output or log
         redirection; a blocking input() on a non-TTY would hang forever.

    WHY THREE LAYERS:
        Each layer addresses a different deployment context. An env var
        can be baked into a Docker Compose file; a CLI flag suits shell
        scripts; TTY detection catches cases where neither of the above
        was set but the process is clearly not interactive.
"""

import os
import sys
import logging
from typing import TYPE_CHECKING

from rich.console import Console
from rich.table import Table
from rich.panel import Panel
from rich import box

if TYPE_CHECKING:
    # Imported for type hints only. At runtime this would create a circular
    # import (reviewer.py ← processor.py uses review_receipt which imports
    # ParsedReceipt). TYPE_CHECKING is False at runtime, True only for type
    # checkers (mypy, Pylance), so the import is never actually executed.
    from batch.processor import ParsedReceipt

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# A single shared Console instance for all Rich output in this module.
#
# WHY SHARED (not per-call):
#   Rich's Console tracks the terminal width, colour support, and paging
#   state. Creating multiple Console instances in the same process can
#   produce interleaved or garbled output. One instance is the safe default.
# ---------------------------------------------------------------------------
_console = Console()


def display_receipt_table(parsed: "ParsedReceipt") -> None:
    """
    Render the receipt review table to the console — display only, no prompt.

    Shows (in order):
        1. Header panel  — store name, purchase date, image filename.
        2. Items table   — one row per ParsedItem: raw name, weight, total
                           price, €/kg rate, and a warning indicator (⚠).
        3. Summary line  — item count, warning count, and a total-check
                           section (computed sum vs. receipt's printed total).
        4. Warnings panel — full warning messages (only when warnings exist).

    WHY EXTRACTED FROM review_receipt():
        In a Jupyter notebook, calling console.input() would raise an error
        or hang because Jupyter cells don't support blocking terminal input.
        Separating display from interaction means:
          - The notebook can call display_receipt_table() to see the Rich
            output without triggering the prompt.
          - review_receipt() calls display_receipt_table() then adds the
            prompt on top, keeping the two responsibilities cleanly split.
          - Future Phase 2 UIs (Streamlit, FastAPI) can reuse just the
            display logic if they want a read-only preview mode.

    Args:
        parsed: The ParsedReceipt to render.
    """
    # ------------------------------------------------------------------
    # 1. Header panel
    # ------------------------------------------------------------------
    store_label = parsed.store.upper().replace("_", " ")
    header_text = (
        f"[bold]{store_label}[/bold]"
        f"  ·  {parsed.purchased_at.strftime('%Y-%m-%d %H:%M')}"
        f"  ·  [dim]{parsed.image_path.name}[/dim]"
    )
    _console.print()
    _console.print(Panel(
        header_text,
        title="[bold cyan]RECEIPT REVIEW[/bold cyan]",
        expand=False,
    ))

    # ------------------------------------------------------------------
    # 2. Items table
    # ------------------------------------------------------------------
    table = Table(
        box=box.SIMPLE_HEAD,
        show_footer=False,
        header_style="bold",
        expand=False,
    )
    table.add_column("#",           justify="right",  style="dim", width=4)
    table.add_column("Raw Name",    justify="left",   min_width=30, max_width=52)
    table.add_column("Weight kg",   justify="right",  width=11)
    table.add_column("Total €",     justify="right",  width=9)
    table.add_column("Discount €",  justify="right",  width=11)
    table.add_column("€/kg",        justify="right",  width=8)
    # The warning column is narrow — just a symbol. Full text is in the panel below.
    table.add_column("⚠",           justify="center", width=3)

    for idx, item in enumerate(parsed.items, start=1):
        has_warning = bool(item.warnings)

        # Highlight the entire row in yellow when the item carries a warning.
        # WHY ROW-LEVEL HIGHLIGHT rather than cell-level:
        #   A yellow row is immediately noticeable when scanning a long table.
        #   Cell-level highlighting (e.g. only the price cell) is easy to miss.
        row_style = "yellow" if has_warning else ""

        weight_str   = f"{item.weight:.3f}" if item.weight is not None else "—"
        price_str    = f"{item.total_price:.2f}"
        # Show discount in green (positive = money saved) or — when zero.
        # 2 d.p. matches the storage/display precision for euro-denominated discounts.
        discount_str = f"[green]{item.discount:.2f}[/green]" if item.discount > 0 else "—"
        pu_str       = f"{item.price_unit:.2f}" if item.price_unit is not None else "—"
        warn_str     = "[yellow]⚠[/yellow]" if has_warning else ""

        table.add_row(
            str(idx),
            item.raw_name,
            weight_str,
            price_str,
            discount_str,
            pu_str,
            warn_str,
            style=row_style,
        )

    _console.print(table)

    # ------------------------------------------------------------------
    # 3. Summary line
    # ------------------------------------------------------------------
    n_items    = len(parsed.items)
    n_warnings = len(parsed.warned_items)

    # Warnings count — colour-coded for quick scanning.
    warn_label = (
        f"[yellow]{n_warnings} warning{'s' if n_warnings != 1 else ''}[/yellow]"
        if n_warnings > 0
        else "[green]no warnings[/green]"
    )

    # Total check — three states: match, mismatch, unavailable.
    # effective_total (post-discount) is compared against receipt_total because
    # TOTAL A PAGAR is the net amount charged, not the full-price basket total.
    effective = parsed.effective_total
    total_savings = round(sum(item.discount for item in parsed.items), 2)
    match = parsed.total_match_status  # True / False / None

    # Build a savings annotation when at least one discount was applied.
    savings_str = (
        f"  [dim](saved [green]€{total_savings:.2f}[/green])[/dim]"
        if total_savings > 0 else ""
    )

    if match is True:
        delta = parsed.receipt_total - effective
        delta_str = f"  [dim](Δ {delta:+.2f})[/dim]" if abs(delta) > 0.005 else ""
        total_part = (
            f"total [green]MATCH ✓[/green]"
            f"  effective [bold]€{effective:.2f}[/bold]"
            f"{savings_str}"
            f"  receipt [bold]€{parsed.receipt_total:.2f}[/bold]"
            f"{delta_str}"
        )
    elif match is False:
        delta = parsed.receipt_total - effective
        total_part = (
            f"total [bold red]MISMATCH ✗[/bold red]"
            f"  effective [bold]€{effective:.2f}[/bold]"
            f"{savings_str}"
            f"  receipt [bold]€{parsed.receipt_total:.2f}[/bold]"
            f"  [red](Δ {delta:+.2f})[/red]"
        )
    else:
        # Receipt total could not be extracted — show effective total only.
        total_part = (
            f"total effective [bold]€{effective:.2f}[/bold]"
            f"{savings_str}"
            f"  [dim](receipt total not available)[/dim]"
        )

    summary = (
        f"  [bold]{n_items}[/bold] item{'s' if n_items != 1 else ''} parsed"
        f"  ·  {warn_label}"
        f"  ·  {total_part}"
    )
    _console.print(summary)

    # ------------------------------------------------------------------
    # 4. Warnings panel — only rendered when at least one warning exists.
    # ------------------------------------------------------------------
    if n_warnings > 0:
        _console.print()
        warning_lines = []
        for row_num, item in parsed.warned_items:
            for msg in item.warnings:
                # Two-line format: item identifier on the first line,
                # warning message indented on the second.
                warning_lines.append(
                    f"  [bold yellow]Row {row_num:>3}[/bold yellow]"
                    f"  [yellow]{item.raw_name}[/yellow]\n"
                    f"           [dim]{msg}[/dim]"
                )
        _console.print(Panel(
            "\n".join(warning_lines),
            title="[yellow]⚠  Flagged Items[/yellow]",
            border_style="yellow",
            expand=False,
        ))


def review_receipt(parsed: "ParsedReceipt", *, auto_confirm: bool = False) -> bool:
    """
    Display a parsed receipt for human inspection and ask for confirmation.

    Renders (in order):
        1. Header panel  — store name, purchase date, image filename.
        2. Items table   — one row per ParsedItem with: row number, raw name,
                           weight (kg), total price (€), €/kg rate, and a
                           warning indicator (⚠) for any flagged rows.
        3. Summary line  — item count, warning count, and a total-check
                           section (computed sum vs. receipt's printed total).
        4. Warnings panel — full warning messages for all flagged items,
                            shown only when at least one warning exists.
        5. Confirm / abort prompt — the user types y to save or N to skip.

    Auto-confirmation:
        When any of the three auto-confirm conditions hold (see module
        docstring), the table is NOT rendered and True is returned
        immediately. The decision is logged at INFO level so the log file
        still records that the receipt was processed without review.

    Args:
        parsed:       The ParsedReceipt to review.
        auto_confirm: True when the --no-review CLI flag was passed.
                      Combined with env-var and TTY detection inside
                      _should_auto_confirm() to make the final decision.

    Returns:
        True  → confirmed (or auto-confirmed): proceed with DB write.
        False → aborted: skip the DB write for this receipt.
    """
    # ------------------------------------------------------------------
    # Auto-confirm guard — evaluated before any Rich output is produced.
    # ------------------------------------------------------------------
    if _should_auto_confirm(auto_confirm):
        logger.info(
            "Review auto-confirmed for %s (%d items).",
            parsed.image_path.name,
            len(parsed.items),
        )
        return True

    # ------------------------------------------------------------------
    # Display: header + table + summary + warnings panel.
    # ------------------------------------------------------------------
    display_receipt_table(parsed)

    # ------------------------------------------------------------------
    # Confirm / abort prompt
    # ------------------------------------------------------------------
    _console.print()
    try:
        answer = _console.input(
            "  Save to database?"
            " [bold green]y[/bold green]/[bold red]N[/bold red]: "
        ).strip().lower()
    except (EOFError, KeyboardInterrupt):
        # stdin closed (disconnected pseudo-terminal) or Ctrl+C.
        # Treat as abort to avoid writing partial/unexpected data.
        _console.print("\n  [dim]Aborted.[/dim]")
        logger.info("Review aborted (EOF/KeyboardInterrupt) for %s.", parsed.image_path.name)
        return False

    confirmed = answer == "y"
    if confirmed:
        _console.print(f"  [green]✓ Confirmed — saving {len(parsed.items)} item(s)...[/green]")
    else:
        _console.print("  [red]✗ Receipt skipped.[/red]")
    _console.print()

    return confirmed


def _should_auto_confirm(cli_flag: bool) -> bool:
    """
    Return True if the review step should be bypassed and auto-confirmed.

    Conditions checked in priority order (first truthy wins):
      1. RECEIPT_NO_REVIEW=1 environment variable (highest priority).
         Set this in Docker Compose or a .env file to disable review
         globally without changing the command line.
      2. The --no-review CLI flag (cli_flag=True).
         Useful for shell scripts and automated runs.
      3. stdout is not a TTY.
         A blocking input() on a non-TTY (piped output, log redirection,
         some test harnesses) would hang the process forever.
         Detecting this automatically is the safest fallback.

    WHY THIS FUNCTION IS PRIVATE:
        The auto-confirm decision is an internal concern of the reviewer.
        Callers only need to pass the CLI flag; they don't need to know
        about env-var conventions or TTY detection. Keeping this logic
        here makes it easy to extend (e.g. add a fourth condition) without
        touching main.py or the processor.

    Args:
        cli_flag: True when --no-review was passed on the command line.

    Returns:
        True if review should be skipped; False if it should be shown.
    """
    if os.environ.get("RECEIPT_NO_REVIEW", "").strip() == "1":
        logger.debug("Auto-confirm: RECEIPT_NO_REVIEW=1 env var is set.")
        return True

    if cli_flag:
        logger.debug("Auto-confirm: --no-review flag was passed.")
        return True

    if not sys.stdout.isatty():
        logger.debug("Auto-confirm: stdout is not a TTY — running unattended.")
        return True

    return False
