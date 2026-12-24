"""
PDF annotation module using PyMuPDF for color-coded marking.

Supports green (correct), amber (review), and red (incorrect) annotations
with highlights, squiggly underlines, strikeouts, and text notes.
"""

import base64
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone
from functools import cache, partial
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple, Type, Union, cast

# PyMuPDF exposes constants dynamically and declares Page and Point as strings
# before defining their classes. Use code-specific ignores at affected accesses.
try:
    from aems_pdf_annotator._fitz import fitz  # PyMuPDF
except ImportError:
    raise ImportError(
        "PyMuPDF is required for PDF annotation. " "Install with: pip install pymupdf"
    )

from aems_pdf_annotator.annotation_geometry import annotation_rect, reading_quad
from aems_pdf_annotator.geometry import native_point_to_pdf, pdf_point_to_native

from aems_pdf_annotator.models import (
    PDFAnnotation,
    AnnotationType,
    AnnotationColor,
    BBox,
)

logger = logging.getLogger(__name__)

embed_textbox_sans: Callable[[fitz.Annot, str, Callable[[fitz.Font], int] | None], None] | None
textbox_sans_font_xref: Callable[[fitz.Document, fitz.Font], int] | None
try:
    from aems_pdf_annotator._textbox_font import (
        embed_textbox_sans as _embed_textbox_sans,
        textbox_sans_font_xref as _textbox_sans_font_xref,
    )
except (ImportError, AttributeError):
    embed_textbox_sans = None
    textbox_sans_font_xref = None
    logger.warning("Notation painting is unavailable. Using native textbox appearances.")
else:
    embed_textbox_sans = _embed_textbox_sans
    textbox_sans_font_xref = _textbox_sans_font_xref

_TextboxDevice = getattr(fitz.mupdf, "FzDevice2", object)


def textbox_content_error(text: str) -> Optional[str]:
    """Return the native text restriction before a caller starts a write."""
    return "Textbox text cannot contain a NUL character." if "\x00" in text else None


def _textbox_rect_on_page(page: Any, rect: Any) -> Any:
    """Keep valid geometry; clamp only rectangles already outside the page."""
    bounds = page.rect * page.derotation_matrix
    requested = fitz.Rect(rect)
    if not bounds.contains(requested):
        bounds = fitz.Rect(bounds.x0 + 4, bounds.y0 + 4, bounds.x1 - 4, bounds.y1 - 4)
    width = min(requested.width, bounds.width)
    height = min(requested.height, bounds.height)
    left = max(bounds.x0, min(requested.x0, bounds.x1 - width))
    top = max(bounds.y0, min(requested.y0, bounds.y1 - height))
    return fitz.Rect(left, top, left + width, top + height)


# The SWIG class is selected dynamically to support the object fallback.
class _TextboxInkBounds(_TextboxDevice):  # type: ignore[valid-type, misc]
    """Observe every glyph the native writer emits, including clipped glyphs."""

    def __init__(self, local: bool = False) -> None:
        super().__init__()
        self.use_virtual_fill_text()
        self.bounds = fitz.Rect()
        self.local = local

    def fill_text(self, ctx: Any, text: Any, ctm: Any, *args: Any) -> None:
        # internal() borrows the SWIG wrapper's storage. Retain the owner until
        # the native call returns; a temporary wrapper dangles on Linux.
        identity = fitz.mupdf.FzMatrix()
        box = fitz.mupdf.ll_fz_bound_text(
            text, None, identity.internal() if self.local else ctm
        )
        self.bounds |= fitz.Rect(box.x0, box.y0, box.x1, box.y1)


class _TextboxRenderError(RuntimeError):
    """MuPDF could not run an appearance through the measurement device."""


def _textbox_ink_bounds(annot: Any, *, local: bool = False) -> Any:
    """Run the appearance without a raster device's clipping side effects."""
    native = fitz.mupdf
    device = _TextboxInkBounds(local=local)
    try:
        native.pdf_run_annot(annot.this, device, native.FzMatrix(), native.FzCookie())
    except Exception as error:
        raise _TextboxRenderError("Could not measure textbox ink") from error
    return device.bounds


def _contain_textbox_ink(annot: Any) -> bool:
    """Fit emitted ink inside the native clip, including all glyph bearings.

    Native FreeText paints in a local, top-down frame before the BT block.
    Measure in that frame so page and annotation rotations cancel out. Keep
    the existing clipping paths and background; transform only the text.
    fz_bound_text's extra unit also leaves room for raster rounding.
    """
    doc = annot.parent.parent
    xref = int(doc.xref_get_key(annot.xref, "AP/N")[1].split()[0])
    stream = doc.xref_stream(xref)
    if b"% AEMS ink containment\n" in stream:
        return False
    bounds = _textbox_ink_bounds(annot, local=True)
    rect = annot.rect
    width, height = (
        (rect.height, rect.width)
        if _textbox_rotation(annot) % 180
        else (rect.width, rect.height)
    )
    target = fitz.Rect(0, 0, width, height)
    if bounds.is_empty or target.contains(bounds):
        return False
    scale = min(1.0, width / bounds.width, height / bounds.height) * 0.999
    dx = max(0.0, -bounds.x0 * scale)
    dy = max(0.0, -bounds.y0 * scale)
    dx = min(dx, width - bounds.x1 * scale)
    dy = min(dy, height - bounds.y1 * scale)
    transform = (
        f"% AEMS ink containment\nq\n"
        f"{scale:.12g} 0 0 {scale:.12g} {dx:.12g} {dy:.12g} cm\n"
    ).encode("ascii")
    stream = stream.replace(b"BT\n", transform + b"BT\n", 1)
    stream = stream.replace(b"ET\n", b"ET\nQ\n", 1)
    doc.update_stream(xref, stream)
    return True


def _textbox_font_size(
    page: Any, rect: Any, text: str, font_name: str, maximum: float, rotation: int = 0
) -> Tuple[float, bool]:
    """Fit using the FreeText writer's own unclipped glyph bounds."""
    error = textbox_content_error(text)
    if error:
        raise ValueError(error)
    if rect.is_empty:
        raise ValueError("The text cannot fit inside this textbox.")
    if _TextboxDevice is object:
        return maximum, True
    # A disposable document avoids adding probe annotations or font resources
    # to the user's PDF. The same writer, encoding and rotation paint both.
    with fitz.open() as probe:
        width, height = (rect.height, rect.width) if rotation % 180 else (rect.width, rect.height)
        target = fitz.Rect(20, 20, 20 + width, 20 + height)
        probe_page = probe.new_page(width=target.x1 + 20, height=target.y1 + 20)
        # Keep unbroken words together too. Measure them with this writer on
        # unconstrained lines, including all fallback fonts and combining runs.
        longest = top_overhang = left_overhang = 0.0
        for word in sorted(set(re.split(r"[ \r\n]+", text)) - {""}):
            word_annot = probe_page.add_freetext_annot(
                fitz.Rect(20, 20, 20 + max(1000, len(word) * 10), 120),
                word, fontsize=1, fontname=font_name
            )
            _safe_set_info(word_annot, "content", word)
            fitz.mupdf.pdf_update_annot(word_annot.this)
            word_bounds = _textbox_ink_bounds(word_annot)
            if not word_bounds.is_empty:
                longest = max(longest, word_bounds.x1 - 21)
                top_overhang = max(top_overhang, 19 - word_bounds.y0)
                left_overhang = max(left_overhang, 19 - word_bounds.x0)
        annot = probe_page.add_freetext_annot(
            target, text, fontsize=maximum, fontname=font_name
        )
        _safe_set_info(annot, "content", text)
        native = fitz.mupdf
        font, _, _ = _native_textbox_style(annot)

        def fits(size: float) -> bool:
            probe.xref_set_key(annot.xref, "DA", fitz.get_pdf_str(f"/{font} {size:.9g} Tf"))
            native.pdf_dirty_annot(annot.this)
            native.pdf_update_annot(annot.this)
            bounds = _textbox_ink_bounds(annot)
            # fz_bound_text pads each glyph bound by one device unit for
            # raster rounding. Compare with that same padding on the box.
            # Native first-line glyph bearings can extend above/left of its
            # origin at every size. Do not mistake that for trailing overflow.
            # Float coordinates are rounded independently at size 1 and size N.
            padded = target + (
                -1.0001 - left_overhang * size, -1.0001 - top_overhang * size, 1.0001, 1.0001
            )
            # PyMuPDF leaves both rectangle predicates untyped.
            return cast(
                bool,
                (bounds.is_empty or padded.contains(bounds))
                and longest * size <= width - min(1.0, width * 0.05),
            )

        if fits(maximum):
            return maximum, True
        low, high = 0.0, maximum
        for _ in range(24):
            size = (low + high) / 2
            if fits(size):
                low = size
            else:
                high = size
    if low <= 0:
        raise ValueError("The text cannot fit inside this textbox.")
    return low, False


def _add_fitted_textbox(
    page: Any,
    rect: Any,
    text: str,
    text_color: Tuple[float, float, float],
    rotation: int = 0,
    *,
    font_name: str = "helv",
    font_size: Optional[float] = None,
) -> Any:
    """Fit the saved appearance, including edits and moves, inside the page."""
    fitted = _textbox_rect_on_page(page, rect)
    size, original_fits = _textbox_font_size(
        page,
        fitted,
        text,
        font_name,
        font_size if font_size is not None else 11.0,
        rotation,
    )
    options = {"rotate": rotation} if rotation else {}
    annot = page.add_freetext_annot(
        fitted,
        text,
        fontsize=size if font_size is not None and original_fits else size * 0.95,
        fontname=font_name,
        text_color=text_color,
        fill_color=(1.0, 1.0, 1.0),
        **options,
    )
    _safe_set_info(annot, "content", text)
    fitz.mupdf.pdf_update_annot(annot.this)
    if _TextboxDevice is not object:
        _contain_textbox_ink(annot)
    return annot


class DuplicateAnnotationIdError(RuntimeError):
    """Refuse to save ambiguous annotation identities without discarding comments."""

    def __init__(self, stable_id: str) -> None:
        self.stable_id = stable_id
        super().__init__(f"Duplicate annotation stable ID: {stable_id!r}")



# PDF annotation type names that should not be used as stable IDs
ANNOTATION_TYPE_NAMES = {
    "Text",
    "Note",
    "Highlight",
    "Underline",
    "Squiggly",
    "StrikeOut",
    "FreeText",
    "Square",
    "Circle",
    "Line",
    "Polygon",
    "PolyLine",
    "Stamp",
    "Caret",
    "Ink",
    "Popup",
    "FileAttachment",
    "Sound",
}

_CHECK_ID_PREFIX_RE = re.compile(r"^(?P<task>[A-Za-z]+\d+[A-Za-z]*)")
_CHECK_ID_FULL_RE = re.compile(r"^[A-Za-z]+\d+[A-Za-z]*(?:[-_][A-Za-z0-9]+)?$")
_CHECK_ID_FROM_CONTENT_RE = re.compile(r"^\[(?P<check_id>[^\]]+)\]\s*")


def is_annotation_type_name(value: Optional[str]) -> bool:
    """Check if a value is a PDF annotation type name (not a valid stable ID)."""
    if not value:
        return False
    return str(value).strip() in ANNOTATION_TYPE_NAMES



def _looks_like_check_id(value: Optional[str]) -> bool:
    """Return True when a stable identifier looks like a rubric check ID."""
    candidate = str(value or "").strip()
    if not candidate or is_annotation_type_name(candidate):
        return False
    return bool(_CHECK_ID_FULL_RE.fullmatch(candidate))



def _infer_check_id(stable_id: Optional[str], content: Optional[str]) -> Optional[str]:
    """Recover check ID from persisted stable ID or legacy bracketed content."""
    stable_candidate = str(stable_id or "").strip()
    if _looks_like_check_id(stable_candidate):
        return stable_candidate

    content_match = _CHECK_ID_FROM_CONTENT_RE.match(str(content or "").strip())
    if content_match:
        content_candidate = content_match.group("check_id").strip()
        if _looks_like_check_id(content_candidate):
            return content_candidate
    return None



def _derive_task_id_from_check_id(check_id: Optional[str]) -> Optional[str]:
    """Derive the owning task identifier from a check ID."""
    candidate = str(check_id or "").strip()
    if not candidate:
        return None
    match = _CHECK_ID_PREFIX_RE.match(candidate)
    if match:
        return match.group("task")
    head = re.split(r"[_-]", candidate, maxsplit=1)[0].strip()
    return head or None



def _safe_set_info(annot: Any, key: str, value: str) -> None:
    """PyMuPDF set_info expects a dict in newer versions; handle both."""
    if (
        key == "content"
        and any("\x18" <= char <= "\x1f" for char in value)
        and annot.type[0] == fitz.PDF_ANNOT_FREE_TEXT  # type: ignore[attr-defined]
    ):
        # Single-byte PDFDocEncoding maps these controls to accent glyphs.
        # An explicit Unicode PDF string retains the original code points.
        doc = annot.parent.parent
        doc.xref_set_key(annot.xref, "Contents", "<FEFF" + value.encode("utf-16-be").hex() + ">")
        fitz.mupdf.pdf_dirty_annot(annot.this)
        return
    try:
        annot.set_info({key: value})
    except TypeError:
        annot.set_info(**{key: value})



def _normalize_pdf_author_name(grader_name: str) -> str:
    """Normalize annotation author title for PDF viewers."""
    raw_name = str(grader_name).strip()
    if not raw_name:
        return ""
    # Strip role suffixes like "(Teacher)" / "(Lid)" so author is stable and concise in PDF popups.
    normalized = re.sub(r"\s+\([^)]*\)\s*$", "", raw_name).strip()
    return normalized or raw_name



#: PDF ``/T`` (author) of every AI-created marker. A product name, deliberately not localised:
#: generated text must not read as personally written by the grading account.
AI_MARKER_AUTHOR = "AEMS"


def _marker_author(
    grader_name: Optional[str],
    existing_title: Optional[str],
    *,
    origin: Optional[str],
) -> str:
    """The author string to store on a marker, from explicit provenance.

    ``origin`` is the marker's ORIGINAL source (``original_source``, else ``source``). An
    AI-created marker is always ``AEMS``, including after a teacher edits it (its ``source``
    becomes HUMAN, its origin does not). Anything else is the modifier's name, falling back to
    the author it already has. Provenance is never inferred from the comment text.
    """
    if str(origin or "").upper() == "AI":
        return AI_MARKER_AUTHOR
    name = grader_name or existing_title
    return _normalize_pdf_author_name(str(name)) if name else ""


def _recorded_origin(
    metadata: Dict[str, Any], explicit_source: Optional[str] = None
) -> Optional[str]:
    """A marker's provenance as RECORDED (or explicitly given), never defaulted.

    ``original_source`` wins, then the stored ``source``, then a source the caller passes
    explicitly. A marker that records none (a pre-provenance PDF, an external viewer) has no
    origin: it is not assumed AI-created, so its author is never rewritten to ``AEMS``.
    """
    return metadata.get("original_source") or metadata.get("source") or explicit_source or None


def _original_source_after_edit(
    metadata: Dict[str, Any], source_to_store: Optional[str]
) -> Optional[str]:
    """``original_source`` to store when a marker's source becomes ``source_to_store``.

    The first HUMAN edit records the marker's previous RECORDED source; it never invents
    ``AI`` for a marker that had none (that would make the next edit relabel it ``AEMS``).
    """
    original = metadata.get("original_source")
    if source_to_store == "HUMAN" and not original:
        original = metadata.get("source")
    return original


def _update_source(metadata: Dict[str, Any], new_source: Optional[str]) -> Optional[str]:
    """The ``new_source`` an update may apply, given the marker's RECORDED provenance.

    An update never makes an existing marker AI-created: AI markers are created AI. So an
    ``AI`` sent for a marker that records no provenance is an echo of a defaulted value (an
    older read path, a UI undo/redo or verdict toggle), not provenance, and is dropped.
    """
    if (
        str(new_source or "").upper() == "AI"
        and not metadata.get("original_source")
        and not metadata.get("source")
    ):
        return None
    return new_source


def _current_markup_rgb(annot: Any, metadata: Dict[str, Any]) -> Optional[List[int]]:
    """The 0-255 RGB a drawing or textbox currently shows (recorded, else native)."""
    recorded = metadata.get("stroke_color_rgb") or metadata.get("textbox_color_rgb")
    if recorded:
        return [int(component) for component in recorded]
    try:
        if annot.type[0] == fitz.PDF_ANNOT_FREE_TEXT:  # type: ignore[attr-defined]
            native: Any = _native_textbox_color(annot)
        else:
            native = (annot.colors or {}).get("stroke")
    except Exception:
        return None
    if not native or len(native) != 3:
        return None
    return [int(round(float(component) * 255)) for component in native]


def _format_pdf_datetime(value: Optional[datetime] = None) -> str:
    """Format datetime to PDF date string: D:YYYYMMDDHHmmSS+HH'mm'."""
    dt = value or datetime.now(timezone.utc)
    if dt.tzinfo is None or dt.utcoffset() is None:
        dt = dt.astimezone()

    offset = dt.utcoffset() or timedelta(0)
    sign = "+" if offset >= timedelta(0) else "-"
    total_minutes = abs(int(offset.total_seconds())) // 60
    offset_hours = total_minutes // 60
    offset_minutes = total_minutes % 60

    return f"D:{dt:%Y%m%d%H%M%S}{sign}{offset_hours:02d}'{offset_minutes:02d}'"


def _iso_from_pdf_datetime(value: Optional[str]) -> Optional[str]:
    """The ISO time of a PDF date with a time zone; None for any other text."""
    found = re.fullmatch(
        r"D:(\d{14})(?:([+-]\d\d)'(\d\d)|Z(?:00'00)?)'?", (value or "").strip()
    )
    if not found:
        return None
    stamp, hours, minutes = found.groups()
    try:
        return datetime.strptime(
            f"{stamp}{hours or '+00'}{minutes or '00'}", "%Y%m%d%H%M%S%z"
        ).isoformat()
    except ValueError:
        return None



def _pymupdf_rect_to_pdf(
    rect: "fitz.Rect", page_height: float
) -> Tuple[float, float, float, float]:
    """Convert a PyMuPDF rect (top-left origin) to PDF rect (bottom-left origin)."""
    return (rect.x0, page_height - rect.y1, rect.x1, page_height - rect.y0)



# A note icon's CENTRE stays within this fraction of the page width from either edge.
# AEMS's grading-quality ruler measures a marker at its icon centre and requires it
# in [0.05, 0.95]; placing the icon's corner at 0.95 left the centre at ~0.965.
NOTE_ICON_CENTRE_MARGIN = 0.05


# A note icon is drawn at NOTE_ICON_SIZE points on a page this wide (a scanned A4 sheet);
# wider pages (phone photos, 1700-2600 pt) get a proportionally larger icon so it keeps the
# same share of the page in viewers that scale annotations with the page (Chrome's PDF
# viewer draws a fixed 16 pt icon as a 4 px dot on a 2566 pt page at fit-to-page).
NOTE_ICON_SIZE = 16.0
NOTE_ICON_REFERENCE_WIDTH = 720.0


def _scale_note_icons(doc: Any) -> None:
    """Store every text note's /Rect in proportion to its page, anchored at its top-left.

    PyMuPDF rewrites /Rect on update, so this runs just before saving. The size depends on
    the page alone: PyMuPDF 1 reports a note at 16 pt whatever the file holds, PyMuPDF 2 at
    its stored size, so scaling the reported size enlarged every icon again at each save.
    The appearance stream is unchanged: viewers
    map its bounding box onto /Rect. The anchor (top-left, what the grading ruler reads)
    does not move unless the enlarged icon would leave the page. Rotated pages are left
    as drawn, as in _keep_note_icon_centre_on_page.
    """
    for page in doc:
        if getattr(page, "rotation", 0):
            continue
        page_rect = page.rect
        scale = float(page_rect.width) / NOTE_ICON_REFERENCE_WIDTH
        if scale <= 1.0:
            continue  # standard pages keep every note exactly as placed
        size = NOTE_ICON_SIZE * scale
        for annot in page.annots() or []:
            if annot.type[0] != fitz.PDF_ANNOT_TEXT:  # type: ignore[attr-defined]
                continue
            rect = annot.rect
            x0 = min(max(float(rect.x0), float(page_rect.x0)), float(page_rect.x1) - size)
            y0 = min(max(float(rect.y0), float(page_rect.y0)), float(page_rect.y1) - size)
            pdf_rect = fitz.Rect(x0, y0, x0 + size, y0 + size) * ~page.transformation_matrix
            doc.xref_set_key(
                annot.xref,
                "Rect",
                f"[{pdf_rect.x0:.4f} {pdf_rect.y0:.4f} {pdf_rect.x1:.4f} {pdf_rect.y1:.4f}]",
            )


def _moved_rect(page: Any, annot: Any, requested: Any) -> Any:
    """``requested``, but a text note keeps its present size at the requested top-left.

    A viewer sends the marker's box on screen, which is larger than the note. PyMuPDF 2
    stores that box as given, so a drag enlarged the icon. Top-left is meant as seen on
    the page, also when the page is turned.
    """
    annot_type = getattr(annot, "type", None)
    if not isinstance(annot_type, (tuple, list)) or not annot_type:
        return requested
    if annot_type[0] != fitz.PDF_ANNOT_TEXT:  # type: ignore[attr-defined]
        return requested
    seen = requested * page.rotation_matrix
    present = annot.rect * page.rotation_matrix
    moved = fitz.Rect(seen.x0, seen.y0, seen.x0 + present.width, seen.y0 + present.height)
    return moved * page.derotation_matrix


def _keep_note_icon_centre_on_page(page: Any, annot: Any) -> None:
    """Shift a text note so its icon centre lies inside the page's visual x margins.

    Called wherever a note is created or its rect is set (render, review-UI move,
    cross-page move). Uses the icon rect PyMuPDF actually drew, so it holds for any
    page size and icon size. Rotated pages are left as drawn: PyMuPDF's note rect on
    a rotated page does not map through rotation_matrix as a plain rect (measured
    2026-09-27), so a shift there is not yet verified. Other annotation kinds and
    notes already inside the margins are untouched.
    """
    annot_type = getattr(annot, "type", None)
    if not isinstance(annot_type, (tuple, list)) or not annot_type:
        return
    if annot_type[0] != fitz.PDF_ANNOT_TEXT:  # type: ignore[attr-defined]
        return
    if getattr(page, "rotation", 0):
        return
    rect = annot.rect
    # Duck-typed: callers (and tests that patch ``fitz``) may hand in a stand-in whose
    # rect is not a real fitz.Rect; anything without numeric edges is left alone.
    try:
        x0, x1 = float(rect.x0), float(rect.x1)
    except (AttributeError, TypeError, ValueError):
        return
    try:
        width = float(page.rect.width)
    except (AttributeError, TypeError, ValueError):
        return
    if x1 < x0 or width <= 0:
        return
    half = (x1 - x0) / 2.0
    centre = x0 + half
    # Half a point inside each bound: the rect is stored at PDF float precision.
    low = NOTE_ICON_CENTRE_MARGIN * width + 0.5
    high = (1.0 - NOTE_ICON_CENTRE_MARGIN) * width - 0.5
    target = min(max(centre, low), high)
    if abs(target - centre) < 1e-6:
        return
    shift = target - centre
    annot.set_rect(fitz.Rect(rect.x0 + shift, rect.y0, rect.x1 + shift, rect.y1))



def _pdf_rect_to_pymupdf(
    rect: Sequence[float],
    page_height: float,
) -> Tuple[float, float, float, float]:
    """Convert a PDF rect (bottom-left origin) to PyMuPDF rect (top-left origin)."""
    x0, y0, x1, y1 = rect
    return (x0, page_height - y1, x1, page_height - y0)



def _rgb_ints_to_floats(
    rgb: Optional[Sequence[int]],
) -> Optional[Tuple[float, float, float]]:
    """Convert 0-255 RGB values to PyMuPDF's 0.0-1.0 float tuple."""
    if rgb is None or len(rgb) != 3:
        return None
    return (rgb[0] / 255.0, rgb[1] / 255.0, rgb[2] / 255.0)



def _color_name_from_rgb(stroke: Any) -> str:
    """Classify PyMuPDF stroke RGB as an annotation color name."""
    if not isinstance(stroke, (list, tuple)) or len(stroke) < 3:
        return "amber"
    r, g, b = float(stroke[0]), float(stroke[1]), float(stroke[2])
    if r > 0.8 and g < 0.4:
        return "red"
    if r > 0.8 and g > 0.75 and b < 0.25:
        return "yellow"
    if r > 0.8 and g > 0.4:
        return "amber"
    if r < 0.4 and g > 0.5:
        return "green"
    return "amber"



def _parse_rgb_token(token: str) -> Optional[List[int]]:
    """Parse an r,g,b metadata token into integer RGB values."""
    parts = [part.strip() for part in token.split(",")]
    if len(parts) != 3:
        return None
    try:
        rgb = [int(part) for part in parts]
    except ValueError:
        return None
    if any(component < 0 or component > 255 for component in rgb):
        return None
    return rgb



def _looks_like_pdf_file(path: Path) -> bool:
    """Return True when the file header looks like a PDF."""
    try:
        with path.open("rb") as handle:
            header = handle.read(1024)
    except OSError:
        return False
    return b"%PDF-" in header



def _decode_subject_metadata(subject_value: Any) -> Dict[str, Any]:
    """Decode stable ID and metadata from the PDF annotation subject field."""
    subject_text = str(subject_value or "").strip()
    metadata: Dict[str, Any] = {
        "stable_id": None,
        "has_explicit_stable_id": False,
        "check_id": None,
        "source": None,
        "original_source": None,
        "is_verdict": False,
        "icon": None,
        "drawing_style": None,
        "stroke_width": None,
        "stroke_opacity": None,
        "stroke_color_rgb": None,
        "textbox_color_rgb": None,
        "anchor_text": None,
    }
    if not subject_text:
        return metadata

    encoded_payload = ""
    if "#" in subject_text:
        stable_id, encoded_payload = subject_text.split("#", 1)
    elif "|" in subject_text:
        parts = subject_text.split("|")
        stable_id = parts[0]
        encoded_payload = "|".join(parts[1:])
    else:
        stable_id = subject_text

    metadata["stable_id"] = stable_id or None

    if not encoded_payload:
        return metadata

    decoded_payload = encoded_payload
    if "#" in subject_text:
        try:
            decoded_payload = base64.b64decode(encoded_payload).decode("utf-8")
        except Exception:
            return metadata
        metadata["has_explicit_stable_id"] = bool(stable_id)

    tokens = decoded_payload.split("|")
    if tokens:
        metadata["source"] = tokens[0] or None

    for token in tokens[1:]:
        if not token:
            continue
        if token == "V":
            metadata["is_verdict"] = True
            continue
        if token.startswith("I:"):
            metadata["icon"] = token[2:] or None
            continue
        if token.startswith("C:"):
            metadata["check_id"] = token[2:] or None
            continue
        if token.startswith("D:"):
            drawing_parts = token.split(":")
            if len(drawing_parts) >= 4:
                metadata["drawing_style"] = drawing_parts[1]
                try:
                    metadata["stroke_width"] = float(drawing_parts[2])
                    metadata["stroke_opacity"] = float(drawing_parts[3])
                except ValueError:
                    logger.debug("Invalid drawing metadata token: %s", token)
                if len(drawing_parts) >= 5:
                    metadata["stroke_color_rgb"] = _parse_rgb_token(drawing_parts[4])
            continue
        if token.startswith("T:"):
            metadata["textbox_color_rgb"] = _parse_rgb_token(token[2:])
            continue
        if token.startswith("A:"):
            # anchor_text is base64-encoded within its token so the verbatim
            # phrase can contain '|', ':' or '#' without breaking tokenisation.
            try:
                metadata["anchor_text"] = (
                    base64.b64decode(token[2:]).decode("utf-8") or None
                )
            except Exception:
                logger.debug("Invalid anchor_text token: %s", token)
            continue
        if (
            metadata["original_source"] is None
            and token in {"AI", "HUMAN"}
        ):
            metadata["original_source"] = token

    return metadata


def _annotation_stable_id(
    info: Dict[str, Any], subject_metadata: Dict[str, Any]
) -> Optional[str]:
    """Resolve the reader's stable identity, including legacy annotation fields."""
    stable_id = subject_metadata.get("stable_id")
    if not stable_id or is_annotation_type_name(stable_id):
        stable_id = info.get("name") or info.get("id")
    return stable_id



def _native_textbox_style(annot: Any) -> Tuple[str, float, Tuple[float, float, float]]:
    """Read native FreeText color, including empty legacy comments, through MuPDF."""
    native = fitz.mupdf
    color = native.new_floats(4)
    try:
        font_name, font_size, count = native.pdf_annot_default_appearance(
            annot.this, color
        )
        font_name = str(font_name or "helv")
        font_size = float(font_size) if font_size > 0 else 11.0
        spaces = {
            1: native.fz_device_gray(),
            3: native.fz_device_rgb(),
            4: native.fz_device_cmyk(),
        }
        if count not in spaces:
            return font_name, font_size, (0.0, 0.0, 0.0)
        rgb = native.fz_convert_color(
            spaces[count],
            color,
            native.fz_device_rgb(),
            native.FzColorspace(),
            native.FzColorParams(native.fz_default_color_params),
        )
        return font_name, font_size, (float(rgb[0]), float(rgb[1]), float(rgb[2]))
    finally:
        native.delete_floats(color)


def _native_textbox_color(annot: Any) -> Tuple[float, float, float]:
    """Read FreeText ink, including legacy gray and CMYK default appearances."""
    return _native_textbox_style(annot)[2]


def _textbox_rotation(annot: Any) -> int:
    """MuPDF reports absent FreeText rotation as -1; that means zero degrees."""
    value = int(getattr(annot, "rotation", 0) or 0)
    return value if value in (90, 180, 270) else 0


def fit_existing_textboxes(doc: Any, *, failed_xrefs: set[int] | None = None) -> int:
    """Repair legacy plain FreeText appearances without changing review evidence.

    Existing valid rectangles, native font/color, identity and audit fields stay
    intact. Native font metrics also handle old blank or clipped appearances.
    Unsupported external font metrics retain their existing appearance.
    """
    if _TextboxDevice is object:
        return 0
    repaired = 0
    for page in doc:
        for annot in page.annots():
            if annot.type[0] != fitz.PDF_ANNOT_FREE_TEXT:  # type: ignore[attr-defined]
                continue
            info = annot.info or {}
            text = str(info.get("content") or "")
            if not text.strip():
                continue
            try:
                repaired += _fit_existing_textbox(doc, page, annot, text)
            except _TextboxRenderError:
                if failed_xrefs is not None:
                    failed_xrefs.add(annot.xref)
                logger.warning(
                    "Could not measure textbox xref %s. Keeping existing appearance.",
                    annot.xref,
                    exc_info=True,
                )
    return repaired


def _fit_existing_textbox(doc: Any, page: Any, annot: Any, text: str) -> bool:
    rect = _textbox_rect_on_page(page, annot.rect)
    moved = tuple(rect) != tuple(annot.rect)
    painted = "".join(annot.get_text().split())
    if not moved and painted == "".join(text.split()):
        clip = fitz.mupdf.pdf_bound_annot(annot.this)
        clip = fitz.Rect(clip.x0, clip.y0, clip.x1, clip.y1)
        # Bound-text adds a device unit for raster rounding; accept
        # that padding, never an actual glyph bearing outside the clip.
        if (clip + (-1.0001, -1.0001, 1.0001, 1.0001)).contains(
            _textbox_ink_bounds(annot)
        ):
            return False
    font_name, maximum, _ = _native_textbox_style(annot)
    try:
        fitz.get_text_length("M", fontname=font_name, fontsize=1)
    except ValueError:
        logger.warning(
            "Existing textbox font metrics unsupported; appearance retained"
        )
        return False
    size, original_fits = _textbox_font_size(
        page, rect, text, font_name, maximum, _textbox_rotation(annot)
    )
    target_size = maximum if original_fits else size * 0.95
    original_da = doc.xref_get_key(annot.xref, "DA")
    # The native update can overwrite the current Form in place. Capture it
    # before making changes so a failed containment measurement can roll back.
    original_annot = doc.xref_object(annot.xref)
    ap_kind, ap_ref = doc.xref_get_key(annot.xref, "AP/N")
    if ap_kind == "xref":
        ap_xref = int(ap_ref.split()[0])
        original_ap = doc.xref_object(ap_xref)
        original_stream = doc.xref_stream(ap_xref)
    if moved:
        annot.set_rect(rect)
    da = original_da[1] if original_da[0] == "string" else ""
    if original_da[0] == "string":
        # Keep authored operators, replacing only the font size.
        matches = list(
            re.finditer(
                r"/[^\s]+\s+([-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[Ee][-+]?\d+)?)\s+Tf",
                original_da[1],
            )
        )
        if matches:
            match = matches[-1]
            da = (
                original_da[1][: match.start(1)]
                + format(target_size, ".9g")
                + original_da[1][match.end(1) :]
            )
        else:
            da += f" /{font_name} {target_size:.9g} Tf"
    else:
        da = f"/{font_name} {target_size:.9g} Tf"
    doc.xref_set_key(annot.xref, "DA", fitz.get_pdf_str(da))
    # PyMuPDF 1.25's high-level update rewrites an absolute native
    # Form stream into local coordinates without matching its BBox.
    # MuPDF regenerates the whole appearance consistently, including
    # the authored rotation, font, color and existing annotation xref.
    fitz.mupdf.pdf_dirty_annot(annot.this)
    fitz.mupdf.pdf_update_annot(annot.this)
    try:
        _contain_textbox_ink(annot)
    except _TextboxRenderError:
        doc.update_object(annot.xref, original_annot)
        if ap_kind == "xref":
            doc.update_object(ap_xref, original_ap)
            doc.update_stream(ap_xref, original_stream)
        raise
    return True


def _legacy_subject_id(metadata: Dict[str, Any]) -> Optional[str]:
    """Return an implicit subject ID that older readers can still understand."""
    value = metadata.get("stable_id")
    if metadata.get("has_explicit_stable_id") or not value or is_annotation_type_name(value):
        return None
    if "|" in value:
        raise ValueError("Legacy subject identity contains a reserved delimiter")
    return str(value)


def _encode_replacement_subject(
    original: Any, replacement: Any, info: Dict[str, Any],
    metadata: Dict[str, Any], source: Optional[str], **fields: Any,
) -> str:
    """Preserve native identities and the legacy implicit subject namespace."""
    legacy_id = _legacy_subject_id(metadata)
    stable_id = _annotation_stable_id(info, metadata)
    if original is not replacement:
        native = fitz.mupdf
        old_object = native.pdf_annot_obj(original.this)
        new_object = native.pdf_annot_obj(replacement.this)
        for key in ("NM", "Name"):
            native.pdf_dict_puts(new_object, key, native.pdf_dict_gets(old_object, key))
    if legacy_id and stable_id:
        return _encode_subject_metadata(stable_id, source, legacy_subject=True, **fields)
    if metadata.get("has_explicit_stable_id") or not stable_id:
        return _encode_subject_metadata(stable_id or str(uuid.uuid4()), source, **fields)
    return _encode_subject_metadata("", source, **fields)



def _validate_unique_annotation_ids(doc: Any) -> None:
    """Walk the open document once; never parse a second PDF or drop a comment.

    Reading info also flushes pending metadata before incremental saves, replacing
    the save path's former info-only traversal. Only IDs explicitly stored in encoded
    subject metadata count; the reader's legacy fallback identities may be shared.
    """
    seen: set[str] = set()
    for page in doc:
        for annot in page.annots():
            info = annot.info or {}
            metadata = _decode_subject_metadata(info.get("subject", ""))
            if not metadata["has_explicit_stable_id"]:
                continue
            stable_id = metadata["stable_id"]
            if not stable_id or is_annotation_type_name(stable_id):
                continue
            if stable_id in seen:
                raise DuplicateAnnotationIdError(stable_id)
            seen.add(stable_id)



def _encode_subject_metadata(
    stable_id: str,
    source: Optional[str],
    *,
    check_id: Optional[str] = None,
    original_source: Optional[str] = None,
    is_verdict: bool = False,
    icon: Optional[str] = None,
    drawing_style: Optional[str] = None,
    stroke_width: Optional[float] = None,
    stroke_opacity: Optional[float] = None,
    stroke_color_rgb: Optional[Sequence[int]] = None,
    textbox_color_rgb: Optional[Sequence[int]] = None,
    anchor_text: Optional[str] = None,
    legacy_subject: bool = False,
) -> str:
    """Encode stable ID and metadata into the PDF annotation subject field.

    A ``source`` of ``None`` (no recorded provenance) is stored as an empty token and read
    back as ``None``; it is never defaulted.
    """
    tokens = [source or ""]
    metadata_tokens: List[str] = []
    if is_verdict:
        metadata_tokens.append("V")
    if icon:
        metadata_tokens.append(f"I:{icon}")
    if check_id:
        metadata_tokens.append(f"C:{check_id}")
    if anchor_text:
        # base64 the verbatim phrase so it can contain any delimiter safely.
        encoded_anchor = base64.b64encode(anchor_text.encode("utf-8")).decode("ascii")
        metadata_tokens.append(f"A:{encoded_anchor}")
    if drawing_style:
        stroke_w = 2.0 if stroke_width is None else stroke_width
        stroke_o = 1.0 if stroke_opacity is None else stroke_opacity
        drawing_token = f"D:{drawing_style}:{stroke_w}:{stroke_o}"
        if stroke_color_rgb and len(stroke_color_rgb) == 3:
            drawing_token += (
                f":{','.join(str(component) for component in stroke_color_rgb)}"
            )
        metadata_tokens.append(drawing_token)
    if textbox_color_rgb and len(textbox_color_rgb) == 3:
        metadata_tokens.append(
            f"T:{','.join(str(component) for component in textbox_color_rgb)}"
        )

    if original_source is not None or metadata_tokens:
        tokens.append(original_source or "")
    tokens.extend(metadata_tokens)

    # An all-empty payload would decode as "no payload" and drop the explicit-id flag.
    payload = "|".join(tokens) or "|"
    if legacy_subject:
        return f"{stable_id}|" + payload
    encoded_payload = base64.b64encode(payload.encode("utf-8")).decode("ascii")
    return f"{stable_id}#{encoded_payload}"



def _flatten_points(obj: Any) -> Iterator[Tuple[float, float]]:
    """Yield (x, y) leaf points from an arbitrarily nested vertices structure.

    PyMuPDF exposes text-markup ``QuadPoints`` as ``annot.vertices`` in a shape
    that varies by version: a flat list of ``fitz.Point`` (4 per quad) in older
    builds, or a list of per-quad point groups in newer ones. Flattening first
    lets the caller chunk uniformly into 4-point quads.
    """
    if hasattr(obj, "x") and hasattr(obj, "y"):
        try:
            yield (float(obj.x), float(obj.y))
        except (TypeError, ValueError):
            return
        return
    if isinstance(obj, (list, tuple)):
        if len(obj) == 2 and all(isinstance(v, (int, float)) for v in obj):
            yield (float(obj[0]), float(obj[1]))
            return
        for sub in obj:
            yield from _flatten_points(sub)



def _is_translucent(opacity: Optional[float]) -> bool:
    """PyMuPDF reports -1 for an annotation without an opacity."""
    return opacity is not None and 0 <= opacity < 1


def _set_translucent(annot: Any, opacity: Optional[float]) -> None:
    """Give ``annot`` this opacity; a solid one is left untouched."""
    if _is_translucent(opacity):
        annot.set_opacity(opacity)


def _extract_markup_quads(annot: Any) -> List[List[float]]:
    """Extract per-line quad rects from a text-markup annotation.

    Highlights (and underline/strikeout/squiggly) store one quad per text line in
    ``QuadPoints``. Returns a list of ``[x0, y0, x1, y1]`` rects in the same
    top-left page space as ``BBox`` — one per highlighted line, in document order.
    Returns an empty list when no quad geometry is present.
    """
    vertices = getattr(annot, "vertices", None)
    if not vertices:
        return []

    points = list(_flatten_points(vertices))
    quads: List[List[float]] = []
    for i in range(0, len(points) - 3, 4):
        group = points[i : i + 4]
        xs = [p[0] for p in group]
        ys = [p[1] for p in group]
        quads.append([min(xs), min(ys), max(xs), max(ys)])
    return quads



class PDFAnnotator:
    """
    PDF annotator using PyMuPDF to add color-coded annotations.

    This class handles opening PDFs, adding various types of annotations
    (highlights, squiggly underlines, strikeouts, text notes), and saving
    the annotated PDFs.
    """

    def __init__(self, pdf_path: Union[Path, str]):
        """
        Initialize the annotator with a PDF file.

        Args:
            pdf_path: Path to the PDF file to annotate
        """
        self.pdf_path = Path(pdf_path)
        if not self.pdf_path.exists():
            raise FileNotFoundError(f"PDF not found: {self.pdf_path}")

        self.doc: Optional[fitz.Document] = None
        self._open()


    def _open(self) -> None:
        """Open the PDF document."""
        try:
            if not _looks_like_pdf_file(self.pdf_path):
                raise ValueError(f"Not a PDF file: {self.pdf_path}")
            self.doc = fitz.open(self.pdf_path)
            logger.info(f"Opened PDF: {self.pdf_path} ({self.doc.page_count} pages)")
        except Exception as e:
            logger.error(f"Failed to open PDF {self.pdf_path}: {e}")
            raise


    def close(self) -> None:
        """Close the PDF document."""
        if self.doc:
            self.doc.close()
            self.doc = None


    def __enter__(self) -> "PDFAnnotator":
        """Context manager entry."""
        return self


    def __exit__(
        self,
        exc_type: Optional[Type[BaseException]],
        exc_val: Optional[BaseException],
        exc_tb: Any,
    ) -> None:
        """Context manager exit."""
        self.close()


    def add_annotation(self, annotation: PDFAnnotation, *, textbox_rotation: int = 0) -> bool:
        """
        Add a single annotation to the PDF.

        Args:
            annotation: PDFAnnotation object with all details

        Returns:
            True if annotation was added successfully, False otherwise
        """
        if not self.doc:
            logger.error("PDF document not opened")
            return False

        if annotation.page_index >= self.doc.page_count:
            logger.error(
                f"Page {annotation.page_index} out of range "
                f"(PDF has {self.doc.page_count} pages)"
            )
            return False

        try:
            page = self.doc[annotation.page_index]
            rgb = annotation.get_rgb_color()

            # Add annotation based on type
            if annotation.kind == AnnotationType.HIGHLIGHT:
                # A phrase that wraps across lines is highlighted with one quad
                # per line so the highlight follows the text instead of covering
                # the whole paragraph block. ``quads`` are per-line rects in the
                # same top-left space as ``bbox``; fall back to the single union
                # rect when no per-line geometry was supplied.
                highlight_quads = getattr(annotation, "quads", None)
                if highlight_quads:
                    quads = [reading_quad(page, fitz.Rect(q.to_rect())) for q in highlight_quads]
                    annot = page.add_highlight_annot(quads)  # type: ignore[attr-defined]
                else:
                    annot = page.add_highlight_annot(  # type: ignore[attr-defined]
                        reading_quad(page, fitz.Rect(annotation.bbox.to_rect()))
                    )
                annot.set_colors(stroke=rgb)
                # Only when asked: the model's default is meant for note icons.
                if "opacity" in annotation.model_fields_set:
                    _set_translucent(annot, annotation.opacity)

            elif annotation.kind == AnnotationType.SQUIGGLY:
                rect = fitz.Rect(annotation.bbox.to_rect())
                annot = page.add_squiggly_annot(rect)  # type: ignore[attr-defined]
                annot.set_colors(stroke=rgb)

            elif annotation.kind == AnnotationType.STRIKEOUT:
                rect = fitz.Rect(annotation.bbox.to_rect())
                annot = page.add_strikeout_annot(rect)  # type: ignore[attr-defined]
                annot.set_colors(stroke=rgb)

            elif annotation.kind == AnnotationType.UNDERLINE:
                rect = fitz.Rect(annotation.bbox.to_rect())
                annot = page.add_underline_annot(rect)  # type: ignore[attr-defined]
                annot.set_colors(stroke=rgb)

            elif annotation.kind == AnnotationType.TEXT:
                # The sticky note needs only a position. Point is a class at runtime.
                position = fitz.Point(annotation.bbox.x0, annotation.bbox.y0)  # type: ignore[operator]
                # Use icon from annotation, default to "Comment" if not specified
                icon = getattr(annotation, "icon", None) or "Comment"
                annot = page.add_text_annot(  # type: ignore[attr-defined]
                    position,  # Position of note icon
                    annotation.format_comment(),
                    icon=icon,  # Add icon parameter
                )
                _keep_note_icon_centre_on_page(page, annot)
                # Set color for text notes to match the requested priority
                annot.set_colors(stroke=rgb)

                # Apply opacity if specified
                if hasattr(annotation, "opacity") and annotation.opacity is not None:
                    annot.set_opacity(annotation.opacity)
                    annot.update()  # Ensure opacity is persisted

            elif annotation.kind == AnnotationType.DRAWING:
                if not annotation.points or len(annotation.points) < 2:
                    logger.warning("Drawing annotation has no points, skipping")
                    return False

                # Convert points from PDF coords (bottom-left) to PyMuPDF coords (top-left)
                converted_points = [tuple(pdf_point_to_native(pt, page)) for pt in annotation.points]

                # Determine stroke properties
                width = annotation.stroke_width or (
                    2.0 if annotation.drawing_style == "pen" else 14.0
                )
                opacity = (
                    annotation.stroke_opacity
                    if annotation.stroke_opacity is not None
                    else (1.0 if annotation.drawing_style == "pen" else 0.35)
                )

                # Get color
                drawing_rgb = _rgb_ints_to_floats(annotation.stroke_color_rgb)
                if drawing_rgb:
                    rgb = drawing_rgb
                else:
                    rgb = annotation.get_rgb_color()

                # Create ink annotation (freehand drawing in PyMuPDF)
                annot = page.add_ink_annot([converted_points])  # type: ignore[attr-defined]
                annot.set_colors(stroke=rgb)
                annot.set_border(width=width)
                annot.set_opacity(opacity)
                annot.update()

            elif annotation.kind == AnnotationType.TEXTBOX:
                # Create a free text annotation (text box)
                pymupdf_rect = fitz.Rect(annotation.bbox.to_rect())

                text = annotation.comment or ""
                textbox_rgb = _rgb_ints_to_floats(annotation.stroke_color_rgb)
                if textbox_rgb:
                    text_color = textbox_rgb
                else:
                    text_color = (0.0, 0.0, 0.0)

                annot = _add_fitted_textbox(page, pymupdf_rect, text, text_color, textbox_rotation)
                annot.set_opacity(0.9)
                annot.update()

            else:
                logger.error(f"Unknown annotation type: {annotation.kind}")
                return False

            annot_id = str(getattr(annotation, "id", None) or uuid.uuid4())
            grader_name = getattr(annotation, "grader_name", None)

            annotation_source = getattr(annotation, "source", None)
            if annotation_source:
                try:
                    original_source = getattr(annotation, "original_source", None)
                    subject_value = _encode_subject_metadata(
                        annot_id,
                        annotation_source.value,
                        check_id=getattr(annotation, "check_id", None),
                        original_source=(
                            original_source.value
                            if original_source is not None
                            else None
                        ),
                        is_verdict=bool(getattr(annotation, "is_verdict", False)),
                        icon=getattr(annotation, "icon", None),
                        drawing_style=annotation.drawing_style,
                        stroke_width=annotation.stroke_width,
                        stroke_opacity=annotation.stroke_opacity,
                        stroke_color_rgb=annotation.stroke_color_rgb,
                        textbox_color_rgb=(
                            annotation.stroke_color_rgb
                            if annotation.kind == AnnotationType.TEXTBOX
                            else None
                        ),
                        anchor_text=getattr(annotation, "anchor_text", None),
                    )
                    _safe_set_info(annot, "subject", subject_value)
                    annot.update()
                    logger.debug(
                        "Stored annotation metadata in subject '%s' (xref=%s)",
                        subject_value,
                        getattr(annot, "xref", None),
                    )
                except Exception as source_error:
                    logger.warning(
                        "Failed to store source metadata for annotation %s: %s",
                        annot_id,
                        source_error,
                    )

            # Store the author in the "title" field (what PDF viewers display as author)
            created_origin = getattr(annotation, "original_source", None) or annotation_source
            author_title = _marker_author(
                grader_name,
                None,
                origin=getattr(created_origin, "value", created_origin),
            )
            if author_title:
                try:
                    grader_name_str = author_title
                    _safe_set_info(annot, "title", grader_name_str)
                    logger.debug(
                        "Stored grader_name in PDF annotation title field: '%s'",
                        grader_name_str,
                    )
                except Exception as e:
                    logger.error(
                        "[ANNOTATOR] Failed to store grader_name '%s' in title field: %s",
                        grader_name,
                        e,
                        exc_info=True,
                    )
            else:
                logger.warning(
                    "[ANNOTATOR] No grader_name provided - annotation will have no author attribution"
                )

            # Persist PDF timestamp tags for external viewer auditability.
            try:
                created_at = getattr(annotation, "created_at", None)
                modified_at = getattr(annotation, "modified_at", None) or created_at
                if created_at is not None:
                    _safe_set_info(
                        annot, "creationDate", _format_pdf_datetime(created_at)
                    )
                _safe_set_info(annot, "modDate", _format_pdf_datetime(modified_at))
            except Exception as date_error:
                logger.warning(
                    "Failed to store PDF timestamp metadata for annotation %s: %s",
                    annot_id,
                    date_error,
                )

            # Add comment to all annotation types (except text which has it built-in).
            # include_check_id MUST be False: the content is student-facing and the
            # check_id is already round-tripped via the subject metadata. This was a
            # dormant legacy True until text-anchored HIGHLIGHTs (a non-TEXT kind)
            # started rendering, at which point it leaked "[Q2-01]" onto every
            # highlight (2026-07-18 live-audit defect).
            if annotation.kind != AnnotationType.TEXT:
                formatted_comment = annotation.format_comment(include_check_id=False)
                if formatted_comment:
                    try:
                        _safe_set_info(annot, "content", formatted_comment)
                    except Exception as info_error:
                        logger.error(
                            "[ANNOTATOR] Failed to persist annotation content: %s",
                            info_error,
                        )

            # Update annotation appearance
            annot.update()

            logger.debug(
                f"Added {annotation.kind.value} annotation "
                f"(color={annotation.color.value}) on page {annotation.page_index}"
            )
            return True

        except Exception as e:
            logger.error(f"Failed to add annotation: {e}")
            return False


    def _extract_ink_points_pdf(
        self, annot: Any, page: Any
    ) -> List[List[float]]:
        """Extract ink annotation points in PDF-space coordinates."""
        paths = getattr(annot, "vertices", None)
        if not paths:
            legacy_paths = getattr(annot, "ink_list", None)
            if legacy_paths:
                paths = legacy_paths
        if not paths:
            return []

        first_path = paths[0] if isinstance(paths[0], (list, tuple)) else paths
        points: List[List[float]] = []
        for point in first_path:
            try:
                if hasattr(point, "x") and hasattr(point, "y"):
                    x_value = float(point.x)
                    y_value = float(point.y)
                else:
                    x_value = float(point[0])
                    y_value = float(point[1])
            except (IndexError, TypeError, ValueError):
                logger.debug("Skipping malformed ink point: %r", point)
                continue
            points.append(native_point_to_pdf([x_value, y_value], page))
        return points


    def _replace_drawing_annotation(
        self,
        page_index: int,
        annot: Any,
        annotation_identifier: str,
        new_points: Optional[List[List[float]]],
        new_stroke_color_rgb: Optional[List[int]],
        grader_name: Optional[str],
        new_source: Optional[str],
        new_is_verdict: Optional[bool],
    ) -> Union[bool, Tuple[bool, Optional[int], Optional[int]]]:
        """Replace an ink annotation to persist drawing point or color updates."""
        if self.doc is None:
            return False

        page = self.doc[page_index]
        info = annot.info or {}
        metadata = _decode_subject_metadata(info.get("subject", ""))
        current_points = self._extract_ink_points_pdf(annot, page)
        points_to_store = new_points or current_points
        if len(points_to_store) < 2:
            logger.error(
                "Cannot replace drawing annotation %s without at least 2 points",
                annotation_identifier,
            )
            return False

        stroke_rgb = new_stroke_color_rgb or metadata.get("stroke_color_rgb")
        stroke_rgb_float = _rgb_ints_to_floats(stroke_rgb)

        drawing_style = metadata.get("drawing_style") or "pen"
        stroke_width = metadata.get("stroke_width")
        if stroke_width is None:
            stroke_width = 14.0 if drawing_style == "highlighter" else 2.0
        stroke_opacity = metadata.get("stroke_opacity")
        if stroke_opacity is None:
            stroke_opacity = 0.35 if drawing_style == "highlighter" else 1.0

        converted_points = [tuple(pdf_point_to_native(point, page)) for point in points_to_store]

        try:
            new_annot = page.add_ink_annot([converted_points])  # type: ignore[attr-defined]
            if stroke_rgb_float:
                new_annot.set_colors(stroke=stroke_rgb_float)
            new_annot.set_border(width=stroke_width)
            new_annot.set_opacity(stroke_opacity)

            effective_source = new_source or metadata.get("source")
            original_source_to_store = _original_source_after_edit(
                metadata, effective_source
            )

            author_title = _marker_author(
                grader_name,
                info.get("title"),
                origin=_recorded_origin(metadata, new_source),
            )
            if author_title:
                _safe_set_info(new_annot, "title", author_title)

            subject_value = _encode_replacement_subject(
                annot, new_annot, info, metadata,
                effective_source,
                check_id=metadata.get("check_id"),
                original_source=original_source_to_store,
                is_verdict=(
                    bool(metadata.get("is_verdict"))
                    if new_is_verdict is None
                    else bool(new_is_verdict)
                ),
                icon=metadata.get("icon"),
                drawing_style=drawing_style,
                stroke_width=stroke_width,
                stroke_opacity=stroke_opacity,
                stroke_color_rgb=stroke_rgb,
            )
            _safe_set_info(new_annot, "subject", subject_value)

            creation_date = info.get("creationDate")
            if creation_date:
                _safe_set_info(new_annot, "creationDate", str(creation_date))
            _safe_set_info(new_annot, "modDate", _format_pdf_datetime())

            content = info.get("content")
            if content:
                _safe_set_info(new_annot, "content", str(content))

            new_annot.update()
            new_xref = new_annot.xref if hasattr(new_annot, "xref") else None
            page.delete_annot(annot)  # type: ignore[attr-defined]
            return (True, page_index, new_xref)
        except Exception as e:
            logger.error(
                "Failed to replace drawing annotation %s: %s", annotation_identifier, e
            )
            return False


    def _replace_highlight_annotation(
        self,
        page_index: int,
        annot: Any,
        annotation_identifier: str,
        new_quads: Optional[List[List[float]]],
        new_content: Optional[str],
        new_color: Optional[str],
        grader_name: Optional[str],
        new_source: Optional[str],
        new_is_verdict: Optional[bool],
        new_anchor_text: Optional[str],
    ) -> Union[bool, Tuple[bool, Optional[int], Optional[int]]]:
        """Recreate a text-anchored highlight with new per-line quads.

        Highlights are quad-based, so an extend/shorten edit that changes the
        highlighted span cannot be applied with ``set_rect``; the annotation is
        deleted and re-created with the new quad geometry while preserving its
        stable id, check_id, comment, verdict, grader, anchor phrase and colour.
        Returns ``(success, page_index, new_xref)`` so callers learn the
        recreated annotation's xref (PyMuPDF reassigns it).
        """
        if self.doc is None:
            return False

        page = self.doc[page_index]
        info = annot.info or {}
        metadata = _decode_subject_metadata(info.get("subject", ""))

        quad_source = new_quads if new_quads else _extract_markup_quads(annot)
        quad_rects: List[Any] = []
        for quad in quad_source or []:
            if isinstance(quad, (list, tuple)) and len(quad) >= 4:
                try:
                    quad_rects.append(
                        fitz.Rect(
                            float(quad[0]),
                            float(quad[1]),
                            float(quad[2]),
                            float(quad[3]),
                        )
                    )
                except (TypeError, ValueError):
                    continue
        if not quad_rects:
            # Never drop the annotation entirely; fall back to the union rect.
            if annot.rect:
                quad_rects = [fitz.Rect(annot.rect)]
            else:
                logger.error(
                    "Cannot replace highlight %s without geometry",
                    annotation_identifier,
                )
                return False

        if new_color is not None:
            color_map = {
                "red": (1.0, 0.0, 0.0),
                "amber": (1.0, 0.647, 0.0),
                "yellow": (1.0, 0.9, 0.0),
                "green": (0.0, 0.784, 0.0),
            }
            stroke_rgb = color_map.get(new_color.lower())
        else:
            stroke_rgb = None
        if stroke_rgb is None:
            old_colors = annot.colors or {}
            stroke_rgb = old_colors.get("stroke") or (1.0, 0.647, 0.0)

        try:
            new_annot = page.add_highlight_annot(  # type: ignore[attr-defined]
                [reading_quad(page, rect) for rect in quad_rects]
            )
            new_annot.set_colors(stroke=stroke_rgb)
            _set_translucent(new_annot, annot.opacity)

            effective_source = new_source or metadata.get("source")
            original_source_to_store = _original_source_after_edit(
                metadata, effective_source
            )

            author_title = _marker_author(
                grader_name,
                info.get("title"),
                origin=_recorded_origin(metadata, new_source),
            )
            if author_title:
                _safe_set_info(new_annot, "title", author_title)

            anchor_to_store = (
                new_anchor_text
                if new_anchor_text is not None
                else metadata.get("anchor_text")
            )

            subject_value = _encode_replacement_subject(
                annot, new_annot, info, metadata,
                effective_source,
                check_id=metadata.get("check_id"),
                original_source=original_source_to_store,
                is_verdict=(
                    bool(metadata.get("is_verdict"))
                    if new_is_verdict is None
                    else bool(new_is_verdict)
                ),
                icon=metadata.get("icon"),
                anchor_text=anchor_to_store,
            )
            _safe_set_info(new_annot, "subject", subject_value)

            creation_date = info.get("creationDate")
            if creation_date:
                _safe_set_info(new_annot, "creationDate", str(creation_date))
            _safe_set_info(new_annot, "modDate", _format_pdf_datetime())

            content = info.get("content") if new_content is None else new_content
            if content:
                _safe_set_info(new_annot, "content", str(content))

            new_annot.update()
            new_xref = new_annot.xref if hasattr(new_annot, "xref") else None
            page.delete_annot(annot)  # type: ignore[attr-defined]
            return (True, page_index, new_xref)
        except Exception as e:
            logger.error(
                "Failed to replace highlight annotation %s: %s",
                annotation_identifier,
                e,
            )
            return False


    def _replace_textbox_annotation(
        self,
        page_index: int,
        annot: Any,
        annotation_identifier: str,
        new_rect: Optional[Tuple[float, float, float, float]],
        new_content: Optional[str],
        new_stroke_color_rgb: Optional[List[int]],
        grader_name: Optional[str],
        new_source: Optional[str],
        new_is_verdict: Optional[bool],
    ) -> Union[bool, Tuple[bool, Optional[int], Optional[int]]]:
        """Fit FreeText while preserving the existing object when possible."""
        if self.doc is None:
            return False

        page = self.doc[page_index]
        info = annot.info or {}
        metadata = _decode_subject_metadata(info.get("subject", ""))
        rect = fitz.Rect(new_rect) if new_rect is not None else annot.rect

        textbox_rgb = new_stroke_color_rgb or metadata.get("textbox_color_rgb")
        font_name, font_size, native_color = _native_textbox_style(annot)
        text_color = _rgb_ints_to_floats(textbox_rgb) or native_color
        content = info.get("content", "") if new_content is None else new_content
        in_place = new_stroke_color_rgb is None

        try:
            if in_place:
                new_annot = annot
                if new_rect is not None:
                    new_annot.set_rect(_textbox_rect_on_page(page, rect))
            else:
                new_annot = _add_fitted_textbox(
                    page,
                    rect,
                    content,
                    text_color,
                    _textbox_rotation(annot),
                    font_name=font_name,
                    font_size=font_size,
                )
                new_annot.set_opacity(0.9)

            effective_source = new_source or metadata.get("source")
            original_source_to_store = _original_source_after_edit(
                metadata, effective_source
            )

            author_title = _marker_author(
                grader_name,
                info.get("title"),
                origin=_recorded_origin(metadata, new_source),
            )
            if author_title:
                _safe_set_info(new_annot, "title", author_title)

            subject_value = _encode_replacement_subject(
                annot, new_annot, info, metadata,
                effective_source,
                check_id=metadata.get("check_id"),
                original_source=original_source_to_store,
                is_verdict=(
                    bool(metadata.get("is_verdict"))
                    if new_is_verdict is None
                    else bool(new_is_verdict)
                ),
                icon=metadata.get("icon"),
                textbox_color_rgb=textbox_rgb,
            )
            _safe_set_info(new_annot, "subject", subject_value)

            creation_date = info.get("creationDate")
            if creation_date:
                _safe_set_info(new_annot, "creationDate", str(creation_date))
            _safe_set_info(new_annot, "modDate", _format_pdf_datetime())
            if content or in_place:
                _safe_set_info(new_annot, "content", str(content))

            if in_place:
                fitz.mupdf.pdf_dirty_annot(new_annot.this)
                fitz.mupdf.pdf_update_annot(new_annot.this)
                fit_existing_textboxes(self.doc)
            else:
                new_annot.update()
            new_xref = new_annot.xref if hasattr(new_annot, "xref") else None
            if not in_place:
                page.delete_annot(annot)  # type: ignore[attr-defined]
            return (True, page_index, new_xref)
        except Exception as e:
            logger.error(
                "Failed to replace textbox annotation %s: %s", annotation_identifier, e
            )
            return False

    def _find_annotation(
        self,
        *,
        annotation_id: Optional[str] = None,
        xref: Optional[int] = None,
        canonical: bool = False,
    ) -> Optional[Tuple[int, Any]]:
        """
        Locate an annotation either by its stable ID or legacy xref.

        ``canonical`` marks already-decoded metadata: reserved wire prefixes in
        that value are literal data and must not be parsed a second time.

        Handles various identifier formats:
        - UUID strings (e.g., "49cf44f5-4b1d-4699-b8c3-f9eb8f7710f0")
        - Simple IDs (e.g., "1", "Note:1")
        - XRef numbers
        """
        if not self.doc:
            logger.debug("Document not opened, cannot find annotation")
            return None

        search_id = str(annotation_id).strip() if annotation_id else None
        if not canonical and search_id and search_id.startswith(("xref:", "id:")):
            parsed_xref, search_id = self._parse_annotation_identifier(search_id)
            if parsed_xref is not None:
                xref = parsed_xref
        search_alias = (
            search_id.split(":", 1)[1].strip()
            if search_id and search_id.startswith(("Note:", "Text:"))
            else None
        )

        # Store positions, not native annotation wrappers whose page may expire
        # during the traversal. Reload the chosen page only after resolving it.
        matches: List[Tuple[int, int, Optional[int], bool]] = []
        aliases: List[Tuple[int, int, Optional[int], bool]] = []
        xref_match: Optional[Tuple[int, int, Optional[int], bool]] = None
        for page_idx in range(self.doc.page_count):
            page = self.doc[page_idx]
            for ordinal, annot in enumerate(page.annots()):  # type: ignore[attr-defined]
                try:
                    if hasattr(annot, "parent") and annot.parent is None:
                        continue
                except Exception:
                    logger.debug("Could not check annotation parent")
                info = annot.info or {}
                metadata = _decode_subject_metadata(info.get("subject", ""))
                stable_id = _annotation_stable_id(info, metadata)
                actual_xref = getattr(annot, "xref", None)
                exact = bool(search_id and stable_id == search_id)
                legacy_alias = bool(
                    search_id
                    and stable_id
                    and (
                        (search_alias and stable_id == search_alias)
                        or (
                            not metadata.get("has_explicit_stable_id")
                            and str(stable_id).startswith(("Note:", "Text:"))
                            and str(stable_id).split(":", 1)[1].strip()
                            in {search_id, search_alias}
                        )
                    )
                )
                entry = (
                    page_idx,
                    ordinal,
                    actual_xref,
                    bool(metadata.get("has_explicit_stable_id")),
                )
                if exact:
                    matches.append(entry)
                elif legacy_alias:
                    aliases.append(entry)
                if xref is not None and actual_xref == xref:
                    if not search_id or exact:
                        xref_match = entry
        if xref is None and not matches:
            matches = aliases

        explicit = [entry for entry in matches if entry[3]]
        # A wire pair identifies one object. A stale implicit pair must never
        # fall through to an unrelated explicit object sharing its native ID.
        # Unique explicit IDs can survive recreation through an unscoped ID.
        if xref is not None:
            chosen = xref_match
        elif len(explicit) == 1:
            chosen = explicit[0]
        elif explicit:
            return None
        elif len(matches) == 1:
            chosen = matches[0]
        else:
            return None
        if chosen is None:
            return None
        page_idx, ordinal, _, _ = chosen
        page = self.doc[page_idx]
        for index, annot in enumerate(page.annots()):  # type: ignore[attr-defined]
            if index == ordinal:
                return page_idx, annot
        return None

    def find_annotation_by_id(self, annotation_id: str) -> Optional[Tuple[int, object]]:
        return self._find_annotation(annotation_id=annotation_id)


    def find_annotation_by_xref(self, xref: int) -> Optional[Tuple[int, object]]:
        return self._find_annotation(xref=xref)


    def update_annotation_by_xref(
        self,
        xref: int,
        new_content: Optional[str] = None,
        new_rect: Optional[Tuple[float, float, float, float]] = None,
        new_color: Optional[str] = None,
        new_page_index: Optional[int] = None,
    ) -> Union[bool, Tuple[bool, Optional[int], Optional[int]]]:
        return self.update_annotation(
            annotation_identifier=str(xref),
            new_content=new_content,
            new_rect=new_rect,
            new_color=new_color,
            new_page_index=new_page_index,
        )


    @staticmethod
    def _parse_annotation_identifier(
        identifier: Optional[str],
    ) -> Tuple[Optional[int], Optional[str]]:
        """
        Parse annotation identifier into (xref, annotation_id) tuple.

        Handles formats:
        - "xref:123" -> (123, None)
        - "id:uuid-here" -> (None, "uuid-here")
        - "Note:1" -> (None, "Note:1")  # Exact ID before legacy prefix fallback
        - "123" -> (123, None)  # Pure numeric treated as xref
        - "uuid-string" -> (None, "uuid-string")  # Non-numeric treated as ID
        """
        if identifier is None:
            return None, None

        identifier_str = str(identifier).strip()
        if not identifier_str:
            return None, None

        xref = None
        annotation_id = None

        # Handle composite formats like "xref:123|id:uuid" or "xref:123|uuid"
        if (
            "xref:" in identifier_str
            or "id:" in identifier_str
            or "|" in identifier_str
        ):
            parts = identifier_str.split("|")
            for part in parts:
                part = part.strip()
                if not part:
                    continue
                if part.startswith("xref:"):
                    value = part.split(":", 1)[1]
                    if value:
                        try:
                            xref = int(value)
                            continue
                        except (TypeError, ValueError):
                            pass
                elif part.startswith("id:"):
                    value = part.split(":", 1)[1]
                    if value:
                        annotation_id = value
                        continue

                if xref is None:
                    try:
                        xref = int(part)
                        continue
                    except (TypeError, ValueError):
                        pass
                if annotation_id is None:
                    annotation_id = part

            return xref, annotation_id

        # A literal stable ID may itself start with Note:/Text:. The finder
        # tries that exact identity before considering a legacy type prefix.

        # Try pure numeric as xref
        try:
            return int(identifier_str), None
        except (TypeError, ValueError):
            # Non-numeric treated as stable ID
            return None, identifier_str

    def update_annotation(
        self,
        annotation_identifier: str,
        new_content: Optional[str] = None,
        new_rect: Optional[Tuple[float, float, float, float]] = None,
        new_color: Optional[str] = None,
        new_page_index: Optional[int] = None,
        grader_name: Optional[str] = None,
        new_source: Optional[str] = None,
        new_is_verdict: Optional[bool] = None,
        new_points: Optional[List[List[float]]] = None,
        new_stroke_color_rgb: Optional[List[int]] = None,
        new_quads: Optional[List[List[float]]] = None,
        new_anchor_text: Optional[str] = None,
    ) -> Union[bool, Tuple[bool, Optional[int], Optional[int]]]:
        """
        Update an existing annotation's content, position, color, and/or page using a stable ID or xref.

        When a teacher modifies another grader's annotation, it gets retagged with the teacher's name.

        Args:
            annotation_identifier: Stable annotation ID (preferred) or legacy/xref composite identifier
            new_content: New comment text (None to keep unchanged)
            new_rect: Optional new bounding box (x0, y0, x1, y1) in top-left page coordinates
                (None to keep unchanged)
            new_color: Optional new color/priority: "red", "amber", or "green" (None to keep unchanged)
            new_page_index: Optional new page index to move annotation to (None to keep on same page)
            grader_name: Display name with role of modifier (e.g., "Prof. Example (Teacher)")
            new_is_verdict: Optional verdict flag (None to keep unchanged)
            new_points: Optional updated drawing points in PDF coordinates
            new_stroke_color_rgb: Optional updated markup RGB color

        Returns:
            bool: True/False for in-place updates
            Tuple[bool, int, int]: (success, page_index, new_xref) for recreated or moved annotations

        Note (PDF-5 FIX): Cross-page moves return a tuple to provide the new xref
        after PyMuPDF reassigns it. Callers must check isinstance(result, tuple).
        """
        xref, annotation_id = self._parse_annotation_identifier(annotation_identifier)

        result = self._find_annotation(annotation_id=annotation_id, xref=xref, canonical=True)
        if not result:
            logger.error(
                "Annotation not found: identifier='%s' (xref=%s, id=%s)",
                annotation_identifier,
                xref,
                annotation_id,
            )
            return False

        # _find_annotation guarantees self.doc is not None when returning a result
        assert self.doc is not None  # nosec B101
        page_index, annot = result

        if new_page_index is not None:
            if new_page_index < 0 or new_page_index >= self.doc.page_count:
                logger.error(
                    "Target page %d out of range (PDF has %d pages)",
                    new_page_index,
                    self.doc.page_count,
                )
                return False

        # Refresh annotation reference from page to avoid "not bound to a page" error
        page = self.doc[page_index]
        annot_xref = annot.xref if hasattr(annot, "xref") else None

        if annot_xref:
            # Reload the annotation from the page using its xref
            fresh_annot = None
            for a in page.annots():  # type: ignore[attr-defined]
                if hasattr(a, "xref") and a.xref == annot_xref:
                    fresh_annot = a
                    break

            if fresh_annot:
                annot = fresh_annot
            else:
                logger.error("Failed to refresh annotation xref=%s", annot_xref)

        if (
            new_content is not None
            and textbox_content_error(new_content)
            and annot.type[0] == fitz.PDF_ANNOT_FREE_TEXT  # type: ignore[attr-defined]
        ):
            logger.error("Refusing textbox update containing a NUL character")
            return False

        try:
            _legacy_subject_id(_decode_subject_metadata((annot.info or {}).get("subject", "")))
        except ValueError:
            logger.error("Refusing annotation update with an unencodable legacy identity")
            return False

        new_source = _update_source(
            _decode_subject_metadata((annot.info or {}).get("subject", "")), new_source
        )

        # Auto-transfer ownership from AI to HUMAN if any field ACTUALLY changes
        # This ensures any human modification takes ownership. A marker that records no
        # source transfers too; it records HUMAN with no invented original_source.
        if new_source is None:
            info = annot.info or {}
            subject_metadata = _decode_subject_metadata(info.get("subject", ""))
            current_source = subject_metadata.get("source")
            if current_source in (None, "AI"):
                # Read current values to compare
                old_content = info.get("content", "")
                old_rect = (
                    tuple(annot.rect) if hasattr(annot, "rect") and annot.rect else None
                )

                # Determine current color name from RGB stroke
                old_colors = annot.colors or {}
                old_stroke = old_colors.get("stroke")
                current_color_name = _color_name_from_rgb(old_stroke)

                # Check if anything ACTUALLY changed
                content_changed = (
                    new_content is not None
                    and new_content.strip() != (old_content or "").strip()
                )
                color_changed = (
                    new_color is not None
                    and current_color_name is not None
                    and new_color.lower() != current_color_name
                )
                position_changed = (
                    new_rect is not None
                    and old_rect is not None
                    and tuple(new_rect) != old_rect
                )
                page_changed = (
                    new_page_index is not None and new_page_index != page_index
                )
                old_points = None
                if new_points is not None:
                    try:
                        old_points = self._extract_ink_points_pdf(
                            annot,
                            page,
                        )
                    except Exception:
                        old_points = None
                points_changed = new_points is not None and (
                    old_points is None
                    or [
                        [round(float(pt[0]), 3), round(float(pt[1]), 3)]
                        for pt in new_points
                    ]
                    != [
                        [round(float(pt[0]), 3), round(float(pt[1]), 3)]
                        for pt in old_points
                    ]
                )

                quads_changed = new_quads is not None
                anchor_changed = new_anchor_text is not None
                rgb_changed = new_stroke_color_rgb is not None and [
                    int(component) for component in new_stroke_color_rgb
                ] != _current_markup_rgb(annot, subject_metadata)

                # Transfer ownership if ANY field actually changed
                if (
                    content_changed
                    or color_changed
                    or position_changed
                    or page_changed
                    or points_changed
                    or quads_changed
                    or anchor_changed
                    or rgb_changed
                ):
                    new_source = "HUMAN"
                    logger.info(
                        "Auto-transferring ownership to HUMAN for annotation %s "
                        "(content=%s, color=%s, position=%s, page=%s, points=%s, "
                        "quads=%s, anchor=%s, rgb=%s)",
                        annotation_identifier,
                        content_changed,
                        color_changed,
                        position_changed,
                        page_changed,
                        points_changed,
                        quads_changed,
                        anchor_changed,
                        rgb_changed,
                    )

        # Defensive: a same-page rect update on a multi-line text-anchored
        # highlight that does NOT supply new_quads must not collapse its per-line
        # geometry into a single union box (the recreate branch below rebuilds a
        # highlight from one rect). Preserve the existing quads so the highlight
        # stays anchored line-by-line. Anchored highlights are never moved
        # cross-page via the UI (they are tethered), so the cross-page path is
        # left untouched.
        _annot_type_code_pre = annot.type[0] if hasattr(annot, "type") else None
        _is_cross_page_move = (
            new_page_index is not None and new_page_index != page_index
        )
        if (
            _annot_type_code_pre == fitz.PDF_ANNOT_HIGHLIGHT  # type: ignore[attr-defined]
            and new_quads is None
            and new_rect is not None
            and not _is_cross_page_move
        ):
            _existing_quads = _extract_markup_quads(annot)
            if len(_existing_quads) > 1:
                new_quads = _existing_quads
                new_rect = None

        # Check if moving to a different page
        if new_page_index is not None and new_page_index != page_index:
            logger.info(
                "Moving annotation %s from page %d to page %d",
                annotation_identifier,
                page_index,
                new_page_index,
            )
            move_result = self._move_annotation_to_page(
                page_index,
                annot,
                new_page_index,
                new_content,
                new_rect,
                new_color,
                annotation_id,
                grader_name,
                new_source,
                new_is_verdict,
                new_points,
                new_stroke_color_rgb,
            )
            if isinstance(move_result, tuple):
                return move_result
            return move_result

        try:
            annot_type_code = annot.type[0] if hasattr(annot, "type") else None

            # Extend/shorten of a text-anchored highlight ships new per-line quads
            # (and possibly a new anchor phrase). Highlights are quad-based, so
            # this recreates the annotation with the new geometry rather than
            # resizing a single rect.
            if annot_type_code == fitz.PDF_ANNOT_HIGHLIGHT and (  # type: ignore[attr-defined]
                new_quads is not None or new_anchor_text is not None
            ):
                return self._replace_highlight_annotation(
                    page_index,
                    annot,
                    annotation_identifier,
                    new_quads,
                    new_content,
                    new_color,
                    grader_name,
                    new_source,
                    new_is_verdict,
                    new_anchor_text,
                )

            if annot_type_code == fitz.PDF_ANNOT_INK and (  # type: ignore[attr-defined]
                new_points is not None or new_stroke_color_rgb is not None
            ):
                return self._replace_drawing_annotation(
                    page_index,
                    annot,
                    annotation_identifier,
                    new_points,
                    new_stroke_color_rgb,
                    grader_name,
                    new_source,
                    new_is_verdict,
                )

            if annot_type_code == fitz.PDF_ANNOT_FREE_TEXT and (  # type: ignore[attr-defined]
                new_stroke_color_rgb is not None
                or new_content is not None
                or new_rect is not None
            ):
                return self._replace_textbox_annotation(
                    page_index,
                    annot,
                    annotation_identifier,
                    new_rect,
                    new_content,
                    new_stroke_color_rgb,
                    grader_name,
                    new_source,
                    new_is_verdict,
                )

            if new_rect is not None and annot_type_code in {
                fitz.PDF_ANNOT_HIGHLIGHT,  # type: ignore[attr-defined]
                fitz.PDF_ANNOT_SQUIGGLY,  # type: ignore[attr-defined]
                fitz.PDF_ANNOT_STRIKE_OUT,  # type: ignore[attr-defined]
                fitz.PDF_ANNOT_UNDERLINE,  # type: ignore[attr-defined]
            }:
                target_page_idx = (
                    new_page_index
                    if new_page_index is not None
                    else page_index
                )
                move_result = self._move_annotation_to_page(
                    page_index,
                    annot,
                    target_page_idx,
                    new_content,
                    new_rect,
                    new_color,
                    annotation_id,
                    grader_name,
                    new_source,
                    new_is_verdict,
                    new_points,
                    new_stroke_color_rgb,
                )
                # Preserve full tuple return (success, target_page, new_xref)
                # so callers can learn the recreated annotation's xref.
                return move_result

            # Update content if provided
            if new_content is not None:
                _safe_set_info(annot, "content", new_content)
                annot.update()

            # Update rect if provided
            if new_rect is not None:
                annot.set_rect(_moved_rect(page, annot, fitz.Rect(*new_rect)))
                _keep_note_icon_centre_on_page(page, annot)
                annot.update()

            # Update color if provided
            if new_color is not None:
                color_map = {
                    "red": (1.0, 0.0, 0.0),
                    "amber": (1.0, 0.647, 0.0),
                    "yellow": (1.0, 0.9, 0.0),
                    "green": (0.0, 0.784, 0.0),
                }
                rgb = color_map.get(new_color.lower())
                if rgb:
                    annot.set_colors(stroke=rgb)
                    annot.update()
                    logger.debug(
                        "Updated annotation %s color to %s (%s)",
                        annotation_identifier,
                        new_color,
                        rgb,
                    )
                else:
                    logger.warning(
                        "Unknown color '%s', skipping color update", new_color
                    )

            # Retag annotation with modifier's grader name (AI markers stay "AEMS")
            if grader_name is not None:
                try:
                    retag_metadata = _decode_subject_metadata(
                        (annot.info or {}).get("subject", "")
                    )
                    _safe_set_info(
                        annot,
                        "title",
                        _marker_author(
                            grader_name,
                            None,
                            origin=_recorded_origin(retag_metadata, new_source),
                        ),
                    )
                    annot.update()
                    logger.info(
                        "Retagged annotation %s with grader name: %s",
                        annotation_identifier,
                        grader_name,
                    )
                except Exception as e:
                    logger.error(
                        "FAILED to update grader_name in title field: %s",
                        e,
                        exc_info=True,
                    )

            try:
                _safe_set_info(annot, "modDate", _format_pdf_datetime())
                annot.update()
            except Exception as date_error:
                logger.warning(
                    "Failed to update modDate for annotation %s: %s",
                    annotation_identifier,
                    date_error,
                )

            # Update source and/or verdict in subject field using base64 encoding: UUID#<base64-encoded-source>
            if new_source is not None or new_is_verdict is not None:
                try:
                    info = annot.info or {}
                    subject_metadata = _decode_subject_metadata(info.get("subject", ""))

                    source_to_store = (
                        new_source
                        if new_source is not None
                        else subject_metadata.get("source")
                    )
                    original_source_to_store = _original_source_after_edit(
                        subject_metadata, source_to_store
                    )
                    is_verdict_to_store = (
                        bool(subject_metadata.get("is_verdict"))
                        if new_is_verdict is None
                        else bool(new_is_verdict)
                    )

                    new_subject = _encode_replacement_subject(
                        annot, annot, info, subject_metadata,
                        source_to_store,
                        check_id=subject_metadata.get("check_id"),
                        original_source=original_source_to_store,
                        is_verdict=is_verdict_to_store,
                        icon=subject_metadata.get("icon"),
                        drawing_style=subject_metadata.get("drawing_style"),
                        stroke_width=subject_metadata.get("stroke_width"),
                        stroke_opacity=subject_metadata.get("stroke_opacity"),
                        stroke_color_rgb=subject_metadata.get("stroke_color_rgb"),
                        textbox_color_rgb=subject_metadata.get("textbox_color_rgb"),
                        # Preserve the highlight's anchor phrase across a
                        # source-only ownership transfer / verdict toggle.
                        anchor_text=subject_metadata.get("anchor_text"),
                    )

                    _safe_set_info(annot, "subject", new_subject)
                    annot.update()

                    # Force refresh annotation info - PyMuPDF may cache it
                    # Reload annotation from page to get fresh info dict
                    if annot_xref:
                        fresh_annot = None
                        for a in page.annots():  # type: ignore[attr-defined]
                            if hasattr(a, "xref") and a.xref == annot_xref:
                                fresh_annot = a
                                break
                        if fresh_annot:
                            annot = fresh_annot
                            info_after = annot.info or {}
                            source_from_subject = _decode_subject_metadata(
                                info_after.get("subject", "")
                            ).get("source")

                            logger.debug(
                                "Source after refresh: %s (from subject), Full info keys: %s",
                                source_from_subject,
                                list(info_after.keys()),
                            )
                            # Verify source was actually set
                            if source_from_subject != source_to_store:
                                logger.error(
                                    "CRITICAL: Source not set correctly! Expected %s, got %s (from subject: %s)",
                                    source_to_store,
                                    source_from_subject,
                                    str(info_after.get("subject", ""))[:50] or "None",
                                )

                    logger.info(
                        "Updated annotation %s source to %s",
                        annotation_identifier,
                        new_source,
                    )
                except Exception as e:
                    logger.error("FAILED to update source: %s", e, exc_info=True)
                    return False

            logger.debug(
                "Updated annotation %s on page %s (content=%s, rect=%s, color=%s, grader=%s, source=%s)",
                annotation_identifier,
                page_index,
                "updated" if new_content is not None else "unchanged",
                "updated" if new_rect is not None else "unchanged",
                "updated" if new_color is not None else "unchanged",
                "updated" if grader_name is not None else "unchanged",
                "updated" if new_source is not None else "unchanged",
            )
            return True

        except Exception as e:
            logger.error("Failed to update annotation %s: %s", annotation_identifier, e)
            return False


    def _move_annotation_to_page(
        self,
        old_page_index: int,
        annot: Any,
        new_page_index: int,
        new_content: Optional[str],
        new_rect: Optional[Tuple[float, float, float, float]],
        new_color: Optional[str],
        stable_id: Optional[str],
        grader_name: Optional[str] = None,
        new_source: Optional[str] = None,
        new_is_verdict: Optional[bool] = None,
        new_points: Optional[List[List[float]]] = None,
        new_stroke_color_rgb: Optional[List[int]] = None,
    ) -> Union[bool, Tuple[bool, Optional[int], Optional[int]]]:
        """
        Move an annotation from one page to another by deleting and recreating it.

        Args:
            old_page_index: Source page index
            annot: Annotation object to move
            new_page_index: Target page index
            new_content: Optional new content
            new_rect: Optional new rect (required for move)
            new_color: Optional new color
            stable_id: Stable ID to preserve
            grader_name: Grader name to preserve or update
            new_source: Optional new source (AI or HUMAN)

        Returns:
            Tuple (success: bool, new_page_index: int | None, new_xref: int | None)
        """
        try:
            # Ensure document is open
            if self.doc is None:
                logger.error("Document not open, cannot move annotation")
                return (False, None, None)

            # Validate target page
            if new_page_index >= self.doc.page_count or new_page_index < 0:
                logger.error(
                    "Target page %d out of range (PDF has %d pages)",
                    new_page_index,
                    self.doc.page_count,
                )
                return (False, None, None)

            # Extract annotation properties
            info = annot.info or {}
            old_content = info.get("content", "")
            content = new_content if new_content is not None else old_content

            # Preserve grader_name from old annotation if not provided
            if grader_name is None:
                title_value = info.get("title")

                grader_name = title_value if title_value else None

            # Get annotation type
            annot_type_code = annot.type[0] if hasattr(annot, "type") else None
            annot_type = annot.type[1] if hasattr(annot, "type") else "Text"
            annot_type_name = str(annot_type).replace(" ", "").lower()
            is_text = (
                annot_type_code == fitz.PDF_ANNOT_TEXT or annot_type_name == "text"  # type: ignore[attr-defined]
            )
            is_freetext = (
                annot_type_code == fitz.PDF_ANNOT_FREE_TEXT  # type: ignore[attr-defined]
                or annot_type_name
                in {
                    "freetext",
                    "textbox",
                }
            )
            is_ink = annot_type_code == fitz.PDF_ANNOT_INK or annot_type_name in {  # type: ignore[attr-defined]
                "ink",
                "drawing",
            }

            # Get colors
            old_colors = annot.colors or {}
            old_stroke = old_colors.get("stroke", (1.0, 0.647, 0.0))  # Default amber

            # Determine RGB for new annotation
            if new_color:
                color_map = {
                    "red": (1.0, 0.0, 0.0),
                    "amber": (1.0, 0.647, 0.0),
                    "yellow": (1.0, 0.9, 0.0),
                    "green": (0.0, 0.784, 0.0),
                }
                rgb = color_map.get(new_color.lower(), old_stroke)
            else:
                rgb = old_stroke

            # Get rect (use new_rect if provided, otherwise use old rect)
            if new_rect:
                rect = fitz.Rect(new_rect)
            else:
                rect = (
                    fitz.Rect(annot.rect)
                    if isinstance(annot.rect, tuple)
                    else annot.rect
                )

            # Preserve or generate a stable ID
            subject_metadata = _decode_subject_metadata(info.get("subject", ""))
            candidate_id = (
                stable_id
                or subject_metadata.get("stable_id")
                or info.get("name")
                or info.get("id")
                or info.get("title")
            )
            preserved_id = (
                None if is_annotation_type_name(candidate_id) else candidate_id
            )
            effective_drawing_style = subject_metadata.get("drawing_style")
            effective_stroke_width = subject_metadata.get("stroke_width")
            effective_stroke_opacity = subject_metadata.get("stroke_opacity")

            logger.debug(
                "Moving %s from page %d to %d",
                annot_type,
                old_page_index,
                new_page_index,
            )

            # Get target page
            target_page = self.doc[new_page_index]

            # Create new annotation on target page
            new_annot = None
            if annot_type_name == "highlight":
                new_annot = target_page.add_highlight_annot(  # type: ignore[attr-defined]
                    reading_quad(target_page, fitz.Rect(rect))
                )
                _set_translucent(new_annot, annot.opacity)
            elif annot_type_name == "squiggly":
                new_annot = target_page.add_squiggly_annot(rect)  # type: ignore[attr-defined]
            elif annot_type_name == "strikeout":
                new_annot = target_page.add_strikeout_annot(rect)  # type: ignore[attr-defined]
            elif annot_type_name == "underline":
                new_annot = target_page.add_underline_annot(rect)  # type: ignore[attr-defined]
            elif is_text:
                position = fitz.Point(rect.x0, rect.y0)  # type: ignore[operator]
                icon = subject_metadata.get("icon") or "Note"
                new_annot = target_page.add_text_annot(position, content, icon=icon)  # type: ignore[attr-defined]
                _keep_note_icon_centre_on_page(target_page, new_annot)
                source_opacity = getattr(annot, "opacity", None)
                if source_opacity is not None:
                    try:
                        new_annot.set_opacity(float(source_opacity))
                    except (TypeError, ValueError):
                        pass
            elif is_freetext:
                textbox_rgb = new_stroke_color_rgb or subject_metadata.get(
                    "textbox_color_rgb"
                )
                font_name, font_size, native_color = _native_textbox_style(annot)
                text_color = _rgb_ints_to_floats(textbox_rgb) or native_color
                new_rotation = (
                    _textbox_rotation(annot)
                    + target_page.rotation  # type: ignore[attr-defined]
                    - self.doc[old_page_index].rotation  # type: ignore[attr-defined]
                ) % 360
                new_annot = _add_fitted_textbox(
                    target_page,
                    rect,
                    content,
                    text_color,
                    new_rotation,
                    font_name=font_name,
                    font_size=font_size,
                )
                new_annot.set_opacity(0.9)
            elif is_ink:
                source_page = self.doc[old_page_index]
                points_to_store = new_points or self._extract_ink_points_pdf(
                    annot, source_page
                )
                if len(points_to_store) < 2:
                    annot_ref = preserved_id or (
                        str(annot.xref)
                        if hasattr(annot, "xref") and annot.xref
                        else "unknown"
                    )
                    logger.error(
                        "Cannot move drawing annotation %s without at least 2 points",
                        annot_ref,
                    )
                    return (False, None, None)

                stroke_rgb = new_stroke_color_rgb or subject_metadata.get(
                    "stroke_color_rgb"
                )
                stroke_rgb_float = _rgb_ints_to_floats(stroke_rgb)
                effective_drawing_style = effective_drawing_style or "pen"
                if effective_stroke_width is None:
                    effective_stroke_width = (
                        14.0 if effective_drawing_style == "highlighter" else 2.0
                    )
                if effective_stroke_opacity is None:
                    effective_stroke_opacity = (
                        0.35 if effective_drawing_style == "highlighter" else 1.0
                    )

                converted_points = [
                    tuple(pdf_point_to_native(point, target_page))
                    for point in points_to_store
                ]
                new_annot = target_page.add_ink_annot([converted_points])  # type: ignore[attr-defined]
                if stroke_rgb_float:
                    new_annot.set_colors(stroke=stroke_rgb_float)
                new_annot.set_border(width=effective_stroke_width)
                new_annot.set_opacity(effective_stroke_opacity)
            else:
                position = fitz.Point(rect.x0, rect.y0)  # type: ignore[operator]
                new_annot = target_page.add_text_annot(position, content)  # type: ignore[attr-defined]
                _keep_note_icon_centre_on_page(target_page, new_annot)

            if not new_annot:
                logger.error("Failed to create annotation on target page")
                return (False, None, None)

            # Set colors on the new annotation
            if not is_freetext and not is_ink:
                try:
                    new_annot.set_colors(stroke=rgb)
                except Exception as e:
                    logger.warning("Failed to set color: %s", e)

            # Set content for non-text annotations
            if not is_text and content:
                try:
                    _safe_set_info(new_annot, "content", content)
                except Exception as e:
                    logger.warning("Could not set content: %s", e)

            # Store UUID and source/verdict metadata in "subject" field (base64 encoded)
            try:
                if not preserved_id:
                    preserved_id = str(uuid.uuid4())
                source_to_set = new_source or subject_metadata.get("source")
                original_source_to_set = subject_metadata.get("original_source")
                if new_source == "HUMAN" and not original_source_to_set:
                    original_source_to_set = subject_metadata.get("source")

                effective_stroke_color_rgb = (
                    (new_stroke_color_rgb or subject_metadata.get("stroke_color_rgb"))
                    if is_ink
                    else subject_metadata.get("stroke_color_rgb")
                )
                effective_textbox_color_rgb = (
                    (new_stroke_color_rgb or subject_metadata.get("textbox_color_rgb"))
                    if is_freetext
                    else subject_metadata.get("textbox_color_rgb")
                )

                new_subject = _encode_replacement_subject(
                    annot, new_annot, info, subject_metadata,
                    source_to_set,
                    check_id=subject_metadata.get("check_id"),
                    original_source=original_source_to_set,
                    is_verdict=(
                        bool(subject_metadata.get("is_verdict"))
                        if new_is_verdict is None
                        else bool(new_is_verdict)
                    ),
                    icon=subject_metadata.get("icon"),
                    drawing_style=effective_drawing_style,
                    stroke_width=effective_stroke_width,
                    stroke_opacity=effective_stroke_opacity,
                    stroke_color_rgb=effective_stroke_color_rgb,
                    textbox_color_rgb=effective_textbox_color_rgb,
                    # Preserve a highlight's anchor phrase when the annotation is
                    # recreated (cross-page move / general update path).
                    anchor_text=subject_metadata.get("anchor_text"),
                )
                _safe_set_info(new_annot, "subject", new_subject)
            except Exception as e:
                logger.error(
                    "Failed to set UUID/source in subject field: %s", e, exc_info=True
                )
                return (False, None, None)

            # Store the author in the "title" field (AI markers stay "AEMS")
            moved_title = _marker_author(
                grader_name,
                info.get("title"),
                origin=_recorded_origin(subject_metadata, new_source),
            )
            if moved_title:
                try:
                    _safe_set_info(new_annot, "title", moved_title)
                except Exception as e:
                    logger.error(
                        "Failed to set grader_name on moved annotation: %s",
                        e,
                        exc_info=True,
                    )

            # Preserve creation date when moving; always refresh modification time.
            try:
                existing_creation_date = info.get("creationDate")
                if existing_creation_date:
                    _safe_set_info(
                        new_annot, "creationDate", str(existing_creation_date)
                    )
                else:
                    _safe_set_info(new_annot, "creationDate", _format_pdf_datetime())
                _safe_set_info(new_annot, "modDate", _format_pdf_datetime())
            except Exception as date_error:
                logger.warning(
                    "Failed to store timestamp metadata on moved annotation: %s",
                    date_error,
                )

            # Update the new annotation
            new_annot.update()

            # Get the new annotation's xref BEFORE deleting the old one
            new_xref = new_annot.xref if hasattr(new_annot, "xref") else None

            # Delete old annotation from source page
            old_page = self.doc[old_page_index]
            try:
                old_page.delete_annot(annot)  # type: ignore[attr-defined]
            except Exception as e:
                logger.error("Failed to delete annotation from source page: %s", e)

            return (True, new_page_index, new_xref)

        except Exception as e:
            logger.error("Failed to move annotation: %s", e)
            return (False, None, None)


    def delete_annotation_by_xref(self, xref: int) -> bool:
        return self.delete_annotation(annotation_identifier=str(xref))


    def delete_annotation(self, annotation_identifier: str) -> bool:
        """
        Delete an annotation using its stable ID or xref number.

        Args:
            annotation_identifier: Stable annotation ID or legacy xref value

        Returns:
            True if deleted successfully, False otherwise
        """
        xref, annotation_id = self._parse_annotation_identifier(annotation_identifier)

        result = self._find_annotation(annotation_id=annotation_id, xref=xref, canonical=True)
        if not result:
            logger.warning("Annotation %s not found", annotation_identifier)
            return False

        page_index, annot = result

        try:
            # Refresh annotation reference from page
            if self.doc is None:
                logger.error("Document is not open")
                return False
            page = self.doc[page_index]
            annot_xref = annot.xref if hasattr(annot, "xref") else None

            if annot_xref:
                try:
                    annot = page.load_annot(annot_xref)  # type: ignore[attr-defined]
                except Exception as refresh_error:
                    logger.error(
                        "Failed to refresh annotation xref=%s for deletion: %s",
                        annot_xref,
                        refresh_error,
                    )
                    return False

                if annot is None:
                    logger.error(
                        "Failed to refresh annotation xref=%s for deletion", annot_xref
                    )
                    return False

            page.delete_annot(annot)  # type: ignore[attr-defined]
            logger.info(
                "Deleted annotation %s from page %d", annotation_identifier, page_index
            )
            return True

        except Exception as e:
            logger.error("Failed to delete annotation %s: %s", annotation_identifier, e)
            return False


    def add_annotations(self, annotations: List[PDFAnnotation]) -> int:
        """
        Add multiple annotations to the PDF.

        Args:
            annotations: List of PDFAnnotation objects

        Returns:
            Number of annotations successfully added
        """
        count = 0
        for annotation in annotations:
            if self.add_annotation(annotation):
                count += 1
        return count


    def save(self, output_path: Optional[Union[Path, str]] = None) -> Path:
        """
        Save the annotated PDF.

        Args:
            output_path: Path to save the annotated PDF. If None, overwrites original.

        Returns:
            Path to the saved PDF

        Raises:
            DuplicateAnnotationIdError: Two annotations share a stable ID, even
                across pages or AI/HUMAN sources. Neither the source nor an
                existing output file is written; no comments are removed.
        """
        if not self.doc:
            raise RuntimeError("PDF document not opened")

        if output_path is None:
            output_path = self.pdf_path
        else:
            output_path = Path(output_path)

        # Ensure output directory exists
        output_path.parent.mkdir(parents=True, exist_ok=True)

        try:
            _validate_unique_annotation_ids(self.doc)
            failed_xrefs: set[int] = set()
            fit_existing_textboxes(self.doc, failed_xrefs=failed_xrefs)
            if embed_textbox_sans is not None and textbox_sans_font_xref is not None:
                notation_font_xref = cache(partial(textbox_sans_font_xref, self.doc))
                # Document iterates via __getitem__.
                for page in self.doc:  # type: ignore[attr-defined]
                    for annot in page.annots(
                        types=(fitz.PDF_ANNOT_FREE_TEXT,),  # type: ignore[attr-defined]
                    ):
                        if annot.xref in failed_xrefs:
                            continue
                        da = self.doc.xref_get_key(annot.xref, "DA")[1]
                        if re.search(r"/(?:Helv|Helvetica)\s", da, re.IGNORECASE):
                            try:
                                embed_textbox_sans(
                                    annot, annot.info.get("content", ""), notation_font_xref
                                )
                            except Exception:
                                logger.warning(
                                    "Could not embed notation font for textbox xref %s. "
                                    "Keeping native appearance.",
                                    annot.xref,
                                    exc_info=True,
                                )
            _scale_note_icons(self.doc)
            output_resolved = output_path.resolve()
            source_resolved = self.pdf_path.resolve()
            # Use incremental save if overwriting, or full save if new file
            if output_resolved == source_resolved:
                self.doc.save(
                    str(output_path),
                    incremental=True,
                    encryption=fitz.PDF_ENCRYPT_KEEP,  # type: ignore[attr-defined]
                )
            else:
                self.doc.save(str(output_path), garbage=1, deflate=True)

            logger.info(f"Saved annotated PDF: {output_path}")
            return output_path

        except Exception as e:
            logger.error(f"Failed to save PDF to {output_path}: {e}")
            raise

    def get_annotations_on_page(self, page_index: int) -> List[dict]:
        """
        Get existing annotations on a page with stable xref identifiers.

        Args:
            page_index: Page number (0-indexed)

        Returns:
            List of annotation dictionaries with type, rect, color, content, xref, page_index.
            Rect coordinates use the same top-left origin space as `BBox`.
        """
        if not self.doc:
            logger.error("PDF document not opened")
            return []

        if page_index >= self.doc.page_count:
            logger.warning(f"Page {page_index} out of range")
            return []

        page = self.doc[page_index]
        annotations = []

        for annot in page.annots():  # type: ignore[attr-defined]
            try:
                info = annot.info or {}

                # Map color to our color names
                colors = annot.colors or {}
                stroke = colors.get("stroke", (0, 0, 0))
                color = _color_name_from_rgb(stroke)

                subject_metadata = _decode_subject_metadata(info.get("subject", ""))
                stable_id = _annotation_stable_id(info, subject_metadata)

                grader_name = info.get("title")

                # Combine xref and stable_id for maximum compatibility
                xref = getattr(annot, "xref", None)
                if stable_id and xref:
                    combined_id = f"xref:{xref}|id:{stable_id}"
                elif stable_id:
                    combined_id = stable_id
                elif xref:
                    combined_id = str(xref)
                else:
                    combined_id = None

                edit_rect = annotation_rect(page, annot, drawn=False)
                rect = list(edit_rect) if edit_rect else None
                # Determine annotation type, with special handling for ink/freetext
                annot_type_str: str = (
                    annot.type[1] if hasattr(annot, "type") else "Unknown"
                )
                extra_fields: dict[str, Any] = {}
                if annot_type_str == "Text" and page.rotation:  # type: ignore[attr-defined]
                    extra_fields["display_rect"] = list(annotation_rect(page, annot))

                if hasattr(annot, "type") and annot.type[0] == fitz.PDF_ANNOT_INK:  # type: ignore[attr-defined]
                    annot_type_str = "drawing"
                    try:
                        pdf_points = self._extract_ink_points_pdf(annot, page)
                        if pdf_points:
                            extra_fields["points"] = pdf_points
                    except Exception as e:
                        logger.warning("Failed to extract ink points: %s", e)

                elif (
                    hasattr(annot, "type") and annot.type[0] == fitz.PDF_ANNOT_FREE_TEXT  # type: ignore[attr-defined]
                ):
                    annot_type_str = "textbox"
                    extra_fields["rotation"] = _textbox_rotation(annot)
                    if subject_metadata.get("textbox_color_rgb"):
                        extra_fields["stroke_color_rgb"] = subject_metadata[
                            "textbox_color_rgb"
                        ]

                # Text-anchored highlights carry per-line quad geometry (read
                # back from native QuadPoints) plus the verbatim anchor phrase so
                # the interactive UI can render per-line boxes and re-anchor on
                # extend/shorten.
                if (
                    hasattr(annot, "type")
                    and annot.type[0] == fitz.PDF_ANNOT_HIGHLIGHT  # type: ignore[attr-defined]
                ):
                    markup_quads = _extract_markup_quads(annot)
                    if markup_quads:
                        extra_fields["quads"] = markup_quads
                    if _is_translucent(annot.opacity):
                        extra_fields["opacity"] = round(annot.opacity, 3)
                if subject_metadata.get("anchor_text"):
                    extra_fields["anchor_text"] = subject_metadata["anchor_text"]

                if subject_metadata.get("drawing_style"):
                    extra_fields["drawing_style"] = subject_metadata["drawing_style"]
                if subject_metadata.get("stroke_width") is not None:
                    extra_fields["stroke_width"] = subject_metadata["stroke_width"]
                if subject_metadata.get("stroke_opacity") is not None:
                    extra_fields["stroke_opacity"] = subject_metadata["stroke_opacity"]
                if subject_metadata.get("stroke_color_rgb"):
                    extra_fields["stroke_color_rgb"] = subject_metadata[
                        "stroke_color_rgb"
                    ]

                annotation_data = {
                    "type": annot_type_str,
                    "rect": rect,
                    "color": color,
                    "content": info.get("content", ""),
                    "xref": xref,
                    "page_index": page_index,
                    "id": combined_id,
                    "stable_id": stable_id,
                    "has_explicit_stable_id": bool(
                        subject_metadata.get("has_explicit_stable_id")
                        and subject_metadata.get("stable_id") == stable_id
                        and not is_annotation_type_name(stable_id)
                    ),  # Expose raw stable ID for direct lookup
                    "grader_name": grader_name,
                    # Recorded provenance only: an unrecorded source is reported as None,
                    # never defaulted to "AI" (a client would echo it back as provenance).
                    "source": subject_metadata.get("source"),
                    "original_source": subject_metadata.get("original_source"),
                    "is_verdict": bool(subject_metadata.get("is_verdict")),
                    # The undo of a delete sends these back.
                    "created_at": _iso_from_pdf_datetime(info.get("creationDate")),
                    "modified_at": _iso_from_pdf_datetime(info.get("modDate")),
                    **extra_fields,
                }
                annotation_data["check_id"] = (
                    subject_metadata.get("check_id")
                    or _infer_check_id(stable_id, annotation_data.get("content"))
                )
                annotation_data["task_id"] = _derive_task_id_from_check_id(
                    annotation_data.get("check_id")
                )

                # Icon: from subject metadata, or derive from task identity.
                # Only derive for Text annotations (sticky notes), not
                # drawings, underlines, or other manual markup types.
                annot_icon = subject_metadata.get("icon")
                if not annot_icon and annot_type_str == "Text":
                    check_id_val = annotation_data.get("check_id") or ""
                    is_summary = str(check_id_val).endswith("_SUMMARY")
                    if is_summary or annotation_data.get("is_verdict"):
                        annot_icon = "Star"
                    else:
                        annot_icon = "Comment"
                annotation_data["icon"] = annot_icon
                # Debug: log what source is being read for this annotation
                logger.debug(
                    "Reading annotation xref=%s, stable_id=%s: source=%s (from info keys: %s), full_info=%s",
                    xref,
                    stable_id,
                    annotation_data["source"],
                    list(info.keys()) if info else [],
                    dict(info) if info else {},
                )
                annotations.append(annotation_data)

            except Exception as e:
                logger.warning(f"Error reading annotation: {e}")
                continue

        return annotations


    def find_text_location(
        self, page_index: int, search_text: str, fuzzy: bool = True
    ) -> Optional[BBox]:
        """
        Find the bounding box of specific text on a page.

        Args:
            page_index: Page number (0-indexed)
            search_text: Text to search for
            fuzzy: If True, allow partial/fuzzy matching

        Returns:
            BBox if found, None otherwise
        """
        if not self.doc:
            logger.error("PDF document not opened")
            return None

        if page_index >= self.doc.page_count:
            return None

        page = self.doc[page_index]
        text_instances = page.search_for(search_text)  # type: ignore[attr-defined]

        if text_instances:
            rect = text_instances[0]
            return BBox(x0=rect.x0, y0=rect.y0, x1=rect.x1, y1=rect.y1)

        if fuzzy and len(search_text) > 10:
            partial = search_text[:10]
            text_instances = page.search_for(partial)  # type: ignore[attr-defined]
            if text_instances:
                rect = text_instances[0]
                return BBox(x0=rect.x0, y0=rect.y0, x1=rect.x1, y1=rect.y1)

        return None


    def add_smart_annotation(
        self,
        page_index: int,
        search_text: str,
        annotation_type: AnnotationType,
        color: AnnotationColor,
        comment: str = "",
        check_id: str = "",
        fallback_bbox: Optional[BBox] = None,
    ) -> bool:
        """
        Add an annotation with smart positioning based on text search.

        Finds the text location automatically and places the annotation there.

        Args:
            page_index: Page number (0-indexed)
            search_text: Text to search for and annotate
            annotation_type: Type of annotation
            color: Color/priority of annotation
            comment: Comment text
            check_id: Check ID for tracking
            fallback_bbox: Fallback bounding box if text not found

        Returns:
            True if annotation was added, False otherwise
        """
        bbox = self.find_text_location(page_index, search_text)

        if not bbox:
            if fallback_bbox:
                bbox = fallback_bbox
                logger.warning(
                    f"Text '{search_text}' not found, using fallback position"
                )
            else:
                logger.error(f"Text '{search_text}' not found and no fallback provided")
                return False

        annotation = PDFAnnotation(
            page_index=page_index,
            bbox=bbox,
            kind=annotation_type,
            color=color,
            comment=comment,
            check_id=check_id,
        )

        return self.add_annotation(annotation)
