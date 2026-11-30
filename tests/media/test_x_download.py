import tempfile
import unittest
from pathlib import Path
from unittest import mock

from toolbox.media import XDownloader


class XDownloaderTests(unittest.TestCase):
    def test_downloads_post_url_with_firefox_cookies(self):
        url = "https://x.com/user/status/2126968836037775420"
        with tempfile.TemporaryDirectory() as temp_dir:
            with mock.patch("toolbox.media.x.video.yt_dlp.YoutubeDL") as youtube_dl:
                XDownloader(temp_dir).download(url)

        options = youtube_dl.call_args.args[0]
        self.assertEqual(options["cookiesfrombrowser"], ("firefox",))
        self.assertEqual(options["format"], "bestvideo+bestaudio/best")
        self.assertEqual(options["merge_output_format"], "mp4")
        self.assertTrue(options["noplaylist"])
        youtube_dl.return_value.__enter__.return_value.download.assert_called_once_with([url])

    def test_browser_can_be_overridden(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with mock.patch("toolbox.media.x.video.yt_dlp.YoutubeDL") as youtube_dl:
                XDownloader(temp_dir, browser="chrome").download("https://x.com/user/status/1")

        self.assertEqual(youtube_dl.call_args.args[0]["cookiesfrombrowser"], ("chrome",))

    def test_creates_output_directory(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            output_dir = Path(temp_dir) / "downloads"
            with mock.patch("toolbox.media.x.video.yt_dlp.YoutubeDL"):
                XDownloader(str(output_dir))

        self.assertTrue(output_dir.is_dir())
