import base64
import json
import subprocess
import unittest

from course_exporter.browser import FETCH_CEILING_BYTES, OpenClawBrowser
from course_exporter.model import BrowserError, PageNotReady, UnsupportedMedia


def reply(result: dict, ok: bool = True) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], 0, json.dumps({"ok": ok, "payload": {"result": result}}), "")


class FakeOpenClaw:
    def __init__(self, *results: subprocess.CompletedProcess) -> None:
        self.results, self.params = list(results), []

    def __call__(self, args, **kwargs):
        self.params.append(json.loads(args[args.index("--params") + 1]))
        return self.results.pop(0)


class BrowserTest(unittest.TestCase):
    def test_one_tab_per_origin_is_opened_once_then_reused_and_closed(self):
        run = FakeOpenClaw(reply({"ok": True, "suggestedTargetId": "t4"}), reply({"ok": True, "result": "one"}),
                           reply({"ok": True, "result": {"n": 2}}),
                           reply({"ok": True, "suggestedTargetId": "t5"}), reply({"ok": True, "result": 3}),
                           reply({"ok": True}), reply({"ok": True}))
        tab = OpenClawBrowser(node="mac", profile="chrome", openclaw="openclaw", run=run)
        self.assertEqual(tab.evaluate("https://a.test/1", "document.title"), "one")
        self.assertEqual(tab.evaluate("https://a.test/2", "({n: 2})"), {"n": 2})
        self.assertEqual(tab.evaluate("https://player.test/p", "3"), 3)
        tab.close()
        calls = [(p["method"], p["path"]) for p in run.params]
        self.assertEqual(calls, [("POST", "/tabs/open"), ("POST", "/act"), ("POST", "/act"), ("POST", "/tabs/open"),
                                 ("POST", "/act"), ("DELETE", "/tabs/t4"), ("DELETE", "/tabs/t5")])
        self.assertEqual(run.params[1]["body"], {"kind": "evaluate", "targetId": "t4", "fn": "async () => (document.title)"})
        self.assertTrue(all(p["query"] == {"profile": "chrome"} for p in run.params))

    def test_a_lost_tab_is_reopened_once(self):
        lost = subprocess.CompletedProcess([], 1, "", "INVALID_REQUEST: Error: 404: tab not found: t4")
        run = FakeOpenClaw(reply({"ok": True, "suggestedTargetId": "t4"}), lost,
                           reply({"ok": True, "suggestedTargetId": "t9"}), reply({"ok": True, "result": "back"}))
        self.assertEqual(OpenClawBrowser(node="mac", profile="chrome", openclaw="openclaw", run=run).evaluate("https://a.test/1", "1"), "back")
        self.assertEqual(run.params[3]["body"]["targetId"], "t9")

    def test_failures_raise_browser_error_without_urls(self):
        failed = subprocess.CompletedProcess([], 1, "", "tab access revoked for https://a.test/x?token=SECRET")
        with self.assertRaises(BrowserError) as caught:
            OpenClawBrowser(node="mac", profile="chrome", openclaw="openclaw", run=FakeOpenClaw(failed)).evaluate("https://a.test/x", "1")
        self.assertNotIn("SECRET", str(caught.exception))
        not_ok = FakeOpenClaw(reply({"ok": True, "targetId": "t1"}), reply({"ok": False, "error": "eval threw"}))
        with self.assertRaises(BrowserError):
            OpenClawBrowser(node="mac", profile="chrome", openclaw="openclaw", run=not_ok).evaluate("https://a.test/x", "1")


def payload(result: dict, files: list | None = None) -> subprocess.CompletedProcess:
    body = {"result": result} if files is None else {"result": result, "files": files}
    return subprocess.CompletedProcess([], 0, json.dumps({"ok": True, "payload": body}), "")


class FreshTabTest(unittest.TestCase):
    def browser(self, run):
        clock = iter(range(0, 1000, 2))
        return OpenClawBrowser(node="mac", profile="chrome", openclaw="openclaw", run=run, sleep=lambda s: None,
                               clock=lambda: next(clock))

    def test_render_waits_for_the_selector_then_evaluates_and_closes_its_own_tab(self):
        run = FakeOpenClaw(reply({"ok": True, "targetId": "q1"}), reply({"ok": True, "result": False}),
                           reply({"ok": True, "result": True}), reply({"ok": True, "result": ["task"]}),
                           reply({"ok": True}))
        self.assertEqual(self.browser(run).render("https://a.test/quiz/1", "[...x]", ".practice-question"), ["task"])
        self.assertEqual([(p["method"], p["path"]) for p in run.params],
                         [("POST", "/tabs/open"), ("POST", "/act"), ("POST", "/act"), ("POST", "/act"),
                          ("DELETE", "/tabs/q1")])
        self.assertIn('document.querySelector(".practice-question")', run.params[1]["body"]["fn"])

    def test_render_times_out_and_still_closes_the_tab(self):
        run = FakeOpenClaw(reply({"ok": True, "targetId": "q1"}), *[reply({"ok": True, "result": False})] * 40,
                           reply({"ok": True}))
        with self.assertRaisesRegex(BrowserError, "did not render"):
            self.browser(run).render("https://a.test/quiz/1", "1", ".never", timeout_s=10)
        self.assertEqual(run.params[-1]["path"], "/tabs/q1")

    def test_pdf_waits_for_the_ready_element_before_printing(self):
        run = FakeOpenClaw(reply({"ok": True, "targetId": "n1"}), *[reply({"ok": True, "result": False})] * 40,
                           reply({"ok": True}))
        with self.assertRaises(PageNotReady):
            self.browser(run).pdf("https://w.notion.site/p", ".notion-page-content", timeout_s=10)
        self.assertIn('document.querySelector(".notion-page-content")', run.params[1]["body"]["fn"])
        self.assertNotIn("/pdf", [p["path"] for p in run.params])
        self.assertEqual(run.params[-1]["path"], "/tabs/n1")

    def test_pdf_waits_for_steady_text_expands_toggles_and_decodes_the_file(self):
        pdf = "JVBERi0xLjQKJcfs"  # %PDF-1.4
        run = FakeOpenClaw(reply({"ok": True, "targetId": "n1"}), *[reply({"ok": True, "result": n}) for n in
                                                                     (-1, 900, 3500, 3500, 3500)],
                           reply({"ok": True, "result": 0}),
                           payload({"ok": True, "path": "/x.pdf"}, [{"mimeType": "application/pdf", "base64": pdf}]),
                           reply({"ok": True}))
        self.assertTrue(self.browser(run).pdf("https://w.notion.site/p-0123").startswith(b"%PDF-"))
        self.assertEqual(run.params[-2], {"method": "POST", "path": "/pdf", "query": {"profile": "chrome"},
                                          "body": {"targetId": "n1"}})
        self.assertEqual(run.params[-1]["path"], "/tabs/n1")

    def test_pdf_without_a_pdf_file_is_an_error(self):
        run = FakeOpenClaw(reply({"ok": True, "targetId": "n1"}), *[reply({"ok": True, "result": 5})] * 3,
                           reply({"ok": True, "result": 0}),
                           payload({"ok": True}, [{"mimeType": "text/html", "base64": "PGh0bWw+"}]), reply({"ok": True}))
        with self.assertRaisesRegex(BrowserError, "no PDF"):
            self.browser(run).pdf("https://w.notion.site/p")


class FetchTest(unittest.TestCase):
    URL = "https://school.test/materials/36/content"
    HEADERS = {"X-Viewer": "1"}
    BODY = b"%PDF-1.7 body %%EOF"

    def fetch(self, page_reply, url=URL, headers=None):
        run = FakeOpenClaw(reply({"ok": True, "suggestedTargetId": "t1"}), reply({"ok": True, "result": 1}),
                           page_reply if isinstance(page_reply, subprocess.CompletedProcess)
                           else reply({"ok": True, "result": page_reply}))
        browser = OpenClawBrowser(node="mac", profile="chrome", openclaw="openclaw", run=run)
        browser.evaluate("https://school.test/courses/c", "1")
        return browser.fetch(url, self.HEADERS if headers is None else headers), run

    def body_reply(self, body=BODY, length="auto", encoding=None):
        return {"b64": base64.b64encode(body).decode(), "contentLength": str(len(body)) if length == "auto" else length,
                "contentEncoding": encoding}

    def test_returns_the_decoded_body_fetched_in_the_origin_tab(self):
        body, run = self.fetch(self.body_reply())
        self.assertEqual(body, self.BODY)
        self.assertEqual([p["path"] for p in run.params], ["/tabs/open", "/act", "/act"], "the tab is reused")
        self.assertEqual(run.params[2]["body"]["targetId"], "t1")
        script = run.params[2]["body"]["fn"]
        for part in ('"https://school.test/materials/36/content"', '{"X-Viewer": "1"}', "redirect: 'manual'",
                     "url.origin !== location.origin", str(FETCH_CEILING_BYTES)):
            self.assertIn(part, script)

    def test_never_opens_a_tab_for_an_origin_the_run_has_not_opened(self):
        run = FakeOpenClaw()
        browser = OpenClawBrowser(node="mac", profile="chrome", openclaw="openclaw", run=run)
        with self.assertRaisesRegex(BrowserError, "no tab of this run"):
            browser.fetch(self.URL, self.HEADERS)
        self.assertEqual(run.params, [])

    def test_a_failed_bridge_call_never_carries_body_bytes_into_the_error(self):
        canary = "JVBERi0xLjc="
        nonzero_exit = subprocess.CompletedProcess([], 1, json.dumps({"ok": False, "partial": canary}), canary)
        error_envelope = reply({"ok": False, "error": f"reply cut at {canary}"})
        for name, failed in (("nonzero exit", nonzero_exit), ("error envelope", error_envelope)):
            with self.subTest(name), self.assertRaisesRegex(BrowserError, "^fetch: the bridge call failed$") as caught:
                self.fetch(failed)
            self.assertNotIn(canary, str(caught.exception))
            self.assertIsNone(caught.exception.__cause__)
            self.assertTrue(caught.exception.__suppress_context__ or caught.exception.__context__ is None)

    def test_a_lost_tab_during_a_fetch_is_dropped_and_named(self):
        lost = subprocess.CompletedProcess([], 1, "", "INVALID_REQUEST: Error: 404: tab not found: t1")
        with self.assertRaisesRegex(BrowserError, "^fetch: tab not found$"):
            self.fetch(lost)

    def test_refuses_an_unsafe_request_before_building_any_argv(self):
        cases = {
            "plain http": ("http://school.test/m/1", {}),
            "query string": ("https://school.test/m/1?token=SECRET", {}),
            "empty query": ("https://school.test/m/1?", {}),
            "fragment": ("https://school.test/m/1#p2", {}),
            "userinfo": ("https://owner:pw@school.test/m/1", {}),
            "empty userinfo": ("https://@school.test/m/1", {}),
            "cookie": (self.URL, {"cookie": "session=SECRET"}),
            "authorization": (self.URL, {"Authorization": "Bearer SECRET"}),
            "set-cookie": (self.URL, {"Set-Cookie": "a=b"}),
            "proxy auth": (self.URL, {"Proxy-Authorization": "Basic x"}),
            "long value": (self.URL, {"X-Viewer": "1" * 65}),
            "newline": (self.URL, {"X-Viewer": "1\r\nCookie: x"}),
            "odd name": (self.URL, {"X Viewer": "1"}),
            "five headers": (self.URL, {f"X-H{n}": "1" for n in range(5)}),
        }
        for name, (url, headers) in cases.items():
            with self.subTest(name):
                run = FakeOpenClaw()
                browser = OpenClawBrowser(node="mac", profile="chrome", openclaw="openclaw", run=run)
                with self.assertRaises(ValueError) as caught:
                    browser.fetch(url, headers)
                self.assertEqual(run.params, [], "no openclaw call was made")
                self.assertNotIn("SECRET", str(caught.exception))

    def test_a_response_the_page_refused_is_unsupported(self):
        for refused in ("redirect", "the tab left the origin", f"body over {FETCH_CEILING_BYTES} bytes"):
            with self.subTest(refused), self.assertRaisesRegex(UnsupportedMedia, refused):
                self.fetch({"refused": refused})
        for status in (403, 404, 410):
            with self.subTest(status), self.assertRaisesRegex(UnsupportedMedia, f"HTTP {status}"):
                self.fetch({"status": status})

    def test_a_network_failure_or_a_busy_server_is_a_browser_error_the_rerun_retries(self):
        with self.assertRaisesRegex(BrowserError, "network error"):
            self.fetch({"failed": "network error"})
        for status in (429, 500, 503):
            with self.subTest(status), self.assertRaisesRegex(BrowserError, f"HTTP {status}"):
                self.fetch({"status": status})
        with self.assertRaises(BrowserError):
            self.fetch({"b64": "not base64!"})

    def test_an_identity_body_must_match_content_length(self):
        with self.assertRaisesRegex(UnsupportedMedia, "received 19 bytes, Content-Length says 20"):
            self.fetch(self.body_reply(length="20"))
        with self.assertRaisesRegex(UnsupportedMedia, "Content-Length"):
            self.fetch(self.body_reply(length="20", encoding="identity"))

    def test_a_compressed_or_unsized_body_skips_the_length_check(self):
        self.assertEqual(self.fetch(self.body_reply(length="7", encoding="gzip"))[0], self.BODY)
        self.assertEqual(self.fetch(self.body_reply(length=None))[0], self.BODY)

    def test_an_oversized_reply_is_refused_before_decoding(self):
        too_long = "A" * ((FETCH_CEILING_BYTES + 2) // 3 * 4 + 4)
        with self.assertRaisesRegex(UnsupportedMedia, "body over"):
            self.fetch({"b64": too_long, "contentLength": None, "contentEncoding": None})


if __name__ == "__main__":
    unittest.main()
