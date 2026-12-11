"""Capture a view from the review site with a headless browser.

Playwright is optional (`pip install "django-ticketshot[capture]"`). Captures
hide what the bar hides: the configured selectors, password fields, emails,
and phone numbers, with the bar's own masking module. The service user of
`TICKETSHOT["CAPTURE_LOGIN"]` is only sent to `REVIEW_URL` or to this
machine.
"""
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qsl, unquote, urlsplit

from django.conf import settings
from django.shortcuts import resolve_url
from django.utils.translation import gettext as _, to_locale

from . import conf, exports, states, urltemplate
from .assets import BAR_DIR

# Browser context per device.
VIEWPORTS = {
    "desktop": {"viewport": {"width": 1440, "height": 900}},
    "mobile": {"viewport": {"width": 390, "height": 844}, "device_scale_factor": 2,
               "is_mobile": True, "has_touch": True},
}
MAX_HEIGHT = 6000
SETTLE_MS = 5000
MASK_COLOR = "#8b8f98"
MASK_MODULE = Path(__file__).parent / "static" / BAR_DIR / "mask.js"
LOOPBACK = ("localhost", "127.0.0.1", "::1")
PORTS = {"http": 80, "https": 443}
LOGIN_FORM = 'form:has(input[type="password"])'
USER_FIELD = ('input[name="username"], input[name="email"], input[type="email"], '
              'input[type="text"]')
PASSWORD_FIELD = 'input[type="password"]'
# Every address a submitted login form can send its fields to.
FORM_TARGETS = """(form) => [form.getAttribute('action'),
  ...Array.from(form.querySelectorAll('[formaction]'), (b) => b.getAttribute('formaction'))]
  .map((target) => target ? new URL(target, document.baseURI).href : document.location.href)"""
# Runs after the bar's masking module inside `mask_script`.
MASK_PAGE = """
document.querySelectorAll('[data-ticketshot-ui]').forEach(
  (el) => el.style.setProperty('display', 'none', 'important'));
const roots = [document.body || document.documentElement];
const hosts = [document.documentElement];
for (let i = 0; i < hosts.length; i++) {
  hosts[i].querySelectorAll('*').forEach((el) => {
    if (el.shadowRoot) { roots.push(el.shadowRoot); hosts.push(el.shadowRoot); }
  });
}
const mask = createMask(options);
return roots.reduce((count, root) => count + (options.verify
  ? mask.maskFields(root) + (options.patterns.length ? mask.maskTextNodes(root) : 0)
  : mask.apply(root)), 0);"""


class CaptureError(Exception):
    """A capture could not be taken safely."""


@dataclass(frozen=True)
class Request:
    base_url: str
    path: str
    devices: tuple
    folder: Path
    login_path: str
    # `(username, password)`, or None to capture without signing in.
    login: Optional[tuple] = field(default=None, repr=False)


# --------------------------------------------------------------- planning

def origin(url):
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    return parts.scheme, (parts.hostname or "").lower(), port or PORTS.get(parts.scheme)


def _base(base_url):
    base = (base_url or conf.current().review_url).strip().rstrip("/")
    if not base:
        raise CaptureError(_("Pass --base-url or configure TICKETSHOT['REVIEW_URL']."))
    found = origin(base)
    if found is None or found[0] not in PORTS or not found[1] or "@" in urlsplit(base).netloc:
        raise CaptureError(_("%(url)s is not an http(s) address without credentials.") % {"url": base})
    return base


def trusted(base):
    """True for the review site and this machine, where the login may go."""
    host = origin(base)[1]
    review = conf.current().review_url.strip()
    return host in LOOPBACK or host.endswith(".localhost") or \
        bool(review) and origin(base) == origin(review)


def _view_path(url, base):
    try:
        parts = urlsplit(url.strip())
    except ValueError as exc:
        raise CaptureError(_("%(url)s is not a valid address.") % {"url": url}) from exc
    if (parts.scheme or parts.netloc) and origin(url) != origin(base):
        raise CaptureError(_("--url must be a path on %(base)s.") % {"base": base})
    return urltemplate.relative(url)


def credentials():
    """Return the configured `(username, password)`, or None."""
    value = conf.current().capture_login
    if callable(value):
        value = value()
    if not value:
        return None
    if isinstance(value, dict):
        value = (value.get("username"), value.get("password"))
    if not (isinstance(value, (tuple, list)) and len(value) == 2 and all(value)):
        raise CaptureError(_("TICKETSHOT['CAPTURE_LOGIN'] returned no username and password."))
    return str(value[0]), str(value[1])


def default_folder():
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    return exports.project_path(Path(exports.FOLDER) / "captures" / stamp)


def prepare(url, device, *, base_url="", folder="", login_path="", use_login=True):
    """Validate what to capture; nothing is opened yet."""
    base = _base(base_url)
    path = _view_path(url, base)
    login = credentials() if use_login else None
    if login and not trusted(base):
        raise CaptureError(_("The capture login is only sent to REVIEW_URL or this machine. "
                             "Pass --no-login to capture %(base)s without signing in.") % {"base": base})
    devices = tuple(states.IMAGE_DEVICES) if device == states.Device.BOTH else (device,)
    sign_in = urltemplate.relative(login_path or str(resolve_url(settings.LOGIN_URL)))
    return Request(base, path, tuple(str(d) for d in devices),
                   Path(folder).absolute() if folder else default_folder(), sign_in, login)


# --------------------------------------------------------------- browser

def _playwright():
    try:
        from playwright import sync_api
    except ImportError as exc:
        raise CaptureError(_('Captures need Playwright: pip install "django-ticketshot[capture]" '
                             "and then playwright install chromium.")) from exc
    return sync_api


def _clean(message, login):
    """First line of a browser error, with the login removed."""
    first = (str(message).strip().splitlines() or [""])[0]
    for secret in login or ():
        first = first.replace(secret, "***")
    return first[:300]


def mask_script():
    """The bar's masking module as a function for the throwaway page.

    It hides the bar and masks the document and its open shadow roots. With
    `options.verify` it only counts the text that was still readable.
    """
    source = re.sub(r"(?m)^export\s+", "", MASK_MODULE.read_text(encoding="utf-8"))
    return "(options) => {\n" + source + "\n" + MASK_PAGE + "\n}"


def _same_path(url, other):
    return urlsplit(url).path == urlsplit(other).path


def _same_view(url, requested):
    """Same path, a trailing slash aside, keeping the requested parameters."""
    got, want = urlsplit(url), urlsplit(requested)
    return (unquote(got.path).rstrip("/") == unquote(want.path).rstrip("/")
            and set(parse_qsl(want.query, keep_blank_values=True))
            <= set(parse_qsl(got.query, keep_blank_values=True)))


def _open(page, url, sync_api):
    response = page.goto(url, wait_until="load")
    try:
        page.wait_for_load_state("networkidle", timeout=SETTLE_MS)
    except sync_api.TimeoutError:
        pass  # Pages that keep a connection open never go idle.
    return response


def _sign_in(page, request, sync_api):
    address = request.base_url + request.login_path
    _open(page, address, sync_api)
    if origin(page.url) != origin(request.base_url):
        raise CaptureError(_("The login page redirected to another site; the capture login "
                             "was not sent."))
    form_page = page.url
    form = page.locator(LOGIN_FORM).first
    if any(origin(url) != origin(request.base_url) for url in form.evaluate(FORM_TARGETS)):
        raise CaptureError(_("The login form sends data to another site; the capture login "
                             "was not sent."))
    username, password = request.login
    form.locator(USER_FIELD).first.fill(username)
    secret = form.locator(PASSWORD_FIELD).first
    secret.fill(password)
    with page.expect_navigation():
        secret.press("Enter")
    page.wait_for_load_state("load")
    if _same_path(page.url, form_page) and page.locator(PASSWORD_FIELD).count():
        raise CaptureError(_("Could not sign in with the capture login (still on the login page)."))
    return form_page


def _check(page, request, login_page, response=None):
    """Refuse to keep a capture of something other than the requested view."""
    if response is not None and response.status >= 400:
        raise CaptureError(_("%(path)s answered %(status)s.") %
                           {"path": request.path, "status": response.status})
    if origin(page.url) != origin(request.base_url):
        raise CaptureError(_("%(path)s redirected to another site.") % {"path": request.path})
    if _same_view(page.url, request.base_url + request.path):
        return
    logins = (request.base_url + request.login_path, login_page)
    # A login page shows by its address or its password field.
    if any(_same_path(page.url, url) for url in logins if url) or \
            page.locator(PASSWORD_FIELD).count():
        raise CaptureError(_("%(path)s asks to sign in. Configure TICKETSHOT['CAPTURE_LOGIN'] "
                             "with a user that can open it.") % {"path": request.path})
    raise CaptureError(_("%(path)s redirected to %(final)s; capture that address instead.") %
                       {"path": request.path, "final": urlsplit(page.url).path})


def _freeze(page, sync_api):
    """Stop the page's scripts, so nothing rewrites what the mask hides."""
    for target in (page, *page.frames[1:]):
        try:
            session = page.context.new_cdp_session(target)
        except sync_api.Error:
            continue  # A frame in the page's own process.
        session.send("Emulation.setScriptExecutionDisabled", {"value": True})


def _mask(page, verify=False):
    config = conf.current()
    options = {"selectors": list(config.mask_selectors), "patterns": list(config.mask_patterns),
               "verify": verify}
    return sum(frame.evaluate(mask_script(), options) for frame in page.frames)


def _grow(page, device):
    """A taller window, not a full-page screenshot, which moves fixed layouts."""
    viewport = VIEWPORTS[device]["viewport"]
    height = page.evaluate("document.documentElement.scrollHeight")
    page.set_viewport_size({"width": viewport["width"],
                            "height": min(max(viewport["height"], height), MAX_HEIGHT)})
    page.wait_for_timeout(200)


def _shoot(page, request, login_page, target):
    """Mask the frozen page, capture it, and check nothing escaped the mask."""
    _check(page, request, login_page)
    _mask(page)
    selectors = (*conf.current().mask_selectors, PASSWORD_FIELD)
    image = page.screenshot(mask=[page.locator(s) for s in selectors], mask_color=MASK_COLOR,
                            animations="disabled")
    # Nothing is saved unless the page is still the masked, requested view.
    if _mask(page, verify=True):
        raise CaptureError(_("%(path)s kept changing; its private data could not be hidden.") %
                           {"path": request.path})
    _check(page, request, login_page)
    target.write_bytes(image)


def _device(browser, request, device, sync_api):
    context = browser.new_context(locale=to_locale(settings.LANGUAGE_CODE).replace("_", "-"),
                                  **VIEWPORTS[device])
    try:
        page = context.new_page()
        login_page = _sign_in(page, request, sync_api) if request.login else ""
        response = _open(page, request.base_url + request.path, sync_api)
        _check(page, request, login_page, response)
        _grow(page, device)
        _freeze(page, sync_api)
        target = request.folder / f"{device}.png"
        _shoot(page, request, login_page, target)
        return {"device": device, "file": str(target)}
    finally:
        context.close()


def run(request):
    """Take every capture, or raise CaptureError without keeping a partial set."""
    sync_api = _playwright()
    exports.private_folder(request.folder)
    taken = []
    try:
        with sync_api.sync_playwright() as driver:
            browser = driver.chromium.launch()
            try:
                for device in request.devices:
                    taken.append(_device(browser, request, device, sync_api))
            finally:
                browser.close()
    except (sync_api.Error, CaptureError) as exc:
        for item in taken:
            Path(item["file"]).unlink(missing_ok=True)
        if isinstance(exc, CaptureError):
            raise
        message = _clean(exc, request.login)
        if "Executable doesn't exist" in message:
            message += " " + _("Run: playwright install chromium")
        raise CaptureError(_("The browser failed: %(error)s") % {"error": message}) from None
    return taken
