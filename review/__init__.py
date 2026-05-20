"""
review/
-------
Interactive review step for the receipt-scanner pipeline.

Exposes review_receipt() — the human-in-the-loop confirmation step that sits
between parse_receipt() and commit_receipt() in the pipeline.

WHY A SEPARATE PACKAGE:
    The review step is an optional, UI-facing layer. By isolating it in its
    own package, we keep the core pipeline (ocr → parsers → database) free
    of any UI dependency. In V2 (FastAPI), this package would be replaced or
    supplemented by a web-based equivalent without touching anything else.

Importing from this package:
    from review.reviewer import review_receipt
"""
