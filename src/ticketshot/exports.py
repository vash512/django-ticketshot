"""Local copies of ticket captures, so a person or an assistant can see them."""
import re
from pathlib import Path

from django.conf import settings

from .storage import backend_for

# Default folder, relative to BASE_DIR, for what the commands download.
FOLDER = ".ticketshot"
EXTENSIONS = ("webp", "png", "jpg", "jpeg")


def project_path(value):
    """Resolve a relative path from the project folder."""
    return Path(getattr(settings, "BASE_DIR", None) or Path.cwd()) / value


def private_folder(path):
    """Create a folder; one this call creates is kept out of version control.

    Captures can show private data. An existing folder is left alone: it may
    be one the team tracks.
    """
    path = Path(path).absolute()
    missing = [part for part in (path, *path.parents) if not part.exists()]
    path.mkdir(parents=True, exist_ok=True)
    if missing:
        (missing[-1] / ".gitignore").write_text("*\n", encoding="utf-8")
    return path


def file_name(image):
    parts = (f"{image.position + 1:02d}", image.role, image.device)
    stem = "-".join(re.sub(r"[^a-z0-9_]", "", part) for part in parts if part)
    ext = image.image.name.rpartition(".")[2].lower()
    return f"{stem}.{ext if ext in EXTENSIONS else 'bin'}"


def _copy(image, target):
    # Captures never change: a complete copy is not downloaded again.
    if target.exists() and target.stat().st_size == image.size_bytes:
        return
    with backend_for(image.storage_mode).open(image.image.name, "rb") as source:
        target.write_bytes(source.read())


def captures(ticket, root, copy=True):
    """Copy a ticket's captures to `root/<KEY>/`.

    Return the copied paths and one message per capture that failed. With
    `copy=False`, only return where they would go.
    """
    images = list(ticket.images.all())
    if not images:
        return [], []
    if not copy:
        return [Path(root).absolute() / ticket.key / file_name(image) for image in images], []
    folder = private_folder(root) / ticket.key
    folder.mkdir(exist_ok=True)
    copied, failed = [], []
    for image in images:
        target = folder / file_name(image)
        try:
            _copy(image, target)
        except Exception as exc:  # noqa: BLE001 - storage backends raise their own errors
            failed.append(f"{ticket.key} · {image.position + 1}: {type(exc).__name__}: {exc}")
        else:
            copied.append(target)
    return copied, failed
