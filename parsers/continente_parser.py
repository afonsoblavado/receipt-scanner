"""
parsers/continente_parser.py
-----------------------------
Parses receipt text from Continente supermarkets.

CONTINENTE RECEIPT FORMAT (documented from real OCR samples):
    - The items section is delimited by:
        START: the line containing "IVA DESCRICAO" / "VALOR" (column headers)
        END:   the line starting with "TOTAL A PAGAR"
    - Within the section, items are grouped under human-readable category
      headers that end with a colon (e.g. "Mercearia Doce:").  These headers
      must be skipped.
    - Each item begins with a VAT-code prefix: (A), (B), (C), or <C>.
      The prefix encodes the VAT bracket but is NOT needed for our output —
      we strip it immediately.
    - Three quantity/price patterns exist:

      Pattern 1 — integer quantity × unit price (two receipt lines):
          (A) CARCACA PORTUGUESA 70G
          5 X 0,20    1,00
          → emit 5 rows, weight from name (70G → 0.07 kg),
            price_unit = 0.20 / 0.07, total_price = 0.20

      Pattern 2 — decimal weight × price per kg (two receipt lines):
          (A) CLEMENTINA
          1,015 X 2,49    2,53
          → emit 1 row, weight = 1.015 kg, price_unit = 2.49,
            total_price = 2.53

      Pattern 3 — NxWG embedded in name (single receipt line):
          (A) IOG LIQ 00% CNT MOR 4X160G    1,39
          → emit 4 rows, strip multiplier "4X" from name (keep "160G" in raw_name),
            weight = 0.16 kg, total_price = 1.39 / 4

    - Discount/savings lines (POUPANCA, DESCONTO DIRETO) are skipped
      entirely.  Business decision: we track retail (pre-discount) prices so
      that price comparisons across receipts are not distorted by one-off
      promotions.

    - Items with a bare "KG" in the name but no leading numeric weight (e.g.
      "PERNA FRANGO ASSADA KG") are treated as having no weight — the
      physical weight was weighed at the counter, appears only on a sticker,
      and does not appear in the OCR text we receive.

DATE FORMAT:
    The date appears on the "Nro:FS ..." invoice line:
        "Nro:FS AAI002/923055 15/03/2026 22:45 | NIF:PT263291847"
    We scan for a DD/MM/YYYY pattern anywhere in the text.
"""

import re
import logging
from datetime import date, datetime
from typing import Optional

from parsers.base_parser import BaseParser
from models.schemas import ParsedItem

logger = logging.getLogger(__name__)


class ContinenteParser(BaseParser):
    """
    Parses OCR text from a Continente supermarket receipt.

    Inherits shared utilities (price normalisation, weight extraction,
    name cleaning) from BaseParser. Only store-specific logic lives here.
    """

    store = "continente"

    # ------------------------------------------------------------------
    # Regex constants — compiled once at class level for performance.
    # Using named groups so match access reads like documentation.
    # ------------------------------------------------------------------

    # Matches the VAT prefix that Continente prepends to every item line.
    # Both round-bracket "(A)" and angle-bracket "<C>" forms appear in OCR.
    #   WHY a regex instead of startswith: the bracket type varies, so a single
    #   pattern handles all variants in one shot.
    _RE_VAT_PREFIX = re.compile(r"^[\(<]\s*[A-Z]\s*[\)>]\s*")

    # Matches the two-line quantity/price block that follows some item names:
    #   "5 X 0,20   1,00"    ← integer count × unit price
    #   "1,015 X 2,49   2,53" ← decimal weight-kg × price/kg
    # Named groups:
    #   qty_or_weight : the number before X (may contain a comma → it's a weight)
    #   unit_price    : price per unit or price per kg
    #   total_price   : total charged for this line (present when OCR merges all three
    #                   fields onto a single line)
    #
    # TWO variants are handled:
    #   Full  (3-field):  "1,015 X 2,49 2,53"   — all on one line
    #   Short (2-field):  "5 X 0,20"             — total on the NEXT line
    _RE_QTY_LINE_FULL = re.compile(
        r"^(?P<qty_or_weight>[\d,\.]+)\s+[Xx]\s+(?P<unit_price>[\d,\.]+)\s+(?P<total_price>[\d,\.]+)$"
    )
    _RE_QTY_LINE_SHORT = re.compile(
        r"^(?P<qty_or_weight>[\d,\.]+)\s+[Xx]\s+(?P<unit_price>[\d,\.]+)$"
    )

    # Matches a standalone price line — a line that contains ONLY a decimal price.
    # Accepts both comma ("1,69") and period ("4.79") as decimal separator because
    # Google Vision OCR occasionally misreads a comma as a period on receipt scans.
    #
    # CAVEAT: a period-decimal number that is NOT a price (e.g. a weight token from a
    # malformed qty line) could theoretically match.  In practice this does not occur
    # because weight tokens only appear as part of a full qty line, never alone.
    _RE_PRICE_ONLY = re.compile(r"^\d+[,\.]\d+$")

    # ⚠  DORMANT — not used in the active parsing pipeline (2026-05 raw_name refactor).
    # Kept as a ready-made tool if weight stripping is ever re-enabled.
    # Only referenced by the dormant _strip_weight_from_name() override below.
    # PLANNED REMOVAL: will be deleted in the same future refactoring as _strip_weight_from_name.
    #
    # Matches a weight+unit token anywhere inside a product name.
    # Deliberately broader than BaseParser.extract_weight_from_name to also
    # find tokens like "1KG" (no space between number and unit).
    # Used to strip the weight token from the name string.
    _RE_WEIGHT_IN_NAME = re.compile(
        r"\b(\d[\d,\.]*)\s*(KG|GRS?|G|ML|L)\b",
        re.IGNORECASE,
    )

    # Matches the NxWG pattern embedded in a product name:
    #   "4X160G"  → quantity=4, per-unit weight 160 g
    #   "3*90G"   → quantity=3, per-unit weight 90 g  (Google Vision OCR sometimes
    #               reads the × symbol on packaging as an asterisk)
    # This is distinct from Pattern 1 (separate line) because the quantity
    # and weight are both encoded inside the name itself.
    _RE_NxWG_IN_NAME = re.compile(
        r"\b(\d+)\s*[Xx\*]\s*(\d[\d,\.]*)\s*(KG|GRS?|G|ML|L)\b",
        re.IGNORECASE,
    )

    # Date pattern: DD/MM/YYYY anywhere on a line.
    _RE_DATE = re.compile(r"\b(\d{2}/\d{2}/\d{4})\b")

    # Lines to skip unconditionally inside the items section:
    # - category section headers (end with ":")
    # - discount/savings lines (POUPANCA, DESCONTO DIRETO)
    # These are stored as a compiled pattern for easy extension.
    _RE_SKIP_LINE = re.compile(
        r"^(POUPANCA|DESCONTO\s+DIRETO)",
        re.IGNORECASE,
    )

    # ------------------------------------------------------------------
    # Public interface (required by BaseParser ABC)
    # ------------------------------------------------------------------

    def parse_date(self) -> date:
        """
        Extract the purchase date from the Continente receipt text.

        The date appears on the invoice number line in the header:
            "Nro:FS AAI002/923055 15/03/2026 22:45 | NIF:PT263291847"
        We scan all lines for the first DD/MM/YYYY occurrence because the
        position of this line can shift slightly between receipt layouts.

        Returns:
            A datetime.date object representing the purchase date.

        Raises:
            ValueError: If no DD/MM/YYYY pattern is found anywhere in the text.
        """
        for line in self.lines:
            m = self._RE_DATE.search(line)
            if m:
                return datetime.strptime(m.group(1), "%d/%m/%Y").date()

        raise ValueError(
            f"[{self.store}] No date found in receipt text. "
            "Expected a DD/MM/YYYY pattern on the 'Nro:FS ...' invoice line."
        )

    def parse_items(self) -> list[ParsedItem]:
        """
        Parse all purchased items from the Continente receipt.

        ALGORITHM:
            1. Locate the items section using _find_items_section().
            2. Iterate through lines with an explicit index (i) so we can
               peek at the NEXT line when we expect a qty/price continuation.
            3. For each line:
               a. Skip non-item lines (section headers ending in ":", discount
                  lines, blank lines) via _should_skip_line().
               b. Try to match a VAT prefix → item name line.
               c. Check if line i+1 matches _RE_QTY_LINE (continuation):
                    - Yes → call _parse_qty_line() and advance i by 2.
                    - No  → the item is either a single-unit item with a
                            price already on the same line (currently not
                            observed in samples) or the next line is another
                            item. Advance i by 1.
            4. For each resolved (name, total_price, weight, price_unit) tuple,
               emit one ParsedItem per logical unit.

        Returns:
            List of ParsedItem objects, one per individual unit purchased.
            Empty list if the items section cannot be located.
        """
        start, end = self._find_items_section()
        if start is None:
            logger.warning("[%s] Could not find items section in receipt text.", self.store)
            return []

        items: list[ParsedItem] = []
        section_lines = self.lines[start:end]
        i = 0

        while i < len(section_lines):
            line = section_lines[i].strip()

            # --- Skip non-item lines ---
            if self._should_skip_line(line):
                i += 1
                continue

            # --- Try to strip the VAT prefix ---
            # If the line doesn't start with a VAT prefix, it's not an item name.
            # (e.g. it could be a stray OCR line we haven't accounted for.)
            stripped = self._RE_VAT_PREFIX.sub("", line).strip()
            if stripped == line:
                # No VAT prefix found; log and skip.
                self.log_parse_warning(line, "no VAT prefix found — not an item line")
                i += 1
                continue

            name_raw = stripped

            # Peek at the next line(s) to check for a quantity/price continuation.
            next_line = section_lines[i + 1].strip() if (i + 1) < len(section_lines) else ""
            after_next = section_lines[i + 2].strip() if (i + 2) < len(section_lines) else ""

            qty_match_full = self._RE_QTY_LINE_FULL.match(next_line)
            qty_match_short = self._RE_QTY_LINE_SHORT.match(next_line)

            if qty_match_full:
                # Full 3-field qty/price line: "1,015 X 2,49 2,53"
                parsed = self._parse_with_qty_line(name_raw, qty_match_full, total_override=None)
                if parsed:
                    items.extend(parsed)
                i += 2  # consume name + qty/price line
            elif qty_match_short and self._RE_PRICE_ONLY.match(after_next):
                # Short 2-field qty line: "5 X 0,20" with total on the line after.
                parsed = self._parse_with_qty_line(name_raw, qty_match_short, total_override=after_next)
                if parsed:
                    items.extend(parsed)
                i += 3  # consume name + qty/price line + total line
            elif self._RE_PRICE_ONLY.match(next_line):
                # Single-unit item: the price is on the very next line as a
                # standalone number.  Combine name + price and delegate.
                combined = name_raw + " " + next_line
                parsed = self._parse_single_line_item(combined)
                if parsed:
                    items.extend(parsed)
                i += 2  # consume both the name line and the price line
            else:
                # Pattern 3 (NxWG in name with inline price) or truly unparseable.
                parsed = self._parse_single_line_item(name_raw)
                if parsed:
                    items.extend(parsed)
                i += 1

        return items

    # ------------------------------------------------------------------
    # Private helpers — Continente-specific
    # ------------------------------------------------------------------

    def _find_items_section(self) -> tuple[Optional[int], Optional[int]]:
        """
        Identify the start and end indices (into self.lines) of the items section.

        START ANCHOR: the line that contains "IVA DESCRICAO" (case-insensitive).
            Rationale: this column-header line reliably precedes the first item
            on all Continente receipts observed so far.  We start parsing at
            the line AFTER this anchor.

        END ANCHOR: the first line that starts with "TOTAL A PAGAR".
            Rationale: this total line reliably follows the last item and
            precedes payment-method and tax-summary lines we do not need.

        Returns:
            (start_index, end_index) as indices into self.lines, or
            (None, None) if either anchor is not found.
        """
        start = None
        end = None

        for idx, line in enumerate(self.lines):
            upper = line.strip().upper()
            if start is None and "IVA DESCRICAO" in upper:
                # Scan forward from here to find the first real item line
                # (one that starts with a VAT prefix).  This is more robust
                # than a fixed +2 offset because the number of sub-header
                # lines between "IVA DESCRICAO" and the first item varies:
                #   Receipt 1: IVA DESCRICAO → VALOR → first item   (+2)
                #   Receipt 2: IVA DESCRICAO → category: → VALOR → first item (+3)
                for look in range(idx + 1, len(self.lines)):
                    if self._RE_VAT_PREFIX.match(self.lines[look].strip()):
                        start = look
                        break
            if start is not None and upper.startswith("TOTAL A PAGAR"):
                end = idx
                break

        if start is None or end is None:
            return None, None

        return start, end

    def _should_skip_line(self, line: str) -> bool:
        """
        Return True if a line inside the items section should be skipped.

        Lines skipped:
          - Empty or whitespace-only lines (BaseParser base logic).
          - Category section headers: lines that end with ":" and contain
            no VAT prefix (e.g. "Mercearia Doce:", "Padaria:").
          - Discount/savings lines: POUPANCA, DESCONTO DIRETO.
          - Lines that are only a price number (OCR noise from a standalone
            price value that was not merged with its product name).

        WHY NOT use super().is_section_header():
            BaseParser.is_section_header() is intentionally minimal and shared
            across all parsers. Continente-specific skip rules (category
            headers ending in ":", discount keywords) belong here.

        Args:
            line: A single line from the items section (already stripped).

        Returns:
            True if the line should be skipped.
        """
        if not line:
            return True

        # Category headers end with ":" and never start with a VAT prefix.
        if line.endswith(":") and not self._RE_VAT_PREFIX.match(line):
            return True

        # Discount and savings lines.
        if self._RE_SKIP_LINE.match(line):
            return True

        # Pure-price lines (e.g. a stray "1,69" on its own line).
        if re.fullmatch(r"[\d,\.]+", line):
            return True

        return False

    def _parse_with_qty_line(
        self, name_raw: str, qty_match: re.Match, total_override: Optional[str]
    ) -> Optional[list[ParsedItem]]:
        """
        Build ParsedItem(s) from an item name and its associated qty/price line.

        This handles both:
          Pattern 1 — integer quantity:
              name:          "CARCACA PORTUGUESA 70G"
              qty_line:      "5 X 0,20"   (short form) or "5 X 0,20 1,00" (full form)
              total_override: "1,00"        (only for short form; None for full form)
              → 5 rows, total_price=0.20 each, weight=0.07, price_unit=2.86

          Pattern 2 — decimal weight (kg × €/kg):
              name:          "CLEMENTINA"
              qty_line:      "1,015 X 2,49 2,53"  (full form — weight items always full)
              total_override: None
              → 1 row, total_price=2.53, weight=1.015, price_unit=2.49

        DISTINGUISHING PATTERN 1 FROM PATTERN 2:
            If the qty_or_weight group contains a comma it is a Portuguese
            decimal number → treat as kg weight (Pattern 2).
            If it is a plain integer string (no comma) → treat as a count
            quantity (Pattern 1).

            CAVEAT: This heuristic fails if OCR ever produces a whole-number
            weight like "2 X 2,49" that is actually 2 kg, not 2 units.
            We have not observed this case in Continente receipts; if it arises
            the caller should add a product-name keyword check (e.g. presence
            of a weight-per-kg indicator like "/KG" on the receipt).

        Args:
            name_raw:       Product name string after VAT prefix has been stripped.
            qty_match:      re.Match object from _RE_QTY_LINE_FULL or _RE_QTY_LINE_SHORT.
            total_override: Raw price string for the total when the qty line is in short
                            form (qty × unit only, total on a separate line).
                            Pass None when qty_match already contains a total_price group.

        Returns:
            List of ParsedItem objects (length = quantity), or None on error.
        """
        qty_or_weight_str = qty_match.group("qty_or_weight")
        unit_price_str = qty_match.group("unit_price")

        # Resolve the total price string: either from the match itself or from the
        # override (short-form qty line where total is on the following OCR line).
        if total_override is not None:
            total_price_str = total_override
        else:
            try:
                total_price_str = qty_match.group("total_price")
            except IndexError:
                self.log_parse_warning(qty_match.group(0), "no total_price in match and no override")
                return None

        unit_price = self.normalise_price(unit_price_str)
        total_price = self.normalise_price(total_price_str)

        if unit_price is None or total_price is None:
            self.log_parse_warning(
                qty_match.group(0),
                "could not parse unit_price or total_price from qty line",
            )
            return None

        is_weight_pattern = "," in qty_or_weight_str

        if is_weight_pattern:
            # Pattern 2: qty_or_weight is the weight in kg.
            weight = self.normalise_price(qty_or_weight_str)  # comma→dot, then float
            clean_name = self.clean_product_name(name_raw)

            # Always compute price_unit from receipt totals (total_price / weight).
            # This is more reliable than the stated rate (unit_price) because the
            # stated rate on the receipt is rounded to 2 d.p. and can differ slightly
            # from the true per-kg price — computing it ourselves ensures consistency
            # with how we derive price_unit for all other item patterns.
            price_unit: Optional[float] = None
            if weight:
                price_unit = self.compute_price_unit(total_price, weight)

                # Sanity-check: if the computed price_unit deviates more than 10%
                # from the receipt's stated rate, something is likely mis-parsed
                # (e.g. OCR read a weight or price incorrectly).
                if abs(price_unit - unit_price) / unit_price > 0.10:
                    self.log_parse_warning(
                        qty_match.group(0),
                        f"computed price_unit {price_unit} differs >10% from "
                        f"receipt's stated rate {unit_price} — possible OCR error",
                    )

            return [
                ParsedItem(
                    raw_name=clean_name,
                    total_price=total_price,
                    weight=weight,
                    price_unit=price_unit,
                    weight_from_name=False,  # weight is a till measurement (decimal kg from receipt line)
                )
            ]
        else:
            # Pattern 1: qty_or_weight is an integer count.
            try:
                quantity = int(qty_or_weight_str)
            except ValueError:
                self.log_parse_warning(
                    qty_match.group(0),
                    f"expected integer quantity, got '{qty_or_weight_str}'",
                )
                return None

            # Extract weight from the product name (e.g. "70G" in "CARCACA PORTUGUESA 70G").
            weight = self.extract_weight_from_name(name_raw)

            # DESIGN DECISION: preserve the weight token in raw_name.
            # Different package sizes of the same product (e.g. "ARROZ 500G" vs
            # "ARROZ 1KG") are now treated as distinct rows in the products table,
            # using (raw_name, store) as the unique key.
            # See CONTEXT.md §raw_name policy for full rationale.
            #
            # TO SWITCH BACK (strip weight token from raw_name):
            #   Replace the two lines below with:
            #       clean_name = self._strip_weight_from_name(name_raw)
            #       clean_name = self.clean_product_name(clean_name)
            clean_name = self.clean_product_name(name_raw)

            # price_unit = unit_price / weight  (€ per kg).
            # Only computable when a weight was found; otherwise leave None.
            # unit_price = total_price per individual unit, so this is equivalent
            # to total_price / weight — consistent with all other patterns.
            price_unit: Optional[float] = None
            if weight:
                price_unit = self.compute_price_unit(unit_price, weight)

            return [
                ParsedItem(
                    raw_name=clean_name,
                    total_price=unit_price,   # one unit costs unit_price
                    weight=weight,
                    price_unit=price_unit,
                    weight_from_name=weight is not None,  # weight extracted from product name token (e.g. '70G')
                )
                for _ in range(quantity)
            ]

    def _parse_single_line_item(self, name_raw: str) -> Optional[list[ParsedItem]]:
        """
        Build ParsedItem(s) from an item that has NO separate qty/price line.

        Two sub-cases:
          Pattern 3 — NxWG embedded in name:
              "IOG LIQ 00% CNT MOR 4X160G    1,39"
              → the name contains a NxWG token and a trailing price.
              → emit 4 rows, each with total_price = 1.39 / 4, weight = 0.16.

          Single-unit item — no NxWG, trailing price:
              "QJ FLAMENGO CONTINENTE FATIAS E    3,99"
              → emit 1 row with total_price = 3.99, no weight.

        PRICE EXTRACTION:
            For both sub-cases the total price is the last whitespace-separated
            token on the line, matching a Portuguese decimal number.
            If no trailing price token is found the item is skipped with a
            warning — we cannot create a ParsedItem without a price.

        Args:
            name_raw: Product name string (and possibly trailing price) after
                      VAT prefix has been stripped.

        Returns:
            List of ParsedItem objects, or None if the line cannot be parsed.
        """
        # The last token on the line should be the price (e.g. "1,39").
        # Split on whitespace and try to parse the rightmost token as a price.
        tokens = name_raw.split()
        if not tokens:
            return None

        total_price = self.normalise_price(tokens[-1])
        if total_price is None:
            # No parseable price at the end of the line.
            self.log_parse_warning(name_raw, "no trailing price found on single-line item")
            return None

        # Everything except the last token is the product name (possibly with NxWG).
        name_part = " ".join(tokens[:-1])

        # Check for NxWG token in the name part (Pattern 3).
        nxwg_match = self._RE_NxWG_IN_NAME.search(name_part)
        if nxwg_match:
            quantity = int(nxwg_match.group(1))
            weight = self.normalise_weight(nxwg_match.group(2) + nxwg_match.group(3))

            # Strip the NxWG multiplier (e.g. "3*"), preserving the per-unit
            # weight token (e.g. "90G") in raw_name.
            # Rationale: the quantity (N) is encoded in the N emitted ParsedItems;
            # the weight token distinguishes different package sizes as distinct SKUs.
            # See CONTEXT.md §raw_name policy for full rationale.
            #
            # ╔══════════════════════════════════════════════════════════════════╗
            # ║  ⚠  DORMANT ALTERNATIVE — preserve full NxWG token in raw_name  ║
            # ║  (original 2026-05 design; rolled back 2026-05-19)             ║
            # ║  Decision may be revisited. To re-activate:                   ║
            # ║    Replace the three lines below with:                        ║
            # ║        clean_name = self.clean_product_name(name_part)        ║
            # ╚══════════════════════════════════════════════════════════════════╝
            nxwg_weight_only = self._RE_NxWG_IN_NAME.sub(
                lambda m: m.group(2) + m.group(3), name_part
            )
            clean_name = self.clean_product_name(nxwg_weight_only)

            per_unit_price = self.round_half_up(total_price / quantity, decimals=4)

            # price_unit = per_unit_price / weight  (€ per kg), if weight known.
            price_unit: Optional[float] = None
            if weight:
                price_unit = self.compute_price_unit(per_unit_price, weight)

            return [
                ParsedItem(
                    raw_name=clean_name,
                    total_price=per_unit_price,
                    weight=weight,
                    price_unit=price_unit,
                    weight_from_name=weight is not None,  # weight from NxWG token in product name
                )
                for _ in range(quantity)
            ]

        # No NxWG → single-unit item.
        weight = self.extract_weight_from_name(name_part)

        # DESIGN DECISION: preserve the weight token in raw_name.
        # See the NxWG block above and CONTEXT.md §raw_name policy for full rationale.
        #
        # TO SWITCH BACK (strip weight token from raw_name):
        #   Replace the two lines below with:
        #       name_stripped = self._strip_weight_from_name(name_part)
        #       clean_name    = self.clean_product_name(name_stripped)
        clean_name = self.clean_product_name(name_part)

        price_unit: Optional[float] = None
        if weight:
            price_unit = self.compute_price_unit(total_price, weight)

        return [
            ParsedItem(
                raw_name=clean_name,
                total_price=total_price,
                weight=weight,
                price_unit=price_unit,
                weight_from_name=weight is not None,  # weight extracted from standalone token in product name
            )
        ]

    def _strip_weight_from_name(self, name: str) -> str:
        """
        Remove a standalone weight token (e.g. "400G", "800 GR", "1KG") from
        a product name string.

        ╔════════════════════════════════════════════════════════════════════╗
        ║  ⚠  DORMANT — NOT CALLED IN THE ACTIVE PARSING PIPELINE  ⚠       ║
        ║                                                                    ║
        ║  This is a Continente-specific OVERRIDE of BaseParser's method    ║
        ║  of the same name. It uses the class-level _RE_WEIGHT_IN_NAME     ║
        ║  regex (also dormant) instead of a locally compiled one.          ║
        ║                                                                    ║
        ║  As of the 2026-05 raw_name refactor, weight tokens are           ║
        ║  PRESERVED in raw_name. See BaseParser._strip_weight_from_name()  ║
        ║  for the full dormancy rationale, re-activation instructions,     ║
        ║  and planned removal notice.                                       ║
        ╚════════════════════════════════════════════════════════════════════╝

        Args:
            name: Product name string potentially containing a weight token.

        Returns:
            Name string with the weight token removed and excess whitespace
            collapsed. Returns the original string unchanged if no weight
            token is found.

        Examples:
            "CARCACA PORTUGUESA 70G"        → "CARCACA PORTUGUESA"
            "SOPA DE AGRIAO 800 GR CZ CNT"  → "SOPA DE AGRIAO CZ CNT"
            "MANGA"                         → "MANGA"
        """
        # Remove the weight token (number + optional space + unit).
        # Uses _RE_WEIGHT_IN_NAME (also dormant — see class-level comment).
        cleaned = self._RE_WEIGHT_IN_NAME.sub("", name)
        # Collapse any double spaces created by the removal.
        return " ".join(cleaned.split())

    def is_section_header(self, line: str) -> bool:
        """
        Override BaseParser.is_section_header with Continente-specific rules.

        Calls the base implementation first (empty lines, separator lines),
        then adds Continente-specific skip rules.

        Args:
            line: A single line from the OCR output.

        Returns:
            True if the line should be skipped at the whole-receipt level.
        """
        if super().is_section_header(line):
            return True

        upper = line.strip().upper()

        # Receipt header / footer keywords that are never products.
        header_keywords = (
            "CONTINENTE",
            "MODELO CONTINENTE",
            "MCH ",
            "NIF:",
            "REGISTADA",
            "FATURA SIMPLIFICADA",
            "NRO:FS",
            "TOTAL A PAGAR",
            "CARTAO",
            "MULTIBANCO",
            "NUMERARIO",
            "TOTAL DE DESCONTOS",
            "ZIVA",
            "IVA DESCRICAO",
            "VALOR",
            "TOTAL LIQ",
        )
        return any(upper.startswith(kw) for kw in header_keywords)