"""
tests/test_deskew_integration.py
---------------------------------
Integration tests for the receipt deskewing module using real receipt images
and the live Google Cloud Vision API.

─── WHEN THESE TESTS RUN ─────────────────────────────────────────────────────

These tests are SKIPPED by default because they:
  - Require the GOOGLE_APPLICATION_CREDENTIALS environment variable to be set.
  - Require specific receipt image files to exist in data/receipts/.
  - Make real Vision API calls (slow, consume quota, non-deterministic).

Run them explicitly with:
    pytest tests/test_deskew_integration.py -v -m integration

Or include them in a full integration suite run:
    pytest -m integration -v

They are safe for offline CI as long as the integration mark is excluded:
    pytest -m "not integration"

─── WHAT IS TESTED ───────────────────────────────────────────────────────────

For the pingo-doce-receipt-example.jpg receipt (the primary test image from
sandbox-ocr-improvement.ipynb):

  1. DeskewResult sanity check:
       - corners_found=True (the receipt silhouette is detectable)
       - measured_tilt is a plausible value (not 0° from a failure path)

  2. OCR quality comparison (deskewed vs original):
       - The original image bytes are sent to the Vision API directly.
       - The deskewed bytes (from deskew_image()) are sent to the API separately.
       - Both outputs are scored against the known-good reference text using
         the score_reconstruction() metric from the sandbox experiments.
       - ASSERTION: deskewed_score >= original_score (deskewing must not hurt).

─── WHY TWO SEPARATE API CALLS ───────────────────────────────────────────────

The production pipeline (extract_text_from_image) always deskews before
calling the Vision API.  To isolate the deskewing contribution, we bypass
the pipeline and call the API directly on both image variants.  This is
intentional: we are testing the deskewing module's value-add, not the
full pipeline.

─── SCORING METRIC ───────────────────────────────────────────────────────────

score_reconstruction() returns the SequenceMatcher similarity ratio between
the normalised expected output lines and the normalised actual lines.
It mirrors the function used in sandbox-ocr-improvement.ipynb Cell 5, so the
assertion threshold is grounded in the same experiment that validated the
deskewing algorithm.

The assertion uses >= (not >) because deskewing may produce identical OCR
output for a nearly-straight receipt — a score delta of 0.0 is acceptable.
The goal is "do no harm", not "always improve".
"""

import os
from difflib import SequenceMatcher
from pathlib import Path

import pytest

from google.cloud import vision
from google.api_core.exceptions import GoogleAPIError

from config.deskew_settings import deskew_settings
from ocr.deskew import deskew_image, DeskewResult
from ocr.layout import reconstruct_lines_from_annotation


# ─────────────────────────────────────────────────────────────────────────────
# MARKS AND SKIP LOGIC
#
# pytestmark applies @pytest.mark.integration to every test in this module.
# The autouse fixture _require_credentials skips each test individually if
# the environment variable is absent, producing a clear skip message rather
# than an obscure authentication error.
# ─────────────────────────────────────────────────────────────────────────────

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _require_credentials() -> None:
    """
    Skip any test in this module if GOOGLE_APPLICATION_CREDENTIALS is not set.

    WHY autouse=True:
        Every test here makes Vision API calls.  Checking the environment once
        per test (rather than once for the module) produces individual skip
        entries in pytest output, making it clear exactly which tests were
        skipped and why — useful when running a mixed suite that includes both
        integration and unit tests.
    """
    if not os.environ.get("GOOGLE_APPLICATION_CREDENTIALS"):
        pytest.skip(
            "GOOGLE_APPLICATION_CREDENTIALS is not set — "
            "integration tests require a valid Vision API service account key."
        )


# ─────────────────────────────────────────────────────────────────────────────
# RECEIPT IMAGE FIXTURES
#
# Each fixture locates a specific receipt image file.  If the file is absent
# (e.g. in a fresh checkout without the data/ assets), the test that depends
# on it is skipped with a descriptive message.
#
# Image paths match the paths used in sandbox-ocr-improvement.ipynb Cell 2,
# so these integration tests reproduce the same experiment that validated the
# algorithm.
# ─────────────────────────────────────────────────────────────────────────────

_RECEIPTS_DIR = Path(__file__).resolve().parent.parent / "data" / "receipts"


def _receipt_path(filename: str) -> Path:
    """Return an absolute path to a receipt image, skipping if absent."""
    path = _RECEIPTS_DIR / filename
    if not path.exists():
        pytest.skip(
            f"Receipt image not found: {path}.  "
            f"Place the image in data/receipts/ and re-run the integration tests."
        )
    return path


@pytest.fixture(scope="module")
def pingo_doce_1_path() -> Path:
    """Path to the primary Pingo Doce test receipt from the sandbox experiments."""
    return _receipt_path("pingo-doce-receipt-example.jpg")


@pytest.fixture(scope="module")
def continente_1_path() -> Path:
    """Path to the primary Continente test receipt from the sandbox experiments."""
    return _receipt_path("continente-receipt-example.jpg")


# ─────────────────────────────────────────────────────────────────────────────
# SCORING HELPERS
#
# These are the same functions defined in sandbox-ocr-improvement.ipynb Cell 5,
# reproduced here so the integration tests use the same quality metric as the
# experiments that validated the deskewing algorithm.
# ─────────────────────────────────────────────────────────────────────────────

# Lines matching these exact strings are stripped before comparison —
# they are placeholder markers in the reference expected outputs, not real
# receipt content.
_SKIP_MARKERS = frozenset({"{HEADER}", "{FOOTER}"})


def _normalize_lines(text: str | None) -> list[str]:
    """
    Strip placeholder markers and blank lines; trim whitespace from each line.

    This normalisation mirrors normalize_lines() from the sandbox notebook,
    ensuring that score comparisons between tests and the notebook are
    directly comparable.
    """
    return [
        line.strip()
        for line in (text or "").strip().splitlines()
        if line.strip() and line.strip() not in _SKIP_MARKERS
    ]


def _score_reconstruction(actual: str | None, expected: str) -> float:
    """
    Compute the SequenceMatcher similarity ratio between the normalised
    expected and actual OCR lines (0.0 = nothing in common, 1.0 = identical).

    Uses the list-of-lines form of SequenceMatcher so that a single wrong line
    contributes a bounded penalty rather than cascading character-level mismatches
    through the whole receipt.  This matches score_reconstruction() from the
    sandbox notebook (the sequence_similarity metric specifically).
    """
    a_lines = _normalize_lines(actual)
    e_lines = _normalize_lines(expected)
    if not e_lines:
        return 0.0
    return SequenceMatcher(None, e_lines, a_lines).ratio()


def _vision_ocr(image_bytes: bytes) -> str | None:
    """
    Send raw image bytes to the Google Cloud Vision API and return the
    coordinate-reconstructed text.

    WHY THIS BYPASSES extract_text_from_image():
        extract_text_from_image() now always deskews before calling the API.
        To compare deskewed vs original OCR quality, we need to send both
        variants directly to the API without going through the pipeline.
        This function is the minimal wrapper needed for that direct call.

    Returns the coordinate-reconstructed text string, or None if Vision
    returned no geometry data (falls back to raw full_text_annotation.text).
    """
    client = vision.ImageAnnotatorClient()
    image = vision.Image(content=image_bytes)
    response = client.document_text_detection(image=image)

    if response.error.message:
        raise RuntimeError(
            f"Vision API returned an error: {response.error.message}"
        )

    reconstructed = reconstruct_lines_from_annotation(response.full_text_annotation)
    if reconstructed is not None:
        return reconstructed

    # Fall back to Vision's auto-merged text if no geometry is available.
    return response.full_text_annotation.text or None


# ─────────────────────────────────────────────────────────────────────────────
# KNOWN-GOOD REFERENCE OUTPUTS
#
# Copied verbatim from sandbox-ocr-improvement.ipynb Cell 3.  These are the
# texts that the parsers expect to receive — they define "correct" OCR output
# for each receipt.  The {HEADER} and {FOOTER} placeholders are stripped by
# _normalize_lines() before scoring.
# ─────────────────────────────────────────────────────────────────────────────

_EXPECTED_PINGO_DOCE_1 = """
{HEADER}
Artigos
MERCEARIA + PET FOOD
E MOUSSE CHOC.PD 150G 1.29
E TABLETE NESTLE 270G 6,99
Poupança Imediata ( 1.50 )
E CAPS BUONDI DESC.10U 4,69
Poupança Imediata ( 1,50 )
TALHO
C FRANGO PEITO ATP PD 0,746 X 6,59 4,92
PADARIA / PASTELARIA
E SORTIDO HUNGARO 250G 2,49
C PÃO FORMA ESCURO RIO 1,79
C PÃO 8 CEREAIS 400 G 1,29
FRUTAS E VEGETAIS
C MANDARIN TANG 750 1,99
Poupança Imediata ( 0,20 )
C MANGA MATURADA 1,005 X 2,99 3,00
C BANANA IMPORTADA 0,490 X 1,29 0,63
CONGELADOS
C MED PESC CAB IGL0500 10,69
Poupança Imediata ( 2,70 )
C MIST VEG SALT PD400G 1,29
PRODUTOS LACTEOS
C IG 000 % MAR CU4X170G 1,59
C. IG 00 % MO & B 4X170GPD 1,39
C IG LQ MA ME / L PD170G 0,37
C NATAS CULIN LIGHT PD 0,84
E CR CULI SOJA PD200ML 0,99
OVOS
C OVO M / L AR LIV PD 6U 3 X 2,09 6,27
DETERG . E PROD . LIMPEZA
E SACO DE PAPEL O MEU 2 X 0,15 0,30
BAZAR
E PILHAS BOTAO LITIO C 1,99
Resumo
{FOOTER}
"""

_EXPECTED_CONTINENTE_1 = """
{HEADER}
IVA DESCRICAO VALOR
Mercearia Doce:
<C> BOL CNT CRACCKERS C/SAL 500G 1,69
(C) TORTIT MILHO S/SAL SALUTEM 130G 0,93
POUPANCA 0,46
(C) MINI TORTITAS RECEITA MED. BICE 1,99
Laticinios/Beb. Veg.:
(A) IOG LIQ 00% CNT MOR 4X160G 1,39
Charcutaria&Queijos:
(A) QJ FLAMENGO CONTINENTE FATIAS E 3,99
Frutas e Legumes:
(A) MANGA 2,21
DESCONTO DIRETO 0,45
(A) CLEMENTINA
1,015 X 2,49 2,53
(A) UVA ROS/PR S/GR SWEET VALE ROSA 3,29
Padaria:
(A) CARCACA PORTUGUESA 70G
5 X 0,20 1,00
(A) PAO ESCURO RIO MAIOR SEMENTES
2 X 1,99 3,98
(C) SORTIDO HUNGARO 250G ( 2,29
Take Away:
(B) PERNA FRANGO ASSADA KG 3,23
(B) ARROZ ARABE 1KG 9,99
(B) SOPA DE AGRIAO 800 GR CZ CNT 2,69

TOTAL A PAGAR 41,20
Cartao Credito 41,20
{FOOTER}
"""


# ─────────────────────────────────────────────────────────────────────────────
# TESTS
# ─────────────────────────────────────────────────────────────────────────────


class TestDeskewResultOnRealReceipts:
    """
    Smoke tests for DeskewResult fields on real receipt photographs.

    These tests do NOT call the Vision API — they only run deskew_image() on
    the real receipt bytes.  They verify that the deskewing module produces
    plausible output for real photographs before the more expensive
    OCR-quality comparison tests run.
    """

    def test_pingo_doce_1_corners_found(self, pingo_doce_1_path: Path):
        """
        The Pingo Doce receipt is a well-lit photograph with clear contrast
        between the white paper and the background.  Corner detection must
        succeed (corners_found=True).

        If this test fails, the morphological or contour parameters may need
        recalibration for this specific receipt's lighting conditions.
        """
        image_bytes = pingo_doce_1_path.read_bytes()
        result = deskew_image(
            image_bytes, deskew_settings, source_label=pingo_doce_1_path.name
        )

        assert result.corners_found, (
            f"Corner detection failed on {pingo_doce_1_path.name}.  "
            f"DeskewResult: {result}"
        )

    def test_pingo_doce_1_measured_tilt_is_plausible(self, pingo_doce_1_path: Path):
        """
        For a hand-held receipt photograph, measured tilt is typically in the
        range [−10°, +10°].  A value outside this range indicates a corner
        ordering error or a dramatically misaligned photograph.

        WHY ±10° THRESHOLD:
            The sandbox experiment produced tilts in the range ±4° for all
            six test receipts.  ±10° provides a generous tolerance for edge
            cases while still catching completely wrong measurements like ±45°
            (which would indicate TL/TR confusion).
        """
        image_bytes = pingo_doce_1_path.read_bytes()
        result = deskew_image(
            image_bytes, deskew_settings, source_label=pingo_doce_1_path.name
        )

        assert result.corners_found
        assert abs(result.measured_tilt) <= 10.0, (
            f"measured_tilt={result.measured_tilt:+.3f}° is outside the plausible "
            f"range [−10°, +10°].  This likely indicates a corner detection error."
        )

    def test_continente_1_corners_found(self, continente_1_path: Path):
        """
        Same smoke test as test_pingo_doce_1_corners_found for the Continente
        receipt, confirming corner detection works across store formats.
        """
        image_bytes = continente_1_path.read_bytes()
        result = deskew_image(
            image_bytes, deskew_settings, source_label=continente_1_path.name
        )

        assert result.corners_found, (
            f"Corner detection failed on {continente_1_path.name}.  "
            f"DeskewResult: {result}"
        )


class TestDeskewOCRQuality:
    """
    OCR quality comparison: deskewed image must not produce worse OCR output
    than the original image for the same receipt.

    Each test makes TWO Vision API calls:
      1. Original image bytes → original_text
      2. Deskewed image bytes → deskewed_text
    Both are scored against the known-good reference text.
    The assertion is: deskewed_score >= original_score.

    WHY ASSERT >= AND NOT >:
        A nearly-straight receipt may produce identical OCR output before and
        after deskewing (score delta = 0.0).  The goal of deskewing is to fix
        tilted receipts, not to improve already-straight ones.  "Do no harm"
        is the correct design contract.
    """

    def test_pingo_doce_1_deskewed_score_not_worse_than_original(
        self, pingo_doce_1_path: Path
    ):
        """
        Primary validation test: deskewing the pingo_doce_1 receipt must not
        reduce OCR quality compared to sending the original bytes to the API.

        This receipt was the primary test image in the sandbox experiments and
        showed measurable improvement from deskewing.  It is the minimum
        acceptable bar for the integration test suite.

        KNOWN LIMITATION:
            Vision API output is non-deterministic across calls (different runs
            can produce slightly different whitespace or hyphenation).  On
            very rare occasions this may cause the test to fail spuriously even
            when deskewing genuinely helps.  If this test fails repeatedly,
            re-run it; a single failure is likely noise.
        """
        image_bytes = pingo_doce_1_path.read_bytes()

        # Deskew using the production settings singleton.
        deskew_result = deskew_image(
            image_bytes, deskew_settings, source_label=pingo_doce_1_path.name
        )

        # Send both variants to the Vision API.  Two calls are necessary to
        # compare the contributions of the two image variants independently.
        original_text = _vision_ocr(image_bytes)
        deskewed_text = _vision_ocr(deskew_result.image_bytes)

        original_score = _score_reconstruction(original_text, _EXPECTED_PINGO_DOCE_1)
        deskewed_score = _score_reconstruction(deskewed_text, _EXPECTED_PINGO_DOCE_1)

        assert deskewed_score >= original_score, (
            f"Deskewed OCR quality ({deskewed_score:.4f}) is worse than original "
            f"({original_score:.4f}) for {pingo_doce_1_path.name}.  "
            f"Tilt correction applied: {deskew_result.cv2_angle_applied:+.3f}°  "
            f"(measured={deskew_result.measured_tilt:+.3f}°, "
            f"target={deskew_result.target_tilt:+.3f}°)."
        )

    def test_continente_1_deskewed_score_not_worse_than_original(
        self, continente_1_path: Path
    ):
        """
        Same OCR quality assertion for the Continente receipt.

        This confirms that the improvement seen for pingo_doce_1 in the sandbox
        generalises across store formats and is not an artefact of one
        particular receipt's geometry.
        """
        image_bytes = continente_1_path.read_bytes()

        deskew_result = deskew_image(
            image_bytes, deskew_settings, source_label=continente_1_path.name
        )

        original_text = _vision_ocr(image_bytes)
        deskewed_text = _vision_ocr(deskew_result.image_bytes)

        original_score = _score_reconstruction(original_text, _EXPECTED_CONTINENTE_1)
        deskewed_score = _score_reconstruction(deskewed_text, _EXPECTED_CONTINENTE_1)

        assert deskewed_score >= original_score, (
            f"Deskewed OCR quality ({deskewed_score:.4f}) is worse than original "
            f"({original_score:.4f}) for {continente_1_path.name}.  "
            f"cv2_angle_applied={deskew_result.cv2_angle_applied:+.3f}°."
        )
