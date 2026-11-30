import unittest
from dataclasses import replace
from urllib.parse import urlencode

from course_exporter.model import Asset, BrowserError, LessonRef, UnsupportedMedia
from course_exporter.providers.craftemy import CraftemyProvider


ORIGIN = "https://craftemy.com"
COURSE = f"{ORIGIN}/courses/example-course"
LESSON_URL = f"{COURSE}/lessons/101"
PLAYER = "https://player.vimeo.com/video/12345?" + urlencode({"h": "abcdef0123"})


def course_page(modules=(), materials=()):
    return {"present": True, "modules": list(modules), "materials": list(materials)}


class FixtureBrowser:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = []

    def evaluate(self, url, script):
        self.calls.append((url, script))
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        return response


class CraftemyTests(unittest.TestCase):
    def setUp(self):
        self.provider = CraftemyProvider()
        self.lesson = LessonRef("craftemy", "example-course", "101", (1, 1), "Lesson", LESSON_URL, ("Module",))
        self.materials = LessonRef("craftemy", "example-course", "materials", (10000,), "Materials", COURSE,
                                   entry_kind="materials")
        self.video = Asset("vimeo-101", "video", "Lesson", "vimeo-101", expected_seconds=123)

    def test_discovery_numbers_modules_and_lessons_and_adds_course_entries(self):
        browser = FixtureBrowser([course_page(modules=[
            {"title": "1. Module", "links": [{"url": LESSON_URL, "title": "Lesson A"}]},
            {"title": "2. Module", "links": [
                {"url": f"{COURSE}/lessons/103", "title": "Lesson B"},
                {"url": "/materials/202", "title": "Module material"},
                {"url": f"{COURSE}/lessons/102", "title": "Lesson C"},
                {"url": LESSON_URL, "title": "Duplicate"},
                {"url": "/courses/unowned/lessons/104", "title": "Other course"},
            ]},
        ], materials=[{"url": f"{COURSE}/calculator"}, {"url": "/materials/201", "title": "Material"}])])

        refs = self.provider.discover(browser, COURSE)

        self.assertEqual([(ref.lesson_id, ref.entry_kind, ref.order, ref.modules) for ref in refs], [
            ("101", "lesson", (1, 1), ("1. Module",)),
            ("103", "lesson", (2, 1), ("2. Module",)),
            ("102", "lesson", (2, 2), ("2. Module",)),
            ("materials", "materials", (10000,), ()),
            ("calculator", "calculator", (10001,), ()),
        ])
        self.assertEqual([ref.title for ref in refs], ["Lesson A", "Lesson B", "Lesson C", "Materials", "Calculator"])
        self.assertEqual([ref.url for ref in refs[-2:]], [COURSE, f"{COURSE}/calculator"])
        self.assertEqual([url for url, _ in browser.calls], [COURSE])

    def test_discovery_handles_materials_only_course(self):
        browser = FixtureBrowser([course_page(materials=[{"url": "/materials/201", "title": "Material"}])])
        self.assertEqual(self.provider.discover(browser, COURSE), [self.materials])

    def test_discovery_refuses_signed_out_page_and_untrusted_course_url(self):
        browser = FixtureBrowser([{"present": False}])
        with self.assertRaisesRegex(BrowserError, "Check course access"):
            self.provider.discover(browser, COURSE)
        with self.assertRaisesRegex(BrowserError, "requires a course URL"):
            self.provider.discover(browser, "https://other.example/courses/example-course")
        self.assertEqual(len(browser.calls), 1)

    def test_lesson_extraction_returns_opaque_video_ref_and_allowed_page_fields(self):
        outside = "https://t.me/example_support"
        private_invite = "https://t.me/+fake-invite"
        module = {"title": "Module", "links": [{"url": LESSON_URL}, {"url": "/materials/1", "title": "Sugar & water"}]}
        other_module = {"title": "Other module", "links": [{"url": "/materials/2", "title": "Other module material"}]}
        browser = FixtureBrowser([{
            "present": True, "duration": "Урок 1 з 2 · 1 год 2 хв", "player": PLAYER,
            "start": 135,
            "materials": ["Entire course inventory"], "notes": "Private draft",
            "outside": [{"url": outside, "title": "Support"}, {"url": private_invite, "title": "Private invite"}],
        }, course_page(modules=[module, other_module], materials=[{"url": "/materials/3", "title": "Course material"}])])

        lesson = self.provider.extract(browser, self.lesson)

        self.assertEqual(lesson.assets, (Asset("vimeo-101", "video", "Lesson", "vimeo-101", expected_seconds=3720,
                                               duration_step=60.0),))
        self.assertIn("Starts at 2:15", lesson.html)
        self.assertEqual(lesson.html.count("Sugar &amp; water"), 1)
        self.assertIn("Materials entry", lesson.html)
        self.assertIn(outside, lesson.html)
        self.assertNotIn(PLAYER, repr(lesson))
        self.assertNotIn(private_invite, lesson.html)
        self.assertNotIn("Private draft", lesson.html)
        self.assertNotIn("Other module material", lesson.html)
        self.assertNotIn("Course material", lesson.html)
        self.assertNotIn("Entire course inventory", lesson.html)
        self.assertNotIn(PLAYER, browser.calls[0][1])

    def test_lesson_only_marks_rounded_durations_when_exact_seconds_are_absent(self):
        for display, expected in (("Урок 1 з 1 · 2 хв 5 сек", (125, 0.0)), ("Урок 1 з 1", (None, 0.0))):
            with self.subTest(display=display):
                browser = FixtureBrowser([{"present": True, "duration": display}, course_page()])
                asset = self.provider.extract(browser, self.lesson).assets[0]
                self.assertEqual((asset.expected_seconds, asset.duration_step), expected)

    def test_lesson_with_no_module_materials_keeps_the_pointer_without_repeating_course_materials(self):
        course = course_page(modules=[{"title": "Module", "links": [{"url": LESSON_URL}]}],
                             materials=[{"url": "/materials/1", "title": "Course material"}])
        browser = FixtureBrowser([course, {"present": True}])
        lesson_ref = self.provider.discover(browser, COURSE)[0]

        lesson = self.provider.extract(browser, lesson_ref)

        self.assertIn("Materials entry", lesson.html)
        self.assertNotIn("Course material", lesson.html)
        self.assertEqual([url for url, _ in browser.calls], [COURSE, LESSON_URL])

    def test_materials_use_stable_ids_grouping_and_batched_head_lengths(self):
        rows = [{"url": f"/materials/{index}", "section": "Filling <A>" if index > 1 else "",
                 "title": f"Material {index}"} for index in range(1, 14)]
        rows.append({"url": "/materials/1", "title": "Duplicate"})
        rows.append({"url": "https://outside.example/materials/14", "title": "Unowned"})
        browser = FixtureBrowser([course_page(materials=rows), ["2048"] * 11 + [None], ["0"]])

        lesson = self.provider.extract(browser, self.materials)

        self.assertEqual([asset.ref for asset in lesson.assets], [f"material-{index}" for index in range(1, 14)])
        self.assertEqual([asset.expected_bytes for asset in lesson.assets], [2048] * 11 + [None, None])
        self.assertIn('<li><a href="asset:material-1">Material 1</a></li>', lesson.html)
        self.assertIn("<h2>Filling &lt;A&gt;</h2>", lesson.html)
        self.assertNotIn("Duplicate", lesson.html)
        head_scripts = [script for _, script in browser.calls[1:]]
        self.assertEqual([script.count("/content") for script in head_scripts], [12, 1])
        self.assertTrue(all("method: 'HEAD'" in script for script in head_scripts))

    def test_materials_include_program_and_course_sections_and_deduplicate_ids(self):
        module_links = [{"url": LESSON_URL}] + [
            {"url": f"/materials/{index}", "title": f"Module file {index}"} for index in range(1, 26)
        ]
        course_links = [
            {"url": f"/materials/{index}", "title": f"Course file {index}"} for index in range(26, 38)
        ] + [{"url": "/materials/1", "title": "Duplicate file"}]
        browser = FixtureBrowser([
            course_page(modules=[{"title": "Desserts", "links": module_links}], materials=course_links),
            *([["1024"] * 12] * 3), ["1024"],
        ])

        lesson = self.provider.extract(browser, self.materials)

        self.assertEqual([asset.ref for asset in lesson.assets], [f"material-{index}" for index in range(1, 38)])
        self.assertIn("<h2>Desserts</h2>", lesson.html)
        self.assertIn("Course file 37", lesson.html)
        self.assertNotIn("Duplicate file", lesson.html)
        self.assertEqual([script.count("/content") for _, script in browser.calls[1:]], [12, 12, 12, 1])

    def test_calculator_exports_only_recipe_tables_and_batch_yield(self):
        calculator = LessonRef("craftemy", "example-course", "calculator", (10001,), "Calculator",
                               f"{COURSE}/calculator", entry_kind="calculator")
        browser = FixtureBrowser([{
            "present": True, "settings": {"price": "Private price"},
            "recipes": [{"title": "Base <A>", "batch_yield": 3, "components": [{
                "name": "Filling", "ingredients": [
                    {"name": "Chocolate", "amount": 23, "amount_max": 25, "unit": "g"},
                    {"name": "Vanilla", "amount": 2, "unit": "tsp", "note": "Private memo"},
                    {"name": "Egg", "amount": 3, "unit": "pcs"},
                    {"name": "Color", "unit": "as_needed"},
                    {"name": "Salt", "unit": "pinch"},
                ],
            }]}],
        }])

        lesson = self.provider.extract(browser, calculator)

        self.assertEqual(lesson.assets, ())
        self.assertIn("<h2>Base &lt;A&gt;</h2><p>Batch yield 3</p>", lesson.html)
        for name, amount in (("Chocolate", "23-25 g"), ("Vanilla", "2 tsp"), ("Egg", "3 pcs"),
                             ("Color", "as needed"), ("Salt", "pinch")):
            with self.subTest(name):
                self.assertIn(f"<tr><td>{name}</td><td>{amount}</td></tr>", lesson.html)
        self.assertNotIn("Private", lesson.html)
        self.assertNotIn("config.settings", browser.calls[0][1])

    def test_video_resolution_reads_the_embed_fresh_each_time(self):
        changed = PLAYER.replace("12345", "54321")
        browser = FixtureBrowser([{"present": True, "player": PLAYER}, {"present": True, "player": changed}])

        first = self.provider.resolve(browser, self.lesson, self.video)
        second = self.provider.resolve(browser, self.lesson, self.video)

        self.assertEqual((first.url, second.url), (PLAYER, changed))
        self.assertEqual(first.headers, {"Referer": f"{ORIGIN}/"})
        self.assertEqual((first.kind, first.expected_seconds), ("hls", 123))
        self.assertNotIn(PLAYER, repr(first))
        for url, script in browser.calls:
            self.assertEqual(url, LESSON_URL)
            self.assertNotIn(PLAYER, script)
            self.assertNotIn(changed, script)

    def test_video_resolution_strips_a_start_offset_without_altering_the_query(self):
        browser = FixtureBrowser([{"present": True, "player": PLAYER + "#t=135s"}])
        media = self.provider.resolve(browser, self.lesson, self.video)
        self.assertEqual(media.url, PLAYER)

    def test_video_resolution_refuses_untrusted_sources(self):
        for source in (
            "https://other.example/video/12345",
            "https://player.vimeo.com@other.example/video/12345",
            "http://player.vimeo.com/video/12345",
            "https://player.vimeo.com/video/not-a-number",
            PLAYER + "#chapter",
            PLAYER + "#t=-1s",
            PLAYER + "#t=2s#extra",
        ):
            with self.subTest(source=source):
                browser = FixtureBrowser([{"present": True, "player": source}])
                with self.assertRaisesRegex(UnsupportedMedia, "no supported Vimeo player"):
                    self.provider.resolve(browser, self.lesson, self.video)

    def test_material_resolution_emits_only_the_canonical_path_and_viewer_header(self):
        browser = FixtureBrowser([])
        material = Asset("material-101", "file", "Material", "material-101")

        media = self.provider.resolve(browser, self.materials, material)

        self.assertEqual(media.kind, "browser")
        self.assertEqual(media.url, f"{ORIGIN}/materials/101/content")
        self.assertEqual(media.headers, {"X-Craftemy-Viewer": "1"})
        self.assertEqual(browser.calls, [])

    def test_material_resolution_refuses_unknown_locators(self):
        browser = FixtureBrowser([])
        asset = Asset("material-101", "file", "Material", "material-101/extra")
        with self.assertRaisesRegex(UnsupportedMedia, "unknown source"):
            self.provider.resolve(browser, self.materials, asset)
        self.assertEqual(browser.calls, [])

    def test_video_resolution_reports_signed_out_page_without_player_data(self):
        browser = FixtureBrowser([{"present": False, "player": PLAYER}])
        with self.assertRaisesRegex(BrowserError, "Check course access") as error:
            self.provider.resolve(browser, self.lesson, self.video)
        self.assertNotIn(PLAYER, str(error.exception))

    def test_extraction_does_not_open_a_foreign_browser_tab_from_a_reference(self):
        browser = FixtureBrowser([])
        foreign = replace(self.lesson, url="https://outside.example/courses/example-course/lessons/101")
        with self.assertRaisesRegex(BrowserError, "require a canonical Craftemy URL"):
            self.provider.extract(browser, foreign)
        self.assertEqual(browser.calls, [])
