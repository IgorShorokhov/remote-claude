import io
import json
import mimetypes
import os
import re
import shutil
import stat
import subprocess
import tarfile
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from urllib.parse import quote

from . import users

NAME = "outbox"
ATTACHMENTS = "attachments"
SUBDIRS = frozenset((NAME, ATTACHMENTS))
MAX_BYTES = 250 * 1024 * 1024
MAX_FILES = 200
PREVIEW_TEXT_MAX = 2 * 1024 * 1024
EXTRACT_MAX_BYTES = 25 * 1024 * 1024
EXTRACT_XML_MAX = 5 * 1024 * 1024
EXTRACT_TEXT_MAX = 200 * 1024
EXTRACT_ENTRIES_MAX = 300
PDF_MAX_BYTES = 50 * 1024 * 1024
PDF_MAX_PAGE = 200
CHUNK = 1 << 16
FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK

EXTENSIONLESS_TEXT = frozenset(("dockerfile", "makefile", "readme", "license", "gemfile", "procfile"))

PREVIEW_TYPES = {
    # Images
    "jpg": ("image", "image/jpeg"),
    "jpeg": ("image", "image/jpeg"),
    "png": ("image", "image/png"),
    "webp": ("image", "image/webp"),
    "gif": ("image", "image/gif"),
    "bmp": ("image", "image/bmp"),
    "avif": ("image", "image/avif"),
    "ico": ("image", "image/x-icon"),
    "svg": ("image", "image/svg+xml"),
    # Text & source code
    "txt": ("text", "text/plain; charset=utf-8"),
    "md": ("text", "text/plain; charset=utf-8"),
    "markdown": ("text", "text/plain; charset=utf-8"),
    "py": ("text", "text/plain; charset=utf-8"),
    "js": ("text", "text/plain; charset=utf-8"),
    "mjs": ("text", "text/plain; charset=utf-8"),
    "cjs": ("text", "text/plain; charset=utf-8"),
    "ts": ("text", "text/plain; charset=utf-8"),
    "tsx": ("text", "text/plain; charset=utf-8"),
    "jsx": ("text", "text/plain; charset=utf-8"),
    "json": ("text", "text/plain; charset=utf-8"),
    "jsonl": ("text", "text/plain; charset=utf-8"),
    "yaml": ("text", "text/plain; charset=utf-8"),
    "yml": ("text", "text/plain; charset=utf-8"),
    "toml": ("text", "text/plain; charset=utf-8"),
    "xml": ("text", "text/plain; charset=utf-8"),
    "css": ("text", "text/plain; charset=utf-8"),
    "scss": ("text", "text/plain; charset=utf-8"),
    "less": ("text", "text/plain; charset=utf-8"),
    "sh": ("text", "text/plain; charset=utf-8"),
    "bash": ("text", "text/plain; charset=utf-8"),
    "zsh": ("text", "text/plain; charset=utf-8"),
    "sql": ("text", "text/plain; charset=utf-8"),
    "c": ("text", "text/plain; charset=utf-8"),
    "h": ("text", "text/plain; charset=utf-8"),
    "cpp": ("text", "text/plain; charset=utf-8"),
    "hpp": ("text", "text/plain; charset=utf-8"),
    "cc": ("text", "text/plain; charset=utf-8"),
    "rs": ("text", "text/plain; charset=utf-8"),
    "go": ("text", "text/plain; charset=utf-8"),
    "java": ("text", "text/plain; charset=utf-8"),
    "kt": ("text", "text/plain; charset=utf-8"),
    "swift": ("text", "text/plain; charset=utf-8"),
    "rb": ("text", "text/plain; charset=utf-8"),
    "php": ("text", "text/plain; charset=utf-8"),
    "lua": ("text", "text/plain; charset=utf-8"),
    "r": ("text", "text/plain; charset=utf-8"),
    "ini": ("text", "text/plain; charset=utf-8"),
    "cfg": ("text", "text/plain; charset=utf-8"),
    "conf": ("text", "text/plain; charset=utf-8"),
    "log": ("text", "text/plain; charset=utf-8"),
    "diff": ("text", "text/plain; charset=utf-8"),
    "patch": ("text", "text/plain; charset=utf-8"),
    "tex": ("text", "text/plain; charset=utf-8"),
    "bib": ("text", "text/plain; charset=utf-8"),
    # Delimited tables
    "csv": ("table", "text/plain; charset=utf-8"),
    "tsv": ("table", "text/plain; charset=utf-8"),
    # HTML
    "html": ("html", "text/html; charset=utf-8"),
    "htm": ("html", "text/html; charset=utf-8"),
    # PDF
    "pdf": ("pdf", "application/pdf"),
    # Audio
    "mp3": ("audio", "audio/mpeg"),
    "wav": ("audio", "audio/wav"),
    "ogg": ("audio", "audio/ogg"),
    "m4a": ("audio", "audio/mp4"),
    "flac": ("audio", "audio/flac"),
    "aac": ("audio", "audio/aac"),
    "opus": ("audio", "audio/opus"),
    # Video
    "mp4": ("video", "video/mp4"),
    "webm": ("video", "video/webm"),
    "mov": ("video", "video/quicktime"),
    "m4v": ("video", "video/mp4"),
    # Structured/archive extraction
    "zip": ("extract", "application/json; charset=utf-8"),
    "tar": ("extract", "application/json; charset=utf-8"),
    "tgz": ("extract", "application/json; charset=utf-8"),
    "tar.gz": ("extract", "application/json; charset=utf-8"),
    "docx": ("extract", "application/json; charset=utf-8"),
    "xlsx": ("extract", "application/json; charset=utf-8"),
}

_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
_PDF_PAGES_RE = re.compile(r"^Pages:\s*(\d+)\s*$", re.MULTILINE)


class OutboxError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


def chat_folder(cwd: str | None) -> Path | None:
    if not cwd:
        return None
    try:
        folder = Path(os.path.realpath(cwd))
        root = Path(os.path.realpath(users.chat_root()))
    except (OSError, ValueError):
        return None
    if folder.parent != root or os.path.islink(cwd):
        return None
    return folder


def ensure(folder: Path) -> None:
    path = folder / NAME
    if os.path.islink(path):
        return
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        pass
    except OSError:
        return
    # The portal runs with umask 0117, which strips the execute bit from mkdir(mode=0o700); without it nobody can use the folder.
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return
    try:
        st = os.fstat(fd)
        if st.st_uid == os.getuid() and (st.st_mode & 0o700) != 0o700:
            os.fchmod(fd, 0o700)
    except OSError:
        pass
    finally:
        os.close(fd)


def valid_name(name: str) -> bool:
    return (
        isinstance(name, str)
        and 0 < len(name) <= 255
        and name not in (".", "..")
        and not name.startswith(".")
        and "/" not in name
        and "\\" not in name
        and not any(ord(c) < 32 or ord(c) == 127 for c in name)
    )


def _open_dir(folder: Path, subdir: str = NAME) -> int:
    if subdir not in SUBDIRS:
        raise OutboxError(400, "Bad folder")
    fd = os.open(folder, FLAGS | os.O_DIRECTORY)
    try:
        sub = os.open(subdir, FLAGS | os.O_DIRECTORY, dir_fd=fd)
    finally:
        os.close(fd)
    return sub


def kind(name: str) -> str:
    ext = name.rsplit(".", 1)[-1].upper() if "." in name else ""
    return ext[:8] if ext else "FILE"


def listing(folder: Path | None, subdir: str = NAME) -> list[dict]:
    if folder is None:
        return []
    try:
        fd = _open_dir(folder, subdir=subdir)
    except OSError:
        return []
    out = []
    try:
        with os.scandir(fd) as it:
            for e in it:
                if len(out) >= MAX_FILES:
                    break
                if not valid_name(e.name):
                    continue
                try:
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                    continue
                out.append({
                    "name": e.name,
                    "size": st.st_size,
                    "mtime": st.st_mtime,
                    "type": kind(e.name),
                    "too_big": st.st_size > MAX_BYTES,
                    "preview": preview_kind(e.name),
                })
    finally:
        os.close(fd)
    out.sort(key=lambda f: (f["mtime"], f["name"]))
    return out


def open_file_stat(folder: Path | None, name: str, subdir: str = NAME) -> tuple[int, int, int]:
    if folder is None:
        raise OutboxError(404, "No folder for this chat")
    if not valid_name(name):
        raise OutboxError(403, "Bad file name")
    try:
        dfd = _open_dir(folder, subdir=subdir)
    except OSError:
        raise OutboxError(404, "No folder for this chat")
    try:
        fd = os.open(name, FLAGS, dir_fd=dfd)
    except OSError:
        raise OutboxError(404, "File not found or not allowed")
    finally:
        os.close(dfd)
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        os.close(fd)
        raise OutboxError(403, "Regular files only, no links")
    if st.st_size > MAX_BYTES:
        os.close(fd)
        raise OutboxError(413, "File is over 250 MB and cannot be downloaded here")
    return fd, st.st_size, st.st_mtime_ns


def open_file(folder: Path | None, name: str, subdir: str = NAME) -> tuple[int, int]:
    fd, size, _ = open_file_stat(folder, name, subdir=subdir)
    return fd, size


def stream(fd: int, size: int):
    # The file object owns the descriptor: it is closed even when the response is dropped before the first chunk is asked for.
    source = os.fdopen(fd, "rb", buffering=0)

    def chunks():
        with source:
            left = size
            while left > 0:
                data = source.read(min(CHUNK, left))
                if not data:
                    break
                left -= len(data)
                yield data

    return chunks()


def stream_range(fd: int, start: int, length: int):
    source = os.fdopen(fd, "rb", buffering=0)

    def chunks():
        with source:
            source.seek(start)
            left = length
            while left > 0:
                data = source.read(min(CHUNK, left))
                if not data:
                    break
                left -= len(data)
                yield data

    return chunks()


def parse_range(header: str | None, size: int) -> tuple[int, int] | None:
    if not header or size <= 0:
        return None
    m = _RANGE_RE.fullmatch(header.strip())
    if not m:
        return None
    s_raw, e_raw = m.group(1), m.group(2)
    if not s_raw and not e_raw:
        return None
    if not s_raw:
        suffix = int(e_raw)
        if suffix <= 0:
            return None
        start = max(0, size - suffix)
        end = size - 1
        return start, end
    start = int(s_raw)
    if start >= size:
        return None
    end = int(e_raw) if e_raw else size - 1
    end = min(end, size - 1)
    if end < start:
        return None
    return start, end


def make_etag(size: int, mtime_ns: int, variant: str = "") -> str:
    tag = f"{size:x}-{mtime_ns:x}" + (f"-{variant}" if variant else "")
    return f'W/"{tag}"'


def etag_matches(header: str | None, etag: str) -> bool:
    if not header:
        return False
    raw = header.strip()
    if raw == "*":
        return True
    norm = etag.removeprefix("W/")
    return any(part.strip().removeprefix("W/") == norm for part in raw.split(","))


def _disposition_name(name: str) -> tuple[str, str]:
    ascii_name = "".join(c if 32 <= ord(c) < 127 and c not in '"\\;' else "_" for c in name) or "file"
    return ascii_name, quote(name, safe="")


def headers(name: str, size: int) -> dict:
    ascii_name, encoded = _disposition_name(name)
    return {
        "Content-Disposition": f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{encoded}',
        "Content-Length": str(size),
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "sandbox; default-src 'none'",
        "Cache-Control": "no-store",
    }


def media_type(name: str) -> str:
    return mimetypes.guess_type(name)[0] or "application/octet-stream"


def _ext_key(name: str) -> str:
    low = name.lower()
    if low.endswith(".tar.gz"):
        return "tar.gz"
    if "." in low:
        return low.rsplit(".", 1)[-1]
    return low if low in EXTENSIONLESS_TEXT else ""


def preview_kind(name: str) -> str | None:
    key = _ext_key(name)
    if key in EXTENSIONLESS_TEXT:
        return "text"
    found = PREVIEW_TYPES.get(key)
    return found[0] if found else None


def preview_media_type(name: str) -> str:
    key = _ext_key(name)
    if key in EXTENSIONLESS_TEXT:
        return "text/plain; charset=utf-8"
    return PREVIEW_TYPES[key][1]


def preview_headers(
    name: str,
    size: int,
    scripts: bool = False,
    etag: str | None = None,
    accept_ranges: bool = False,
) -> dict:
    ascii_name, encoded = _disposition_name(name)
    pkind = preview_kind(name)
    if pkind == "html":
        policy = ("sandbox allow-scripts; script-src 'unsafe-inline'; " if scripts else "sandbox; ") + (
            "default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:; media-src data:; "
            "base-uri 'none'; form-action 'none'; frame-ancestors 'self'"
        )
    elif pkind == "pdf":
        policy = "default-src 'none'; object-src 'self'; frame-ancestors 'self'"
    else:
        policy = "sandbox; default-src 'none'; frame-ancestors 'self'"
    out = {
        "Content-Disposition": f'inline; filename="{ascii_name}"; filename*=UTF-8\'\'{encoded}',
        "Content-Length": str(size),
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": policy,
        "Cache-Control": "private, max-age=0, must-revalidate" if etag else "no-store",
    }
    if etag:
        out["ETag"] = etag
    if accept_ranges:
        out["Accept-Ranges"] = "bytes"
    return out


def _read_zip_member(z: zipfile.ZipFile, member: str) -> bytes | None:
    try:
        info = z.getinfo(member)
    except KeyError:
        return None
    if info.file_size > EXTRACT_XML_MAX:
        raise OutboxError(413, "Document content is too large to preview")
    with z.open(info) as stream:
        data = stream.read(EXTRACT_XML_MAX + 1)
    if len(data) > EXTRACT_XML_MAX:
        raise OutboxError(413, "Document content is too large to preview")
    return data


def _extract_docx(stream) -> dict:
    with zipfile.ZipFile(stream) as z:
        xml_bytes = _read_zip_member(z, "word/document.xml")
        if xml_bytes is None:
            raise OutboxError(422, "Invalid Word document")
    root = ET.fromstring(xml_bytes)
    paragraphs = []
    total = 0
    for node in root.iter():
        if node.tag.endswith("}p"):
            parts = [t.text for t in node.iter() if t.tag.endswith("}t") and t.text]
            line = "".join(parts).strip()
            if line:
                paragraphs.append(line)
                total += len(line) + 1
                if total >= EXTRACT_TEXT_MAX:
                    break
    return {"kind": "docx", "text": "\n\n".join(paragraphs)[:EXTRACT_TEXT_MAX]}


def _col_index(ref: str) -> int:
    idx = 0
    for ch in ref:
        if "A" <= ch <= "Z":
            idx = idx * 26 + (ord(ch) - 64)
        elif "a" <= ch <= "z":
            idx = idx * 26 + (ord(ch) - 96)
        else:
            break
    return max(0, idx - 1)


def _extract_xlsx(stream) -> dict:
    with zipfile.ZipFile(stream) as z:
        shared: list[str] = []
        sst_bytes = _read_zip_member(z, "xl/sharedStrings.xml")
        if sst_bytes:
            sst = ET.fromstring(sst_bytes)
            for si in sst:
                if si.tag.endswith("}si"):
                    shared.append("".join(t.text for t in si.iter() if t.tag.endswith("}t") and t.text))

        sheet_names: list[str] = []
        wb_bytes = _read_zip_member(z, "xl/workbook.xml")
        if wb_bytes:
            wb = ET.fromstring(wb_bytes)
            for el in wb.iter():
                if el.tag.endswith("}sheet") and el.attrib.get("name"):
                    sheet_names.append(el.attrib["name"])

        sheet_files = sorted(
            n for n in z.namelist() if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n)
        )[:5]
        if not sheet_files:
            raise OutboxError(422, "No worksheets found in workbook")

        sheets = []
        for idx, sfile in enumerate(sheet_files):
            s_bytes = _read_zip_member(z, sfile)
            if not s_bytes:
                continue
            root = ET.fromstring(s_bytes)
            rows: list[list[str]] = []
            for row_el in root.iter():
                if not row_el.tag.endswith("}row"):
                    continue
                if len(rows) >= 200:
                    break
                row_cells: dict[int, str] = {}
                max_col = -1
                for c in row_el:
                    if not c.tag.endswith("}c"):
                        continue
                    ref = c.attrib.get("r", "")
                    col = _col_index(ref) if ref else (max_col + 1)
                    if col >= 30:
                        continue
                    max_col = max(max_col, col)
                    ctype = c.attrib.get("t", "")
                    val = ""
                    if ctype == "inlineStr":
                        val = "".join(t.text for t in c.iter() if t.tag.endswith("}t") and t.text)
                    else:
                        v_el = next((ch for ch in c if ch.tag.endswith("}v")), None)
                        if v_el is not None and v_el.text is not None:
                            if ctype == "s":
                                try:
                                    val = shared[int(v_el.text)]
                                except (ValueError, IndexError):
                                    val = v_el.text
                            else:
                                val = v_el.text
                    row_cells[col] = val
                if max_col >= 0:
                    rows.append([row_cells.get(i, "") for i in range(max_col + 1)])
            title = sheet_names[idx] if idx < len(sheet_names) else f"Sheet {idx + 1}"
            sheets.append({"name": title, "rows": rows})
    return {"kind": "xlsx", "sheets": sheets}


def extract_preview(fd: int, name: str, size: int) -> dict:
    if size > EXTRACT_MAX_BYTES:
        os.close(fd)
        raise OutboxError(413, "File is too large to inspect; download it instead")
    key = _ext_key(name)
    with os.fdopen(fd, "rb") as stream:
        raw = stream.read(EXTRACT_MAX_BYTES + 1)
    if len(raw) > EXTRACT_MAX_BYTES:
        raise OutboxError(413, "File is too large to inspect; download it instead")
    buf = io.BytesIO(raw)
    try:
        if key == "zip":
            with zipfile.ZipFile(buf) as z:
                entries = [
                    {"name": info.filename, "size": info.file_size, "dir": info.is_dir()}
                    for info in z.infolist()[:EXTRACT_ENTRIES_MAX]
                ]
                return {"kind": "archive", "total": len(z.infolist()), "entries": entries}
        if key in ("tar", "tgz", "tar.gz"):
            with tarfile.open(fileobj=buf, mode="r:*") as tf:
                members = tf.getmembers()
                entries = [
                    {"name": m.name, "size": m.size, "dir": m.isdir()}
                    for m in members[:EXTRACT_ENTRIES_MAX]
                ]
                return {"kind": "archive", "total": len(members), "entries": entries}
        if key == "docx":
            return _extract_docx(buf)
        if key == "xlsx":
            return _extract_xlsx(buf)
    except OutboxError:
        raise
    except (zipfile.BadZipFile, tarfile.TarError, ET.ParseError, OSError, ValueError):
        raise OutboxError(422, "Could not read file contents")
    raise OutboxError(415, "No preview for this file type")


def pdf_meta(fd: int, size: int) -> dict:
    if size > PDF_MAX_BYTES:
        os.close(fd)
        raise OutboxError(413, "PDF is too large to render pages")
    has_renderer = bool(shutil.which("pdftoppm"))
    has_info = bool(shutil.which("pdfinfo"))
    if not has_info:
        os.close(fd)
        return {"kind": "pdf", "pages": None, "renderer": has_renderer}
    with os.fdopen(fd, "rb") as stream:
        raw = stream.read(PDF_MAX_BYTES + 1)
    try:
        res = subprocess.run(["pdfinfo", "-"], input=raw, capture_output=True, timeout=10, check=True)
        m = _PDF_PAGES_RE.search(res.stdout.decode("utf-8", "replace"))
        pages = int(m.group(1)) if m else None
    except (subprocess.SubprocessError, OSError, ValueError):
        pages = None
    return {"kind": "pdf", "pages": pages, "renderer": has_renderer}


def pdf_page_png(fd: int, size: int, page: int) -> bytes:
    if page < 1 or page > PDF_MAX_PAGE:
        os.close(fd)
        raise OutboxError(400, "Page out of range")
    if size > PDF_MAX_BYTES:
        os.close(fd)
        raise OutboxError(413, "PDF is too large to render pages")
    if not shutil.which("pdftoppm"):
        os.close(fd)
        raise OutboxError(501, "PDF page renderer is not installed")
    with os.fdopen(fd, "rb") as stream:
        raw = stream.read(PDF_MAX_BYTES + 1)
    try:
        res = subprocess.run(
            ["pdftoppm", "-png", "-r", "130", "-f", str(page), "-l", str(page), "-singlefile", "-"],
            input=raw,
            capture_output=True,
            timeout=15,
            check=True,
        )
    except (subprocess.SubprocessError, OSError):
        raise OutboxError(422, "Could not render PDF page")
    if not res.stdout:
        raise OutboxError(404, "PDF page not found")
    return res.stdout
