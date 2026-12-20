"""
Windows printer backend using win32print and GDI.
Handles printer discovery, image and PDF printing via Windows driver.
"""
import io
import logging
import ctypes
from ctypes import wintypes
from contextlib import contextmanager
import threading
import os
import tempfile
import time
from PIL import Image, ImageWin

try:
    import fitz  # PyMuPDF
except ImportError:
    fitz = None

logger = logging.getLogger("PrintSVC.Backend")

# Printer state constants
PRINTER_STATE_IDLE = 3
PRINTER_STATE_PRINTING = 4
PRINTER_STATE_STOPPED = 5
PRINTER_STATE_UNKNOWN = 0

PHYSICALWIDTH = 110
PHYSICALHEIGHT = 111
PHYSICALOFFSETX = 112
PHYSICALOFFSETY = 113
HORZRES = 8
VERTRES = 10
LOGPIXELSX = 88
LOGPIXELSY = 90
DM_ORIENTATION = 0x00000001
DM_COPIES = 0x00000100
DM_DUPLEX = 0x00001000
DMORIENT_PORTRAIT = 1
DMORIENT_LANDSCAPE = 2
DMDUP_SIMPLEX = 1
DMDUP_VERTICAL = 2
DMDUP_HORIZONTAL = 3
IPP_ORIENT_PORTRAIT = 3
IPP_ORIENT_LANDSCAPE = 4
IPP_ORIENT_REVERSE_LANDSCAPE = 5
IPP_ORIENT_REVERSE_PORTRAIT = 6


class PrintCanceled(Exception):
    pass


class PrintJobControl:
    """Coordinate cancellation with Windows spool job creation."""

    def __init__(self, printer_name):
        self.printer_name = printer_name
        self._lock = threading.Lock()
        self._canceled = threading.Event()
        self._spool_id = None

    def check(self):
        if self._canceled.is_set():
            raise PrintCanceled()

    def start(self, start_doc):
        with self._lock:
            self.check()
            self._spool_id = start_doc()

    def cancel(self):
        import win32print

        with self._lock:
            if self._spool_id is not None:
                handle = win32print.OpenPrinter(self.printer_name)
                try:
                    win32print.SetJob(handle, self._spool_id, 0, None, win32print.JOB_CONTROL_DELETE)
                finally:
                    win32print.ClosePrinter(handle)
            self._canceled.set()


class _DocInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_int), ("lpszDocName", wintypes.LPCWSTR),
        ("lpszOutput", wintypes.LPCWSTR), ("lpszDatatype", wintypes.LPCWSTR),
        ("fwType", wintypes.DWORD),
    ]


def _start_gdi_doc(hdc, name):
    # PyCDC.StartDoc discards the Windows spool job ID.
    start_doc = ctypes.WinDLL("gdi32", use_last_error=True).StartDocW
    start_doc.argtypes = (wintypes.HDC, ctypes.POINTER(_DocInfo))
    start_doc.restype = ctypes.c_int
    info = _DocInfo(ctypes.sizeof(_DocInfo), name)
    spool_id = start_doc(hdc.GetHandleOutput(), ctypes.byref(info))
    if spool_id <= 0:
        raise ctypes.WinError(ctypes.get_last_error())
    return spool_id


@contextmanager
def _spool_document(control, start_doc, end_doc, abort_doc):
    control.start(start_doc)
    try:
        yield
        control.check()
        end_doc()
    except Exception:
        try:
            abort_doc()
        except Exception:
            logger.debug("Unable to abort spooling", exc_info=True)
        raise

def _margin_to_pixels(value, dpi):
    return int(round((value / 100.0) / 25.4 * dpi))


def _is_landscape_request(orientation):
    return orientation in (IPP_ORIENT_LANDSCAPE, IPP_ORIENT_REVERSE_LANDSCAPE)


def _orient_image_for_page(image, orientation, geometry, use_document_orientation=False):
    page_width, page_height = geometry[:2]
    rotation = 0
    if _is_landscape_request(orientation) or use_document_orientation:
        if image.width != image.height and (image.width > image.height) != (page_width > page_height):
            rotation = 90
    if orientation in (IPP_ORIENT_REVERSE_LANDSCAPE, IPP_ORIENT_REVERSE_PORTRAIT):
        rotation += 180
    return image.rotate(rotation, expand=True) if rotation else image


def _get_margin_pixels(hdc, margins=None):
    margins = margins or {}
    dpi_x = hdc.GetDeviceCaps(LOGPIXELSX)
    dpi_y = hdc.GetDeviceCaps(LOGPIXELSY)
    return {
        "left": _margin_to_pixels(int(margins.get("left", 0)), dpi_x),
        "right": _margin_to_pixels(int(margins.get("right", 0)), dpi_x),
        "top": _margin_to_pixels(int(margins.get("top", 0)), dpi_y),
        "bottom": _margin_to_pixels(int(margins.get("bottom", 0)), dpi_y),
    }


def _get_page_geometry(hdc):
    page_width = hdc.GetDeviceCaps(PHYSICALWIDTH)
    page_height = hdc.GetDeviceCaps(PHYSICALHEIGHT)
    offset_x = hdc.GetDeviceCaps(PHYSICALOFFSETX)
    offset_y = hdc.GetDeviceCaps(PHYSICALOFFSETY)
    return page_width, page_height, offset_x, offset_y, hdc.GetDeviceCaps(HORZRES), hdc.GetDeviceCaps(VERTRES)


def _reset_printer_dc(hdc, devmode, required=False):
    if devmode is None:
        if required:
            raise RuntimeError("Printer driver did not provide a DEVMODE")
        return
    import win32gui

    try:
        win32gui.ResetDC(hdc.GetHandleOutput(), devmode)
    except Exception as exc:
        if required:
            raise
        logger.warning("Printer driver rejected job settings: %s", exc)


def _apply_print_options(devmode, orientation=IPP_ORIENT_PORTRAIT, sides="one-sided"):
    if devmode is None:
        return None

    devmode.Fields |= DM_ORIENTATION | DM_COPIES
    devmode.Orientation = DMORIENT_LANDSCAPE if _is_landscape_request(orientation) else DMORIENT_PORTRAIT
    # GDI pages are repeated in software for each requested copy.
    devmode.Copies = 1

    if sides == "two-sided-long-edge":
        devmode.Fields |= DM_DUPLEX
        devmode.Duplex = DMDUP_VERTICAL
    elif sides == "two-sided-short-edge":
        devmode.Fields |= DM_DUPLEX
        devmode.Duplex = DMDUP_HORIZONTAL
    else:
        devmode.Fields |= DM_DUPLEX
        devmode.Duplex = DMDUP_SIMPLEX

    return devmode


def _centered_print_range(page_size, offset, printable_size, leading_margin, trailing_margin):
    requested_start = max(0, int(leading_margin))
    requested_end = page_size - max(0, int(trailing_margin))
    start = max(offset, requested_start)
    end = min(offset + printable_size, requested_end)
    if start >= end:
        raise ValueError("Requested margins leave no printable area")

    # Preserve the requested center when it is inside the hardware limits.
    center_twice = requested_start + requested_end
    if 2 * start < center_twice < 2 * end:
        start, end = max(start, center_twice - end), min(end, center_twice - start)
    return start - offset, end - offset


def _get_draw_rect(content_width, content_height, geometry, margins=None):
    margins = margins or {}
    page_width, page_height, offset_x, offset_y, printable_width, printable_height = geometry
    left, right = _centered_print_range(
        page_width, offset_x, printable_width, margins.get("left", 0), margins.get("right", 0)
    )
    top, bottom = _centered_print_range(
        page_height, offset_y, printable_height, margins.get("top", 0), margins.get("bottom", 0)
    )
    available_width = right - left
    available_height = bottom - top
    scale = min(available_width / content_width, available_height / content_height)
    draw_w = max(1, int(content_width * scale))
    draw_h = max(1, int(content_height * scale))
    draw_x = left + (available_width - draw_w) // 2
    draw_y = top + (available_height - draw_h) // 2
    return draw_x, draw_y, draw_x + draw_w, draw_y + draw_h


def _log_draw_geometry(doc_kind, image, geometry, draw_rect, orientation, margins):
    logger.info(
        "%s geometry: content=%s paper=%dx%d offset=(%d,%d) printable=%dx%d orientation=%d margins=%s draw_rect=%s",
        doc_kind,
        image.size,
        *geometry,
        orientation,
        margins,
        draw_rect,
    )


def list_printers():
    """List available Windows printers with their status."""
    try:
        import win32print
        printers = []
        for p in win32print.EnumPrinters(win32print.PRINTER_ENUM_LOCAL | win32print.PRINTER_ENUM_CONNECTIONS):
            name = p[2]
            try:
                h = win32print.OpenPrinter(name)
                try:
                    info = win32print.GetPrinter(h, 2)
                    status = info.get("Status", 0)
                    attrs = info.get("Attributes", 0)
                    printers.append({
                        "name": name,
                        "status": status,
                        "is_default": bool(attrs & 4),  # PRINTER_ATTRIBUTE_DEFAULT
                        "is_shared": bool(attrs & 8),
                        "comment": info.get("Comment", ""),
                        "driver": info.get("DriverName", ""),
                        "port": info.get("PortName", ""),
                        "location": info.get("Location", ""),
                    })
                finally:
                    win32print.ClosePrinter(h)
            except Exception as e:
                logger.warning("Failed to query printer '%s': %s", name, e)
                printers.append({"name": name, "status": -1, "error": str(e)})
        return printers
    except Exception as e:
        logger.error("Failed to enumerate printers: %s", e)
        return []


def find_printer(name_hint=None):
    """
    Find a printer by name hint. Returns the full name or the default printer.
    """
    import win32print
    if name_hint:
        try:
            h = win32print.OpenPrinter(name_hint)
            win32print.ClosePrinter(h)
            return name_hint
        except Exception:
            pass
        # Try partial match
        for p in win32print.EnumPrinters(win32print.PRINTER_ENUM_LOCAL | win32print.PRINTER_ENUM_CONNECTIONS):
            if name_hint.lower() in p[2].lower():
                return p[2]

    default = win32print.GetDefaultPrinter()
    if default:
        logger.info("Using default printer: %s", default)
        return default

    printers = list_printers()
    if printers:
        logger.info("Using first available printer: %s", printers[0]["name"])
        return printers[0]["name"]

    return None


def get_printer_status(printer_name):
    """Get numeric printer status."""
    try:
        import win32print
        h = win32print.OpenPrinter(printer_name)
        try:
            info = win32print.GetPrinter(h, 2)
            return info.get("Status", 0)
        finally:
            win32print.ClosePrinter(h)
    except Exception as e:
        logger.error("Error querying printer status: %s", e)
        return -1


def print_image(printer_name, image_bytes, page_size=None, orientation=IPP_ORIENT_PORTRAIT,
                copies=1, sides="one-sided", margins=None, control=None):
    """
    Print an image (PNG, JPEG, etc.) via Windows GDI.
    """
    import win32print
    import win32ui

    control = control or PrintJobControl(printer_name)
    image = Image.open(io.BytesIO(image_bytes))
    img_width, img_height = image.size

    hprinter = win32print.OpenPrinter(printer_name)
    try:
        printer_info = win32print.GetPrinter(hprinter, 2)
        devmode = printer_info.get("pDevMode")
        if devmode is None:
            devmode = win32print.GetPrinter(hprinter, 2)["pDevMode"]

        devmode = _apply_print_options(devmode, orientation=orientation, sides=sides)

        hdc = win32ui.CreateDC()
        try:
            hdc.CreatePrinterDC(printer_name)
            _reset_printer_dc(hdc, devmode)
            geometry = _get_page_geometry(hdc)

            if image.mode != "RGB":
                image = image.convert("RGB")
            image = _orient_image_for_page(image, orientation, geometry)
            img_width, img_height = image.size
            dib = ImageWin.Dib(image)

            margin_pixels = _get_margin_pixels(hdc, margins)
            draw_rect = _get_draw_rect(img_width, img_height, geometry, margin_pixels)
            _log_draw_geometry("Image", image, geometry, draw_rect, orientation, margin_pixels)

            with _spool_document(control, lambda: _start_gdi_doc(hdc, printer_name), hdc.EndDoc, hdc.AbortDoc):
                for _ in range(copies):
                    control.check()
                    hdc.StartPage()
                    dib.draw(hdc.GetHandleOutput(), draw_rect)
                    hdc.EndPage()
            logger.info("Printed image (%dx%d) -> %s", img_width, img_height, printer_name)
        finally:
            hdc.DeleteDC()
    finally:
        win32print.ClosePrinter(hprinter)


def print_pdf(printer_name, pdf_bytes, copies=1, sides="one-sided", orientation=IPP_ORIENT_PORTRAIT,
              margins=None, use_document_orientation=False, control=None):
    """
    Print a PDF by rendering each page to an image and sending to GDI.
    Uses PyMuPDF (fitz) for PDF rendering.
    """
    if fitz is None:
        raise RuntimeError("PyMuPDF (fitz) is not available. Install with: pip install PyMuPDF")

    control = control or PrintJobControl(printer_name)
    with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
        _print_pdf_pages(printer_name, doc, copies, sides, orientation, margins, use_document_orientation, control)


def _print_pdf_pages(printer_name, doc, copies, sides, orientation, margins, use_document_orientation, control):
    num_pages = len(doc)
    logger.info("Printing PDF with %d pages -> %s", num_pages, printer_name)

    import win32print
    import win32ui

    hprinter = win32print.OpenPrinter(printer_name)
    try:
        printer_info = win32print.GetPrinter(hprinter, 2)
        devmode = printer_info.get("pDevMode")
        if devmode is None:
            devmode = win32print.GetPrinter(hprinter, 2)["pDevMode"]
        hdc = win32ui.CreateDC()
        try:
            hdc.CreatePrinterDC(printer_name)
            first_page = doc.load_page(0).rect
            page_orientation = _pdf_page_orientation(first_page, orientation, use_document_orientation)
            devmode = _apply_print_options(devmode, orientation=page_orientation, sides=sides)
            _reset_printer_dc(hdc, devmode)
            geometry = _get_page_geometry(hdc)
            margin_pixels = _get_margin_pixels(hdc, margins)
            with _spool_document(control, lambda: _start_gdi_doc(hdc, printer_name), hdc.EndDoc, hdc.AbortDoc):
                for _ in range(copies):
                    for page in doc:
                        control.check()
                        next_orientation = _pdf_page_orientation(page.rect, orientation, use_document_orientation)
                        if next_orientation != page_orientation:
                            page_orientation = next_orientation
                            _apply_print_options(devmode, orientation=page_orientation, sides=sides)
                            _reset_printer_dc(hdc, devmode, required=True)
                            geometry = _get_page_geometry(hdc)
                            margin_pixels = _get_margin_pixels(hdc, margins)

                        zoom = 300 / 72
                        pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom))
                        img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
                        img = _orient_image_for_page(img, page_orientation, geometry, use_document_orientation)
                        draw_rect = _get_draw_rect(img.width, img.height, geometry, margin_pixels)
                        _log_draw_geometry("PDF", img, geometry, draw_rect, page_orientation, margin_pixels)
                        dib = ImageWin.Dib(img)
                        control.check()
                        hdc.StartPage()
                        dib.draw(hdc.GetHandleOutput(), draw_rect)
                        hdc.EndPage()
            logger.info("PDF printed: %d pages, %d copies", num_pages, copies)
        finally:
            hdc.DeleteDC()
    finally:
        win32print.ClosePrinter(hprinter)


def _pdf_page_orientation(rect, requested, use_document_orientation):
    if not use_document_orientation:
        return requested
    reverse = requested in (IPP_ORIENT_REVERSE_PORTRAIT, IPP_ORIENT_REVERSE_LANDSCAPE)
    if rect.width > rect.height:
        return IPP_ORIENT_REVERSE_LANDSCAPE if reverse else IPP_ORIENT_LANDSCAPE
    return IPP_ORIENT_REVERSE_PORTRAIT if reverse else IPP_ORIENT_PORTRAIT


def print_raw(printer_name, data, doc_name="PrintSVC Job", control=None):
    """
    Send raw data directly to printer driver.
    For use with formats the driver can handle natively (e.g. already-rendered data).
    """
    import win32print
    control = control or PrintJobControl(printer_name)
    try:
        h = win32print.OpenPrinter(printer_name)
        try:
            with _spool_document(
                control, lambda: win32print.StartDocPrinter(h, 1, (doc_name, None, "RAW")),
                lambda: win32print.EndDocPrinter(h), lambda: win32print.AbortPrinter(h),
            ):
                control.check()
                win32print.StartPagePrinter(h)
                if win32print.WritePrinter(h, data) != len(data):
                    raise OSError("Windows accepted only part of the RAW document")
                win32print.EndPagePrinter(h)
            logger.info("Raw data sent to %s (%d bytes)", printer_name, len(data))
        finally:
            win32print.ClosePrinter(h)
    except Exception as e:
        logger.error("Print (raw) failed: %s", e)
        raise


def get_printer_info(printer_name):
    """Get detailed info about a printer."""
    try:
        import win32print
        h = win32print.OpenPrinter(printer_name)
        try:
            info = win32print.GetPrinter(h, 2)
            status = info.get("Status", 0)
            stopped_reasons = (
                (win32print.PRINTER_STATUS_OFFLINE | win32print.PRINTER_STATUS_NOT_AVAILABLE, "offline-error"),
                (win32print.PRINTER_STATUS_PAPER_JAM, "media-jam-error"),
                (win32print.PRINTER_STATUS_PAPER_OUT, "media-empty-error"),
                (win32print.PRINTER_STATUS_DOOR_OPEN, "door-open-error"),
                (win32print.PRINTER_STATUS_NO_TONER, "toner-empty-error"),
                (win32print.PRINTER_STATUS_PAUSED, "paused-error"),
                (win32print.PRINTER_STATUS_ERROR | win32print.PRINTER_STATUS_PAPER_PROBLEM
                 | win32print.PRINTER_STATUS_USER_INTERVENTION, "other-error"),
            )
            state = PRINTER_STATE_IDLE
            state_reason = "none"
            for flags, reason in stopped_reasons:
                if status & flags:
                    state = PRINTER_STATE_STOPPED
                    state_reason = reason
                    break
            else:
                if status & (win32print.PRINTER_STATUS_PRINTING | win32print.PRINTER_STATUS_PROCESSING):
                    state = PRINTER_STATE_PRINTING
                elif status & win32print.PRINTER_STATUS_TONER_LOW:
                    state_reason = "toner-low-warning"
            return {
                "name": info.get("PrinterName", printer_name),
                "driver": info.get("DriverName", ""),
                "port": info.get("PortName", ""),
                "status": status,
                "state": state,
                "state_reason": state_reason,
                "is_shared": bool(info.get("Attributes", 0) & 8),
                "comment": info.get("Comment", ""),
                "location": info.get("Location", ""),
            }
        finally:
            win32print.ClosePrinter(h)
    except Exception as e:
        logger.error("Failed to get printer info for '%s': %s", printer_name, e)
        return {"name": printer_name, "error": str(e)}
