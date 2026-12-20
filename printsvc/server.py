"""
HTTP/IPP server for PrintSVC.
Listens on port 631 (IPP) and handles:
  - IPP requests (POST with application/ipp content-type)
  - Web status page (GET /)
  - Printer info endpoints
"""
import json
import logging
import socket
import threading
import time
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlsplit

from . import ipp as ipp_proto
from . import winprint
from . import docrender
from .netutils import get_local_ip

logger = logging.getLogger("PrintSVC.Server")
MAX_REQUEST_BYTES = 64 * 1024 * 1024
REQUEST_IDLE_SECONDS = 10
REQUEST_BODY_SECONDS = 120
MAX_HTTP_CONNECTIONS = 8
MAX_ACTIVE_JOBS = 4


class JobStore:
    """Simple in-memory job tracking."""

    def __init__(self):
        self._lock = threading.Lock()
        self._jobs = {}
        self._next_id = 1

    def create_job(self, printer_uri, username="unknown", job_name="Untitled",
                   document_format="application/pdf", copies=1, sides="one-sided",
                   orientation=3, control=None):
        with self._lock:
            if sum(job["control"] is not None for job in self._jobs.values()) >= MAX_ACTIVE_JOBS:
                return None, None
            jid = self._next_id
            self._next_id += 1
            job = {
                "id": jid,
                "printer_uri": printer_uri,
                "username": username,
                "job_name": job_name,
                "document_format": document_format,
                "copies": copies,
                "sides": sides,
                "orientation": orientation,
                "control": control,
                "state": "pending",
                "state_reason": "none",
                "created_at": time.time(),
                "processed_at": None,
                "completed_at": None,
                "message": "",
            }
            self._jobs[jid] = job
            return jid, job

    def update_job(self, job_id, **kwargs):
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job["state"] == "canceled":
                return False
            job.update(kwargs)
            return True

    def clear_control(self, job_id):
        with self._lock:
            self._jobs[job_id]["control"] = None

    def cancel_job(self, job_id):
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return ipp_proto.CLIENT_ERROR_NOT_FOUND
            if job["state"] in ("completed", "aborted", "canceled"):
                return ipp_proto.CLIENT_ERROR_GONE
            control = job["control"]
        try:
            if control is not None:
                control.cancel()
        except Exception:
            logger.warning("Windows could not cancel job #%d", job_id, exc_info=True)
            return ipp_proto.SERVER_ERROR_DEVICE_ERROR
        with self._lock:
            job.update(state="canceled", completed_at=time.time(), message="Canceled by user")
        return ipp_proto.OK

    def get_job(self, job_id):
        with self._lock:
            job = self._jobs.get(job_id)
            return job.copy() if job else None

    def get_active_jobs(self):
        with self._lock:
            active_states = {"pending", "processing", "pending-held", "stopped"}
            return [j for j in self._jobs.values() if j["state"] in active_states]

    def get_all_jobs(self, limit=50):
        with self._lock:
            jobs = sorted(self._jobs.values(), key=lambda j: (j["created_at"], j["id"]), reverse=True)
            return [job.copy() for job in jobs[:limit]]

    def __len__(self):
        with self._lock:
            return len(self._jobs)


# Global job store
job_store = JobStore()

# Printer status tracking
printer_name = None
advertised_printer_name = "PrintSVC"
printer_config = {}
server_port = 631
IPP_HEX_PREVIEW_BYTES = 256
_started_at = time.monotonic()


def _printer_up_time():
    return 1 + int(time.monotonic() - _started_at)


def _format_hex_preview(data, max_bytes=IPP_HEX_PREVIEW_BYTES):
    preview = data[:max_bytes]
    if len(data) <= max_bytes:
        return preview.hex()
    return "%s...<%d bytes omitted>" % (preview.hex(), len(data) - max_bytes)


def _iter_request_attrs(req):
    for attr_list in (req.operation_attrs, req.job_attrs):
        for attr in attr_list:
            yield attr


def _parse_print_options(req):
    options = {
        "copies": 1,
        "sides": "one-sided",
        "orientation": 3,
        "margins": {
            "left": 0,
            "right": 0,
            "top": 0,
            "bottom": 0,
        },
    }
    margin_names = {
        "media-left-margin": "left",
        "media-right-margin": "right",
        "media-top-margin": "top",
        "media-bottom-margin": "bottom",
    }

    for attr in _iter_request_attrs(req):
        if attr.name == "copies":
            if attr.tag != ipp_proto.TAG_INTEGER or type(attr.value) is not int:
                raise ValueError("copies must be an IPP integer")
            options["copies"] = attr.value
        elif attr.name == "sides":
            options["sides"] = attr.value
        elif attr.name == "orientation-requested":
            options["orientation"] = int(attr.value)
        elif attr.name in margin_names:
            options["margins"][margin_names[attr.name]] = int(attr.value)

    return options


def _copies_limit(doc_format):
    return 1 if doc_format.lower() in ipp_proto.RAW_FORMATS else ipp_proto.MAX_COPIES


class IPPHandler(BaseHTTPRequestHandler):
    """HTTP request handler that understands IPP protocol."""

    timeout = REQUEST_IDLE_SECONDS

    # Suppress default logging (we do our own)
    def log_message(self, format, *args):
        logger.debug("HTTP: %s - %s", self.client_address, format % args)

    def do_GET(self):
        """Handle GET requests - status page, printer info, etc."""
        path = self.path

        if path == "/" or path == "/status":
            self._handle_status_page()
        elif path == "/api/status":
            self._handle_api_status()
        elif path == "/api/printers":
            self._handle_api_printers()
        elif path.startswith("/ipp/"):
            self._handle_ipp_get_status()
        elif path == "/favicon.ico":
            self.send_response(404)
            self.end_headers()
        else:
            self.send_response(404)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"Not Found")

    def do_POST(self):
        """Handle POST requests - primarily IPP print jobs."""
        content_type = self.headers.get("Content-Type", "")
        transfer_encoding = self.headers.get("Transfer-Encoding", "").lower()
        try:
            content_length = int(self.headers.get("Content-Length", 0))
            if content_length < 0:
                raise ValueError
        except ValueError:
            self.send_error(400, "Invalid Content-Length")
            return

        logger.debug("POST %s from %s, Content-Type: %s, Transfer-Encoding: %s, Length: %d",
                     self.path, self.client_address, content_type, transfer_encoding, content_length)

        is_ipp = "application/ipp" in content_type
        if not is_ipp and content_type != "application/json":
            self.send_error(400, "Unsupported Content-Type")
            return
        try:
            body = self._read_request_body(content_length, transfer_encoding)
        except OverflowError:
            self.send_error(413, "Request body too large")
            return
        except (socket.timeout, TimeoutError):
            self.send_error(408, "Request body timed out")
            return
        except (ValueError, EOFError):
            self.send_error(400, "Invalid request body")
            return
        if is_ipp:
            self._handle_ipp_request(body)
        else:
            self._handle_json_api(body)

    def _read_request_body(self, content_length, transfer_encoding):
        deadline = time.monotonic() + REQUEST_BODY_SECONDS
        body = bytearray()
        if transfer_encoding == "chunked":
            self._read_chunked_body(body, deadline)
        elif transfer_encoding:
            raise ValueError("Unsupported transfer encoding")
        else:
            self._read_bytes(body, content_length, deadline)
        return bytes(body)

    def _read_bytes(self, body, size, deadline):
        if len(body) + size > MAX_REQUEST_BYTES:
            raise OverflowError
        while size:
            self._check_body_deadline(deadline)
            data = self.rfile.read1(min(size, 65536))
            if not data:
                raise EOFError
            body.extend(data)
            size -= len(data)

    def _check_body_deadline(self, deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        self.connection.settimeout(min(self.timeout, remaining))

    def _read_chunked_body(self, body, deadline):
        while True:
            self._check_body_deadline(deadline)
            size_line = self.rfile.readline(1024)
            if not size_line.endswith(b"\r\n"):
                raise ValueError("Invalid chunk header")
            size_text = size_line.split(b";", 1)[0].strip()
            if not size_text or any(char not in b"0123456789abcdefABCDEF" for char in size_text):
                raise ValueError("Invalid chunk size")
            size = int(size_text, 16)
            if size == 0:
                trailer_bytes = 0
                while True:
                    self._check_body_deadline(deadline)
                    line = self.rfile.readline(8192)
                    if line == b"\r\n":
                        return
                    trailer_bytes += len(line)
                    if not line.endswith(b"\r\n") or trailer_bytes >= 8192:
                        raise ValueError("Invalid chunk trailer")
            self._read_bytes(body, size, deadline)
            terminator = bytearray()
            self._read_bytes(terminator, 2, deadline)
            if terminator != b"\r\n":
                raise ValueError("Invalid chunk terminator")

    # ---- IPP Request Handling ----

    def _handle_ipp_request(self, body):
        """Parse and handle an IPP request."""
        global printer_name

        try:
            req = ipp_proto.parse_ipp_request(body)
            logger.info("IPP request: op=0x%04X (%s) id=%d from %s",
                        req.operation_id, self._op_name(req.operation_id),
                        req.request_id, self.client_address[0])

            # Dump raw request bytes for debugging
            logger.debug("IPP request hex[%d]: %s", len(body), _format_hex_preview(body))

            # Dispatch based on operation
            if req.operation_id == ipp_proto.OP_GET_PRINTER_ATTRS:
                response = self._ipp_get_printer_attrs(req)
            elif req.operation_id == ipp_proto.OP_PRINT_JOB:
                response = self._ipp_print_job(req)
            elif req.operation_id == ipp_proto.OP_VALIDATE_JOB:
                response = self._ipp_validate_job(req)
            elif req.operation_id == ipp_proto.OP_GET_JOBS:
                response = self._ipp_get_jobs(req)
            elif req.operation_id == ipp_proto.OP_GET_JOB_ATTRS:
                response = self._ipp_get_job_attrs(req)
            elif req.operation_id == ipp_proto.OP_CANCEL_JOB:
                response = self._ipp_cancel_job(req)
            else:
                logger.warning("Unsupported IPP operation: 0x%04X", req.operation_id)
                response = self._ipp_error(req, ipp_proto.SERVER_ERROR_OPERATION_NOT_SUPPORTED)

            # Dump raw response bytes for debugging
            logger.debug("IPP response hex[%d]: %s", len(response), _format_hex_preview(response))

            # Send IPP response over HTTP
            self.send_response(200)
            self.send_header("Content-Type", "application/ipp")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

        except Exception as e:
            logger.error("IPP request handling failed: %s", e, exc_info=True)
            self.send_response(500)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(f"IPP Error: {e}".encode())

    def _op_name(self, op):
        names = {
            0x0002: "Print-Job",
            0x0003: "Print-URI",
            0x0004: "Validate-Job",
            0x0008: "Cancel-Job",
            0x0009: "Get-Job-Attributes",
            0x000A: "Get-Jobs",
            0x000B: "Get-Printer-Attributes",
        }
        return names.get(op, f"Unknown(0x{op:04X})")

    def _ipp_get_printer_attrs(self, req):
        """Handle Get-Printer-Attributes request."""
        logger.info("Get-Printer-Attributes from %s", self.client_address[0])

        pname = advertised_printer_name or "PrintSVC"

        local_ip = get_local_ip()

        # Generate a valid RFC 4122 UUID from the local IP (12 hex chars for last segment)
        ip_parts = local_ip.split(".")
        hex_ip = "".join(f"{int(p):02x}" for p in ip_parts)
        # Pad to 12 hex chars if needed (for IPs with leading zeros)
        hex_ip = hex_ip.zfill(12)[:12]
        printer_uuid = f"urn:uuid:ffffffff-ffff-4fff-bfff-{hex_ip}"

        # Build response attributes
        op_attrs = [
            ("attributes-charset", ipp_proto.TAG_CHARSET, "utf-8"),
            ("attributes-natural-language", ipp_proto.TAG_NATURAL_LANGUAGE, "en"),
        ]

        requested_attrs = []
        for attr in req.operation_attrs:
            if attr.name == "requested-attributes":
                if isinstance(attr.value, (list, tuple)):
                    requested_attrs.extend(attr.value)
                else:
                    requested_attrs.append(attr.value)

        info = winprint.get_printer_info(printer_name) if printer_name else {}
        printer_state = info.get("state", winprint.PRINTER_STATE_STOPPED)
        state_reason = info.get("state_reason", "other-error")
        active_jobs = len(job_store.get_active_jobs())
        if active_jobs and printer_state == winprint.PRINTER_STATE_IDLE:
            printer_state = winprint.PRINTER_STATE_PRINTING
        accepting_jobs = "state" in info
        logger.info(
            "IPP printer status id=%d: state=%d reason=%s accepting=%s active_jobs=%d windows_status=%s",
            req.request_id, printer_state, state_reason, accepting_jobs, active_jobs, info.get("status"),
        )
        printer_attrs = ipp_proto.make_printer_attributes(
            printer_name=pname,
            printer_state=printer_state,
            state_reason=state_reason,
            accepting_jobs=accepting_jobs,
            queued_job_count=active_jobs,
            printer_up_time=_printer_up_time(),
            host_ip=local_ip,
            host_port=server_port,
            printer_uuid=printer_uuid,
            make_model=f"Generic - {pname}",
            device_id="MFG:Generic;MDL:%s;CMD:PDF,JPEG,PNG;CLASS:1.3;" % pname,
        )

        if requested_attrs:
            requested = {name.lower() for name in requested_attrs}
            minimal = {
                "printer-uri-supported",
                "printer-name",
                "printer-state",
                "printer-state-reasons",
                "printer-is-accepting-jobs",
                "printer-uuid",
                "queued-job-count",
            }
            if "all" not in requested:
                printer_attrs = [
                    attr for attr in printer_attrs
                    if attr[0].lower() in minimal or attr[0].lower() in requested
                ]

        response = ipp_proto.encode_ipp_response(
            req.version_major, req.version_minor, ipp_proto.OK, req.request_id,
            op_attrs,
            printer_attrs=printer_attrs
        )
        return response

    def _ipp_print_job(self, req):
        """Handle Print-Job request."""
        global printer_name
        doc_format = req.document_format
        if not _supports_document_format(doc_format):
            logger.warning("Print-Job: unsupported format %s", doc_format)
            return self._ipp_error(req, ipp_proto.CLIENT_ERROR_DOCUMENT_FORMAT_NOT_SUPPORTED)

        try:
            print_options = _parse_print_options(req)
        except (TypeError, ValueError):
            return self._ipp_error(req, ipp_proto.CLIENT_ERROR_BAD_REQUEST)
        copies = print_options["copies"]
        if not 1 <= copies <= _copies_limit(doc_format):
            return self._ipp_error(req, ipp_proto.CLIENT_ERROR_ATTRIBUTES_OR_VALUES_NOT_SUPPORTED,
                                   [("copies", ipp_proto.TAG_INTEGER, copies)])

        pname = printer_name
        if not pname:
            pname = winprint.find_printer()
            if not pname:
                logger.error("No printer available for Print-Job")
                return self._ipp_error(req, ipp_proto.SERVER_ERROR_DEVICE_ERROR)

        job_name = req.job_name or "PrintSVC Job"
        username = req.username or "unknown"

        sides = print_options["sides"]
        orientation = print_options["orientation"]
        margins = print_options["margins"]

        logger.info(
            "Print-Job: fmt=%s, copies=%d, sides=%s, orientation=%d, margins=%s, job=%s, user=%s, size=%d bytes",
            doc_format,
            copies,
            sides,
            orientation,
            margins,
            job_name,
            username,
            len(req.document),
        )

        local_ip = get_local_ip()
        printer_uri = f"ipp://{local_ip}:{server_port}/ipp/print"

        # Create job record
        control = winprint.PrintJobControl(pname)
        jid, _ = job_store.create_job(
            printer_uri=printer_uri,
            username=username,
            job_name=job_name,
            document_format=doc_format,
            copies=copies,
            sides=sides,
            orientation=orientation,
            control=control,
        )
        if jid is None:
            return self._ipp_error(req, ipp_proto.SERVER_ERROR_BUSY)

        # Start printing in background thread
        def _do_print():
            try:
                if not job_store.update_job(jid, state="processing", processed_at=time.time()):
                    return
                _print_document(pname, req.document, doc_format, copies, sides, orientation,
                                margins=margins, control=control)
                if job_store.update_job(jid, state="completed", completed_at=time.time(),
                                        message="Printed successfully"):
                    logger.info("Job #%d completed: %s", jid, job_name)
            except winprint.PrintCanceled:
                pass
            except Exception as e:
                if job_store.update_job(jid, state="aborted", completed_at=time.time(), message=str(e)):
                    logger.error("Job #%d failed: %s", jid, e, exc_info=True)
            finally:
                job_store.clear_control(jid)

        t = threading.Thread(target=_do_print, daemon=True, name=f"PrintJob-{jid}")
        try:
            t.start()
        except RuntimeError:
            job_store.update_job(jid, state="aborted", completed_at=time.time())
            job_store.clear_control(jid)
            return self._ipp_error(req, ipp_proto.SERVER_ERROR_TEMPORARY_ERROR)

        # Build response
        op_attrs = [
            ("attributes-charset", ipp_proto.TAG_CHARSET, "utf-8"),
            ("attributes-natural-language", ipp_proto.TAG_NATURAL_LANGUAGE, "en"),
        ]

        job_attrs = ipp_proto.make_job_attributes(
            job_id=jid,
            printer_uri=printer_uri,
            status="pending",
            job_name=job_name,
            username=username,
            document_format=doc_format,
            copies=copies,
            sides=sides,
            printer_up_time=_printer_up_time(),
        )

        response = ipp_proto.encode_ipp_response(
            req.version_major, req.version_minor, ipp_proto.OK, req.request_id,
            op_attrs,
            job_attrs=job_attrs
        )
        return response

    def _ipp_validate_job(self, req):
        """Handle Validate-Job request."""
        doc_format = req.document_format
        if not _supports_document_format(doc_format):
            logger.warning("Validate-Job: unsupported format %s", doc_format)
            return self._ipp_error(req, ipp_proto.CLIENT_ERROR_DOCUMENT_FORMAT_NOT_SUPPORTED)
        try:
            copies = _parse_print_options(req)["copies"]
        except (TypeError, ValueError):
            return self._ipp_error(req, ipp_proto.CLIENT_ERROR_BAD_REQUEST)
        if not 1 <= copies <= _copies_limit(doc_format):
            return self._ipp_error(req, ipp_proto.CLIENT_ERROR_ATTRIBUTES_OR_VALUES_NOT_SUPPORTED,
                                   [("copies", ipp_proto.TAG_INTEGER, copies)])

        op_attrs = [
            ("attributes-charset", ipp_proto.TAG_CHARSET, "utf-8"),
            ("attributes-natural-language", ipp_proto.TAG_NATURAL_LANGUAGE, "en"),
        ]
        response = ipp_proto.encode_ipp_response(
            req.version_major, req.version_minor, ipp_proto.OK, req.request_id, op_attrs
        )
        logger.info("Validate-Job OK for format %s", doc_format)
        return response

    def _ipp_get_jobs(self, req):
        """Handle Get-Jobs request."""
        op_attrs = [
            ("attributes-charset", ipp_proto.TAG_CHARSET, "utf-8"),
            ("attributes-natural-language", ipp_proto.TAG_NATURAL_LANGUAGE, "en"),
        ]

        which_jobs = req.get_op_attr("which-jobs", "not-completed")
        if which_jobs not in ("not-completed", "completed"):
            return ipp_proto.encode_ipp_response(
                req.version_major, req.version_minor,
                ipp_proto.CLIENT_ERROR_ATTRIBUTES_OR_VALUES_NOT_SUPPORTED,
                req.request_id, op_attrs,
                unsupported_attrs=[("which-jobs", ipp_proto.TAG_KEYWORD, which_jobs)],
            )

        limit = req.get_op_attr("limit", 0)
        if not isinstance(limit, int) or limit < 0:
            return self._ipp_error(req, ipp_proto.CLIENT_ERROR_BAD_REQUEST)
        my_jobs = req.get_op_attr("my-jobs", False)
        terminal_states = {"completed", "aborted", "canceled"}
        jobs = job_store.get_all_jobs(limit=None)
        if which_jobs == "not-completed":
            jobs.reverse()

        job_groups = []
        returned_jobs = []
        printer_up_time = _printer_up_time()
        for j in jobs:
            if (j["state"] in terminal_states) != (which_jobs == "completed"):
                continue
            if my_jobs and j["username"] != req.username:
                continue
            job_groups.append(ipp_proto.make_job_attributes(
                job_id=j["id"],
                printer_uri=j["printer_uri"],
                status=j["state"],
                job_name=j["job_name"],
                username=j["username"],
                document_format=j["document_format"],
                copies=j["copies"],
                sides=j["sides"],
                printer_up_time=printer_up_time,
            ))
            returned_jobs.append((j["id"], j["state"]))
            if limit and len(job_groups) >= limit:
                break

        logger.info("IPP Get-Jobs id=%d: which=%s my_jobs=%s limit=%d returned=%d sample=%s",
                    req.request_id, which_jobs, my_jobs, limit, len(job_groups), returned_jobs[:10])
        response = ipp_proto.encode_ipp_response(
            req.version_major, req.version_minor, ipp_proto.OK, req.request_id,
            op_attrs,
            job_groups=job_groups,
        )
        return response

    def _find_requested_job(self, req):
        job_id_val = req.get_op_attr("job-id")
        job_uri = req.get_op_attr("job-uri")
        try:
            if job_uri is not None:
                job_id_val = int(urlsplit(job_uri).path.rsplit("/", 1)[-1])
            job_id = int(job_id_val)
        except (TypeError, ValueError):
            return None, ipp_proto.CLIENT_ERROR_BAD_REQUEST

        job = job_store.get_job(job_id)
        if not job:
            return None, ipp_proto.CLIENT_ERROR_NOT_FOUND
        if job_uri is not None and job_uri != ipp_proto.make_job_uri(job["printer_uri"], job_id):
            return None, ipp_proto.CLIENT_ERROR_NOT_FOUND
        return job, ipp_proto.OK

    def _ipp_get_job_attrs(self, req):
        """Handle Get-Job-Attributes request."""
        job, status = self._find_requested_job(req)
        if job is None:
            return self._ipp_error(req, status)

        op_attrs = [
            ("attributes-charset", ipp_proto.TAG_CHARSET, "utf-8"),
            ("attributes-natural-language", ipp_proto.TAG_NATURAL_LANGUAGE, "en"),
        ]
        job_attrs = ipp_proto.make_job_attributes(
            job_id=job["id"],
            printer_uri=job["printer_uri"],
            status=job["state"],
            job_name=job["job_name"],
            username=job["username"],
            document_format=job["document_format"],
            copies=job["copies"],
            sides=job["sides"],
            printer_up_time=_printer_up_time(),
        )

        response = ipp_proto.encode_ipp_response(
            req.version_major, req.version_minor, ipp_proto.OK, req.request_id,
            op_attrs,
            job_attrs=job_attrs,
        )
        return response

    def _ipp_cancel_job(self, req):
        """Handle Cancel-Job request."""
        job, status = self._find_requested_job(req)
        if job is None:
            return self._ipp_error(req, status)
        status = job_store.cancel_job(job["id"])
        if status != ipp_proto.OK:
            return self._ipp_error(req, status)
        logger.info("Job #%s canceled", job["id"])

        op_attrs = [
            ("attributes-charset", ipp_proto.TAG_CHARSET, "utf-8"),
            ("attributes-natural-language", ipp_proto.TAG_NATURAL_LANGUAGE, "en"),
        ]
        response = ipp_proto.encode_ipp_response(
            req.version_major, req.version_minor, ipp_proto.OK, req.request_id, op_attrs
        )
        return response

    def _ipp_error(self, req, status_code, unsupported_attrs=None):
        """Build a simple error IPP response."""
        op_attrs = [
            ("attributes-charset", ipp_proto.TAG_CHARSET, "utf-8"),
            ("attributes-natural-language", ipp_proto.TAG_NATURAL_LANGUAGE, "en"),
        ]
        logger.warning("IPP error response: %s", ipp_proto.status_str(status_code))
        return ipp_proto.encode_ipp_response(req.version_major, req.version_minor, status_code, req.request_id,
                                            op_attrs, unsupported_attrs=unsupported_attrs)

    # ---- HTTP API and Status Pages ----

    def _handle_status_page(self):
        """Serve the main status HTML page."""
        pname = printer_name or "Not configured"
        printer_info = None
        if pname and pname != "Not configured":
            printer_info = winprint.get_printer_info(pname)

        state_map = {3: "Idle", 4: "Printing", 5: "Stopped"}
        pstate = state_map.get(printer_info.get("state", 0) if printer_info else 0, "Unknown")
        pdriver = printer_info.get("driver", "") if printer_info else ""
        pport = printer_info.get("port", "") if printer_info else ""

        jobs = job_store.get_all_jobs(limit=20)
        job_rows = ""
        for j in jobs:
            created = time.strftime("%H:%M:%S", time.localtime(j["created_at"]))
            fmt_display = j['document_format']
            # Show friendly name for Office formats
            if docrender.is_office_format(fmt_display):
                fmt_display = docrender.friendly_name(fmt_display)
            elif fmt_display.startswith("image/"):
                fmt_display = fmt_display.replace("image/", "").upper()
            elif fmt_display == "application/pdf":
                fmt_display = "PDF"
            job_rows += f"""<tr>
                <td>{j['id']}</td>
                <td>{j['job_name'][:40]}</td>
                <td>{j['username']}</td>
                <td>{j['state']}</td>
                <td>{fmt_display}</td>
                <td>{j['copies']}</td>
                <td>{created}</td>
            </tr>"""

        hostname = socket.gethostname()
        local_ip = get_local_ip()

        html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>PrintSVC - Network Print Service</title>
<style>
  * {{ margin: 0; padding: 0; box-sizing: border-box; }}
  body {{ font: 14px/1.6 -apple-system, 'Microsoft YaHei', sans-serif; background: #f5f5f5; color: #333; }}
  .container {{ max-width: 960px; margin: 20px auto; padding: 0 16px; }}
  h1 {{ font-size: 24px; color: #1a1a2e; margin-bottom: 8px; }}
  h2 {{ font-size: 18px; color: #16213e; margin: 24px 0 12px; border-bottom: 2px solid #e0e0e0; padding-bottom: 6px; }}
  .card {{ background: #fff; border-radius: 8px; padding: 20px; margin-bottom: 16px; box-shadow: 0 1px 3px rgba(0,0,0,.08); }}
  .status-grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }}
  .status-grid .label {{ color: #666; }}
  .status-grid .value {{ font-weight: 600; }}
  .status-dot {{ display: inline-block; width: 10px; height: 10px; border-radius: 50%; margin-right: 6px; }}
  .dot-green {{ background: #4caf50; }}
  .dot-red {{ background: #f44336; }}
  .dot-yellow {{ background: #ff9800; }}
  .dot-gray {{ background: #9e9e9e; }}
  table {{ width: 100%; border-collapse: collapse; }}
  th, td {{ padding: 8px 12px; text-align: left; border-bottom: 1px solid #eee; font-size: 13px; }}
  th {{ background: #fafafa; font-weight: 600; color: #555; }}
  tr:hover {{ background: #f8f9fa; }}
  .footer {{ text-align: center; color: #999; font-size: 12px; margin: 30px 0; }}
</style>
</head>
<body>
<div class="container">
  <h1>🖨️ PrintSVC</h1>
  <p style="color:#666;margin-bottom:20px;">Network Print Service for {hostname} ({local_ip})</p>

  <div class="card">
    <h2>Printer Status</h2>
    <div class="status-grid">
      <span class="label">Printer:</span>
      <span class="value">{pname}</span>
      <span class="label">Driver:</span>
      <span class="value">{pdriver}</span>
      <span class="label">Port:</span>
      <span class="value">{pport}</span>
      <span class="label">State:</span>
      <span class="value">
        <span class="status-dot dot-{'green' if pstate == 'Idle' else 'yellow' if pstate == 'Printing' else 'red'}"></span>
        {pstate}
      </span>
    </div>
  </div>

  <div class="card">
    <h2>Print Service</h2>
    <div class="status-grid">
      <span class="label">Service:</span>
      <span class="value"><span class="status-dot dot-green"></span> Running</span>
      <span class="label">IPP Port:</span>
      <span class="value">{server_port}</span>
      <span class="label">mDNS:</span>
      <span class="value"><span class="status-dot dot-green"></span> Active</span>
      <span class="label">Printer URI:</span>
      <span class="value"><code>ipp://{local_ip}:{server_port}/ipp/{pname or 'printer'}</code></span>
    </div>
  </div>

  <div class="card">
    <h2>Recent Jobs ({len(jobs)})</h2>
    <table>
      <thead>
        <tr><th>ID</th><th>Name</th><th>User</th><th>Status</th><th>Format</th><th>Copies</th><th>Time</th></tr>
      </thead>
      <tbody>
        {job_rows if job_rows else '<tr><td colspan="7" style="text-align:center;color:#999;">No print jobs yet</td></tr>'}
      </tbody>
    </table>
  </div>

  <div class="card">
    <h2>Connect Instructions</h2>
    <h3>Android (Mopria)</h3>
    <p>Open file → Print → Select "PrintSVC" from printer list.</p>
    <h3>Windows</h3>
    <p>Settings → Bluetooth & devices → Printers & scanners → Add device → Select "PrintSVC".</p>
    <h3>iOS / macOS</h3>
    <p>Open file → Print → Select "PrintSVC".</p>
  </div>

  <div class="footer">PrintSVC v1.0.0 - Running on {hostname}</div>
</div>
</body>
</html>"""
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(html.encode("utf-8"))))
        self.end_headers()
        self.wfile.write(html.encode("utf-8"))

    def _handle_api_status(self):
        """JSON API for status."""
        pname = printer_name or "Not configured"
        info = winprint.get_printer_info(pname) if pname != "Not configured" else None
        state = info.get("state", 0) if info else 0
        status_data = {
            "service": "PrintSVC",
            "version": "1.0.0",
            "printer": pname,
            "printer_state": state,
            "printer_ok": state == 3 or state == 4,
            "driver": info.get("driver", "") if info else "",
            "port": info.get("port", "") if info else "",
            "active_jobs": len(job_store.get_active_jobs()),
            "total_jobs": len(job_store),
        }
        self._send_json(status_data)

    def _handle_api_printers(self):
        """JSON API listing available printers."""
        printers = winprint.list_printers()
        self._send_json({"printers": printers, "selected": printer_name})

    def _handle_ipp_get_status(self):
        """Handle IPP path GET (for printer status checks)."""
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"IPP/1.1 200 OK\r\n")

    def _handle_json_api(self, body):
        """Handle JSON API POST requests."""
        try:
            data = json.loads(body)
            action = data.get("action", "")
            if action == "list_printers":
                printers = winprint.list_printers()
                self._send_json({"printers": printers, "selected": printer_name})
            else:
                self._send_json({"error": f"Unknown action: {action}"}, 400)
        except json.JSONDecodeError:
            self._send_json({"error": "Invalid JSON"}, 400)

    def _send_json(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _supports_document_format(doc_format):
    return (doc_format.lower() in ipp_proto.PDF_FORMAT_NAMES + ipp_proto.IMAGE_FORMATS + ipp_proto.RAW_FORMATS
            or docrender.is_office_format(doc_format.lower()))


def _print_document(pname, doc_data, doc_format, copies=1, sides="one-sided", orientation=3,
                    margins=None, control=None):
    """Dispatch a print job to the appropriate printer backend."""
    logger.info("Printing %d bytes to %s (format=%s, copies=%d, sides=%s, orientation=%d)",
                len(doc_data), pname, doc_format, copies, sides, orientation)

    doc_format = doc_format.lower()
    if doc_format in ipp_proto.PDF_FORMAT_NAMES:
        winprint.print_pdf(pname, doc_data, copies=copies, sides=sides, orientation=orientation,
                           margins=margins, use_document_orientation=doc_format == "application/pclm",
                           control=control)
    elif doc_format in ipp_proto.IMAGE_FORMATS:
        winprint.print_image(pname, doc_data, copies=copies, sides=sides, orientation=orientation,
                             margins=margins, control=control)
    elif doc_format in ipp_proto.RAW_FORMATS:
        winprint.print_raw(pname, doc_data, control=control)
    elif docrender.is_office_format(doc_format):
        logger.info("Converting Office document (%s) to PDF for printing", doc_format)
        pdf_data = docrender.office_to_pdf(doc_data, doc_format)
        winprint.print_pdf(pname, pdf_data, copies=copies, sides=sides, orientation=orientation,
                           margins=margins, control=control)
    else:
        raise ValueError(f"Unsupported document format: {doc_format}")


class _IPPHTTPServer(ThreadingHTTPServer):
    def __init__(self, address):
        super().__init__(address, IPPHandler)
        self._connections = threading.BoundedSemaphore(MAX_HTTP_CONNECTIONS)

    def process_request(self, request, client_address):
        if not self._connections.acquire(blocking=False):
            try:
                request.settimeout(0.1)
                request.sendall(b"HTTP/1.0 503 Service Unavailable\r\nContent-Length: 0\r\n\r\n")
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._connections.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._connections.release()


class IPPServer:
    """Main IPP server wrapper."""

    def __init__(self, host="0.0.0.0", port=631):
        self.host = host
        self.port = port
        self._server = None
        self._thread = None

    def start(self):
        """Start the HTTP/IPP server."""
        try:
            self._server = _IPPHTTPServer((self.host, self.port))
            self._thread = threading.Thread(target=self._server.serve_forever, daemon=True, name="IPPServer")
            self._thread.start()
            logger.info("IPP server running on %s:%d", self.host, self.port)
            return True
        except Exception as e:
            logger.error("Failed to start IPP server on %s:%d: %s", self.host, self.port, e)
            return False

    def stop(self):
        """Stop the server."""
        if self._server:
            try:
                if self._thread and self._thread.is_alive():
                    self._server.shutdown()
                self._server.server_close()
            except Exception as e:
                logger.warning("Error closing server: %s", e)
            self._server = None
        logger.info("IPP server stopped")
