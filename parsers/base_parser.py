"""
parsers/base_parser.py
----------------------
Abstract base class that all store-specific parsers must inherit from.

WHY AN ABSTRACT BASE CLASS (ABC):
    We have two parsers now (Continente, Pingo Doce) and potentially more later.
    An ABC enforces a contract: every parser MUST implement the same interface.
    This means main.py and batch/processor.py can call any parser identically, without knowing which store it is.

    This is the "Liskov Substitution Principle" (any parser can be swapped in wherever a BaseParser is expected, and the rest of the code won't care).

WHAT BELONGS HERE vs IN SUBCLASSES:
    - Here: the shared interface (abstract methods), shared utilities (date extraction, price normalisation), and shared state (ocr_text, store).
    - Subclasses: everything specific to a store's receipt format.
"""

import re
import logging
from abc import ABC, abstractmethod
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional

from models.schemas import ParsedItem

logger = logging.getLogger(__name__)


class BaseParser(ABC):
    """
    Abstract base class for all receipt parsers.

    Every store-specific parser inherits from this and must implement:
      - parse_items(): extract line items from raw OCR text
      - parse_date(): extract the receipt date from raw OCR text

    Shared utilities (price normalisation, weight extraction, etc.) live here so they don't need to be duplicated across subclasses.
    """

    # Subclasses set this to their store identifier string.
    # Must match the values allowed by PurchaseCreate's store validator:
    # {"continente", "pingo_doce"}
    store: str = ""

    # ------------------------------------------------------------------
    # Shared regex constants — inherited by all subclasses.
    #
    # These patterns describe receipt primitives that are format-neutral:
    # every Portuguese supermarket uses the same decimal number syntax and
    # the same short qty-line form.  Centralising them here eliminates the
    # risk of silent divergence if one subclass's copy is updated while
    # another's is not.
    #
    # Store-specific patterns (_RE_VAT_PREFIX, _RE_QTY_LINE_FULL,
    # _RE_NxWG_IN_NAME, _RE_DATE, …) are intentionally left in each
    # subclass — they differ in non-trivial ways (anchoring strategy,
    # boundary rules, date format support) that reflect genuine per-store
    # receipt format differences.  See each subclass for WHY comments.
    # ------------------------------------------------------------------

    # A standalone price line — a line that contains ONLY a decimal number.
    # Accepts both "," and "." as decimal separators because Google Vision OCR
    # occasionally misreads a comma as a period on receipt scans.
    # Used to detect:
    #   - a price following a short qty line   ("5 X 0,20" → next line "1,00")
    #   - a price following a name-only line   ("MANGA MATURADA" → next line "3,00")
    #   - an inline trailing price token       (last token of "MOUSSE CHOC.PD 1,29")
    _RE_PRICE_ONLY = re.compile(r"^\d+[,\.]\d+$")

    # Short (2-field) qty line — total is on the following line.
    # Full (3-field) variants (_RE_QTY_LINE_FULL) differ between stores:
    # Continente anchors to start (^) because its qty blocks are always on
    # their own line; PingoDoce omits the ^ anchor to support .search() for
    # inline detection.  The short form is always matched at line start with
    # .match() in both parsers — identical pattern, safe to share.
    _RE_QTY_LINE_SHORT = re.compile(
        r"^(?P<qty_or_weight>[\d,\.]+)\s+[Xx]\s+(?P<unit_price>[\d,\.]+)$"
    )

    # Matches datetime patterns found on Portuguese supermarket receipts.
    # Supports four variants:
    #   DD/MM/YYYY HH:MM[:SS]  — Continente and Pingo Doce POS receipts
    #   YYYY-MM-DD HH:MM[:SS]  — ISO format produced by Vision coordinate reconstruction
    #   DD/MM/YYYY             — date only; time will default to 00:00
    #   YYYY-MM-DD             — date only; time will default to 00:00
    # Named groups allow _parse_datetime_from_lines() to select the correct
    # strptime format without a second regex pass.
    _RE_DATETIME = re.compile(
        r"\b"
        r"(?:"
        r"(?P<dmy>\d{2}/\d{2}/\d{4})"
        r"(?:\s+(?P<dmy_time>\d{2}:\d{2}(?::\d{2})?))?"
        r"|"
        r"(?P<iso>\d{4}-\d{2}-\d{2})"
        r"(?:\s+(?P<iso_time>\d{2}:\d{2}(?::\d{2})?))?"
        r")"
        r"\b"
    )

    def __init__(self, ocr_text: str):
        """
        Args:
            ocr_text: The fully-processed OCR string from OcrResult.text —
                      deskewed, Vision-extracted, and coordinate-reconstructed.
                      Lines are separated by '\n'.
        """
        self.ocr_text = ocr_text
        self.lines = ocr_text.splitlines()  # list of strings, one per OCR line

    # ------------------------------------------------------------------
    # Abstract methods — subclasses MUST implement these.
    # ------------------------------------------------------------------

    def _parse_datetime_from_lines(self) -> datetime | None:
        """
        Scan all OCR lines and return the first datetime found.

        Handles four input patterns:
            DD/MM/YYYY HH:MM[:SS]   — Portuguese POS receipts (Continente, Pingo Doce)
            YYYY-MM-DD HH:MM[:SS]   — ISO format sometimes produced by Vision reconstruction
            DD/MM/YYYY              — date only; time set to 00:00
            YYYY-MM-DD              — date only; time set to 00:00

        When a time component is present, only HH:MM is used (seconds are
        discarded to keep minute-level granularity as the uniqueness target).
        Storing seconds would provide no additional duplicate-detection benefit
        for the current use case and would increase the OCR extraction failure
        rate (three fields instead of two).

        Returns:
            datetime object, or None if no recognisable pattern is found.
        """
        for line in self.lines:
            m = self._RE_DATETIME.search(line)
            if m:
                if m.group("dmy"):
                    date_part = datetime.strptime(m.group("dmy"), "%d/%m/%Y")
                else:
                    date_part = datetime.strptime(m.group("iso"), "%Y-%m-%d")
                time_str = m.group("dmy_time") or m.group("iso_time")
                if time_str:
                    hh, mm = int(time_str[:2]), int(time_str[3:5])
                    return date_part.replace(hour=hh, minute=mm, second=0, microsecond=0)
                else:
                    return date_part.replace(hour=0, minute=0, second=0, microsecond=0)
        return None

    @abstractmethod
    def parse_items(self) -> list[ParsedItem]:
        """
        Parse all line items from the receipt and return them as a list of
        ParsedItem objects.

        Each physical item on the receipt becomes one ParsedItem.
        If the same item was bought 3 times, return 3 identical objects.
        (See database schema notes on why quantity is not stored.)

        WHY ParsedItem AND NOT PurchaseCreate:
            A parser only knows item-level facts (raw_name, total_price,
            weight, price_unit). It cannot know the receipt_id (DB-generated)
            and should not be the source of truth for date/store (those
            belong to the receipt context). Returning ParsedItem keeps the
            parser's contract narrow and honest — the repository attaches
            the context fields when it assembles the persisted PurchaseCreate.

        Returns:
            List of ParsedItem objects.
            Empty list if nothing could be parsed (caller should log a warning in this case).
        """
        pass

    @abstractmethod
    def parse_datetime(self) -> datetime:
        """
        Extract the purchase datetime from the receipt text.

        Returns:
            A datetime.datetime object. Time at minute precision (seconds
            always 0). Receipts with no time field return midnight (00:00).

        Raises:
            ValueError: If no recognisable datetime pattern is found.
                        Caller should catch this and decide whether to abort
                        or fall back to datetime.now().
        """
        pass

    @abstractmethod
    def parse_total(self) -> Optional[float]:
        """
        Extract the receipt grand total from the OCR text.

        The grand total is the final amount charged to the customer as
        printed on the receipt (e.g. "TOTAL A PAGAR  34,72" on Continente,
        "Total  34,72" on Pingo Doce).

        It is used by the review step (review/reviewer.py) to verify that
        the sum of all parsed item prices matches the receipt's own printed
        total — the strongest correctness signal available without comparing
        against an external data source.

        WHY ABSTRACT AND NOT A DEFAULT None RETURN:
            Making this method abstract ensures every store parser explicitly
            addresses total extraction. A new parser that cannot reliably
            extract the total should still implement the method and return
            None — that is a valid, intentional signal ("not available")
            rather than a silent omission inherited from a base-class default.

        Returns:
            Grand total in euros as a float, or None if the total line
            cannot be found or reliably parsed (e.g. OCR garbled the line,
            or this particular receipt variant does not print a grand total).
        """
        pass

    # ------------------------------------------------------------------
    # Shared utilities — available to all subclasses via self or super().
    # These are NOT abstract: subclasses inherit them as-is.
    # ------------------------------------------------------------------

    def normalise_price(self, price_str: str) -> Optional[float]:
        """
        Convert a Portuguese-formatted price string to a Python float.

        Portuguese receipts use a comma as the decimal separator (e.g. "1,89" means 1.89 euros).
        Python's float() does not understand commas, so we must replace them before converting.

        Args:
            price_str: Raw price string as it appears on the receipt.
                       Examples: "1,89"  "12,50"  "0,99"

        Returns:
            Float value in euros, or None if the string cannot be parsed.
            Returning None (rather than raising) lets the caller decide whether a missing price is fatal or skippable.

        Examples:
            "1,89"  → 1.89
            "12,50" → 12.5
            "abc"   → None
        """
        try:
            # Replace Portuguese decimal comma with a dot, then cast.
            return float(price_str.strip().replace(",", "."))
        except (ValueError, AttributeError):
            return None

    def round_half_up(self, value: float, decimals: int = 2) -> float:
        """
        Round a float using conventional half-up rounding.

        WHY NOT use Python's built-in round():
            Python uses banker's rounding (round-half-to-even), so round(1.445, 2)
            gives 1.44 instead of 1.45.  For prices and price_unit values this is
            counterintuitive and inconsistent with what users expect from a receipt.

        WHY Decimal instead of a manual +0.5 trick:
            float arithmetic is inherently imprecise (e.g. 2.675 is stored as
            2.67499... in IEEE 754).  Converting to Decimal via str() first gives
            us the exact decimal representation, making the rounding deterministic.

        Examples (half-up):
            1.445 → 1.45   (Python's round() gives 1.44)
            1.452 → 1.45
            1.458 → 1.46
            1.432 → 1.43

        Args:
            value:    The float to round.
            decimals: Number of decimal places (default 2, appropriate for €/kg).

        Returns:
            Rounded float.
        """
        # "0.00" for decimals=2, "0.000" for decimals=3, etc.
        quantize_str = "0." + "0" * decimals
        return float(
            Decimal(str(value)).quantize(Decimal(quantize_str), rounding=ROUND_HALF_UP)
        )

    def compute_price_unit(self, total_price: float, weight: float) -> float:
        """
        Compute price_unit (€ per kg) using exact Decimal arithmetic.

        WHY NOT just round_half_up(total_price / weight):
            Float division loses precision before rounding.
            Example: 0.99 / 0.4 → 2.4749999999999996 in float (rounds to 2.47),
            but Decimal("0.99") / Decimal("0.4") → 2.475 exactly (rounds to 2.48).
            Converting each operand via str() gives the decimal representation that
            the user typed (e.g. "0.99", "0.4"), avoiding IEEE 754 artefacts.

        Args:
            total_price: Price in euros for one unit.
            weight:      Weight in kg for one unit.

        Returns:
            price_unit rounded to 2 d.p. using half-up rounding.

        Examples:
            compute_price_unit(0.99, 0.4)  → 2.48   (not 2.47)
            compute_price_unit(2.69, 0.8)  → 3.36
            compute_price_unit(2.53, 1.015)→ 2.49
        """
        result = Decimal(str(total_price)) / Decimal(str(weight))
        return float(result.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

    def normalise_weight(self, weight_str: str) -> Optional[float]:
        """
        Convert a weight string from the receipt into kilograms as a float.

        Weights appear in various formats on Portuguese receipts:
          - "400G"     → 0.400 kg
          - "1,320KG"  → 1.320 kg
          - "250ML"    → treat as 0.250 kg (approximate, for liquids)
          - "800 GR"   → 0.800 kg  (space between number and unit)

        WHY normalise to kg:
            Kilograms are the common unit used in price_unit calculations (€/kg).
            Normalising everything to kg means price_unit = total_price / weight
            works uniformly regardless of what unit appeared on the receipt.

        Args:
            weight_str: Raw weight string as it appears on the receipt or embedded in a product name.
                        Must contain a numeric part and a unit part (G, KG, GR, ML, L).

        Returns:
            Weight in kilograms as a float, or None if unparseable.

        Examples:
            "400G"   → 0.4
            "1,320KG"→ 1.32
            "800 GR" → 0.8
            "250ML"  → 0.25
            "abc"    → None
        """
        if not weight_str:
            return None

        # Regex captures an optional-comma number followed by an optional space and unit.
        # Units handled: G, GR, GRS (grams); KG (kilograms); ML (millilitres); L (litres).
        pattern = re.compile(
            r"^([\d,\.]+)\s*(KG|GRS?|G|ML|L)$",
            re.IGNORECASE,
        )
        m = pattern.match(weight_str.strip())
        if not m:
            return None

        value = self.normalise_price(m.group(1))  # reuse comma→dot conversion
        unit = m.group(2).upper()

        if value is None:
            return None

        if unit in ("G", "GR", "GRS"):
            return value / 1000.0
        if unit == "KG":
            return value
        if unit == "ML":
            return value / 1000.0
        if unit == "L":
            return value

        return None

    def extract_weight_from_name(self, name: str) -> Optional[float]:
        """
        Attempt to extract a weight value embedded in a product name.

        Many Portuguese receipt items encode weight in the product name:
          "COGUMELOS CNT LAMINADOS 400G"    → 0.400 kg
          "ARROZ ARABE 1KG"                 → 1.0 kg
          "SOPA DE AGRIAO 800 GR CZ CNT"    → 0.800 kg  (weight mid-name, spaced unit)
          "IOGURTE NATURAL 4X120G"          → NOT handled here — the NxWG pattern is
                                               handled upstream in parse_items() because
                                               it also encodes a quantity.

        WHY THIS METHOD DOES NOT HANDLE "4X120G":
            The NxWG pattern carries two pieces of information (quantity AND weight).
            Splitting that info requires emitting multiple rows, which is a parse_items()
            responsibility, not a utility responsibility. This method only extracts a
            standalone weight token — if the name still contains 'x' notation after the
            NxWG pattern has been processed, that case is handled separately.

        Args:
            name: Raw product name string from OCR. As of the 2026-05 raw_name
                  refactor, this may still contain NxWG tokens (e.g. "4X160G")
                  or NU tokens (e.g. "6U") — neither conflicts with this method:
                  - NxWG: the caller's NxWG check runs before this method, so
                    only the single-unit path (no NxWG found) ever reaches here.
                  - NU:   the NU pattern uses a unit suffix of 'U', which is not
                    in the accepted weight units (KG|G|GR|GRS|ML|L), so '6U'
                    will not be matched as a weight token.

        Returns:
            Weight in kg per unit, or None if no standalone weight token found in name.

        Examples:
            "COGUMELOS CNT LAMINADOS 400G"   → 0.4
            "ARROZ ARABE 1KG"                → 1.0
            "SOPA DE AGRIAO 800 GR CZ CNT"  → 0.8
            "DETERGENTE ROUPA"               → None
        """
        # Matches a number (optional comma-decimal) followed by optional whitespace and a weight unit.
        # The pattern is intentionally broad to catch units mid-name ("800 GR").
        # Using re.IGNORECASE because OCR can occasionally return mixed case.
        weight_pattern = re.compile(
            r"(\d[\d,\.]*)\s*(KG|GRS?|G|ML|L)\b",
            re.IGNORECASE,
        )
        m = weight_pattern.search(name)
        if not m:
            return None

        # Reconstruct the matched token and delegate conversion to normalise_weight.
        token = m.group(1) + m.group(2)
        return self.normalise_weight(token)

    def _strip_weight_from_name(self, name: str) -> str:
        """
        Remove a standalone weight token (e.g. "400G", "800 GR", "1KG") from
        a product name string.

        ╔════════════════════════════════════════════════════════════════════╗
        ║  ⚠  DORMANT — NOT CALLED IN THE ACTIVE PARSING PIPELINE  ⚠       ║
        ║                                                                    ║
        ║  As of the 2026-05 raw_name refactor, weight tokens are            ║
        ║  PRESERVED in raw_name so that different package sizes of the      ║
        ║  same product (e.g. "400G" vs "1KG") are stored as distinct         ║
        ║  rows in the products table, keeping (raw_name, store) a valid     ║
        ║  unique key.                                                        ║
        ║                                                                    ║
        ║  This method is kept as dormant utility code for two reasons:      ║
        ║    1. Ready-made implementation if stripping is re-enabled later.  ║
        ║    2. Its logic is still exercised by direct unit tests, keeping   ║
        ║       the regex behaviour documented and verified.                 ║
        ║                                                                    ║
        ║  TO RE-ACTIVATE (switch back to stripping behavior):              ║
        ║    In every parsing code site that currently contains the comment  ║
        ║    "# DESIGN DECISION: preserve ... token", replace:             ║
        ║                                                                    ║
        ║       clean_name = self.clean_product_name(name_part)             ║
        ║                                                                    ║
        ║    with:                                                           ║
        ║                                                                    ║
        ║       name_stripped = self._strip_weight_from_name(name_part)     ║
        ║       clean_name    = self.clean_product_name(name_stripped)      ║
        ║                                                                    ║
        ║    Note: NxWG multiplier stripping and NU stripping are already     ║
        ║    active in the store-specific parsers (re-enabled 2026-05-19).  ║
        ║    Only standalone weight token stripping remains dormant.         ║
        ║                                                                    ║
        ║  PLANNED REMOVAL: this method and all references to it will be    ║
        ║  deleted in a future refactoring once the raw_name policy is      ║
        ║  confirmed stable across all production receipts.                 ║
        ╚════════════════════════════════════════════════════════════════════╝

        Args:
            name: Product name string potentially containing a weight token.

        Returns:
            Name string with the weight token removed and excess whitespace
            collapsed. Returns the original string (whitespace-collapsed) if
            no weight token is found.

        Examples:
            "CARCACA PORTUGUESA 70G"        → "CARCACA PORTUGUESA"
            "SOPA DE AGRIAO 800 GR CZ CNT"  → "SOPA DE AGRIAO CZ CNT"
            "MIST VEG SALT PD400G"          → "MIST VEG SALT PD"
            "MANGA"                         → "MANGA"
        """
        # Pattern mirrors extract_weight_from_name: number + optional space + unit.
        # No leading \b so it also matches tokens like "PD400G" (letter glued to number).
        weight_pattern = re.compile(
            r"(\d[\d,\.]*)\s*(KG|GRS?|G|ML|L)\b",
            re.IGNORECASE,
        )
        cleaned = weight_pattern.sub("", name)
        return " ".join(cleaned.split())

    def clean_product_name(self, name: str) -> str:
        """
        Lightly clean a raw OCR product name without normalising it.

        WHY "LIGHT" CLEANING ONLY:
            The raw_name stored in the database must stay close to what appears on the receipt.
            Heavy normalisation here would make it harder to match against the products table later, and would obscure OCR errors that need to be visible for debugging.
            
            Full normalisation (pretty_name, category) is a manual step done later via the products table.

        Operations performed:
          - Strip leading/trailing whitespace
          - Collapse multiple internal spaces into one
          - Convert to uppercase (receipts are already uppercase, but OCR can introduce mixed case on some characters)
          - Strip trailing punctuation artifacts: parentheses and brackets that are
            OCR noise, not part of the product name (e.g. "SORTIDO HUNGARO 250G (")

        Args:
            name: Raw product name string from OCR output.

        Returns:
            Lightly cleaned name string.
        """
        # Collapse whitespace and uppercase.
        name = " ".join(name.upper().split())

        # Strip trailing OCR punctuation artifacts.
        # WHY include '(', ')', '[', ']', '-', ',':
        #   Continente receipts occasionally end a product name with a stray '('
        #   (OCR artefact of a price/code printed immediately after the name).
        # WHY NOT include '.':
        #   A trailing period from an abbreviated name segment (e.g. "DESC." in
        #   "CAPS BUONDI DESC.") is semantically meaningful and must be preserved.
        #   NU tokens ("10U", "6U") are explicitly stripped before this method is
        #   called, so there are no trailing-dot OCR artefacts to clean here.
        name = re.sub(r"[\(\)\[\]\-,]+$", "", name).rstrip()

        return name

    def is_section_header(self, line: str) -> bool:
        """
        Return True if a line is a receipt section header, not a product.

        Receipts contain non-product lines that must be skipped during parsing: store name, address, NIF, totals, payment method, etc.

        This method provides a shared filter.
        Subclasses can override it to add store-specific patterns, calling super() first.

        Args:
            line: A single line from the OCR output.

        Returns:
            True if the line should be skipped, False if it may be a product.

        Common patterns to expect:
          - "CONTINENTE", "PINGO DOCE" (store name headers)
          - "NIF:", "CONTRIBUINTE" (tax ID lines)
          - "TOTAL", "SUBTOTAL", "IVA" (summary lines)
          - "MULTIBANCO", "VISA", "NUMERÁRIO" (payment lines)
          - Empty lines or lines that are only whitespace/dashes
        """
        stripped = line.strip()

        # Empty or whitespace-only lines are never products.
        if not stripped:
            return True

        # Lines that are only dashes, equals signs, or underscores are visual separators.
        if re.fullmatch(r"[-=_]+", stripped):
            return True

        # Lines that contain only digits and punctuation are typically totals or codes.
        if re.fullmatch(r"[\d\s\.,\-]+", stripped):
            return True

        return False

    def log_parse_warning(self, line: str, reason: str) -> None:
        """
        Log a warning for a line that could not be parsed.

        WHY A DEDICATED METHOD:
            Consistent warning format across all parsers makes it much easier to grep the logs and identify systematic parsing failures.
            When you run the tool against 20 receipts, you want all "could not parse" messages to look the same.

        Args:
            line:   The raw OCR line that failed to parse.
            reason: Human-readable explanation of why it failed.
        """
        logger.warning(
            "[%s] Could not parse line — %s | Line content: %r",
            self.store,
            reason,
            line,
        )

    def flag_item_warning(self, line: str, reason: str) -> str:
        """
        Log a concern about a PARSED item and return the message for display.

        Unlike log_parse_warning() — which is called when a line is DROPPED
        and no ParsedItem is produced — this method is for items that ARE
        emitted but where something looks suspicious (e.g. the computed €/kg
        deviates significantly from the receipt's stated rate).

        WHY BOTH LOG AND RETURN:
            log_parse_warning() only writes to the rotating log file. That
            is sufficient for skip events: you never see the dropped line in
            the UI so the log is the only record.
            flag_item_warning() must also return the message so the caller
            can append it to ParsedItem.warnings. Without the return value
            the concern would reach the log file but never reach the human
            reviewing the terminal table — the exact silent-failure mode this
            whole review step is designed to prevent.

        WHAT THE CALLER DOES WITH THE RETURN VALUE:
            item_warnings: list[str] = []
            ...
            if <suspicion check>:
                item_warnings.append(self.flag_item_warning(qty_line, reason))
            return [ParsedItem(..., warnings=item_warnings)]

        Args:
            line:   The raw OCR content (qty line, price block, etc.) that
                    triggered the concern. Included in the log entry for
                    post-hoc debugging but NOT in the returned string —
                    the review table already shows the item, so repeating
                    the raw OCR content inline would add noise.
            reason: Human-readable explanation of what looks suspicious.
                    This is what the user reads in the review table.

        Returns:
            The reason string, ready to append to ParsedItem.warnings.
        """
        logger.warning(
            "[%s] Item concern — %s | Content: %r",
            self.store,
            reason,
            line,
        )
        return reason

    def _distribute_discount(
        self, items: list[ParsedItem], total_discount: float
    ) -> list[ParsedItem]:
        """
        Distribute a receipt-level discount evenly across all generated ParsedItem rows.

        WHY DISTRIBUTE EVENLY:
            When a bundle item (e.g. 4X160G) is followed by a discount line, the
            receipt shows a single discount value for the entire bundle. Since the
            pipeline emits N separate ParsedItem rows (one per unit), the discount
            must be split so each row carries its proportional share — consistent
            with how total_price itself is distributed across bundle rows.

        ROUNDING:
            Per-row discount is rounded to 2 decimal places (half-up). When the
            division is not exact, the sum of per-row discounts may differ from
            total_discount by a few cents across the emitted rows. This cent-level
            redistribution loss is accepted as a known limitation of storing
            discounts at euro-cent precision.
            See CONTEXT.md for the full raw_name precision policy rationale.

        WHY model_copy:
            Pydantic v2’s model_copy(update={...}) creates a shallow copy of the
            model with only the specified fields overridden — all other fields
            (raw_name, total_price, weight, warnings, etc.) are preserved.
            This avoids rebuilding each ParsedItem from scratch and is the
            idiomatic Pydantic v2 pattern for "copy with one field changed".

        Args:
            items:          List of ParsedItem rows produced for a single receipt line.
            total_discount: The discount value as printed on the receipt (positive euros).

        Returns:
            New list of ParsedItem objects with `discount` set to the per-row share.
            Returns the original list unchanged if empty or total_discount is zero.
        """
    def _distribute_discount(
        self, items: list[ParsedItem], total_discount: float, gross_up: bool = False
    ) -> list[ParsedItem]:
        """
        Distribute a receipt-level discount evenly across all generated ParsedItem rows.

        WHY DISTRIBUTE EVENLY:
            When a bundle item (e.g. 4X160G) is followed by a discount line, the
            receipt shows a single discount value for the entire bundle. Since the
            pipeline emits N separate ParsedItem rows (one per unit), the discount
            must be split so each row carries its proportional share — consistent
            with how total_price itself is distributed across bundle rows.

        ROUNDING:
            Per-row discount is rounded to 2 decimal places (half-up). When the
            division is not exact, the sum of per-row discounts may differ from
            total_discount by a few cents across the emitted rows. This cent-level
            redistribution loss is accepted as a known limitation.
            See CONTEXT.md for the full raw_name precision policy rationale.

        gross_up semantics:
            False (default — Pingo Doce):
                The receipt prints the GROSS (full) price.  total_price stays
                unchanged; only the discount field is set.  effective_total =
                sum(total_price - discount) = what was charged.

            True (Continente):
                The receipt prints the ALREADY-DISCOUNTED (net) price.  To keep
                total_price as the shelf/gross price we add the per-row discount
                back: total_price += per_row.  price_unit is recomputed from the
                new gross total_price when weight is available.  effective_total =
                sum(total_price - discount) = sum(net_price) = what was charged.

        WHY model_copy:
            Pydantic v2's model_copy(update={...}) creates a shallow copy of the
            model with only the specified fields overridden — all other fields
            (raw_name, weight, warnings, etc.) are preserved.
            This avoids rebuilding each ParsedItem from scratch and is the
            idiomatic Pydantic v2 pattern for "copy with one field changed".

        Args:
            items:          List of ParsedItem rows produced for a single receipt line.
            total_discount: The discount value as printed on the receipt (positive euros).
            gross_up:       When True, add per_row back to total_price (Continente
                            semantics).  When False (default), leave total_price
                            unchanged (Pingo Doce semantics).

        Returns:
            New list of ParsedItem objects with `discount` set to the per-row share
            (and `total_price`/`price_unit` updated when gross_up=True).
            Returns the original list unchanged if empty or total_discount is zero.
        """
        if not items or total_discount <= 0.0:
            return items
        per_row = self.round_half_up(total_discount / len(items), decimals=2)
        if not gross_up:
            return [item.model_copy(update={"discount": per_row}) for item in items]
        # gross_up=True: receipt shows net price; restore gross price and recompute €/kg.
        result = []
        for item in items:
            gross_price = self.round_half_up(item.total_price + per_row, decimals=4)
            price_unit = (
                self.compute_price_unit(gross_price, item.weight)
                if item.weight is not None
                else item.price_unit
            )
            result.append(item.model_copy(update={
                "total_price": gross_price,
                "price_unit":  price_unit,
                "discount":    per_row,
            }))
        return result