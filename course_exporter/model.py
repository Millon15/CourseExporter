"""Types shared by the providers, the runner and the archive writer."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Mapping, Protocol

AssetKind = Literal["video", "image", "file"]
MediaKind = Literal["hls", "mp4", "file", "pdf", "browser"]
"""`pdf` is a page the owner's Chrome prints; its url is the page, never a signed file. `browser` is a same-origin
file the owner's Chrome fetches with the provider's fixed headers."""
EntryKind = Literal["lesson", "materials", "calculator"]
"""A course entry: a lesson, or a course-wide page (all materials, a calculator) with a fixed directory name."""


@dataclass(frozen=True)
class LessonRef:
    provider: str
    course_id: str
    lesson_id: str
    order: tuple[int, ...]
    """Module and lesson position, in course order."""
    title: str
    url: str
    modules: tuple[str, ...] = ()
    entry_kind: EntryKind = "lesson"


@dataclass(frozen=True)
class Asset:
    asset_id: str
    """Stable within its lesson."""
    kind: AssetKind
    title: str
    ref: str
    """Provider-opaque locator; never a signed URL."""
    expected_seconds: float | None = None
    """Video length the provider states; verification and the staging reservation use it."""
    expected_bytes: int | None = None
    """File size the provider learned up front; the staging reservation uses it instead of a flat allowance."""
    duration_step: float = 0.0
    """Seconds `expected_seconds` is rounded to (60 for a whole-minute length); verification allows half of it."""


@dataclass(frozen=True)
class Lesson:
    ref: LessonRef
    status: Literal["available", "gated"]
    html: str
    """Sanitized lesson text; assets appear as `asset:<asset_id>` links."""
    assets: tuple[Asset, ...] = ()


@dataclass(frozen=True)
class Media:
    """A signed source, held in memory only: repr hides it so no log or traceback prints it."""

    kind: MediaKind
    url: str = field(repr=False)
    headers: dict[str, str] = field(default_factory=dict, repr=False)
    expected_seconds: float | None = None
    """Video length the player states, for providers that learn it only at resolve time."""


class UnsupportedMedia(Exception):
    """An asset this exporter will not fetch (DRM, encryption, an unknown player); the message is a reason, never a URL."""


class BrowserError(Exception):
    """The Mac browser call failed; the message never carries a URL query string or page content."""


class PageNotReady(BrowserError):
    """A page opened but its ready element never appeared within the wait."""


class Browser(Protocol):
    def evaluate(self, url: str, script: str) -> Any:
        """Open `url` in the owner's Chrome and return the JSON value of the JavaScript expression `script`."""
        ...

    def render(self, url: str, script: str, ready_selector: str, timeout_s: float = 45) -> Any:
        """Open `url` in a fresh tab, wait until `ready_selector` matches, evaluate `script` there, close the tab."""
        ...

    def pdf(self, url: str, ready_selector: str = "", timeout_s: float = 60) -> bytes:
        """Open `url` in a fresh tab, wait for `ready_selector` (raises PageNotReady) and steady text, expand collapsed
        toggles and return the page printed to PDF."""
        ...

    def fetch(self, url: str, headers: Mapping[str, str]) -> bytes:
        """GET a same-origin `url` inside the owner's tab with `headers` and return the decoded body; raises ValueError
        for a request it will not send, UnsupportedMedia for a response it will not take, BrowserError otherwise."""
        ...


class Provider(Protocol):
    name: str

    def discover(self, browser: Browser, course_url: str) -> list[LessonRef]: ...

    def extract(self, browser: Browser, ref: LessonRef) -> Lesson: ...

    def resolve(self, browser: Browser, ref: LessonRef, asset: Asset) -> Media:
        """Fresh signed media for one asset, right before download; raises UnsupportedMedia."""
        ...
