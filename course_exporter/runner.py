"""Exports one course lesson by lesson, in course order, resuming from the per-course state."""

from __future__ import annotations

import os
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Generator, Protocol, Sequence

from . import links, media
from .model import Asset, Browser, Lesson, LessonRef, Media, PageNotReady, Provider, UnsupportedMedia
from .publish import AdmissionTimeout, BudgetError, DrivePublisher, PublishError, SpaceGuard
from .state import CourseState, LessonStatus, VerifiedFile

MIB = 1 << 20
UNKNOWN_VIDEO_BYTES = 1024 * MIB
FILE_BYTES = 64 * MIB
LESSON_OVERHEAD_BYTES = 64 * MIB
MERGE_FACTOR = 2
PDF_MAGIC = b"%PDF-"
PDF_END = b"%%EOF"
PDF_TAIL_BYTES = 1024
FAILURE_STREAK = 3
"""Lessons in a row that end failed or partial before the run stops: the browser node is gone (the Mac sleeps), and
going on would only mark the rest of the course failed."""
"""yt-dlp holds the fragments and the merged or fixed-up MP4 at the same time."""


class ArchiveWriter(Protocol):
    def lesson_dir(self, out: Path, ref: LessonRef) -> Path: ...

    def write_lesson(self, out: Path, lesson: Lesson, files: dict[str, Path]) -> Path: ...

    def write_index(self, out: Path, entries: Sequence[tuple[LessonRef, str]]) -> Path: ...


@dataclass(frozen=True)
class ExportOptions:
    course_url: str
    out: Path
    max_height: int = 720
    limit: int | None = None
    """Stop after this many lessons, counted in course order."""
    stop_after_videos: int | None = None
    """Stop once this many videos were verified in this run (the pilot uses 1); later assets stay pending."""
    rediscover: bool = False
    decode: bool = False
    refresh_pages: bool = False
    """Re-extract and republish every published lesson: new text and new assets land, files already on Drive are
    linked, not fetched again."""


@dataclass(frozen=True)
class ExportSummary:
    lessons: dict[str, int]
    assets: dict[str, int]
    complete: bool
    """Every lesson finished (published, or done without a publisher, or gated), no asset failed, index uploaded."""
    gaps: int
    """Unsupported assets (DRM, encryption, unknown player) plus gated lessons: finished, but not in the archive."""
    stopped: str | None = None
    """Why the staging budget ended the run early; a rerun resumes at that lesson."""


class Exporter:
    def __init__(self, provider: Provider, browser: Browser, state: CourseState, archive: ArchiveWriter,
                 fetch: Callable[..., Path] = media.download, check: Callable[..., VerifiedFile] = media.verify,
                 log: Callable[[str], None] = print, publisher: DrivePublisher | None = None,
                 space: SpaceGuard | None = None) -> None:
        self._provider = provider
        self._browser = browser
        self._state = state
        self._archive = archive
        self._fetch = fetch
        self._check = check
        self._log = log
        self._publisher = publisher
        self._space = space
        self._videos_verified = 0
        self._stopped: str | None = None
        self._streak = 0
        self._index_uploaded = publisher is None
        self._finished = {"published", "gated"} if publisher else {"done", "published", "gated"}

    def run(self, options: ExportOptions) -> ExportSummary:
        lessons = self._lessons(options)
        for position, (ref, status) in enumerate(lessons, start=1):
            if self._stopped or self._should_stop(options, position):
                break
            if status in self._finished and not (options.refresh_pages and status in ("done", "published")):
                continue
            progress = f"[{position}/{len(lessons)}]"
            if status != "done" or options.refresh_pages:
                status = self._export_lesson(ref, options, progress)
                self._count_streak(status, ref)
            if status == "done" and self._publisher is not None:
                self._publish_lesson(ref, options, progress)
        self._write_index(options)
        return self._summary()

    def _count_streak(self, status: LessonStatus, ref: LessonRef) -> None:
        self._streak = self._streak + 1 if status in ("failed", "partial") else 0
        if self._streak >= FAILURE_STREAK and not self._stopped:
            self._stopped = f"{self._streak} lessons in a row failed, last {ref.title!r}; check the browser node"

    def _lessons(self, options: ExportOptions) -> list[tuple[LessonRef, LessonStatus]]:
        if options.rediscover or not self._state.lessons():
            refs = self._provider.discover(self._browser, options.course_url)
            self._state.record_discovery(refs)
            self._log(f"discovered {len(refs)} lessons")
        return self._state.lessons()

    def _should_stop(self, options: ExportOptions, position: int) -> bool:
        over_limit = options.limit is not None and position > options.limit
        return over_limit or self._enough_videos(options)

    def _enough_videos(self, options: ExportOptions) -> bool:
        return options.stop_after_videos is not None and self._videos_verified >= options.stop_after_videos

    def _export_lesson(self, ref: LessonRef, options: ExportOptions, progress: str) -> LessonStatus:
        try:
            lesson = self._provider.extract(self._browser, ref)
        except Exception as error:  # one broken lesson must not end a multi-hour run; the record keeps the reason
            return self._fail_lesson(ref, progress, "extract failed", error)
        if lesson.status == "gated":
            self._state.set_lesson(ref.lesson_id, "gated")
            self._log(f"{progress} {ref.title}: gated")
            return "gated"
        lesson = links.add_materials(lesson)
        try:
            with self._reservation(lesson, options) as abort:
                files = self._export_assets(lesson, options, abort)
        except BudgetError as error:
            return self._fail_lesson(ref, progress, "over the staging budget", error)
        except (media.Aborted, AdmissionTimeout) as reason:
            self._stopped = str(reason)
            self._state.set_lesson(ref.lesson_id, "partial", f"stopped: {reason}")
            self._log(f"{progress} {ref.title}: stopped, staging budget: {reason}; rerun resumes here")
            return "partial"
        self._archive.write_lesson(options.out, lesson, files)
        finished = all(self._state.asset_status(ref.lesson_id, a.asset_id) in ("verified", "unsupported")
                       for a in lesson.assets)
        status: LessonStatus = "done" if finished else "partial"
        self._state.set_lesson(ref.lesson_id, status)
        self._log(f"{progress} {ref.title}: {status}, {len(files)}/{len(lesson.assets)} files")
        return status

    def _fail_lesson(self, ref: LessonRef, progress: str, what: str, error: BaseException) -> LessonStatus:
        self._state.set_lesson(ref.lesson_id, "failed", _reason(error))
        self._log(f"{progress} {ref.title}: {what}: {_reason(error)}")
        return "failed"

    @contextmanager
    def _reservation(self, lesson: Lesson, options: ExportOptions) -> Generator[Callable[[], str | None]]:
        """Yields the abort check every writer of this lesson polls; without a guard nothing ever aborts."""
        if self._space is None:
            yield lambda: None
            return
        pending = [a for a in lesson.assets
                   if self._state.asset_status(lesson.ref.lesson_id, a.asset_id) not in ("verified", "unsupported")]
        allowance = estimate_bytes(pending, options.max_height)
        lesson_dir = self._archive.lesson_dir(options.out, lesson.ref)
        already = _dir_bytes(lesson_dir)
        with self._space.reserve(allowance):
            yield self._space.watcher(lesson_dir, allowance + already)

    def _export_assets(self, lesson: Lesson, options: ExportOptions,
                       abort: Callable[[], str | None]) -> dict[str, Path]:
        on_drive = self._state.was_published(lesson.ref.lesson_id)
        files: dict[str, Path] = {}
        for asset in lesson.assets:
            known = self._state.verified_path(lesson.ref.lesson_id, asset.asset_id)
            if known is not None and (known.is_file() or on_drive):
                files[asset.asset_id] = known
                continue
            if self._enough_videos(options):
                continue
            path = self._export_asset(lesson.ref, asset, options, abort)
            if path is not None:
                files[asset.asset_id] = path
        return files

    def _export_asset(self, ref: LessonRef, asset: Asset, options: ExportOptions,
                      abort: Callable[[], str | None]) -> Path | None:
        """Raises media.Aborted when the budget stops this writer; its partial files are gone by then."""
        stem = self._archive.lesson_dir(options.out, ref) / _file_stem(asset)
        try:
            if reason := abort():
                raise media.Aborted(reason)
            source = self._resolve(ref, asset)
            path = self._download(source, asset, stem, options, abort)
            verified = self._verify(path, asset, options, source)
        except media.Aborted:
            _discard_partials(stem)
            raise
        except UnsupportedMedia as reason:
            self._state.mark_asset(ref.lesson_id, asset, "unsupported", _reason(reason))
            return None
        except Exception as error:  # recorded per asset; the rerun retries it
            self._state.mark_asset(ref.lesson_id, asset, "failed", _reason(error))
            return None
        self._state.mark_verified(ref.lesson_id, asset, verified)
        self._videos_verified += asset.kind == "video"
        return verified.path

    def _resolve(self, ref: LessonRef, asset: Asset) -> Media:
        if links.is_material(asset):
            return links.resolve(asset)
        return self._provider.resolve(self._browser, ref, asset)

    def _download(self, source: Media, asset: Asset, stem: Path, options: ExportOptions,
                  abort: Callable[[], str | None]) -> Path:
        if source.kind == "pdf":
            return self._save_pdf(source, stem)
        if source.kind == "browser":
            return self._save_fetched_pdf(source, stem, abort)
        path = self._fetch(source, asset, stem, options.max_height, abort=abort)
        if not links.is_material(asset):
            return path
        self._refuse_html(path)
        return links.name_by_content(path)

    def _save_pdf(self, source: Media, stem: Path) -> Path:
        """Prints the page in the owner's Chrome."""
        return _write_once(_pdf_path(stem), lambda: self._print_page(source))

    def _print_page(self, source: Media) -> bytes:
        try:
            return self._browser.pdf(source.url, links.ready_selector(source))
        except PageNotReady as reason:
            raise UnsupportedMedia(f"the page never showed its content, likely a sign-in wall or a removed page: "
                                   f"{reason}") from None

    def _save_fetched_pdf(self, source: Media, stem: Path, abort: Callable[[], str | None]) -> Path:
        """Fetches the original PDF in the owner's Chrome; only a complete PDF reaches the archive, and a staged file
        from an earlier run is reused only when it is one."""
        return _write_once(_pdf_path(stem), lambda: _complete_pdf(self._browser.fetch(source.url, source.headers)),
                           reusable=_is_complete_pdf, abort=abort)

    def _refuse_html(self, path: Path) -> None:
        try:
            links.refuse_html(path)
        except UnsupportedMedia:
            media.set_aside(path)
            raise

    def _verify(self, path: Path, asset: Asset, options: ExportOptions, source: Media) -> VerifiedFile:
        """Checks against the asset's stated length with its rounding step, else the length the player stated."""
        expected, step = (asset.expected_seconds, asset.duration_step) if asset.expected_seconds else (
            source.expected_seconds, 0.0)
        rounding = {"duration_step": step} if step else {}
        try:
            return self._check(path, asset.kind, decode=options.decode, expected_seconds=expected, **rounding)
        except media.VerificationError:
            media.set_aside(path)
            raise

    def _publish_lesson(self, ref: LessonRef, options: ExportOptions, progress: str) -> None:
        assert self._publisher is not None
        self._archive.write_index(options.out, self._state.lessons())
        lesson_dir = self._archive.lesson_dir(options.out, ref)
        try:
            self._publisher.publish_lesson(options.out, lesson_dir, self._state.verified_files(ref.lesson_id))
        except PublishError as error:
            self._log(f"{progress} {ref.title}: upload incomplete, retried next run: {error}")
            return
        self._state.set_lesson(ref.lesson_id, "published")
        self._log(f"{progress} {ref.title}: on Drive")

    def _write_index(self, options: ExportOptions) -> None:
        self._archive.write_index(options.out, self._state.lessons())
        if self._publisher is None:
            return
        try:
            self._publisher.publish_index(options.out)
            self._index_uploaded = True
        except PublishError as error:
            self._log(f"index upload failed: {error}")

    def _summary(self) -> ExportSummary:
        counts = self._state.counts()
        complete = (set(counts["lessons"]) <= self._finished and not counts["assets"].get("failed")
                    and self._index_uploaded)
        return ExportSummary(lessons=counts["lessons"], assets=counts["assets"], complete=complete and not self._stopped,
                             gaps=counts["assets"].get("unsupported", 0) + counts["lessons"].get("gated", 0),
                             stopped=self._stopped)


def estimate_bytes(assets: Sequence[Asset], max_height: int) -> int:
    """Staging a lesson needs: each video at the height cap's peak bitrate twice over (download plus merge), each file
    at its known size or a flat allowance, and an overhead; a video without a stated length gets a fixed allowance."""
    bits_per_second = 2_500_000 if max_height <= 720 else 4_000_000
    total = LESSON_OVERHEAD_BYTES
    for asset in assets:
        if asset.kind != "video":
            total += FILE_BYTES if asset.expected_bytes is None else asset.expected_bytes
        elif asset.expected_seconds:
            total += int(asset.expected_seconds * bits_per_second / 8 * MERGE_FACTOR)
        else:
            total += UNKNOWN_VIDEO_BYTES
    return total


def _pdf_path(stem: Path) -> Path:
    return stem.with_name(stem.name + ".pdf")


def _write_once(target: Path, produce: Callable[[], bytes], reusable: Callable[[Path], bool] = lambda _: True,
                abort: Callable[[], str | None] = lambda: None) -> Path:
    """Writes through `.part` and a rename, polling the staging budget before each write; a finished file from an
    earlier run is reused, like media.download, when `reusable` accepts it."""
    if target.is_file() and target.stat().st_size > 0 and reusable(target):
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".part")
    body = produce()
    _stop_if_aborted(abort)
    partial.write_bytes(body)
    _stop_if_aborted(abort)
    os.replace(partial, target)
    return target


def _stop_if_aborted(abort: Callable[[], str | None]) -> None:
    if reason := abort():
        raise media.Aborted(reason)


def _complete_pdf(body: bytes) -> bytes:
    if not body.startswith(PDF_MAGIC) or PDF_END not in body[-PDF_TAIL_BYTES:]:
        raise UnsupportedMedia(f"not a complete PDF ({len(body)} bytes)")
    return body


def _is_complete_pdf(path: Path) -> bool:
    with path.open("rb") as file:
        head = file.read(len(PDF_MAGIC))
        file.seek(max(0, path.stat().st_size - PDF_TAIL_BYTES))
        return head == PDF_MAGIC and PDF_END in file.read()


def _discard_partials(stem: Path) -> None:
    """Frees what a stopped writer left: every file of this asset (yt-dlp fragments, .part, a half merge)."""
    for leftover in stem.parent.glob(f"{stem.name}*"):
        if leftover.is_file() and not leftover.is_symlink():
            leftover.unlink(missing_ok=True)


def _dir_bytes(directory: Path) -> int:
    if not directory.is_dir():
        return 0
    return sum(entry.stat().st_size for entry in directory.rglob("*") if entry.is_file() and not entry.is_symlink())


def _file_stem(asset: Asset) -> str:
    safe = "".join(c if c.isalnum() or c in "-_." else "-" for c in Path(asset.title).stem)[:60].strip("-.")
    return f"{asset.asset_id}-{safe}" if safe else asset.asset_id


def _reason(error: BaseException) -> str:
    return media.redact(f"{type(error).__name__}: {error}", limit=300)
