import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "bot")))
import bot  # noqa: E402


class FakeTelegram:
    def __init__(self, fail_cached_once: bool = False):
        self.calls = []
        self.uploads = []
        self.reactions = []
        self.errors = []
        self.fail_cached_once = fail_cached_once

    def call(self, method, params=None, timeout=120):
        self.calls.append((method, params or {}))
        return {"ok": True}

    def react(self, chat_id, message_id, emoji):
        self.reactions.append((chat_id, message_id, emoji))

    def send_clean_video_file(self, chat_id, path, thread_id=None, width=None, height=None, duration=None):
        payload = {
            "chat_id": chat_id,
            "path": path,
            "thread_id": thread_id,
            "width": width,
            "height": height,
            "duration": duration,
        }
        self.uploads.append(payload)
        return {
            "video": {
                "file_id": "BAACAgIAAxkBAAI_TEST_FILE_ID",
                "file_unique_id": "AgAD_TEST_UNIQUE",
                "width": width or 720,
                "height": height or 1280,
                "duration": duration or 262,
                "file_size": 12345678,
            }
        }

    def send_clean_video_cached(self, chat_id, file_id, thread_id=None):
        if self.fail_cached_once:
            self.fail_cached_once = False
            raise RuntimeError("Bad Request: wrong file identifier")
        self.calls.append(
            (
                "sendVideo",
                {
                    "chat_id": chat_id,
                    "video": file_id,
                    "supports_streaming": True,
                    **({"message_thread_id": thread_id} if thread_id is not None else {}),
                },
            )
        )
        return {"video": {"file_id": file_id}}

    def send_error(self, chat_id, thread_id=None):
        self.errors.append((chat_id, thread_id, bot.GENERIC_ERROR_TEXT))


class TestExtractionAndNormalization(unittest.TestCase):
    def test_bare_and_buried_urls(self):
        msg = {"text": "check this out https://x.com/alice/status/1234567890?s=20, wild!"}
        self.assertEqual(
            bot.extract_urls_from_message(msg),
            ["https://x.com/alice/status/1234567890?s=20"],
        )

    def test_hidden_text_link_entity_fixupx_embed(self):
        # Mimics a forwarded FixupX / Instant View feed message where the link is in text_link
        msg = {
            "forward_origin": {"type": "user"},
            "text": "🔥 Big post text\nQuoting someone...\nINSTANT VIEW",
            "entities": [
                {
                    "type": "text_link",
                    "offset": 0,
                    "length": 1,
                    "url": "https://fixupx.com/someuser/status/9988776655?s=46",
                }
            ],
        }
        urls = bot.extract_trigger_urls(msg)
        self.assertEqual(urls, ["https://fixupx.com/someuser/status/9988776655?s=46"])

    def test_utf16_url_entity_with_leading_emoji(self):
        # Surrogate-pair emoji takes 2 UTF-16 code units in Telegram
        text = "🔥 https://x.com/u/status/555"
        msg = {
            "text": text,
            "entities": [{"type": "url", "offset": 3, "length": len("https://x.com/u/status/555")}],
        }
        self.assertEqual(bot.extract_urls_from_message(msg), ["https://x.com/u/status/555"])

    def test_dl_reply_reads_replied_to_message(self):
        msg = {
            "chat": {"id": -1004351079502, "type": "supergroup"},
            "text": "/dl",
            "reply_to_message": {
                "caption": "Watch this",
                "caption_entities": [
                    {
                        "type": "text_link",
                        "offset": 0,
                        "length": 5,
                        "url": "https://fxtwitter.com/handle/status/777888999",
                    }
                ],
            },
        }
        self.assertEqual(
            bot.extract_trigger_urls(msg, bot_username="muse_downloader_bot"),
            ["https://fxtwitter.com/handle/status/777888999"],
        )

    def test_x_family_canonicalization_dedup(self):
        variants = [
            "https://x.com/alice/status/1234567890",
            "https://twitter.com/alice/status/1234567890?t=abc&s=20",
            "https://fixupx.com/alice/status/1234567890?s=20",
            "https://fxtwitter.com/alice/status/1234567890",
            "https://vxtwitter.com/i/status/1234567890",
            "https://mobile.twitter.com/alice/status/1234567890#frag",
        ]
        keys = {bot.normalize_url(u)[0] for u in variants}
        self.assertEqual(keys, {"x:1234567890"})
        for u in variants:
            _, canon = bot.normalize_url(u)
            self.assertTrue(canon.startswith("https://x.com/"))
            self.assertNotIn("?", canon)

    def test_other_platform_canonical_keys(self):
        self.assertEqual(
            bot.normalize_url("https://youtu.be/dQw4w9WgXcQ?si=tracking123")[0],
            "yt:dQw4w9WgXcQ",
        )
        self.assertEqual(
            bot.normalize_url("https://www.instagram.com/reel/C9abc123/?igsh=xyz")[0],
            "ig:C9abc123",
        )
        self.assertEqual(
            bot.normalize_url("https://www.tiktok.com/@user/video/7312345678901234567?is_from_webapp=1")[0],
            "tiktok:7312345678901234567",
        )


class TestAccessControlAndCleanSend(unittest.TestCase):
    def setUp(self):
        self.cfg = bot.Config(
            token="TEST_TOKEN",
            allowed_chats={-1004351079502},
            allowed_user=11111,
            auto_strip_chats=set(),
            bot_username="muse_downloader_bot",
        )

    def test_ignores_bot_authored_feed_messages_by_default(self):
        feed_msg = {
            "chat": {"id": -1004351079502, "type": "supergroup"},
            "from": {"id": 99999, "is_bot": True},
            "text": "https://fixupx.com/someone/status/123",
        }
        self.assertFalse(bot.should_process_message(feed_msg, self.cfg))

    def test_ignores_non_allowlisted_user(self):
        stranger_msg = {
            "chat": {"id": 88888, "type": "private"},
            "from": {"id": 88888, "is_bot": False},
            "text": "https://x.com/someone/status/123",
        }
        self.assertFalse(bot.should_process_message(stranger_msg, self.cfg))

    def test_allows_dm_and_sauce_human_messages(self):
        dm = {
            "chat": {"id": 11111, "type": "private"},
            "from": {"id": 11111, "is_bot": False},
            "text": "https://x.com/someone/status/123",
        }
        sauce_dl = {
            "chat": {"id": -1004351079502, "type": "supergroup"},
            "from": {"id": 11111, "is_bot": False},
            "text": "/dl",
        }
        self.assertTrue(bot.should_process_message(dm, self.cfg))
        self.assertTrue(bot.should_process_message(sauce_dl, self.cfg))

    def test_clean_send_omits_caption_and_reply_to(self):
        captured = {}

        class InspectTG(bot.TelegramClient):
            def upload(self, method, fields, files, timeout=900):
                captured["method"] = method
                captured["fields"] = dict(fields)
                captured["files"] = dict(files)
                return {"video": {"file_id": "F1"}}

        client = InspectTG(self.cfg)
        client.send_clean_video_file(
            chat_id=-1004351079502,
            path="/tmp/fake.mp4",
            thread_id=6,
            width=720,
            height=1280,
            duration=262,
        )
        self.assertEqual(captured["method"], "sendVideo")
        self.assertNotIn("caption", captured["fields"])
        self.assertNotIn("reply_to_message_id", captured["fields"])
        self.assertEqual(captured["fields"]["message_thread_id"], "6")
        self.assertEqual(captured["fields"]["supports_streaming"], "true")

    def test_video_only_filter(self):
        files = ["/tmp/a.jpg", "/tmp/b.mp4", "/tmp/c.png", "/tmp/d.gif"]
        self.assertEqual(bot.filter_videos_only(files), ["/tmp/b.mp4", "/tmp/d.gif"])


class TestQueueCacheAndIdempotency(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="dlbot-test-")
        self.db_path = os.path.join(self.tmpdir, "test.db")
        self.store = bot.Store(database_url="", sqlite_path=self.db_path)
        self.cfg = bot.Config(
            token="TEST_TOKEN",
            allowed_chats={-1004351079502},
            allowed_user=11111,
            bot_username="muse_downloader_bot",
        )

    def tearDown(self):
        self.store.close()
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_idempotent_update_and_cache_hit(self):
        tg = FakeTelegram()
        update1 = {
            "update_id": 500,
            "message": {
                "message_id": 10,
                "chat": {"id": 11111, "type": "private"},
                "from": {"id": 11111, "is_bot": False},
                "text": "https://x.com/alice/status/1234567890",
            },
        }
        # First ingest succeeds; redelivery of same update_id is a no-op
        self.assertEqual(bot.ingest_update(update1, self.cfg, self.store, tg), 1)
        self.assertEqual(bot.ingest_update(update1, self.cfg, self.store, tg), 0)

        job = self.store.claim_next_job()
        self.assertIsNotNone(job)

        downloads = {"count": 0}

        def fake_download(url, destdir, cookies_file=""):
            downloads["count"] += 1
            p = os.path.join(destdir, "v.mp4")
            with open(p, "wb") as fh:
                fh.write(b"fake-mp4")
            return [p]

        bot.execute_job(
            job,
            self.cfg,
            self.store,
            tg,
            self.tmpdir,
            download_fn=fake_download,
            prepare_fn=lambda p: p,
            meta_fn=lambda p: {"width": 720, "height": 1280, "duration": 262, "size_bytes": 8},
        )
        self.assertEqual(downloads["count"], 1)
        self.assertEqual(len(tg.uploads), 1)
        self.assertIn((11111, 10, "✅"), tg.reactions)

        # Second link: FixupX variant with ?s=20 -> instant cache hit, zero downloads
        update2 = {
            "update_id": 501,
            "message": {
                "message_id": 11,
                "chat": {"id": 11111, "type": "private"},
                "from": {"id": 11111, "is_bot": False},
                "text": "https://fixupx.com/alice/status/1234567890?s=20",
            },
        }
        self.assertEqual(bot.ingest_update(update2, self.cfg, self.store, tg), 1)
        job2 = self.store.claim_next_job()
        bot.execute_job(
            job2,
            self.cfg,
            self.store,
            tg,
            self.tmpdir,
            download_fn=fake_download,
            prepare_fn=lambda p: p,
            meta_fn=lambda p: {"width": 720, "height": 1280, "duration": 262, "size_bytes": 8},
        )
        self.assertEqual(downloads["count"], 1)  # Did NOT re-download!
        self.assertTrue(any(m == "sendVideo" and "caption" not in p for m, p in tg.calls))

    def test_stale_cache_falls_through_to_fresh_download(self):
        self.store.put_cached_media("x:42", "https://x.com/a/status/42", "EXPIRED_ID")
        tg = FakeTelegram(fail_cached_once=True)
        self.store.enqueue_job(600, 11111, None, 20, 11111, "https://x.com/a/status/42", "x:42", "https://x.com/a/status/42")
        job = self.store.claim_next_job()

        def fake_download(url, destdir, cookies_file=""):
            p = os.path.join(destdir, "v.mp4")
            with open(p, "wb") as fh:
                fh.write(b"fresh")
            return [p]

        bot.execute_job(
            job,
            self.cfg,
            self.store,
            tg,
            self.tmpdir,
            download_fn=fake_download,
            prepare_fn=lambda p: p,
            meta_fn=lambda p: {"width": 720, "height": 720, "duration": 10, "size_bytes": 5},
        )
        self.assertEqual(len(tg.uploads), 1)
        self.assertEqual(self.store.get_cached_media("x:42")["telegram_file_id"], "BAACAgIAAxkBAAI_TEST_FILE_ID")


if __name__ == "__main__":
    unittest.main()
