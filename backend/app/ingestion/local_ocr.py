"""Local OCR extraction via Tesseract (fra+eng) with page, zone and confidence provenance.

Supports scanned/image-only PDFs (rendered via pypdfium2) and raster images (JPG/PNG).
When Tesseract is not installed, reports unavailability honestly without faking results.
"""

from __future__ import annotations

import logging
import re
import shutil
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from io import BytesIO
from typing import Any, Literal, Protocol

import pypdfium2 as pdfium
import pytesseract
from PIL import Image

from app.contracts.enums import FactSource
from app.contracts.models import Document, Fact, Provenance
from app.core.preflight import CheckResult, register_check
from app.ingestion import fields as f
from app.ingestion.controls.suspicious import detect_suspicious, security_fact
from app.ingestion.mistral_client import OcrPage, mistral_key

logger = logging.getLogger(__name__)

MAX_OCR_PAGES = 20
PDF_RENDER_SCALE = 200.0 / 72.0
LOW_CONFIDENCE_THRESHOLD = 0.75

_INSTALL_HINT = (
    "Installer tesseract-ocr avec les langues fra+eng ou définir MISTRAL_API_KEY "
    "(voir backend/app/ingestion/README.md)."
)


class OcrUnavailableError(RuntimeError):
    """Raised when local OCR is requested but Tesseract is not installed."""


@dataclass(frozen=True)
class OcrStatus:
    tesseract_installed: bool
    tesseract_version: str | None
    tesseract_languages: list[str]
    fra_available: bool
    eng_available: bool
    mistral_configured: bool
    ocrmypdf_installed: bool
    active_engine: Literal["mistral", "tesseract", "none"]
    detail: str
    fix_hint: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "tesseract_installed": self.tesseract_installed,
            "tesseract_version": self.tesseract_version,
            "tesseract_languages": self.tesseract_languages,
            "fra_available": self.fra_available,
            "eng_available": self.eng_available,
            "mistral_configured": self.mistral_configured,
            "ocrmypdf_installed": self.ocrmypdf_installed,
            "active_engine": self.active_engine,
            "detail": self.detail,
            "fix_hint": self.fix_hint,
        }


def get_ocr_status() -> OcrStatus:
    mistral_configured = bool(mistral_key())
    tesseract_path = shutil.which("tesseract")
    ocrmypdf_installed = shutil.which("ocrmypdf") is not None
    tesseract_version: str | None = None
    languages: list[str] = []

    if tesseract_path is not None:
        try:
            tesseract_version = str(pytesseract.get_tesseract_version())
        except Exception:
            tesseract_version = None
        try:
            languages = sorted(str(lang) for lang in pytesseract.get_languages(config=""))
        except Exception:
            languages = []

    tesseract_installed = tesseract_path is not None
    fra_available = "fra" in languages
    eng_available = "eng" in languages

    if mistral_configured:
        active_engine: Literal["mistral", "tesseract", "none"] = "mistral"
        if tesseract_installed:
            detail = (
                f"OCR Mistral configuré (connexion non vérifiée) ; Tesseract local disponible "
                f"({', '.join(languages) or 'langues non listées'})."
            )
            fix_hint = (
                None
                if fra_available
                else "Pack langue fra manquant pour Tesseract (tesseract-ocr-fra)."
            )
        else:
            detail = "OCR Mistral configuré (connexion non vérifiée) ; Tesseract local absent."
            fix_hint = None
    elif tesseract_installed:
        active_engine = "tesseract"
        if fra_available and eng_available:
            detail = f"OCR local Tesseract actif ({tesseract_version or 'installé'}, fra+eng)."
            fix_hint = None
        else:
            missing_langs = [
                lang
                for lang, present in (("fra", fra_available), ("eng", eng_available))
                if not present
            ]
            detail = (
                f"OCR local Tesseract actif ({tesseract_version or 'installé'}), "
                f"langues manquantes : {', '.join(missing_langs)}."
            )
            fix_hint = (
                "Installer les packs Tesseract fra et eng (ex. apt install tesseract-ocr-fra)."
            )
    else:
        active_engine = "none"
        detail = (
            "OCR indisponible (ni Tesseract ni MISTRAL_API_KEY) : "
            "les factures scannées ou photos resteront en attente d'extraction."
        )
        fix_hint = _INSTALL_HINT

    return OcrStatus(
        tesseract_installed=tesseract_installed,
        tesseract_version=tesseract_version,
        tesseract_languages=languages,
        fra_available=fra_available,
        eng_available=eng_available,
        mistral_configured=mistral_configured,
        ocrmypdf_installed=ocrmypdf_installed,
        active_engine=active_engine,
        detail=detail,
        fix_hint=fix_hint,
    )


def check_ocr_preflight(**_kwargs: Any) -> CheckResult:
    """Preflight check reporting real OCR readiness (Tesseract fra+eng / Mistral)."""
    status = get_ocr_status()
    return CheckResult(
        name="ocr",
        ok=True,
        detail=status.detail,
        fix_hint=status.fix_hint,
    )


register_check("ocr", check_ocr_preflight)


@dataclass(frozen=True)
class OcrWord:
    text: str
    confidence: float
    left: int
    top: int
    width: int
    height: int
    char_start: int
    char_end: int


@dataclass(frozen=True)
class LocalOcrPage:
    index: int
    text: str
    width: int
    height: int
    words: list[OcrWord]


class OcrRunner(Protocol):
    def run(self, content: bytes, mime: str) -> list[LocalOcrPage]: ...


def _select_tesseract_lang(languages: list[str]) -> str | None:
    has_fra = "fra" in languages
    has_eng = "eng" in languages
    if has_fra and has_eng:
        return "fra+eng"
    if has_fra:
        return "fra"
    if has_eng:
        return "eng"
    return None


def _ocr_pil_image(image: Image.Image, page_index: int, lang: str | None) -> LocalOcrPage:
    rgb = image.convert("RGB")
    img_width, img_height = rgb.size
    kwargs: dict[str, Any] = {"output_type": pytesseract.Output.DICT}
    if lang:
        kwargs["lang"] = lang
    data: dict[str, list[Any]] = pytesseract.image_to_data(rgb, **kwargs)
    count = len(data.get("text", []))
    lines: dict[tuple[int, int, int], list[tuple[str, float, int, int, int, int]]] = defaultdict(
        list
    )
    for idx in range(count):
        raw_text = str(data["text"][idx] or "").strip()
        if not raw_text:
            continue
        raw_conf = data["conf"][idx]
        try:
            conf_float = float(raw_conf)
        except (TypeError, ValueError):
            conf_float = -1.0
        confidence = max(0.0, min(1.0, conf_float / 100.0)) if conf_float >= 0 else 0.5
        key = (
            int(data["block_num"][idx]),
            int(data["par_num"][idx]),
            int(data["line_num"][idx]),
        )
        lines[key].append(
            (
                raw_text,
                confidence,
                int(data["left"][idx]),
                int(data["top"][idx]),
                int(data["width"][idx]),
                int(data["height"][idx]),
            )
        )

    chunks: list[str] = []
    words: list[OcrWord] = []
    cursor = 0
    for line_idx, key in enumerate(sorted(lines)):
        if line_idx > 0:
            chunks.append("\n")
            cursor += 1
        for word_idx, (word_text, conf, left, top, width, height) in enumerate(lines[key]):
            if word_idx > 0:
                chunks.append(" ")
                cursor += 1
            start = cursor
            chunks.append(word_text)
            cursor += len(word_text)
            words.append(
                OcrWord(
                    text=word_text,
                    confidence=conf,
                    left=left,
                    top=top,
                    width=width,
                    height=height,
                    char_start=start,
                    char_end=cursor,
                )
            )
    return LocalOcrPage(
        index=page_index,
        text="".join(chunks),
        width=img_width,
        height=img_height,
        words=words,
    )


class TesseractOcrRunner:
    """Runs real local Tesseract OCR on images and scanned PDFs."""

    def __init__(self, lang: str | None = None) -> None:
        self._lang_override = lang

    def run(self, content: bytes, mime: str) -> list[LocalOcrPage]:
        status = get_ocr_status()
        if not status.tesseract_installed:
            raise OcrUnavailableError(
                "Tesseract OCR n'est pas installé sur cette machine. " + _INSTALL_HINT
            )
        lang = self._lang_override or _select_tesseract_lang(status.tesseract_languages)
        pages: list[LocalOcrPage] = []
        if mime == "application/pdf":
            pdf_doc = pdfium.PdfDocument(content)
            try:
                page_count = min(len(pdf_doc), MAX_OCR_PAGES)
                for idx in range(page_count):
                    page = pdf_doc[idx]
                    bitmap = page.render(scale=PDF_RENDER_SCALE)
                    pil_image = bitmap.to_pil()
                    pages.append(_ocr_pil_image(pil_image, idx + 1, lang))
                    bitmap.close()
                    page.close()
            finally:
                pdf_doc.close()
        elif mime in {"image/jpeg", "image/png"}:
            with Image.open(BytesIO(content)) as img:
                pages.append(_ocr_pil_image(img, 1, lang))
        else:
            raise ValueError(f"Unsupported MIME type for local OCR: {mime}")
        return pages


_ARTICLE_RE = re.compile(
    r"Article\s*:\s*(?P<model>[^\n]+?)\s*[—–-]\s*SKU\s+(?P<sku>\S+)\s*[—–-]\s*"
    r"num[ée]ro de s[ée]rie\s+(?P<serial>[^\s—–]+)"
    r"(?:\s*[—–-]\s*Garantie\s*:\s*(?P<years>\d+)\s+ans?\b[^\n]*)?",
    re.I,
)
_HEADER_SUPPLIER_RE = re.compile(r"^(?:FACTURE|INVOICE)[^\n]*\n([^\n]+)", re.M | re.I)
_LABELED_SUPPLIER_RE = re.compile(
    r"^(?:Fournisseur|Vendeur|Supplier|Vendor)\s*[:：]\s*([^\n]+)", re.M | re.I
)
_INVOICE_NUM_RE = re.compile(
    r"(?:N[°o]\s*(?:de\s*)?(?:facture)?|Facture\s*n[°o]|Invoice\s*(?:No\.?|#|Number)?)"
    r"\s*[:：#]?\s*([A-Z0-9][A-Z0-9._/-]{2,})",
    re.I,
)
_DATE_RE = re.compile(
    r"(?:Date(?:\s*de\s*facture|\s*d['’]achat)?|Invoice\s*Date)\s*[:：]\s*"
    r"(\d{2}[/.-]\d{2}[/.-]\d{4}|\d{4}-\d{2}-\d{2})",
    re.I,
)
_CUSTOMER_RE = re.compile(
    r"^(?:Client|Acheteur|Customer|Bill\s*to)\s*[:：]\s*([^\n]+)", re.M | re.I
)
_TOTAL_TTC_RE = re.compile(
    r"(?:Total\s*TTC|Montant\s*TTC|Grand\s*Total|Total\s*incl\.?\s*VAT)\s*[:：]?\s*"
    r"(\d[\d\s\u00a0]*[.,]\d{2})\s*(?:€|EUR)?",
    re.I,
)
_WARRANTY_YEARS_RE = re.compile(
    r"(?:Garantie|Warranty)\s*[:：]?\s*(\d{1,2})\s*(?:ans?|years?)\b", re.I
)
_WARRANTY_MONTHS_RE = re.compile(
    r"(?:Garantie|Warranty)\s*[:：]?\s*(\d{1,3})\s*(?:mois|months?)\b", re.I
)
_WARRANTY_EXT_RE = re.compile(
    r"(?:extension\s+de\s+garantie|warranty\+|prosupport\s+plus|extended\s+warranty)",
    re.I,
)
_SERIAL_RE = re.compile(
    r"(?:N[°o]\s*de\s*s[ée]rie|Num[ée]ro\s*de\s*s[ée]rie|Serial(?:\s*(?:No\.?|Number))?|S/N|Service\s*Tag)"
    r"\s*[:：]?\s*([A-Z0-9][A-Z0-9-]{3,})",
    re.I,
)
_MODEL_RE = re.compile(
    r"^(?:Mod[èe]le|Model|Produit|Product|Article)\s*[:：]\s*([^\n]+)", re.M | re.I
)
_SKU_RE = re.compile(r"(?:SKU|R[ée]f(?:[ée]rence)?\.?)\s*[:：]?\s*([A-Z0-9][A-Z0-9._-]{2,})", re.I)


def _parse_date(raw: str) -> str | None:
    cleaned = raw.strip().replace(".", "/").replace("-", "/")
    for fmt in ("%d/%m/%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(cleaned, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _parse_amount(raw: str) -> str:
    return re.sub(r"[\s\u00a0]", "", raw).replace(",", ".")


def _span_metrics(page: LocalOcrPage, span: tuple[int, int]) -> tuple[float, str | None]:
    overlapping = [
        word for word in page.words if word.char_end > span[0] and word.char_start < span[1]
    ]
    if not overlapping:
        return 0.6, None
    avg_conf = sum(word.confidence for word in overlapping) / len(overlapping)
    left = min(word.left for word in overlapping)
    top = min(word.top for word in overlapping)
    right = max(word.left + word.width for word in overlapping)
    bottom = max(word.top + word.height for word in overlapping)
    zone = f"zone:{left},{top},{right - left},{bottom - top}"
    return round(max(0.1, min(0.98, avg_conf)), 3), zone


class LocalOcrInvoiceExtractor:
    """Extracts invoice facts from scanned PDFs and images using local Tesseract OCR."""

    def __init__(self, runner: OcrRunner | None = None) -> None:
        self.runner = runner or TesseractOcrRunner()

    def extract(self, document: Document, content: bytes) -> list[Fact]:
        pages = self.runner.run(content, document.mime)
        ocr_pages = [OcrPage(index=page.index, markdown=page.text) for page in pages]
        security = security_fact(document, detect_suspicious(content, ocr_pages))
        facts: list[Fact] = list(security)
        if not pages:
            return facts

        seen_header: set[str] = set()
        line_index = 0

        for page in pages:
            text = page.text
            if not text.strip():
                continue

            def emit(
                field_name: str,
                value: object,
                match: re.Match[str],
                *,
                current_page: LocalOcrPage = page,
            ) -> None:
                span = match.span()
                confidence, zone = _span_metrics(current_page, span)
                excerpt_text = match.group(0).strip()
                excerpt = f"{excerpt_text} [{zone}]" if zone else excerpt_text
                facts.append(
                    Fact(
                        document_id=document.id,
                        field=field_name,
                        value=value,
                        source=FactSource.STRUCTURED,
                        confidence=confidence,
                        provenance=Provenance(
                            document_id=document.id,
                            page=current_page.index,
                            excerpt=excerpt,
                            char_span=span,
                        ),
                    )
                )

            if f.SUPPLIER_NAME not in seen_header:
                supplier_match = _LABELED_SUPPLIER_RE.search(text) or _HEADER_SUPPLIER_RE.search(
                    text
                )
                if supplier_match:
                    supplier_val = supplier_match.group(1).strip()
                    if supplier_val and not _DATE_RE.match(supplier_val):
                        emit(f.SUPPLIER_NAME, supplier_val, supplier_match)
                        seen_header.add(f.SUPPLIER_NAME)

            if f.INVOICE_NUMBER not in seen_header:
                inv_match = _INVOICE_NUM_RE.search(text)
                if inv_match:
                    emit(f.INVOICE_NUMBER, inv_match.group(1).strip(), inv_match)
                    seen_header.add(f.INVOICE_NUMBER)

            if f.INVOICE_DATE not in seen_header:
                date_match = _DATE_RE.search(text)
                if date_match:
                    parsed_date = _parse_date(date_match.group(1))
                    if parsed_date:
                        emit(f.INVOICE_DATE, parsed_date, date_match)
                        seen_header.add(f.INVOICE_DATE)

            if f.CUSTOMER_NAME not in seen_header:
                customer_match = _CUSTOMER_RE.search(text)
                if customer_match:
                    emit(f.CUSTOMER_NAME, customer_match.group(1).strip(), customer_match)
                    seen_header.add(f.CUSTOMER_NAME)

            if f.TOTAL_TTC not in seen_header:
                total_match = _TOTAL_TTC_RE.search(text)
                if total_match:
                    emit(f.TOTAL_TTC, _parse_amount(total_match.group(1)), total_match)
                    seen_header.add(f.TOTAL_TTC)

            if f.WARRANTY_EXTENSION_MENTIONED not in seen_header:
                ext_match = _WARRANTY_EXT_RE.search(text)
                if ext_match:
                    emit(f.WARRANTY_EXTENSION_MENTIONED, True, ext_match)
                    seen_header.add(f.WARRANTY_EXTENSION_MENTIONED)

            if f.WARRANTY_DURATION_MONTHS not in seen_header:
                months_match = _WARRANTY_MONTHS_RE.search(text)
                years_match = _WARRANTY_YEARS_RE.search(text)
                if months_match:
                    emit(f.WARRANTY_DURATION_MONTHS, int(months_match.group(1)), months_match)
                    seen_header.add(f.WARRANTY_DURATION_MONTHS)
                elif years_match:
                    emit(f.WARRANTY_DURATION_MONTHS, int(years_match.group(1)) * 12, years_match)
                    seen_header.add(f.WARRANTY_DURATION_MONTHS)

            structured_articles = list(_ARTICLE_RE.finditer(text))
            if structured_articles:
                for match in structured_articles:
                    emit(f.line_field(line_index, f.MODEL), match.group("model").strip(), match)
                    emit(f.line_field(line_index, f.SKU), match.group("sku").strip(), match)
                    emit(f.line_field(line_index, f.SERIAL), match.group("serial").strip(), match)
                    if match.group("years"):
                        emit(
                            f.line_field(line_index, f.WARRANTY_DURATION_MONTHS),
                            int(match.group("years")) * 12,
                            match,
                        )
                    line_index += 1
            else:
                serial_matches = list(_SERIAL_RE.finditer(text))
                model_matches = list(_MODEL_RE.finditer(text))
                sku_matches = list(_SKU_RE.finditer(text))
                row_count = max(len(serial_matches), len(model_matches))
                for idx in range(row_count):
                    if idx < len(model_matches):
                        emit(
                            f.line_field(line_index, f.MODEL),
                            model_matches[idx].group(1).strip(),
                            model_matches[idx],
                        )
                    if idx < len(sku_matches):
                        emit(
                            f.line_field(line_index, f.SKU),
                            sku_matches[idx].group(1).strip(),
                            sku_matches[idx],
                        )
                    if idx < len(serial_matches):
                        emit(
                            f.line_field(line_index, f.SERIAL),
                            serial_matches[idx].group(1).strip(),
                            serial_matches[idx],
                        )
                    line_index += 1

        return facts
