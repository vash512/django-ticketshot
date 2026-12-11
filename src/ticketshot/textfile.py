"""Read and replace a team's text file without changing its encoding."""
import codecs
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from django.core.exceptions import ValidationError
from django.utils.translation import gettext as _

BOMS = ((codecs.BOM_UTF8, "utf-8"), (codecs.BOM_UTF16_LE, "utf-16-le"),
        (codecs.BOM_UTF16_BE, "utf-16-be"))


@dataclass(frozen=True)
class TextFile:
    path: Path
    # Bytes on disk when read; None when the file did not exist.
    raw: Optional[bytes]
    text: str = ""
    bom: bytes = b""
    codec: str = "utf-8"


def _bytes(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValidationError(_("Cannot read %(path)s: %(error)s") %
                              {"path": path, "error": exc}) from exc


def read(path):
    # Resolve links so a replaced file keeps being the one they point to.
    path = Path(path).resolve()
    raw = _bytes(path)
    if raw is None:
        return TextFile(path, None)
    bom, codec = next(((b, c) for b, c in BOMS if raw.startswith(b)), (b"", "utf-8"))
    try:
        text = raw[len(bom):].decode(codec)
    except UnicodeDecodeError:
        text = None
    # UTF-16 without a BOM decodes as UTF-8 full of NUL characters.
    if text is None or "\0" in text:
        raise ValidationError(_("%(path)s is not UTF-8 or UTF-16 text; it was not changed.") %
                              {"path": path})
    return TextFile(path, raw, text, bom, codec)


def _replace(path, data):
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=".ticketshot-", suffix=".tmp")
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(data)
        shutil.copymode(path, temporary)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def write(source, text):
    """Save text over what `read` returned, unless the file changed meanwhile."""
    path = source.path
    if _bytes(path) != source.raw:
        raise ValidationError(_("%(path)s changed while updating it; run the command again.") %
                              {"path": path})
    data = source.bom + text.encode(source.codec)
    try:
        if source.raw is None:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "xb") as out:
                out.write(data)
        elif data != source.raw:
            _replace(path, data)
    except OSError as exc:
        raise ValidationError(_("Cannot write %(path)s: %(error)s") %
                              {"path": path, "error": exc}) from exc
