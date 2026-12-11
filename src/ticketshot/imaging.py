"""Validate and re-encode every received image."""
import hashlib
from dataclasses import dataclass
from io import BytesIO

from django.core.exceptions import ValidationError
from django.utils.translation import gettext as _
from django.core.files.base import ContentFile
from PIL import Image, ImageOps, UnidentifiedImageError, features

from . import conf

# MPO is how many phones save a JPEG photo (with a second, hidden picture).
ACCEPTED = {"PNG", "WEBP", "JPEG", "MPO"}
EXTENSIONS = {"WEBP": "webp", "JPEG": "jpg", "PNG": "png"}


@dataclass(frozen=True)
class CleanImage:
    """Validated, re-encoded image ready for storage."""
    data: bytes
    ext: str
    width: int
    height: int
    @property
    def size(self):
        return len(self.data)
    @property
    def sha256(self):
        return hashlib.sha256(self.data).hexdigest()

    def content(self):
        return ContentFile(self.data)


def target_format():
    config = conf.current()
    if config.image_format == "WEBP" and not features.check("webp"):
        return "PNG"
    return config.image_format


def _open_checked(data):
    """Open an image and check format, dimensions, and integrity."""
    config = conf.current()
    try:
        probe = Image.open(BytesIO(data))
        if probe.format not in ACCEPTED:
            raise ValidationError(_("Unsupported image format: use PNG, JPEG, or WebP."))
        # Only the first picture would be kept, which is not what was sent.
        if probe.format != "MPO" and getattr(probe, "is_animated", False):
            raise ValidationError(_("Animated images are not accepted."))
        width, height = probe.size
        if width * height > config.max_image_pixels:
            raise ValidationError(_("The image is %(width)s×%(height)s: too large.") %
                                  {"width": width, "height": height})
        probe.verify()
        image = Image.open(BytesIO(data))
        image.load()
        # A photo stands as its camera saw it: the re-encode drops the EXIF
        # (location included) that said how to turn it.
        image = ImageOps.exif_transpose(image)
    except Image.DecompressionBombError as exc:
        raise ValidationError(_("The image has too many pixels to open.")) from exc
    # ValueError: a decoder limit, such as a text chunk too large to unpack.
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError) as exc:
        raise ValidationError(_("The file is not a valid image.")) from exc
    return image


def _has_alpha(image):
    # A transparent color (PNG tRNS) counts too, in any mode.
    return image.mode in ("RGBA", "LA", "PA") or "transparency" in image.info


def _encode(image, fmt):
    if not _has_alpha(image):
        image = image.convert("RGB")
    else:
        # Before the metadata goes: the transparent color lives there.
        image = image.convert("RGBA")
        # A fully transparent pixel keeps its color in the file, where
        # removing the alpha shows it again: it is stored as clear black.
        alpha = image.getchannel("A")
        cleared = Image.new("RGBA", image.size, (0, 0, 0, 0))
        cleared.paste(image, mask=alpha.point(lambda value: 255 if value else 0))
        image = cleared
        if fmt == "JPEG":
            # A transparent pixel still has a color, which JPEG would show.
            flat = Image.new("RGB", image.size, (255, 255, 255))
            flat.paste(image, mask=image.getchannel("A"))
            image = flat
    # Pixels only: no EXIF, XMP, text, or color profile reaches storage.
    image.info.clear()
    options = {
        "WEBP": {"quality": conf.current().image_quality, "method": 4},
        "JPEG": {"quality": conf.current().image_quality},
        "PNG": {"optimize": True},
    }[fmt]
    out = BytesIO()
    image.save(out, fmt, **options)
    return out.getvalue()


def _check_size(size):
    max_bytes = conf.current().max_image_bytes
    if size > max_bytes:
        raise ValidationError(
            _("The image is %(size)s KB; the limit is %(limit)s KB.") %
            {"size": size // 1024, "limit": max_bytes // 1024})


def _check_stored(size):
    max_bytes = conf.current().max_image_bytes
    if size > max_bytes:
        raise ValidationError(
            _("Once saved, the image would be %(size)s KB; the limit is %(limit)s KB.") %
            {"size": size // 1024, "limit": max_bytes // 1024})


def normalize(data):
    """Return a CleanImage from bytes or raise ValidationError."""
    _check_size(len(data))
    fmt = target_format()
    image = _open_checked(data)
    encoded = _encode(image, fmt)
    # A small JPEG can become a large PNG: the limit holds for what is kept.
    _check_stored(len(encoded))
    return CleanImage(encoded, EXTENSIONS[fmt], *image.size)


def normalize_upload(upload):
    """Normalize an upload after checking its size before reading."""
    _check_size(upload.size)
    return normalize(upload.read())
