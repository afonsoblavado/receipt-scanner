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
from datetime import datetime
from typing import Optional

from parsers.base_parser import BaseParser
from models.schemas import ParsedItem

logger = logging.getLogger(__name__)


class ContinenteParser(BaseParser):
    """
    Parses OCR text from a Continente supermarket receipt.

    Inherits shared utilities (price normalisation, weight extraction,
    name cleaning, round_half_up, compute_price_unit) and shared regex
    primitives (_RE_PRICE_ONLY, _RE_QTY_LINE_SHORT) from BaseParser.
    Only store-specific logic lives here.
    """

    store = "continente"

    # ------------------------------------------------------------------
    # Regex constants — compiled once at class level for performance.
    # Using named groups so match access reads like documentation.
    #
    # _RE_PRICE_ONLY and _RE_QTY_LINE_SHORT are inherited from BaseParser
    # (identical in all store parsers; centralised there to prevent silent
    # divergence).  All other constants below are Continente-specific.
    # ------------------------------------------------------------------

    # Matches the VAT prefix that Continente prepends to every item line.
    # Both round-bracket "(A)" and angle-bracket "<C>" forms appear in OCR.
    #   WHY a regex instead of startswith: the bracket type varies, so a single
    #   pattern handles all variants in one shot.
    _RE_VAT_PREFIX = re.compile(r"^[\(<]\s*[A-Z]\s*[\)>]\s*")

    # Matches the full (3-field) quantity/price line that follows item names:
    #   "5 X 0,20 1,00"      ← integer count × unit price × total
    #   "1,015 X 2,49 2,53"  ← decimal weight-kg × price/kg × total
    # Named groups:
    #   qty_or_weight : the number before X (comma → weight in kg; no comma → count)
    #   unit_price    : price per unit or price per kg
    #   total_price   : total charged for this line
    #
    # Anchored to start (^) because Continente always places the qty/price block
    # on its own line — never inline with the item name.  PingoDoce must use
    # .search() for inline detection and therefore cannot anchor to start; its
    # _RE_QTY_LINE_FULL remains store-specific.
    #
    # Short (2-field) form — "5 X 0,20" with total on the next line — is identical
    # in both parsers and is inherited from BaseParser as _RE_QTY_LINE_SHORT.
    _RE_QTY_LINE_FULL = re.compile(
        r"^(?P<qty_or_weight>[\d,\.]+)\s+[Xx]\s+(?P<unit_price>[\d,\.]+)\s+(?P<total_price>[\d,\.]+)$"
    )

    # _RE_PRICE_ONLY is inherited from BaseParser — see base_parser.py for the
    # pattern and rationale.  It was identical in both store parsers and is
    # centralised there to prevent silent divergence.
    #
    # _RE_WEIGHT_IN_NAME (⚠ DORMANT) has been removed.  It was only referenced
    # by the dormant _strip_weight_from_name() override, which has also been
    # removed.  BaseParser._strip_weight_from_name() (also dormant) is sufficient
    # if weight stripping is ever re-activated.  See base_parser.py for
    # re-activation instructions.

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

    # Lines to skip unconditionally inside the items section.
    # Note: DESCONTO DIRETO and POUPANCA are no longer skipped here; both are
    # consumed as discount look-aheads immediately after the item that precedes
    # them.  See _peek_discount_line() and parse_items() for handling logic.
    # Currently no unconditional skip patterns remain — the regex is kept as a
    # no-op placeholder so callers of _should_skip_line() need no change.
    _RE_SKIP_LINE = re.compile(
        r"^$",  # matches only a blank line; real blank filtering is done inline
        re.IGNORECASE,
    )

    # Matches a DESCONTO DIRETO line, optionally capturing the discount amount
    # on the same line.
    # Layouts observed on Continente receipts:
    #   Same-line:  "DESCONTO DIRETO 0,45"
    #   Two-line:   "DESCONTO DIRETO"
    #               "0,45"
    # The amount group is optional so the pattern matches both layouts in one pass.
    _RE_DESCONTO_DIRETO = re.compile(
        r"^DESCONTO\s+DIRETO(?:\s+(?P<amount>[\d,\.]+))?",
        re.IGNORECASE,
    )

    # Matches a POUPANCA line, optionally capturing the discount amount on the
    # same line.  Same two-layout strategy as DESCONTO DIRETO:
    #   Same-line:  "POUPANCA 2,50"
    #   Two-line:   "POUPANCA"
    #               "2,50"
    # POUPANCA appears as a standalone promotional savings label on Continente
    # receipts and, like DESCONTO DIRETO, reflects a price already deducted
    # from the item total (gross_up=True semantics).
    _RE_POUPANCA = re.compile(
        r"^POUPAN[CÇ]A(?:\s+(?P<amount>[\d,\.]+))?",
        re.IGNORECASE,
    )

    # Matches a "Desconto/Poupanca" discount line from Continente online invoices.
    #
    # Online invoices produce:  "Desconto/Poupanca 0,20"
    # Unlike the physical receipt patterns above, the amount is ALWAYS on the
    # same line — no two-line format has been observed.  The amount group is
    # therefore required rather than optional.
    #
    # [çc] handles both the actual Unicode cedilla (U+00E7) and plain ASCII "c"
    # in case the PDF generator or pdfplumber normalises the character during
    # extraction.
    _RE_DESCONTO_POUPANCA_INVOICE = re.compile(
        r"^Desconto/Poupan[çc]a\s+(?P<amount>[\d,\.]+)",
        re.IGNORECASE,
    )

    # ------------------------------------------------------------------
    # Public interface (required by BaseParser ABC)
    # ------------------------------------------------------------------

    def parse_datetime(self) -> datetime:
        """
        Extract the purchase datetime from the Continente receipt text.

        The datetime appears on the invoice number line in the header:
            "Nro:FS AAI303/101892 26/03/2026 19:39"
            "Nro:FR AAB897/110208 10/05/2026 18:49"  (online Fatura Recibo)
        Both POS receipts and online Fatura Recibo invoices use DD/MM/YYYY HH:MM.

        Delegates to BaseParser._parse_datetime_from_lines() which handles
        all known format variants (DD/MM/YYYY, YYYY-MM-DD, with/without time).

        Returns:
            A datetime object at minute precision (seconds = 0).

        Raises:
            ValueError: If no datetime pattern is found anywhere in the text.
        """
        result = self._parse_datetime_from_lines()
        if result is None:
            raise ValueError(
                f"[{self.store}] No datetime found in receipt text. "
                "Expected a DD/MM/YYYY HH:MM pattern on the 'Nro:FS ...' invoice line."
            )
        return result

    def parse_total(self) -> Optional[float]:
        """
        Extract the grand total from the 'TOTAL A PAGAR' line.

        Continente receipts appear in two OCR layouts:
            Single-line : "TOTAL A PAGAR   71,15"
            Two-line    : "TOTAL A PAGAR"
                          "71,15"

        Strategy: find the first line that starts with "TOTAL A PAGAR"
        (case-insensitive).  Try the last token on that line first (single-
        line layout).  If it is not a parseable price, try the first token
        of the next line (two-line layout).

        Returns:
            Grand total in euros as a float, or None if neither token
            yields a parseable price.
        """
        for i, line in enumerate(self.lines):
            if line.strip().upper().startswith("TOTAL A PAGAR"):
                tokens = line.split()
                # WHY TWO-LINE FALLBACK:
                #   Some Continente receipts keep the price on the same line
                #   ("TOTAL A PAGAR  71,15"), while others — confirmed in OCR
                #   output — emit the label and the price on consecutive lines:
                #       "TOTAL A PAGAR"
                #       "71,15"
                #   We try the same-line token first, then fall back to the
                #   very next line so both layouts are handled without branching
                #   by receipt variant.
                price = self.normalise_price(tokens[-1]) if tokens else None
                if price is not None:
                    return price
                # Same-line price not found — try the next line.
                if i + 1 < len(self.lines):
                    next_tokens = self.lines[i + 1].split()
                    if next_tokens:
                        price = self.normalise_price(next_tokens[0])
                        if price is not None:
                            return price
        return None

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
                advance = 2  # name line + qty/price line
            elif qty_match_short and self._RE_PRICE_ONLY.match(after_next):
                # Short 2-field qty line: "5 X 0,20" with total on the line after.
                parsed = self._parse_with_qty_line(name_raw, qty_match_short, total_override=after_next)
                advance = 3  # name line + qty/price line + total line
            elif self._RE_PRICE_ONLY.match(next_line):
                # Single-unit item: price is on the very next line as a standalone number.
                combined = name_raw + " " + next_line
                parsed = self._parse_single_line_item(combined)
                advance = 2  # name line + price line
            else:
                # Pattern 3 (NxWG in name with inline price) or truly unparseable.
                parsed = self._parse_single_line_item(name_raw)
                advance = 1  # name line only

            if parsed:
                # Check whether the first unconsumed line after this item is a
                # DESCONTO DIRETO discount line. If so, distribute the discount
                # evenly across all emitted rows and consume the discount line(s).
                discount, d_adv = self._peek_discount_line(section_lines, i + advance)
                if discount is not None:
                    parsed = self._distribute_discount(parsed, discount, gross_up=True)
                    advance += d_adv
                items.extend(parsed)

            i += advance

        return items

    # ------------------------------------------------------------------
    # Private helpers — Continente-specific
    # ------------------------------------------------------------------

    def _peek_discount_line(
        self, section_lines: list[str], idx: int
    ) -> tuple[Optional[float], int]:
        """
        Check whether section_lines[idx] is a Continente discount line
        (DESCONTO DIRETO or POUPANCA) and extract the discount amount.

        Both discount types use identical OCR layouts:
            Same-line : "DESCONTO DIRETO 0,45"  /  "POUPANCA 2,50"
            Two-line  : "DESCONTO DIRETO"        /  "POUPANCA"
                        "0,45"                       "2,50"

        Strategy: try DESCONTO DIRETO first, then POUPANCA.  For whichever
        header matches, attempt the optional inline amount group first, then
        fall back to the very next line as a standalone price.  If neither
        yields a parseable amount the header line is consumed (advance=1) to
        prevent the main loop from stalling, and a warning is logged.

        NOTE on gross_up:
            Both discount types on Continente reflect a price already deducted
            from the printed item total.  Callers must pass gross_up=True to
            _distribute_discount() so the original shelf price is restored.

        Args:
            section_lines: The full list of lines in the items section.
            idx:           Index of the first unconsumed line after the item.

        Returns:
            (amount, lines_consumed) where:
                amount         is the discount in euros (positive float), or None
                               if this is not a discount line or no amount could
                               be parsed.
                lines_consumed is 0 (not a discount line), 1 (same-line amount
                               or header consumed without amount), or 2 (two-line
                               amount).
        """
        if idx >= len(section_lines):
            return None, 0

        line = section_lines[idx].strip()

        # Online invoice format: "Desconto/Poupanca 0,20" (amount always on same line).
        # Checked first because invoice text never contains the bare "POUPANCA" /
        # "DESCONTO DIRETO" labels, so falling through to the physical-receipt check
        # would always be a no-op for invoice input.
        m = self._RE_DESCONTO_POUPANCA_INVOICE.match(line)
        if m:
            amount = self.normalise_price(m.group("amount"))
            if amount is not None:
                return amount, 1
            self.log_parse_warning(
                line, "Desconto/Poupanca line found but amount could not be parsed"
            )
            return None, 1

        # Physical receipt formats: "DESCONTO DIRETO 0,45" / "POUPANCA 2,50"
        # (may be two lines: label on one line, amount on the next)
        m = self._RE_DESCONTO_DIRETO.match(line) or self._RE_POUPANCA.match(line)
        if not m:
            return None, 0

        # Try same-line amount (optional group in the regex).
        amount_str = m.group("amount")
        if amount_str:
            amount = self.normalise_price(amount_str)
            if amount is not None:
                return amount, 1

        # Fall back to the next line as a standalone price.
        if idx + 1 < len(section_lines):
            next_line = section_lines[idx + 1].strip()
            if self._RE_PRICE_ONLY.match(next_line):
                amount = self.normalise_price(next_line)
                if amount is not None:
                    return amount, 2

        # Discount header found but no parseable amount — log and consume the
        # header line to prevent the main loop from stalling on it.
        self.log_parse_warning(
            line, "discount line found but no amount could be parsed"
        )
        return None, 1

    # Kept as an alias for any callers that may reference the old name.
    _peek_desconto_direto = _peek_discount_line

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
            item_warnings: list[str] = []
            price_unit: Optional[float] = None
            if weight:
                price_unit = self.compute_price_unit(total_price, weight)

                # Sanity-check: if the computed price_unit deviates more than 10%
                # from the receipt's stated rate, something is likely mis-parsed
                # (e.g. OCR read a weight or price incorrectly).
                # flag_item_warning() logs the concern AND returns the message so
                # it can be attached to the ParsedItem for display in the review table.
                if abs(price_unit - unit_price) / unit_price > 0.10:
                    item_warnings.append(self.flag_item_warning(
                        qty_match.group(0),
                        f"computed €/kg {price_unit:.2f} differs >10% from "
                        f"receipt's stated rate {unit_price:.2f} — possible OCR error",
                    ))

            return [
                ParsedItem(
                    raw_name=clean_name,
                    total_price=total_price,
                    weight=weight,
                    price_unit=price_unit,
                    weight_from_name=False,  # weight is a till measurement (decimal kg from receipt line)
                    warnings=item_warnings,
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