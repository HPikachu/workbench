from pathlib import Path

import yt_dlp


class XDownloader:
    """Download videos from X post URLs using Firefox cookies."""

    def __init__(self, output_dir: str, *, browser: str = "firefox"):
        self.output_dir = Path(output_dir).expanduser()
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.browser = browser

    def download(self, url: str) -> None:
        options = {
            "outtmpl": str(self.output_dir / "%(title)s [%(id)s].%(ext)s"),
            "format": "bestvideo[height<=1080]+bestaudio/best[height<=1080]",
            "merge_output_format": "mp4",
            "noplaylist": True,
            "cookiesfrombrowser": (self.browser,),
        }

        with yt_dlp.YoutubeDL(options) as downloader:
            downloader.download([url])
