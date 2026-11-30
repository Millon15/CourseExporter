"""Export Craftemy courses through the signed-in browser."""

from __future__ import annotations

from html import escape
import json
from math import isfinite
import re
from typing import Any
from urllib.parse import urlsplit

from ..model import Asset, Browser, BrowserError, Lesson, LessonRef, Media, UnsupportedMedia


_ORIGIN = "https://craftemy.com"
_COURSE_PATH = re.compile(r"/courses/([a-zA-Z0-9_-]+)/?\Z")
_LESSON_PATH = re.compile(r"/courses/([a-zA-Z0-9_-]+)/lessons/([1-9][0-9]*)/?\Z")
_MATERIAL_PATH = re.compile(r"/materials/([1-9][0-9]*)/?\Z")
_MATERIAL_REF = re.compile(r"material-([1-9][0-9]*)\Z")
_PLAYER_PATH = re.compile(r"/video/[1-9][0-9]*\Z")
_START_FRAGMENT = re.compile(r"t=[0-9]+s\Z")
_TELEGRAM = re.compile(r"https://t\.me/[A-Za-z][A-Za-z0-9_]*(?:/[0-9]+)?\Z")
_DURATION = re.compile(r"([0-9]+)\s*(год|хв|сек)(?=\s|[.,·]|$)")
_TIME_UNITS = {"год": 3600, "хв": 60, "сек": 1}
_RECIPE_UNITS = {"g": "g", "pcs": "pcs", "tsp": "tsp", "pinch": "pinch", "as_needed": "as needed"}
_HEAD_BATCH = 12
_VIEWER_HEADER = {"X-Craftemy-Viewer": "1"}

_FETCH_PAGE = r"""(async (url, project) => {
    if (new URL(url).origin !== location.origin) return {unavailable: true};
    let response;
    try {
        response = await fetch(url, {mode: 'same-origin', credentials: 'same-origin',
                                    cache: 'no-store', redirect: 'error'});
    } catch {
        return {unavailable: true};
    }
    if (!response.ok) return {unavailable: true};
    const page = new DOMParser().parseFromString(await response.text(), 'text/html');
    return project(page, location.origin);
})"""

_COURSE = r"""(page, origin) => {
    const sections = [...page.querySelectorAll('main section')];
    const named = title => sections.find(section => section.querySelector(':scope > h2')?.textContent.trim() === title);
    const program = named('Програма курсу');
    const materials = named('Матеріали курсу');
    const label = (node, selector) => {
        const copy = node.querySelector(selector)?.cloneNode(true);
        copy?.querySelectorAll('.sr-only').forEach(hidden => hidden.remove());
        return copy?.textContent.trim() || '';
    };
    const route = /^\/(?:courses\/[a-zA-Z0-9_-]+\/(?:lessons\/[1-9][0-9]*|calculator)|materials\/[1-9][0-9]*)\/?$/;
    const links = section => [...section.querySelectorAll('a[href]')].flatMap(anchor => {
        let url;
        try {
            url = new URL(anchor.getAttribute('href'), origin);
        } catch {
            return [];
        }
        if (url.origin !== origin || url.username || url.password || url.search || url.hash || !route.test(url.pathname)) {
            return [];
        }
        return [{url: url.pathname, title: label(anchor, ':scope > .flex-1 > span:first-child'),
                 section: label(anchor.closest('details') || section, ':scope > summary .font-bold')}];
    });
    return {
        present: Boolean(page.querySelector('main h1') && (program || materials)),
        modules: program ? [...program.querySelectorAll(':scope > details')].map(module => ({
            title: label(module, ':scope > summary .font-bold'),
            links: links(module),
        })) : [],
        materials: materials ? links(materials) : [],
    };
}"""

_LESSON = r"""(page) => {
    const lesson = page.querySelector('[data-lesson]');
    const title = lesson?.querySelector('h1');
    const player = lesson?.querySelector('iframe#lesson-player, #lesson-player iframe');
    const src = player?.getAttribute('src') || player?.getAttribute('data-src') || '';
    const hash = src.indexOf('#');
    const offset = hash < 0 ? null : /^#t=([0-9]+)s$/.exec(src.slice(hash));
    const start = offset ? Number(offset[1]) : null;
    const outside = [...page.querySelectorAll('main a[href^="https://t.me/"]')].flatMap(anchor => {
        const url = anchor.getAttribute('href');
        if (!/^https:\/\/t\.me\/[A-Za-z][A-Za-z0-9_]*(?:\/[0-9]+)?$/.test(url)) return [];
        return [{url, title: anchor.textContent.trim() || anchor.getAttribute('aria-label') || ''}];
    });
    return {present: Boolean(title), duration: title?.nextElementSibling?.textContent || '',
            start: Number.isSafeInteger(start) ? start : null, outside};
}"""

_PLAYER = r"""(page) => {
    const player = page.querySelector('#lesson-player');
    const iframe = player?.matches('iframe') ? player : player?.querySelector('iframe');
    return {present: Boolean(page.querySelector('[data-lesson]')),
            player: iframe?.getAttribute('src') || iframe?.getAttribute('data-src') || ''};
}"""

_MATERIAL_LENGTHS = r"""(async (paths, headers) => {
    const lengths = await Promise.all(paths.map(async path => {
        try {
            const response = await fetch(path, {method: 'HEAD', mode: 'same-origin', credentials: 'same-origin',
                                                cache: 'no-store', redirect: 'error', headers,
                                                signal: AbortSignal.timeout(8000)});
            const type = response.headers.get('content-type')?.split(';')[0].trim().toLowerCase();
            const encoding = response.headers.get('content-encoding')?.trim().toLowerCase();
            if (!response.ok || type !== 'application/pdf' || (encoding && encoding !== 'identity')) return null;
            return response.headers.get('content-length');
        } catch {
            return null;
        }
    }));
    return lengths;
})"""

_CALCULATOR = r"""(page) => {
    const data = page.querySelector('script#calculator-data[type="application/json"]');
    if (!data) return {present: false};
    let config;
    try {
        config = JSON.parse(data.textContent);
    } catch {
        return {present: false};
    }
    const rows = value => Array.isArray(value) ? value : [];
    const text = value => typeof value === 'string' ? value : '';
    const number = value => typeof value === 'number' && Number.isFinite(value) ? value : null;
    const units = new Set(%s);
    const recipes = [...rows(config?.bases), ...rows(config?.fillings)].map(recipe => ({
        title: text(recipe?.title),
        batch_yield: number(recipe?.batch_yield),
        components: rows(recipe?.components).map(component => ({
            name: text(component?.name),
            ingredients: rows(component?.items).map(item => ({
                name: text(config?.ingredients?.[item?.ingredient]?.name) || text(item?.ingredient),
                unit: units.has(item?.measure) ? item.measure : null,
                amount: number(item?.amount),
                amount_max: number(item?.amount_max),
            })),
        })),
    }));
    return {present: recipes.length > 0, recipes};
}""" % json.dumps(list(_RECIPE_UNITS))


def _site_path(value: str) -> str:
    try:
        parts = urlsplit(value)
    except ValueError:
        return ""
    if parts.query or parts.fragment or "\\" in value:
        return ""
    if parts.scheme == "https" and parts.netloc.lower() == "craftemy.com":
        return parts.path
    if not parts.scheme and not parts.netloc and value.startswith("/") and not value.startswith("//"):
        return parts.path
    return ""


def _read(browser: Browser, url: str, project: str) -> dict[str, Any]:
    if not url.startswith(f"{_ORIGIN}/") or not _site_path(url):
        raise BrowserError("Craftemy browser reads require a canonical Craftemy URL")
    page = browser.evaluate(url, f"{_FETCH_PAGE}({json.dumps(url)}, {project})")
    if not isinstance(page, dict) or page.get("unavailable") or not page.get("present"):
        raise BrowserError("Craftemy did not return the expected page. Check course access in Chrome")
    return page


def _rows(value: Any) -> list[dict[str, Any]]:
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def _text(value: Any) -> str:
    return " ".join(value.split()) if isinstance(value, str) else ""


def _length(value: Any) -> int | None:
    if isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,15}", value):
        return int(value)
    return None


def _material_lengths(browser: Browser, course_url: str, ids: list[str]) -> list[int | None]:
    paths = [f"/materials/{material_id}/content" for material_id in ids]
    values = browser.evaluate(course_url, f"{_MATERIAL_LENGTHS}({json.dumps(paths)}, {json.dumps(_VIEWER_HEADER)})")
    if not isinstance(values, list) or len(values) != len(ids):
        return [None] * len(ids)
    return [_length(value) for value in values]


def _player_url(value: Any) -> str:
    if isinstance(value, str) and not re.search(r"[\s\\\x00-\x1f\x7f]", value):
        try:
            parts = urlsplit(value)
        except ValueError:
            parts = None
        if parts and parts.scheme == "https" and parts.netloc.lower() == "player.vimeo.com":
            if _PLAYER_PATH.fullmatch(parts.path) and (not parts.fragment or _START_FRAGMENT.fullmatch(parts.fragment)):
                return value.split("#", 1)[0]
    raise UnsupportedMedia("Craftemy lesson has no supported Vimeo player")


def _duration(value: Any) -> tuple[float | None, float]:
    parts = _DURATION.findall(_text(value))
    seconds = sum(int(amount) * _TIME_UNITS[unit] for amount, unit in parts)
    if not seconds:
        return None, 0.0
    has_seconds = any(unit == "сек" for _, unit in parts)
    return float(seconds), 0.0 if has_seconds else 60.0


def _course_url(course_id: str) -> str:
    return f"{_ORIGIN}/courses/{course_id}"


def _discover_lessons(course_id: str, modules: Any) -> list[LessonRef]:
    lessons = []
    seen = set()
    for module_no, module in enumerate(_rows(modules), 1):
        label = _text(module.get("title"))
        lesson_no = 0
        for row in _rows(module.get("links")):
            match = _LESSON_PATH.fullmatch(_site_path(_text(row.get("url"))))
            if not match or match[1] != course_id or match[2] in seen:
                continue
            lesson_id = match[2]
            seen.add(lesson_id)
            lesson_no += 1
            title = _text(row.get("title")) or f"Lesson {lesson_id}"
            lessons.append(LessonRef("craftemy", course_id, lesson_id, (module_no, lesson_no), title,
                                     f"{_course_url(course_id)}/lessons/{lesson_id}", (label,) if label else ()))
    return lessons


def _lesson_html(page: dict[str, Any], material_titles: list[str], duration: float | None) -> str:
    body = []
    if duration is not None:
        body.append(f"<p>{escape(_text(page.get('duration')))}</p>")
    start = page.get("start")
    if type(start) is int and start >= 0:
        minutes, seconds = divmod(start, 60)
        body.append(f"<p>Starts at {minutes}:{seconds:02d}</p>")
    body.append("<p>See the Materials entry in the course index.</p>")
    if material_titles:
        items = "".join(f"<li>{escape(title)}</li>" for title in material_titles)
        body.append(f"<ul>{items}</ul>")
    for row in _rows(page.get("outside")):
        url = _text(row.get("url"))
        if _TELEGRAM.fullmatch(url):
            body.append(f'<p><a href="{escape(url)}">{escape(_text(row.get("title")) or url)}</a></p>')
    return "".join(body)


def _material_rows(rows: list[dict[str, Any]]) -> list[tuple[str, str, str]]:
    materials = []
    for row in rows:
        match = _MATERIAL_PATH.fullmatch(_site_path(_text(row.get("url"))))
        if not match:
            continue
        material_id = match[1]
        title = _text(row.get("title")) or f"Material {material_id}"
        materials.append((material_id, title, _text(row.get("section"))))
    return materials


def _materials(page: dict[str, Any]) -> dict[str, list[tuple[str, str]]]:
    groups: dict[str, list[tuple[str, str]]] = {}
    module_rows = [(material_id, title, _text(module.get("title")) or section)
                   for module in _rows(page.get("modules"))
                   for material_id, title, section in _material_rows(_rows(module.get("links")))]
    seen = set()
    for material_id, title, section in module_rows + _material_rows(_rows(page.get("materials"))):
        if material_id in seen:
            continue
        seen.add(material_id)
        section = section or "Materials"
        groups.setdefault(section, []).append((material_id, title))
    return groups


def _lesson_material_titles(course: dict[str, Any], ref: LessonRef) -> list[str]:
    ref_path = _site_path(ref.url).rstrip("/")
    for module in _rows(course.get("modules")):
        rows = _rows(module.get("links"))
        if any(_site_path(_text(row.get("url"))).rstrip("/") == ref_path for row in rows):
            materials = {material_id: title for material_id, title, _ in _material_rows(rows)}
            return list(materials.values())
    return []


def _materials_lesson(browser: Browser, ref: LessonRef, groups: dict[str, list[tuple[str, str]]]) -> Lesson:
    ids = [material_id for group in groups.values() for material_id, _ in group]
    sizes = [size for start in range(0, len(ids), _HEAD_BATCH)
             for size in _material_lengths(browser, ref.url, ids[start:start + _HEAD_BATCH])]
    by_id = dict(zip(ids, sizes, strict=True))
    assets = []
    html = []
    for section, group in groups.items():
        items = []
        for material_id, title in group:
            key = f"material-{material_id}"
            assets.append(Asset(key, "file", title, key, expected_bytes=by_id[material_id]))
            items.append(f'<li><a href="asset:{key}">{escape(title)}</a></li>')
        html.append(f"<h2>{escape(section)}</h2><ul>{''.join(items)}</ul>")
    return Lesson(ref, "available", "".join(html), tuple(assets))


def _quantity(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value) and value >= 0:
        return str(value)
    return ""


def _recipe_amount(item: dict[str, Any]) -> str:
    unit = _RECIPE_UNITS.get(_text(item.get("unit")), "")
    if unit in {"as needed", ""}:
        return unit or "Quantity unavailable"
    amount = _quantity(item.get("amount"))
    maximum = _quantity(item.get("amount_max"))
    if amount and maximum and amount != maximum:
        amount = f"{amount}-{maximum}"
    return f"{amount} {unit}" if amount else unit


def _recipe_html(recipe: dict[str, Any]) -> str:
    title = escape(_text(recipe.get("title")))
    if not title:
        return ""
    batch = _quantity(recipe.get("batch_yield"))
    html = [f"<h2>{title}</h2>"]
    if batch:
        html.append(f"<p>Batch yield {batch}</p>")
    for component in _rows(recipe.get("components")):
        label = escape(_text(component.get("name")))
        rows = []
        for item in _rows(component.get("ingredients")):
            name = escape(_text(item.get("name")))
            if name:
                rows.append(f"<tr><td>{name}</td><td>{escape(_recipe_amount(item))}</td></tr>")
        if rows:
            html.append(f"<h3>{label}</h3><table><thead><tr><th>Ingredient</th><th>Amount</th></tr></thead>"
                        f"<tbody>{''.join(rows)}</tbody></table>")
    return "".join(html)


class CraftemyProvider:
    name = "craftemy"

    def __init__(self) -> None:
        self._catalog: tuple[Browser, str, dict[str, Any]] | None = None

    def discover(self, browser: Browser, course_url: str) -> list[LessonRef]:
        match = _COURSE_PATH.fullmatch(_site_path(course_url))
        if not match:
            raise BrowserError("Craftemy requires a course URL on craftemy.com")
        course_id = match[1]
        url = _course_url(course_id)
        page = self._course_page(browser, url, refresh=True)
        refs = _discover_lessons(course_id, page.get("modules"))
        if not refs and not _materials(page):
            raise BrowserError("Craftemy course has no readable lessons or materials")
        refs.append(LessonRef(self.name, course_id, "materials", (10000,), "Materials", url, entry_kind="materials"))
        calculator = f"/courses/{course_id}/calculator"
        if any(_site_path(_text(row.get("url"))) == calculator for row in _rows(page.get("materials"))):
            refs.append(LessonRef(self.name, course_id, "calculator", (10001,), "Calculator", f"{_ORIGIN}{calculator}",
                                  entry_kind="calculator"))
        return refs

    def extract(self, browser: Browser, ref: LessonRef) -> Lesson:
        if ref.entry_kind == "materials":
            groups = _materials(self._course_page(browser, ref.url))
            return _materials_lesson(browser, ref, groups)
        if ref.entry_kind == "calculator":
            recipes = _rows(_read(browser, ref.url, _CALCULATOR).get("recipes"))
            html = "".join(_recipe_html(recipe) for recipe in recipes)
            if not html:
                raise BrowserError("Craftemy calculator has no readable recipes")
            return Lesson(ref, "available", html)
        page = _read(browser, ref.url, _LESSON)
        course = self._course_page(browser, _course_url(ref.course_id))
        key = f"vimeo-{ref.lesson_id}"
        duration, step = _duration(page.get("duration"))
        video = Asset(key, "video", ref.title, key, expected_seconds=duration, duration_step=step)
        html = _lesson_html(page, _lesson_material_titles(course, ref), duration)
        return Lesson(ref, "available", html, (video,))

    def resolve(self, browser: Browser, ref: LessonRef, asset: Asset) -> Media:
        if ref.entry_kind == "lesson" and asset.ref == f"vimeo-{ref.lesson_id}" and asset.kind == "video":
            page = _read(browser, ref.url, _PLAYER)
            return Media("hls", _player_url(page.get("player")), {"Referer": f"{_ORIGIN}/"}, asset.expected_seconds)
        material = _MATERIAL_REF.fullmatch(asset.ref)
        if ref.entry_kind == "materials" and material and asset.kind == "file":
            return Media("browser", f"{_ORIGIN}/materials/{material[1]}/content", dict(_VIEWER_HEADER))
        raise UnsupportedMedia("Craftemy asset has an unknown source")

    def _course_page(self, browser: Browser, url: str, refresh: bool = False) -> dict[str, Any]:
        catalog = self._catalog
        if not refresh and catalog and catalog[0] is browser and catalog[1] == url:
            return catalog[2]
        page = _read(browser, url, _COURSE)
        self._catalog = browser, url, page
        return page
