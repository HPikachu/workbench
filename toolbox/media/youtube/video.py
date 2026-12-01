"""YouTube downloader with independent video/subtitle stages.

The public YoutubeDownloader API remains compatible with the previous version:

    downloader.download(url, subtitle_languages=None,
                        download_subtitles=True, verbose=False,
                        hard_subtitles=False)

Video download failures are raised to the caller. Subtitle failures are recorded
in the returned result and do not invalidate an already downloaded video.
"""

from __future__ import annotations

import random
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

import yt_dlp
from yt_dlp.postprocessor import PostProcessor
from yt_dlp.postprocessor.ffmpeg import FFmpegPostProcessor
from yt_dlp.utils import DownloadError, ExtractorError, PostProcessingError

from .subtitles import build_bilingual_ass


def _is_chinese(language: str) -> bool:
    return language.lower().split("-")[0] == "zh"


def _contains_http_429(error: BaseException) -> bool:
    """Check the exception chain/text because yt-dlp wraps HTTP errors."""
    current: Optional[BaseException] = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if "429" in str(current) and (
            "HTTP Error" in str(current) or "Too Many Requests" in str(current)
        ):
            return True
        current = current.__cause__ or current.__context__
    return "HTTP Error 429" in str(error) or "Too Many Requests" in str(error)


class _BilingualSubtitlesPP(PostProcessor):
    """Select an original-language track and a Chinese track for hard subs."""

    def __init__(self, downloader: Any, languages: Optional[Sequence[str]] = None):
        super().__init__(downloader)
        self.languages = list(languages or [])

    def run(self, info: dict[str, Any]):
        manual = info.get("subtitles") or {}
        automatic = info.get("automatic_captions") or {}
        # Prefer creator-provided subtitles when the same language exists in both.
        available = {**automatic, **manual}
        available = {
            key: formats
            for key, formats in available.items()
            if formats and key != "live_chat"
        }

        original = None
        for pattern in self.languages:
            original = next(
                (
                    key
                    for key in available
                    if not _is_chinese(key)
                    and (
                        re.fullmatch(pattern, key)
                        or re.fullmatch(pattern, key.removesuffix("-orig"))
                    )
                ),
                None,
            )
            if original:
                break

        if not original:
            originals = [
                key for key in available
                if key.endswith("-orig") and not _is_chinese(key)
            ]
            video_language = (info.get("language") or "").split("-")[0]
            if len(originals) == 1:
                original = originals[0]
            elif video_language and not _is_chinese(video_language):
                original = next(
                    (key for key in originals if key.split("-")[0] == video_language),
                    None,
                )
                original = original or next(
                    (
                        key for key in available
                        if key == video_language or key == info.get("language")
                    ),
                    None,
                )

            if not original and not originals and not video_language:
                manual_candidates = [
                    key for key in manual
                    if key in available and not _is_chinese(key)
                ]
                if len({key.split("-")[0] for key in manual_candidates}) == 1:
                    original = manual_candidates[0]

            if original and original.endswith("-orig") and original[:-5] in manual:
                original = original[:-5]

        chinese = None
        for pattern in self.languages:
            chinese = next(
                (
                    key for key in available
                    if _is_chinese(key) and re.fullmatch(pattern, key)
                ),
                None,
            )
            if chinese:
                break

        chinese = chinese or next(
            (
                key for key in ("zh-Hans", "zh-CN", "zh", "zh-Hant", "zh-TW")
                if key in available
            ),
            None,
        )
        chinese = chinese or next(
            (key for key in available if _is_chinese(key)),
            None,
        )
        if not chinese:
            raise ExtractorError(
                "缺少中文字幕，无法生成双语硬字幕。", expected=True
            )

        selected: dict[str, dict[str, Any]] = {}
        for key in (key for key in (original, chinese) if key):
            formats = available[key]
            # Prefer VTT, then let yt-dlp use another supported subtitle format.
            track = next(
                (item for item in reversed(formats) if item.get("ext") == "vtt"),
                None,
            )
            track = track or next(
                (item for item in reversed(formats) if item.get("url")),
                None,
            )
            if not track:
                raise ExtractorError(
                    f"{key} 没有可用的字幕格式。", expected=True
                )
            selected[key] = dict(track)

        info["requested_subtitles"] = selected
        self.to_screen(
            f"Selected subtitles: {' + '.join(selected)}"
        )
        return [], info


def _subtitle_filter_path(path: Path) -> str:
    """Escape a path for FFmpeg's subtitles filter argument."""
    value = re.sub(r"([\\':])", r"\\\1", str(path.resolve()))
    return re.sub(r"([\\'\[\],;])", r"\\\1", value)


class _FFmpegHardSubtitlesPP(FFmpegPostProcessor):
    def check_available(self) -> None:
        self.check_version()
        result = subprocess.run(
            [self.executable, "-hide_banner", "-filters"],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode or not re.search(
            r"^\s*\S+\s+subtitles\s", result.stdout, re.MULTILINE
        ):
            raise PostProcessingError(
                "硬字幕模式需要支持 libass subtitles 滤镜的 FFmpeg。"
                "macOS 可安装 ffmpeg-full，并通过 ffmpeg_location 指定其路径。"
            )

    def run(self, info: dict[str, Any]):
        subtitles = info.get("requested_subtitles") or {}
        if not subtitles:
            raise PostProcessingError("没有匹配的字幕，无法生成硬字幕视频。")

        original = next(
            (key for key in subtitles if not _is_chinese(key)), None
        )
        chinese = next(
            (key for key in subtitles if _is_chinese(key)), None
        )
        if not chinese:
            raise PostProcessingError("硬字幕需要中文字幕。")

        paths = [
            Path(subtitles[key].get("filepath") or "")
            for key in (original, chinese)
            if key
        ]
        if any(not path.is_file() for path in paths):
            raise PostProcessingError(
                "字幕文件不存在，无法生成双语硬字幕视频。"
            )

        source = Path(info["filepath"])
        if not source.is_file():
            raise PostProcessingError(f"待处理的视频文件不存在：{source}")
        destination = source.with_suffix(".mp4")
        self.to_screen(
            f'Burning {" + ".join(key for key in (original, chinese) if key)} '
            f'subtitles into "{destination}"'
        )

        try:
            with tempfile.TemporaryDirectory(
                prefix=".youtube-hard-", dir=source.parent
            ) as temp_dir:
                temp_dir = Path(temp_dir)
                temp_subtitle = temp_dir / "bilingual.ass"
                try:
                    texts = [
                        path.read_text(encoding="utf-8-sig") for path in paths
                    ]
                    content = build_bilingual_ass(
                        texts[0] if original else None, texts[-1]
                    )
                except (ValueError, UnicodeError) as error:
                    raise PostProcessingError(
                        f"双语字幕生成失败：{error}"
                    ) from error

                temp_subtitle.write_text(content, encoding="utf-8")
                subtitle_filter = (
                    f"subtitles=filename={_subtitle_filter_path(temp_subtitle)}"
                )

                # Help FFmpeg/fontconfig find a CJK font on macOS.
                cjk_font = Path(
                    "/System/Library/Fonts/Supplemental/Arial Unicode.ttf"
                )
                if cjk_font.is_file():
                    fonts_dir = temp_dir / "fonts"
                    fonts_dir.mkdir()
                    shutil.copyfile(cjk_font, fonts_dir / "ArialUnicode.ttf")
                    subtitle_filter += (
                        f":fontsdir={_subtitle_filter_path(fonts_dir)}"
                    )

                encoded = temp_dir / "encoded.mp4"
                self.run_ffmpeg(
                    str(source),
                    str(encoded),
                    [
                        "-map", "0:v:0",
                        "-map", "0:a?",
                        "-sn",
                        "-vf", subtitle_filter,
                        "-c:v", "libx264",
                        "-crf", "20",
                        "-preset", "medium",
                        "-pix_fmt", "yuv420p",
                        "-c:a", "aac",
                        "-b:a", "192k",
                    ],
                )

                ass_destination = destination.with_suffix(".bilingual.ass")
                ass_backup = temp_dir / "previous.ass"
                if ass_destination.is_file():
                    shutil.copyfile(ass_destination, ass_backup)
                temp_subtitle.replace(ass_destination)
                try:
                    encoded.replace(destination)
                except OSError:
                    if ass_backup.is_file():
                        ass_backup.replace(ass_destination)
                    else:
                        ass_destination.unlink(missing_ok=True)
                    raise
        except OSError as error:
            raise PostProcessingError(
                f"硬字幕视频处理失败：{error}"
            ) from error

        info["filepath"] = str(destination)
        info["ext"] = "mp4"
        if source != destination:
            source.unlink(missing_ok=True)
        return [], info


class YoutubeDownloader:
    """Download YouTube videos first, then fetch subtitles in a separate pass."""

    def __init__(
        self,
        output_dir: str,
        browser: Optional[str] = None,
        progress_callback: Optional[Callable[[dict], None]] = None,
        *,
        ffmpeg_location: Optional[str] = None,
        subtitle_retries: int = 2,
        subtitle_retry_base_seconds: int = 30,
    ):
        self.output_dir = Path(output_dir)
        self.browser = browser
        self.progress_callback = progress_callback
        self.ffmpeg_location = ffmpeg_location
        self.subtitle_retries = max(0, subtitle_retries)
        self.subtitle_retry_base_seconds = max(1, subtitle_retry_base_seconds)
        self.output_dir.mkdir(parents=True, exist_ok=True)

    def _build_base_options(self) -> dict[str, Any]:
        options: dict[str, Any] = {
            "outtmpl": str(self.output_dir / "%(title)s.%(ext)s"),
            "noplaylist": True,
            "quiet": False,
            "no_warnings": False,
            "concurrent_fragment_downloads": 1,
            # These control extractor/subtitle request pacing, not just fragments.
            "sleep_interval_requests": 1,
            "sleep_interval_subtitles": 5,
            "sleep_interval": 5,
            "max_sleep_interval": 10,
            "retries": 3,
            "extractor_retries": 3,
            "fragment_retries": 3,
        }
        if self.browser:
            options["cookiesfrombrowser"] = (self.browser,)
        if self.progress_callback:
            options["progress_hooks"] = [self.progress_callback]
        if self.ffmpeg_location:
            options["ffmpeg_location"] = self.ffmpeg_location
        # Do not pin player_client to web_embedded/default. Let yt-dlp choose
        # supported clients for the installed version and current YouTube behavior.
        return options

    @staticmethod
    def _video_path(info: dict[str, Any], ydl: yt_dlp.YoutubeDL) -> Path:
        path = info.get("filepath")
        if not path:
            downloads = info.get("requested_downloads") or []
            if downloads:
                path = downloads[-1].get("filepath")
        if not path:
            path = ydl.prepare_filename(info)
        return Path(path)

    @staticmethod
    def _subtitle_languages(
        subtitle_languages: Optional[list[str]],
    ) -> list[str]:
        return subtitle_languages or [r"zh-(?:Hans|CN)"]

    def _download_video(
        self,
        url: str,
        video_ydl: yt_dlp.YoutubeDL,
    ) -> tuple[dict[str, Any], Path]:
        info = video_ydl.extract_info(url, download=True)
        if not info:
            raise DownloadError(f"无法提取或下载视频：{url}")
        path = self._video_path(info, video_ydl)
        if not path.is_file():
            raise DownloadError(
                f"yt-dlp 已完成视频下载，但找不到输出文件：{path}"
            )
        return info, path

    def _download_subtitles_with_retry(
        self,
        url: str,
        subtitle_ydl: yt_dlp.YoutubeDL,
        hard_subtitles: bool,
        video_path: Path,
    ) -> tuple[bool, Optional[str], Optional[dict[str, Any]]]:
        last_error: Optional[BaseException] = None
        attempts = self.subtitle_retries + 1

        for attempt in range(attempts):
            try:
                info = subtitle_ydl.extract_info(url, download=True)
                if not info:
                    raise DownloadError(f"无法提取字幕信息：{url}")

                if hard_subtitles:
                    info["filepath"] = str(video_path)
                    processor = _FFmpegHardSubtitlesPP(subtitle_ydl)
                    processor.check_available()
                    processor.run(info)

                return True, None, info
            except Exception as error:  # subtitle errors must not discard video
                last_error = error
                if not _contains_http_429(error) or attempt >= attempts - 1:
                    break

                delay = self.subtitle_retry_base_seconds * (2 ** attempt)
                delay += random.uniform(0, min(10, delay * 0.2))
                print(
                    f"字幕请求触发 HTTP 429，{delay:.1f} 秒后重试 "
                    f"({attempt + 1}/{self.subtitle_retries})"
                )
                time.sleep(delay)

        message = str(last_error) if last_error else "未知字幕下载错误"
        return False, message, None

    def download(
        self,
        url: str,
        subtitle_languages: Optional[list[str]] = None,
        download_subtitles: bool = True,
        verbose: bool = False,
        *,
        hard_subtitles: bool = False,
    ) -> dict[str, Any]:
        results = self.batch_download(
            [url],
            subtitle_languages,
            download_subtitles,
            verbose,
            hard_subtitles=hard_subtitles,
        )
        return results[0] if results else {}

    def batch_download(
        self,
        urls: list[str],
        subtitle_languages: Optional[list[str]] = None,
        download_subtitles: bool = True,
        verbose: bool = False,
        *,
        hard_subtitles: bool = False,
    ) -> list[dict[str, Any]]:
        """Download videos, then subtitles; subtitle failures leave videos intact.

        Each result contains video_path, subtitle_status, subtitle_error and
        final_path. Video-stage failures still raise, matching the old behavior.
        """
        if hard_subtitles and not download_subtitles:
            raise ValueError(
                "hard_subtitles=True 时必须启用 download_subtitles。"
            )

        if not urls:
            return []

        language_patterns = self._subtitle_languages(subtitle_languages)

        video_options = self._build_base_options()
        video_options.update({
            "format": "bestvideo[height<=1080]+bestaudio/best[height<=1080]",
            "merge_output_format": "mp4",
            "verbose": verbose,
            # Intentionally do not request subtitles in the video pass.
            "writesubtitles": False,
            "writeautomaticsub": False,
        })

        results: list[dict[str, Any]] = []

        # Stage 1: download all videos without touching subtitle endpoints.
        # A single YoutubeDL instance reuses its cookies/session for this batch.
        with yt_dlp.YoutubeDL(video_options) as video_ydl:
            for url in urls:
                self._ydl_message(video_ydl, f"[video] Downloading: {url}")
                video_info, video_path = self._download_video(url, video_ydl)
                results.append({
                    "url": url,
                    "video_id": video_info.get("id"),
                    "title": video_info.get("title"),
                    "video_path": str(video_path),
                    "final_path": str(video_path),
                    "subtitle_status": "not_requested",
                    "subtitle_error": None,
                })

        if not download_subtitles:
            return results

        # Stage 2: fetch subtitles in a separate YoutubeDL session. This keeps
        # subtitle 429s from failing the already completed video downloads.
        subtitle_options = self._build_base_options()
        subtitle_options.update({
            "skip_download": True,
            "writesubtitles": True,
            "writeautomaticsub": True,
            "subtitleslangs": language_patterns,
            "subtitlesformat": "vtt/best",
            "verbose": verbose,
        })

        with yt_dlp.YoutubeDL(subtitle_options) as subtitle_ydl:
            if hard_subtitles:
                subtitle_ydl.add_post_processor(
                    _BilingualSubtitlesPP(subtitle_ydl, language_patterns),
                    when="pre_process",
                )
                hard_subtitle_processor = _FFmpegHardSubtitlesPP(subtitle_ydl)
                hard_subtitle_processor.check_available()
            else:
                hard_subtitle_processor = None

            for result in results:
                self._ydl_message(
                    subtitle_ydl,
                    f"[subtitles] Downloading: {result['url']}",
                )
                video_path = Path(result["video_path"])
                ok, error, subtitle_info = self._download_subtitles_with_retry(
                    url=result["url"],
                    subtitle_ydl=subtitle_ydl,
                    hard_subtitles=hard_subtitles,
                    video_path=video_path,
                )
                if ok:
                    result["subtitle_status"] = "success"
                    if hard_subtitles:
                        final_path = video_path.with_suffix(".mp4")
                        result["video_path"] = str(final_path)
                        result["final_path"] = str(final_path)
                    if subtitle_info:
                        result["subtitle_languages"] = list(
                            (subtitle_info.get("requested_subtitles") or {}).keys()
                        )
                else:
                    result["subtitle_status"] = "failed"
                    result["subtitle_error"] = error
                    print(
                        f"字幕下载失败，保留已下载视频：{video_path}\n"
                        f"原因：{error}"
                    )

        return results

    @staticmethod
    def _ydl_message(ydl: yt_dlp.YoutubeDL, message: str) -> None:
        ydl.to_screen(message)
