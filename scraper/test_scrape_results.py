import os
import unittest
from unittest.mock import patch

from requests import Response

with (
    patch.dict(os.environ, DATABASE_URL="postgresql://test/reader"),
    patch("psycopg2.pool.ThreadedConnectionPool"),
    patch("utils.storage.SupabaseStorage"),
):
    import main


SERIES = "https://sakuranovel.id/series/isekai-nonbiri-nouka/"
INDEX = """
<div class="series-title"><h2>Isekai Nonbiri Nouka</h2></div>
<div class="series-thumb"><img src="/cover.jpg"></div>
<ul class="series-flexright">
  <li><a href="/second/"><span>Chapter 2</span><span>Yesterday</span></a></li>
  <li><a href="/first/">Chapter 1</a></li>
  <li><a href="/first/#comments">Chapter 1</a></li>
</ul>
"""


def response(html, status=200, headers=None):
    result = Response()
    result.url = SERIES
    result.status_code = status
    result.encoding = "utf-8"
    result._content = html.encode()
    result.headers.update(headers or {})
    return result


class SourceTests(unittest.TestCase):
    def test_sakura_series_and_chapter(self):
        with patch.object(main.requests, "get", return_value=response(INDEX)):
            title, cover, _, chapters = main.get_chapters(SERIES)
        self.assertEqual(title, "Isekai Nonbiri Nouka")
        self.assertEqual(cover, "https://sakuranovel.id/cover.jpg")
        self.assertEqual([ch["title"] for ch in chapters], ["Chapter 1", "Chapter 2"])
        self.assertEqual(chapters[0]["url"], "https://sakuranovel.id/first/")
        html = '<div class="entry-content"><p>Just a moment, she said.</p><img src="/pic.png"></div>'
        with patch.object(main.requests, "get", return_value=response(html)):
            blocks = main.scrape_chapter(chapters[0]["url"])
        self.assertEqual(blocks[0]["content"], "Just a moment, she said.")
        self.assertEqual(blocks[1]["src"], "https://sakuranovel.id/pic.png")

    def test_challenge_stops_extraction(self):
        for status in (200, 403, 503):
            with self.subTest(status=status), patch.object(
                main.requests, "get", return_value=response(INDEX, status, {"Cf-Mitigated": "challenge"})
            ) as get:
                with self.assertRaises(main.CloudflareChallenge):
                    main.get_chapters(SERIES)
                get.assert_called_once()
        with self.assertRaises(main.CloudflareChallenge):
            main.checked_response(response("<title>Just a moment...</title>"))

    def test_madara_chapter_list_ajax_challenge(self):
        with (
            patch.object(main, "cffi_session") as session,
            patch.object(main.time, "sleep"),
            patch.object(main, "_get_antibrow_browser") as browser,
        ):
            session.get.return_value = response("<h1>Example</h1>")
            session.post.return_value = response("", 403, {"cf-mitigated": "challenge"})
            with self.assertRaises(main.CloudflareChallenge):
                main.get_chapters("https://example.org/novel/")
            session.post.assert_called_once()
            browser.assert_not_called()


class ResultTests(unittest.TestCase):
    def setUp(self):
        self.pool = self.enterContext(patch.object(main, "db_pool"))
        self.storage = self.enterContext(patch.object(main, "storage", enabled=False))
        self.enterContext(patch.object(main, "WORKERS", 1))
        self.index = self.enterContext(patch.object(main, "get_chapters"))
        self.index.return_value = main.sakuranovel_series(INDEX, SERIES)
        self.scrape = self.enterContext(patch.object(main, "scrape_chapter"))
        self.cur = self.pool.getconn.return_value.cursor.return_value
        self.cur.fetchall.return_value = []
        self.cur.fetchone.return_value = ("chapter-id",)

    def test_partial_and_empty_chapters_fail(self):
        self.scrape.side_effect = [[{"type": "paragraph", "content": "ok"}], []]
        with self.assertRaisesRegex(RuntimeError, "saved 1 of 2"):
            main.run(SERIES)

    def test_challenge_stops_remaining_chapters(self):
        self.scrape.side_effect = main.CloudflareChallenge("challenge")
        with self.assertRaisesRegex(RuntimeError, "saved 0 of 2"):
            main.run(SERIES)
        self.scrape.assert_called_once()

    def test_empty_list_fails_and_completed_sync_succeeds(self):
        self.cur.fetchall.return_value = [(1,), (2,)]
        main.run(SERIES)
        self.scrape.assert_not_called()
        self.index.return_value = ("Series", None, None, [])
        with self.assertRaisesRegex(ValueError, "Empty chapter list"):
            main.run(SERIES)

    def test_database_write_error_fails(self):
        self.scrape.return_value = [{"type": "paragraph", "content": "ok"}]
        with patch.object(main, "flush_batch", side_effect=RuntimeError("write failed")):
            with self.assertRaisesRegex(RuntimeError, "write failed"):
                main.run(SERIES)
        self.assertEqual(main.stats["scraped"], 0)

    def test_all_novels_remembers_earlier_failures(self):
        self.cur.fetchall.return_value = [("one",), ("two",)]
        with patch.object(main, "run_single_novel", side_effect=[ValueError("empty"), None]) as run:
            with self.assertRaisesRegex(RuntimeError, "1 of 2 novels failed"):
                main.run("ALL")
            self.assertEqual(run.call_count, 2)
