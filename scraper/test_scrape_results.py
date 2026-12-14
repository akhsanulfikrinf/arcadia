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
    def test_meionovels_catalogue_and_reader(self):
        url = "https://meionovels.com/novel/loop-7/"
        html = """
        <main id="konten"><img alt="Cover Loop 7" src="/cover.jpg"><h1>Loop 7</h1>
        <section id="daftar-chapter">
          <h3><button aria-controls="vol-1">Volume 1 <span>1 chapter</span></button></h3>
          <div id="vol-1"><a id="ch-11" href="v1/c1/"><span>Chapter 1</span>
            <time>Yesterday</time></a></div>
          <h3><button aria-controls="vol-2">Volume 2 <span>1 chapter</span></button></h3>
          <div id="vol-2" hidden><a id="ch-22" href="v2/c1/">Chapter 1</a></div>
        </section></main>"""
        result = response(html)
        result.url = url
        with patch.object(main.requests, "get", return_value=result) as get:
            title, cover, _, chapters = main.get_chapters(url + "?urut=desc#daftar-chapter")
            get.assert_called_once_with(url, timeout=30)
        self.assertEqual((title, cover), ("Loop 7", "https://meionovels.com/cover.jpg"))
        self.assertEqual(chapters, [
            {"url": url + "v1/c1/", "title": "Volume 1 · Chapter 1"},
            {"url": url + "v2/c1/", "title": "Volume 2 · Chapter 1"},
        ])
        result = response('<article><div class="reader-inner"><p>Isi cerita.</p><img src="/p.jpg"></div>'
                          '</article><p>Komentar</p>')
        result.url = chapters[0]["url"]
        with patch.object(main.requests, "get", return_value=result):
            blocks = main.scrape_chapter(result.url)
        self.assertEqual(blocks, [{"type": "title", "content": "Isi cerita."},
                                 {"type": "image", "src": "https://meionovels.com/p.jpg"}])

    def test_meionovels_refuses_block_page(self):
        url = "https://meionovels.com/novel/loop-7/"
        result = response('<div id="cf-error-details">Blocked</div>', 403, {"Server": "cloudflare"})
        result.url = url
        with patch.object(main.requests, "get", return_value=result) as get:
            with self.assertRaisesRegex(main.CloudflareChallenge, "HTTP 403"):
                main.get_chapters(url)
            get.assert_called_once()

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
