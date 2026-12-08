import os
import re
import stat
from contextlib import contextmanager, suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Literal
from urllib.parse import parse_qs, urlsplit

if TYPE_CHECKING:
    from collections.abc import Iterator

    from playwright.sync_api import BrowserContext, Page

ORIGIN = "https://dikidi.ru"
DIKIDI_HOSTS = {"dikidi.ru", "www.dikidi.ru", "auth.dikidi.ru"}
PROFILE_MARKER = ".barberopt-dikidi-profile-v1"
PROFILE_LOCK = ".barberopt-dikidi.lock"
SECTION_PATHS = {
    "employees": "/ru/owner/masters/",
    "services": "/ru/owner/services/",
    "schedule": "/ru/owner/schedule/",
    "visits": "/ru/owner/journal/",
}
SECTION_LANDMARKS = {
    "employees": ".company-masters table",
    "services": ".company-services-table",
    "schedule": ".sch_frame",
    "visits": ".journal458[data-datetime]",
}


class BrowserWorkerError(RuntimeError):
    """Safe machine-readable failure for queues and logs."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class BrowserAuthRequired(BrowserWorkerError):
    def __init__(
        self, reason: Literal["sign_in", "challenge", "unauthorized"] = "sign_in"
    ) -> None:
        super().__init__("auth_required")
        self.reason = reason


class BrowserTemporaryError(BrowserWorkerError):
    """Transient failure that can be retried by the worker queue."""


def company_url(section: str, project_id: str) -> str:
    if section not in SECTION_PATHS or not re.fullmatch(
        r"[1-9][0-9]{0,15}", project_id
    ):
        raise BrowserWorkerError("invalid_request")
    return f"{ORIGIN}{SECTION_PATHS[section]}?company={project_id}"


def matches_company(url: str, section: str, project_id: str) -> bool:
    parsed = urlsplit(url)
    return (
        parsed.scheme == "https"
        and parsed.netloc == "dikidi.ru"
        and parsed.path == SECTION_PATHS[section]
        and parse_qs(parsed.query).get("company") == [project_id]
    )


def auth_reason(page: "Page") -> Literal["sign_in", "challenge"] | None:
    url = urlsplit(page.url)
    if url.hostname not in DIKIDI_HOSTS:
        return None
    segments = set(url.path.casefold().split("/"))
    if (
        segments & {"challenge", "captcha", "verify", "2fa"}
        or page.locator(
            'input[autocomplete="one-time-code"]:visible, iframe[src*="captcha" i]:visible'
        ).count()
        or page.get_by_role(
            "heading",
            name=re.compile(
                r"^(проверка безопасности|код подтверждения)$", re.IGNORECASE
            ),
        ).count()
    ):
        return "challenge"
    if (
        segments & {"auth", "authorization", "login", "signin", "sign-in"}
        or page.locator('input[type="password"]:visible').count()
        or page.get_by_role(
            "heading",
            name=re.compile(r"^(авторизация|вход|войти в dikidi)$", re.IGNORECASE),
        ).count()
    ):
        return "sign_in"
    return None


def is_sign_in(page: "Page") -> bool:
    return auth_reason(page) is not None


def is_access_denied(page: "Page") -> bool:
    return urlsplit(page.url).hostname in DIKIDI_HOSTS and bool(
        page.get_by_role(
            "heading",
            name=re.compile(
                r"^(доступ запрещ[её]н|доступ ограничен|недостаточно прав|нет доступа к проекту)$",
                re.IGNORECASE,
            ),
        ).count()
    )


@contextmanager
def locked_profile(raw_path: Path) -> "Iterator[Path]":
    import fcntl

    try:
        if raw_path.expanduser().is_symlink():
            raise BrowserWorkerError("invalid_profile")
        path = raw_path.expanduser().resolve()
        home = Path.home().resolve()
        browser_roots = (
            home / "Library/Application Support/Google",
            home / "Library/Application Support/Chromium",
            home / ".config/google-chrome",
            home / ".config/chromium",
        )
        if (
            path == home
            or any(path == root or path.is_relative_to(root) for root in browser_roots)
            or any((parent / ".git").exists() for parent in (path, *path.parents))
        ):
            raise BrowserWorkerError("invalid_profile")
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        mode = path.stat()
        if (
            not stat.S_ISDIR(mode.st_mode)
            or mode.st_uid != os.getuid()
            or mode.st_mode & 0o077
        ):
            raise BrowserWorkerError("invalid_profile")

        lock = os.open(
            path / PROFILE_LOCK, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600
        )
        try:
            lock_stat = os.fstat(lock)
            if (
                not stat.S_ISREG(lock_stat.st_mode)
                or lock_stat.st_uid != os.getuid()
                or lock_stat.st_mode & 0o077
            ):
                raise BrowserWorkerError("invalid_profile")
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise BrowserTemporaryError("profile_busy") from None

            marker = path / PROFILE_MARKER
            if marker.is_symlink():
                raise BrowserWorkerError("invalid_profile")
            if marker.exists():
                marker_stat = marker.stat()
                if (
                    not stat.S_ISREG(marker_stat.st_mode)
                    or marker_stat.st_uid != os.getuid()
                    or marker_stat.st_mode & 0o077
                ):
                    raise BrowserWorkerError("invalid_profile")
            else:
                if any(item.name != PROFILE_LOCK for item in path.iterdir()):
                    raise BrowserWorkerError("invalid_profile")
                marker_fd = os.open(
                    marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
                )
                os.close(marker_fd)
            yield path
        finally:
            os.close(lock)
    except OSError:
        raise BrowserWorkerError("invalid_profile") from None


@contextmanager
def open_browser(
    profile_dir: Path, *, headless: bool, timeout_ms: int
) -> "Iterator[BrowserContext]":
    try:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import TimeoutError as PlaywrightTimeout
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise BrowserWorkerError("browser_unavailable") from None

    executable = os.environ.get("BARBEROPT_DIKIDI_BROWSER_EXECUTABLE") or None
    with (
        locked_profile(profile_dir) as profile,
        TemporaryDirectory(prefix="barberopt-dikidi-cache-") as cache,
    ):
        try:
            with sync_playwright() as playwright:
                try:
                    context = playwright.chromium.launch_persistent_context(
                        profile,
                        headless=headless,
                        executable_path=executable,
                        chromium_sandbox=True,
                        timeout=timeout_ms,
                        accept_downloads=False,
                        service_workers="block",
                        locale="ru-RU",
                        timezone_id="Europe/Moscow",
                        viewport={"width": 1440, "height": 1000},
                        args=[f"--disk-cache-dir={cache}"],
                    )
                except PlaywrightTimeout:
                    raise BrowserTemporaryError("timeout") from None
                except PlaywrightError:
                    raise BrowserWorkerError("browser_unavailable") from None

                context.set_default_timeout(timeout_ms)
                context.set_default_navigation_timeout(timeout_ms)
                try:
                    yield context
                finally:
                    with suppress(PlaywrightError):
                        context.close()
        except PlaywrightTimeout:
            raise BrowserTemporaryError("timeout") from None
        except PlaywrightError:
            raise BrowserTemporaryError("page_unavailable") from None
