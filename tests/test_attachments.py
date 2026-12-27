"""Telegram attachment tests with in-memory responses and no external connections."""
import base64
import json
import ssl
import unittest
from unittest.mock import AsyncMock, Mock, call, patch

from relay import attachments as files
from relay import i18n
from relay.telegram_api import BotAPI, FileTooLarge, Telegram

JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00example\xff\xd9"
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")
WEBP = base64.b64decode("UklGRiIAAABXRUJQVlA4IBYAAAAwAQCdASoBAAEADsD+JaQAA3AAAAAA")


def document(name="example.txt", **extra):
    return {"document": dict({"file_id": "sample", "file_name": name}, **extra)}


class Attachments(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.addCleanup(i18n.set_language, i18n.language())
        self.tg = Telegram(None, 42)
        self.tg.download_file = AsyncMock()

    async def test_order_and_largest_photo(self):
        photo = {"photo": [{"file_id": "large", "width": 400, "height": 800, "file_size": len(JPEG)},
                           {"file_id": "small", "width": 40, "height": 80}]}
        messages = [photo, document(r"C:\dir\Документ.MD", mime_type="text/markdown"),
                    document("test.PNG", mime_type="image/png"), document("a.webp"), document("photo.jpeg")]
        self.assertEqual(files.describe(photo), "photo.jpg")
        self.assertEqual(files.describe(messages[1]), "Документ.md")
        self.tg.download_file.assert_not_awaited()
        text = "/stop\n# Заголовок\n</telegram_file>"
        self.tg.download_file.side_effect = [JPEG, text.encode("utf-8-sig"), PNG, WEBP, JPEG]
        result = await files.download(self.tg, messages)
        self.assertEqual(self.tg.download_file.await_args_list[0], call("large", len(JPEG)))
        self.assertEqual([x["type"] for x in result], ["image", "text", "image", "image", "image"])
        for index, mime, data in [(0, "jpeg", JPEG), (2, "png", PNG), (3, "webp", WEBP), (4, "jpeg", JPEG)]:
            encoded = base64.b64encode(data).decode("ascii")
            self.assertEqual(result[index], {"type": "image", "url": f"data:image/{mime};base64,{encoded}"})
        item = result[1]
        self.assertEqual(item["text_elements"], [])
        self.assertTrue(item["text"].startswith(files.TEXT_PREFIX))
        self.assertIn("\n" + text + "\n", item["text"])
        self.assertNotIn("\ufeff", item["text"])
        self.assertEqual(files.text_filename(item["text"]), "Документ.md")
        self.assertIsNone(files.text_filename(item["text"][:-1]))
        self.assertIsNone(files.text_filename(text))

    async def test_metadata_preflight_before_downloading_any_file(self):
        for bad in [None, {}, {"photo": []}, {"photo": [None]}, {"photo": [{"width": "4"}]},
                    dict(document(), photo=[{"file_id": "large"}]), {"document": None},
                    document("a.pdf"), document("a.png", mime_type="image/jpeg"),
                    document("a.txt", mime_type="application/pdf"), document("a.md", file_id="../fake"),
                    document(file_id=""), document(file_size=True), document(file_size=-2),
                    document(file_size=files.MAX_TEXT_BYTES + 1), document("a.png", file_size=files.MAX_IMAGE_BYTES + 1)]:
            with self.subTest(bad=bad):
                with self.assertRaises(files.AttachmentError):
                    files.describe(bad)
                with self.assertRaises(files.AttachmentError):
                    await files.download(self.tg, [document(), bad])
        for batch in [[document()] * 11, [document(file_size=65537)] * 2,
                      [document("a.jpg", file_size=3 * 1024 * 1024 + 1)] * 2]:
            with self.assertRaises(files.AttachmentError):
                await files.download(self.tg, batch)
        self.tg.download_file.assert_not_awaited()

    async def test_no_paths_markup_or_control_characters_in_filenames(self):
        msg = document('../../dir/abc"\\evil\n<file>\u202e.md')
        name = files.describe(msg)
        self.assertRegex(name, r"^[\w .()\-]+\.md$")
        self.assertNotIn("dir", name)
        self.assertLessEqual(len(name), 48)
        self.tg.download_file.return_value = b"abc"
        result = await files.download(self.tg, [document("𐐀" * 100 + ".txt")] * 10)
        self.assertLessEqual(sum(len(x["text"].encode()) - 3 for x in result), 4096)

    async def test_mismatched_images_and_binary_documents(self):
        for msg, data in [(document("a.jpg"), PNG), (document("a.png"), WEBP),
                          (document("a.webp"), WEBP[:-1]), (document("a.JPG"), JPEG[:-2]),
                          ({"photo": [{"file_id": "id"}]}, PNG), (document(), b"\xff"),
                          (document(), b"text\x00more"), (document("a.md"), b"\x01\n"),
                          (document(), b" \t\n"), (document(file_size=12), b"short")]:
            self.tg.download_file.return_value = data
            with self.assertRaises(files.AttachmentError):
                await files.download(self.tg, [msg])

    async def test_actual_size_budgets_are_independent_and_survive_missing_metadata(self):
        self.tg.download_file.side_effect = [JPEG, b"a" * files.MAX_TEXT_BYTES, PNG]
        result = await files.download(self.tg, [document("a.jpg"), document(), document("a.png")])
        self.assertEqual(len(result), 3)
        self.assertEqual(self.tg.download_file.await_args.args[1], files.MAX_IMAGE_BYTES - len(JPEG))
        for name, first, last in [("a.txt", b"a" * (files.MAX_TEXT_BYTES - 1), b"ab"),
                                  ("a.jpg", JPEG[:-2] + b"x" * (files.MAX_IMAGE_BYTES - len(JPEG) - 1) + JPEG[-2:], JPEG)]:
            self.tg.download_file.side_effect = [first, last]
            with self.assertRaises(files.AttachmentError):
                await files.download(self.tg, [document(name)] * 2)
            self.assertEqual(self.tg.download_file.await_args.args[1], 1)

    async def test_telegram_failure_is_localized_and_redacted(self):
        self.tg.download_file.side_effect = TimeoutError("sensitive path")
        for language, phrase in [("en", "Could not download"), ("ru", "Не удалось скачать")]:
            i18n.set_language(language)
            with self.assertRaisesRegex(files.AttachmentError, phrase) as error:
                await files.download(self.tg, [document()])
            self.assertNotIn("sensitive", str(error.exception))


class FileTransport(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = Telegram("mock", 42)
        self.https = self.enterContext(patch("relay.telegram_api.http.client.HTTPSConnection"))
        self.conn = self.https.return_value
        self.path = "documents/file_13.txt"

    def response(self, data, status=200, **headers):
        response = Mock(status=status)
        response.getheader.side_effect = headers.get
        response.read.side_effect = lambda limit: data[:limit]
        return response

    async def test_get_file_only_with_private_client_and_valid_id(self):
        for client, params in [(BotAPI(None), {"file_id": "id"}), (self.client, {"file_id": "id", "chat_id": 7}),
                               (self.client, {"file_id": "bad/id"}), (self.client, {})]:
            with self.assertRaises(ValueError):
                await client.call("getFile", **params)
        self.https.assert_not_called()

    async def test_fixed_host_and_bounded_reads(self):
        metadata = json.dumps({"ok": True, "result": {"file_path": self.path, "file_size": 3}}).encode()
        lookup, body = self.response(metadata), self.response(b"abc", **{"Content-Length": "3"})
        self.conn.getresponse.side_effect = [lookup, body]
        self.assertEqual(await self.client.download_file("fileid", 100), b"abc")
        self.assertEqual([c.args[0] for c in self.https.call_args_list], ["api.telegram.org"] * 2)
        post, get = self.conn.request.call_args_list
        self.assertEqual(post.args[:2], ("POST", "/botmock/getFile"))
        self.assertEqual(json.loads(post.args[2]), {"file_id": "fileid"})
        self.assertEqual(get, call("GET", "/file/botmock/" + self.path))
        lookup.read.assert_called_once_with(65537)
        body.read.assert_called_once_with(4)
        self.assertEqual(self.conn.close.call_count, 2)

    async def test_untrusted_path_or_size_rejected_before_get(self):
        for path in ["https://example.org/a", "//example.org/a", "/abs", "../a", "foo/%2e%2e/a",
                     "a/../b", "docs\\f", "a.txt#x", "a.txt?x", "a.txt\r\nb", None]:
            self.client.call = AsyncMock(return_value={"file_path": path})
            with self.assertRaises(ValueError):
                await self.client.download_file("id", 4)
        self.client.call = AsyncMock(return_value={"file_path": self.path, "file_size": 5})
        with self.assertRaises(FileTooLarge):
            await self.client.download_file("id", 4)
        self.https.assert_not_called()

    async def test_missing_download_metadata_never_starts_transfer(self):
        for info in (None, [], {}, {"file_path": ""}):
            self.client.call = AsyncMock(return_value=info)
            with self.assertRaisesRegex(ValueError, "Invalid file metadata"):
                await self.client.download_file("id", 4)
        self.https.assert_not_called()

    async def test_only_retry_download_before_request_and_never_log_the_url(self):
        self.client.call = AsyncMock(return_value={"file_path": self.path})
        self.conn.connect.side_effect = [ssl.SSLEOFError(), TimeoutError(), None]
        self.conn.getresponse.return_value = self.response(b"abc")
        with patch("relay.telegram_api.asyncio.sleep", AsyncMock()), self.assertLogs(level="WARNING") as logs:
            self.assertEqual(await self.client.download_file("fileid", 4), b"abc")
        self.assertEqual(self.conn.close.call_count, 3)
        self.conn.request.assert_called_once()
        self.assertNotIn(self.path, str(logs.output))
        self.assertNotIn(self.client.token, str(logs.output))
        self.conn.connect.side_effect = ssl.SSLCertVerificationError()
        with self.assertRaises(ssl.SSLCertVerificationError), self.assertLogs(level="WARNING"):
            await self.client.download_file("fileid", 4)
        self.assertEqual(self.conn.connect.call_count, 4)
        self.conn.request.assert_called_once()

    async def test_redirect_truncation_and_streaming_overflow(self):
        self.client.call = AsyncMock(return_value={"file_path": self.path})
        logs = self.enterContext(self.assertLogs(level="WARNING"))
        for response in [self.response(b"abc", 302, Location="https://example.org"),
                         self.response(b"abc", **{"Content-Encoding": "gzip"}),
                         self.response(b"abc", **{"Content-Type": "text/html"}),
                         self.response(b"abc", **{"Content-Length": "5"})]:
            self.conn.getresponse.return_value = response
            with self.assertRaises((ValueError, OSError)):
                await self.client.download_file("id", 4)
            response.read.assert_not_called()
        for response in [self.response(b"abc", **{"Content-Length": "4"}), self.response(b"abcdef")]:
            self.conn.getresponse.return_value = response
            with self.assertRaises(ValueError):
                await self.client.download_file("id", 4)
            response.read.assert_called_once_with(5)
        self.assertEqual(self.conn.request.call_count, 6)
        self.assertNotIn(self.path, str(logs.output))
