from __future__ import annotations

import http.cookiejar
import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse, urlunparse

import requests
from requests.adapters import HTTPAdapter
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError

from . import covers, douyin
from .paths import author_output_root
from services.cancellation import DownloadCancelled, raise_if_cancelled


LogFn = Callable[[str], None]

_BILIBILI_URL_RE = re.compile(
    r"https?://(?:www\.|m\.)?bilibili\.com/video/(?:BV[A-Za-z0-9]+|av\d+)[^\s<>\"']*"
    r"|https?://(?:www\.|m\.)?bilibili\.com/bangumi/play/(?:ep\d+|ss\d+)[^\s<>\"']*"
    r"|https?://b23\.tv/[A-Za-z0-9]+[^\s<>\"']*",
    re.IGNORECASE,
)
_TRAILING_PUNCTUATION = ").,;!?]}>'\"，。；！？）】》」』"
_RANGE_CHUNK_SIZE = 4 * 1024 * 1024
_RANGE_RETRIES = 3
_MAX_RANGE_WORKERS = 8
BILIBILI_LOGIN_URL = "https://passport.bilibili.com/login"
BILIBILI_HOME_URL = "https://www.bilibili.com/"
FORMAT_SELECTOR = "bestvideo+bestaudio/best"
FORMAT_SORT = ("res", "fps", "br")
_THREAD_LOCAL = threading.local()


class BilibiliDownloadError(RuntimeError):
    """Raised when a Bilibili video cannot be parsed, downloaded, or verified."""


class _ParallelDownloadUnavailable(RuntimeError):
    """Raised when a Bilibili stream should fall back to sequential Range download."""


def extract_url(text: str) -> str:
    urls = extract_urls(text)
    if not urls:
        raise BilibiliDownloadError("没有识别到 Bilibili 视频或番剧链接，请粘贴完整分享文本或链接。")
    return urls[0]


def extract_urls(text: str) -> list[str]:
    urls: list[str] = []
    seen: set[str] = set()
    for match in _BILIBILI_URL_RE.finditer(text):
        url = re.split(r"[，。；！？）】》」』]", match.group(0), maxsplit=1)[0]
        url = url.rstrip(_TRAILING_PUNCTUATION)
        key = _url_key(url)
        if key and key not in seen:
            seen.add(key)
            urls.append(url)
    return urls


def _url_key(url: str) -> str:
    parsed = urlparse(url)
    host = parsed.netloc.lower().removeprefix("www.").removeprefix("m.")
    path = parsed.path.rstrip("/")
    return f"{host}{path}".lower()


def normalize_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.netloc.lower() == "m.bilibili.com" and parsed.path.lower().startswith("/bangumi/"):
        return urlunparse(parsed._replace(netloc="www.bilibili.com"))
    return url


def _is_bangumi_season_url(url: str) -> bool:
    return bool(re.search(r"/bangumi/play/ss\d+", urlparse(url).path, re.IGNORECASE))


def download_video(
    url: str,
    output_root: Path,
    log: LogFn | None = None,
    max_workers: int = 4,
    cookie_header: str = "",
    download_cover: bool = False,
    organize_by_author: bool = False,
) -> dict:
    logger = log or (lambda _message: None)
    raise_if_cancelled()
    url = normalize_url(extract_url(url))
    ffmpeg = find_executable("ffmpeg")
    ffprobe = find_executable("ffprobe")
    if not ffmpeg or not ffprobe:
        raise BilibiliDownloadError(
            "Bilibili 最高质量视频需要 FFmpeg 合并并验证音视频。"
            "请安装 ffmpeg 和 ffprobe，或使用已捆绑这两个工具的正式版。"
        )

    output_root = Path(output_root)
    output_root.mkdir(parents=True, exist_ok=True)
    if _is_bangumi_season_url(url):
        logger("检测到 Bilibili 番剧季链接，当前默认解析第 1 集；如需指定单集，请复制该集的 ep 链接。")
    logger("正在解析 Bilibili 视频和可用清晰度...")

    try:
        with tempfile.TemporaryDirectory(prefix=".bilibili-", dir=output_root) as temp_name:
            temp_dir = Path(temp_name)
            options = {
                "format": FORMAT_SELECTOR,
                "format_sort": list(FORMAT_SORT),
                "noplaylist": True,
                "socket_timeout": 30,
                "retries": 3,
                "logger": _YtDlpLogger(logger),
                "quiet": True,
                "no_warnings": False,
            }
            if _is_bangumi_season_url(url):
                options["playlist_items"] = "1"
            with YoutubeDL(options) as ydl:
                load_bilibili_cookies(ydl, cookie_header)
                info = ydl.extract_info(url, download=False)
                info = _unwrap_info(info)
                attach_backup_urls(info, ydl, logger, cookie_header=cookie_header)
            media_path = download_selected_media(info, temp_dir, ffmpeg, logger, max_workers=max_workers)
            probe = probe_media(media_path, ffprobe)
            if not probe["has_video"] or not probe["has_audio"]:
                missing = "视频" if not probe["has_video"] else "音频"
                raise BilibiliDownloadError(f"下载结果缺少{missing}流，未将其保存为完成品。")

            author = _info_author(info)
            item_root = author_output_root(output_root, author, organize_by_author)
            target = unique_path(item_root / media_path.name)
            shutil.move(str(media_path), str(target))
            report = build_report(info, target, probe)
            report["authenticated"] = bool(cookie_header)
            if download_cover:
                try:
                    report["cover"] = download_cover_from_info(info, item_root, logger)
                except covers.CoverDownloadError as exc:
                    report["cover_error"] = str(exc)
                    logger(f"Bilibili 封面获取失败：{exc}")
            logger(
                f"Bilibili 下载完成：{report['resolution']}，"
                f"视频 {report['video_codec']}，音频 {report['audio_codec']}"
            )
            logger(str(target))
            return report
    except BilibiliDownloadError:
        raise
    except DownloadError as exc:
        raise BilibiliDownloadError(_friendly_download_error(exc)) from exc
    except (OSError, requests.RequestException, subprocess.SubprocessError, ValueError) as exc:
        raise BilibiliDownloadError(f"Bilibili 视频处理失败：{exc}") from exc


def download_cover_only(
    url: str,
    output_root: Path,
    log: LogFn | None = None,
    cookie_header: str = "",
    organize_by_author: bool = False,
) -> dict:
    logger = log or (lambda _message: None)
    url = normalize_url(extract_url(url))
    output_root = Path(output_root)
    output_root.mkdir(parents=True, exist_ok=True)
    options = {
        "noplaylist": True,
        "skip_download": True,
        "socket_timeout": 30,
        "retries": 3,
        "logger": _YtDlpLogger(logger),
        "quiet": True,
        "no_warnings": False,
    }
    if _is_bangumi_season_url(url):
        options["playlist_items"] = "1"
        logger("检测到 Bilibili 番剧季链接，当前默认解析第 1 集；如需指定单集，请复制该集的 ep 链接。")
    logger("正在解析 Bilibili 作品封面，不下载视频媒体...")
    try:
        with YoutubeDL(options) as ydl:
            load_bilibili_cookies(ydl, cookie_header)
            info = _unwrap_info(ydl.extract_info(url, download=False))
        author = _info_author(info)
        item_root = author_output_root(output_root, author, organize_by_author)
        cover = download_cover_from_info(info, item_root, logger)
        report = covers.build_cover_only_report(
            "Bilibili",
            _info_content_id(info),
            _info_title(info),
            author,
            str(info.get("webpage_url") or info.get("original_url") or url),
            cover,
        )
        report["authenticated"] = bool(cookie_header)
        logger(f"Bilibili 仅封面任务完成：{cover.get('resolution', '未知分辨率')}")
        return report
    except BilibiliDownloadError:
        raise
    except covers.CoverDownloadError as exc:
        raise BilibiliDownloadError(f"Bilibili 封面获取失败：{exc}") from exc
    except DownloadError as exc:
        raise BilibiliDownloadError(_friendly_download_error(exc)) from exc
    except (OSError, requests.RequestException, ValueError) as exc:
        raise BilibiliDownloadError(f"Bilibili 封面处理失败：{exc}") from exc


def _unwrap_info(info) -> dict:
    if not isinstance(info, dict):
        raise BilibiliDownloadError("Bilibili 返回了无法识别的视频信息。")
    entries = info.get("entries")
    if entries is not None:
        first = next((entry for entry in entries if isinstance(entry, dict)), None)
        if first is None:
            raise BilibiliDownloadError("Bilibili 视频列表为空。")
        return first
    return info


def attach_backup_urls(info: dict, ydl: YoutubeDL, logger: LogFn, cookie_header: str = "") -> None:
    webpage_url = str(info.get("webpage_url") or info.get("original_url") or "")
    bvid_match = re.search(r"/video/(BV[A-Za-z0-9]+)", webpage_url, re.IGNORECASE)
    ep_id = _extract_bangumi_ep_id(info, webpage_url)
    if not webpage_url or (not bvid_match and not ep_id):
        return
    headers = {"User-Agent": "Mozilla/5.0", "Referer": webpage_url}
    if cookie_header:
        headers["Cookie"] = cookie_header
    try:
        dash: dict = {}
        if bvid_match:
            page = requests.get(webpage_url, headers=headers, timeout=(10, 30)).text
            cid = extract_cid(page)
            if not cid:
                return
            extractor = ydl.get_info_extractor("BiliBili")
            extractor.initialize()
            play_info = extractor._download_playinfo(  # noqa: SLF001 - yt-dlp omits Bilibili backup URLs from public formats.
                bvid_match.group(1), cid, headers={"Referer": webpage_url}, query={"try_look": 1}, fatal=False
            )
            if isinstance(play_info, dict) and isinstance(play_info.get("dash"), dict):
                dash = play_info["dash"]
        elif ep_id:
            response = requests.get(
                "https://api.bilibili.com/pgc/player/web/v2/playurl",
                params={"fnval": 12240, "fourk": 1, "ep_id": ep_id},
                headers=headers,
                timeout=(10, 30),
            )
            response.raise_for_status()
            dash = _extract_bangumi_dash(response.json())
        if not dash:
            return
        requested = info.get("requested_formats")
        requested = requested if isinstance(requested, list) else [info]
        stream_items = _dash_stream_items(dash)
        attached = 0
        for selected in requested:
            if not isinstance(selected, dict):
                continue
            format_id = str(selected.get("format_id") or "")
            for item in stream_items:
                urls = stream_item_urls(item)
                if not urls or not format_matches(format_id, selected, item, urls):
                    continue
                selected["_download_urls"] = unique_urls([str(selected.get("url") or ""), *urls])
                attached += max(0, len(selected["_download_urls"]) - 1)
                break
        if attached:
            logger(f"已读取 Bilibili 备用媒体节点：{attached} 个。")
    except Exception as exc:  # noqa: BLE001 - backup enrichment is optional; primary URL remains usable.
        logger(f"Bilibili 备用节点读取失败，将使用主节点：{exc}")


def _extract_bangumi_ep_id(info: dict, webpage_url: str) -> str:
    episode_id = str(info.get("episode_id") or "").strip()
    if episode_id.isdigit():
        return episode_id
    match = re.search(r"/bangumi/play/ep(\d+)", webpage_url, re.IGNORECASE)
    return match.group(1) if match else ""


def _extract_bangumi_dash(payload) -> dict:
    if not isinstance(payload, dict):
        return {}
    node = payload
    for key in ("raw", "data", "result", "video_info"):
        child = node.get(key)
        if isinstance(child, dict):
            node = child
    dash = node.get("dash")
    return dash if isinstance(dash, dict) else {}


def _dash_stream_items(dash: dict) -> list[dict]:
    items: list[dict] = []
    for key in ("video", "audio"):
        entries = dash.get(key)
        if isinstance(entries, list):
            items.extend(item for item in entries if isinstance(item, dict))
    dolby = dash.get("dolby")
    if isinstance(dolby, dict) and isinstance(dolby.get("audio"), list):
        items.extend(item for item in dolby["audio"] if isinstance(item, dict))
    flac = dash.get("flac")
    if isinstance(flac, dict):
        flac_audio = flac.get("audio")
        if isinstance(flac_audio, dict):
            items.append(flac_audio)
        elif isinstance(flac_audio, list):
            items.extend(item for item in flac_audio if isinstance(item, dict))
    return items


def _info_content_id(info: dict) -> str:
    episode_id = str(info.get("episode_id") or "").strip()
    if episode_id.isdigit():
        return f"ep{episode_id}"
    raw_id = str(info.get("id") or "").strip()
    webpage_url = str(info.get("webpage_url") or info.get("original_url") or "")
    if raw_id.isdigit() and re.search(r"/bangumi/play/ep\d+", webpage_url, re.IGNORECASE):
        return f"ep{raw_id}"
    return raw_id


def _info_author(info: dict) -> str:
    return str(
        info.get("uploader")
        or info.get("uploader_id")
        or info.get("series")
        or info.get("season")
        or "未知作者"
    )


def _info_title(info: dict) -> str:
    raw_title = str(info.get("title") or "").strip()
    series = str(info.get("series") or "").strip()
    if series and raw_title and series not in raw_title:
        return f"{series} {raw_title}"
    return raw_title or series or _info_content_id(info) or "未命名视频"


def extract_cid(page_html: str) -> int:
    match = re.search(r"window\.__INITIAL_STATE__\s*=\s*", page_html)
    if not match:
        return 0
    try:
        state = json.JSONDecoder().raw_decode(page_html[match.end() :])[0]
    except (json.JSONDecodeError, TypeError, ValueError):
        return 0
    video_data = state.get("videoData") if isinstance(state, dict) else {}
    return _to_int(video_data.get("cid") if isinstance(video_data, dict) else 0)


def stream_item_urls(item: dict) -> list[str]:
    base = item.get("baseUrl") or item.get("base_url") or item.get("url")
    backups = item.get("backupUrl") or item.get("backup_url") or []
    backups = backups if isinstance(backups, list) else []
    return unique_urls([str(base or ""), *(str(url or "") for url in backups)])


def format_matches(format_id: str, selected: dict, item: dict, urls: list[str]) -> bool:
    if format_id and any(format_id in url for url in urls):
        return True
    if format_id and format_id == str(item.get("id") or ""):
        return True
    selected_codec = str(selected.get("vcodec") or selected.get("acodec") or "").lower()
    item_codec = str(item.get("codecs") or "").lower()
    return bool(selected_codec and item_codec and selected_codec == item_codec)


def download_selected_media(
    info: dict,
    temp_dir: Path,
    ffmpeg: str,
    logger: LogFn,
    max_workers: int = 4,
) -> Path:
    requested = info.get("requested_formats")
    requested = requested if isinstance(requested, list) else []
    video = next(
        (item for item in requested if isinstance(item, dict) and item.get("vcodec") not in (None, "none")),
        None,
    )
    audio = next(
        (
            item
            for item in requested
            if isinstance(item, dict)
            and item.get("acodec") not in (None, "none")
            and item.get("vcodec") in (None, "none")
        ),
        None,
    )
    stem = safe_filename(f"Bilibili_{_info_title(info)}_{_info_content_id(info)}", 180)

    if video and audio:
        logger(f"已选择视频：{format_description(video)}")
        logger(f"已选择音频：{format_description(audio)}")
        video_path = temp_dir / f"video.{safe_extension(video.get('ext'), 'mp4')}"
        audio_path = temp_dir / f"audio.{safe_extension(audio.get('ext'), 'm4a')}"
        download_stream(video, video_path, "视频", logger, max_workers=max_workers)
        download_stream(audio, audio_path, "音频", logger, max_workers=max_workers)
        container = ".mp4" if video_path.suffix.lower() == ".mp4" and audio_path.suffix.lower() in {".m4a", ".mp4"} else ".mkv"
        output = temp_dir / f"{stem}{container}"
        merge_streams(video_path, audio_path, output, ffmpeg)
        return output

    combined = info
    if combined.get("vcodec") in (None, "none") or combined.get("acodec") in (None, "none"):
        raise BilibiliDownloadError("没有找到可同时组成视频和音频的最高质量格式。")
    logger(f"已选择单文件格式：{format_description(combined)}")
    output = temp_dir / f"{stem}.{safe_extension(combined.get('ext'), 'mp4')}"
    download_stream(combined, output, "媒体", logger, max_workers=max_workers)
    return output


def download_stream(
    format_info: dict,
    target: Path,
    label: str,
    logger: LogFn,
    max_workers: int = 4,
) -> None:
    url = str(format_info.get("url") or "")
    if not url.startswith(("http://", "https://")):
        raise BilibiliDownloadError(f"{label}流没有可下载的 HTTP 地址。")
    urls = unique_urls([url, *(format_info.get("_download_urls") or [])])
    headers = media_request_headers(format_info)
    urls, probed_total = choose_working_urls(urls, headers, label, logger)
    total = probed_total or _to_int(format_info.get("filesize"))
    workers = max(1, min(_to_int(max_workers) or 1, _MAX_RANGE_WORKERS))

    if workers > 1 and total > 0:
        try:
            download_parallel_stream(
                urls,
                headers,
                target,
                label,
                total,
                logger,
                max_workers=workers,
            )
            return
        except _ParallelDownloadUnavailable as exc:
            logger(f"{label}流并行下载不可用，自动切换到稳定模式：{exc}")

    download_stream_sequential(urls, headers, target, label, total, logger)


def download_parallel_stream(
    urls: list[str],
    headers: dict[str, str],
    target: Path,
    label: str,
    total: int,
    logger: LogFn,
    max_workers: int = 4,
) -> None:
    if not urls or total <= 0:
        raise _ParallelDownloadUnavailable(f"{label}流缺少可验证的地址或精确大小。")
    workers = max(1, min(_to_int(max_workers) or 1, _MAX_RANGE_WORKERS))
    if workers <= 1:
        raise _ParallelDownloadUnavailable(f"{label}流当前只允许单连接。")

    ranges = build_ranges(total, _RANGE_CHUNK_SIZE)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.unlink(missing_ok=True)
    with target.open("wb") as output:
        output.truncate(total)

    logger(f"开始并行下载{label}流：{workers} 路连接，4 MiB 分段。")
    started = time.monotonic()
    completed = 0
    last_percent = -10
    executor = ThreadPoolExecutor(max_workers=workers)
    futures = {
        executor.submit(
            _download_range_chunk,
            urls,
            headers,
            start,
            end,
            total,
        ): (start, end)
        for start, end in ranges
    }
    try:
        with target.open("r+b") as output:
            for future in as_completed(futures):
                raise_if_cancelled()
                start, data = future.result()
                output.seek(start)
                output.write(data)
                completed += len(data)
                percent = min(100, int(completed / total * 100))
                if percent >= last_percent + 10 or completed >= total:
                    last_percent = percent
                    elapsed = max(time.monotonic() - started, 0.001)
                    speed = completed / 1024 / 1024 / elapsed
                    logger(f"{label}流下载进度：{percent}%（{speed:.2f} MiB/s）")
    except DownloadCancelled:
        for future in futures:
            future.cancel()
        target.unlink(missing_ok=True)
        raise
    except Exception as exc:
        for future in futures:
            future.cancel()
        target.unlink(missing_ok=True)
        if isinstance(exc, _ParallelDownloadUnavailable):
            raise
        raise _ParallelDownloadUnavailable(f"{label}流并行分段失败：{exc}") from exc
    finally:
        executor.shutdown(wait=True, cancel_futures=True)

    actual = target.stat().st_size if target.is_file() else 0
    if completed != total or actual != total:
        target.unlink(missing_ok=True)
        raise _ParallelDownloadUnavailable(
            f"{label}流大小校验失败：预期 {total}，实际写入 {completed}，文件 {actual}。"
        )
    elapsed = max(time.monotonic() - started, 0.001)
    logger(
        f"{label}流下载完成：{total / 1024 / 1024:.1f} MiB，"
        f"平均 {total / 1024 / 1024 / elapsed:.2f} MiB/s。"
    )


def _download_range_chunk(
    urls: list[str],
    headers: dict[str, str],
    start: int,
    end: int,
    total: int,
) -> tuple[int, bytes]:
    expected = end - start + 1
    last_error: Exception | None = None
    attempts = max(_RANGE_RETRIES + 1, len(urls))
    for attempt in range(attempts):
        raise_if_cancelled()
        url = urls[attempt % len(urls)]
        request_headers = dict(headers)
        request_headers["Range"] = f"bytes={start}-{end}"
        try:
            session = _thread_http_session()
            with session.get(url, headers=request_headers, stream=True, timeout=(10, 30)) as response:
                if response.status_code != 206:
                    raise requests.HTTPError(f"HTTP {response.status_code}", response=response)
                range_start, range_end, range_total = parse_content_range(
                    response.headers.get("Content-Range", "")
                )
                if range_start != start or range_end != end:
                    raise requests.ConnectionError(
                        f"Content-Range 不匹配：预期 {start}-{end}，"
                        f"实际 {range_start}-{range_end}"
                    )
                if range_total not in (0, total):
                    raise requests.ConnectionError(
                        f"媒体总大小不一致：预期 {total}，实际 {range_total}"
                    )
                chunks: list[bytes] = []
                for chunk in response.iter_content(256 * 1024):
                    raise_if_cancelled()
                    if chunk:
                        chunks.append(chunk)
                data = b"".join(chunks)
                if len(data) != expected:
                    raise requests.ConnectionError(
                        f"分段长度不完整：预期 {expected}，实际 {len(data)}"
                    )
                return start, data
        except requests.RequestException as exc:
            last_error = exc
            if attempt + 1 < attempts:
                time.sleep(min(attempt + 1, 3))
    raise _ParallelDownloadUnavailable(
        f"Range {start}-{end} 已尝试 {attempts} 次：{last_error}"
    ) from last_error


def _thread_http_session() -> requests.Session:
    session = getattr(_THREAD_LOCAL, "session", None)
    if session is None:
        session = requests.Session()
        adapter = HTTPAdapter(
            pool_connections=2,
            pool_maxsize=2,
            max_retries=0,
            pool_block=True,
        )
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        _THREAD_LOCAL.session = session
    return session


def build_ranges(total: int, chunk_size: int = _RANGE_CHUNK_SIZE) -> list[tuple[int, int]]:
    if total <= 0 or chunk_size <= 0:
        return []
    return [
        (start, min(total - 1, start + chunk_size - 1))
        for start in range(0, total, chunk_size)
    ]


def download_stream_sequential(
    urls: list[str],
    headers: dict[str, str],
    target: Path,
    label: str,
    total: int,
    logger: LogFn,
) -> None:
    active_url_index = 0
    target.parent.mkdir(parents=True, exist_ok=True)
    target.unlink(missing_ok=True)
    position = 0
    last_percent = -10
    logger(f"开始稳定下载{label}流...")

    with requests.Session() as session:
        while total <= 0 or position < total:
            raise_if_cancelled()
            requested_end = position + _RANGE_CHUNK_SIZE - 1
            if total > 0:
                requested_end = min(requested_end, total - 1)
            chunk_start = position
            for attempt in range(1, _RANGE_RETRIES + 2):
                request_url = urls[(active_url_index + attempt - 1) % len(urls)]
                request_headers = dict(headers)
                request_headers["Range"] = f"bytes={chunk_start}-{requested_end}"
                try:
                    with session.get(request_url, headers=request_headers, stream=True, timeout=(10, 30)) as response:
                        if response.status_code not in (200, 206):
                            raise BilibiliDownloadError(f"{label}流返回 HTTP {response.status_code}。")
                        if response.status_code == 200 and chunk_start > 0:
                            raise BilibiliDownloadError(
                                f"{label}流节点不支持从断点 {chunk_start} 继续下载。"
                            )
                        range_start, range_end, range_total = parse_content_range(response.headers.get("Content-Range", ""))
                        if response.status_code == 206 and range_start != chunk_start:
                            raise BilibiliDownloadError(
                                f"{label}流返回了错误的分段起点：预期 {chunk_start}，实际 {range_start}。"
                            )
                        if range_total > 0:
                            total = range_total
                            requested_end = min(requested_end, total - 1)
                        elif total <= 0:
                            total = _to_int(response.headers.get("Content-Length"))
                        mode = "ab" if chunk_start else "wb"
                        written = 0
                        with target.open(mode) as output:
                            for data in response.iter_content(128 * 1024):
                                raise_if_cancelled()
                                if data:
                                    output.write(data)
                                    written += len(data)
                        expected = (range_end - range_start + 1) if range_end >= range_start >= 0 else written
                        if written != expected:
                            raise requests.ConnectionError(f"分段长度不完整：预期 {expected}，实际 {written}")
                        position = chunk_start + written
                        active_url_index = urls.index(request_url)
                        break
                except (requests.RequestException, BilibiliDownloadError) as exc:
                    with target.open("ab") as output:
                        output.truncate(chunk_start)
                    if attempt > _RANGE_RETRIES:
                        raise BilibiliDownloadError(
                            f"{label}流分段下载失败（已重试 {_RANGE_RETRIES} 次）：{exc}"
                        ) from exc
                    logger(
                        f"{label}流连接中断，正在重试 "
                        f"{attempt}/{_RANGE_RETRIES}..."
                    )
                    time.sleep(attempt)
            if total > 0:
                percent = min(100, int(position / total * 100))
                if percent >= last_percent + 10 or position >= total:
                    last_percent = percent
                    logger(f"{label}流下载进度：{percent}%")
            if position <= chunk_start:
                raise BilibiliDownloadError(f"{label}流下载没有取得进展。")

    if total > 0 and target.stat().st_size != total:
        raise BilibiliDownloadError(f"{label}流大小校验失败：预期 {total}，实际 {target.stat().st_size}。")


def choose_working_url(urls: list[str], headers: dict[str, str], label: str, logger: LogFn) -> str:
    ordered, _total = choose_working_urls(urls, headers, label, logger)
    return ordered[0]


def choose_working_urls(
    urls: list[str],
    headers: dict[str, str],
    label: str,
    logger: LogFn,
) -> tuple[list[str], int]:
    if not urls:
        raise BilibiliDownloadError(f"{label}流没有可用的媒体节点。")
    successes: list[tuple[float, str, int]] = []

    def probe(candidate: str) -> tuple[float, str, int] | None:
        raise_if_cancelled()
        request_headers = dict(headers)
        request_headers["Range"] = "bytes=0-65535"
        started = time.monotonic()
        try:
            with requests.get(
                candidate,
                headers=request_headers,
                stream=True,
                timeout=(5, 15),
            ) as response:
                if response.status_code != 206:
                    return None
                range_start, range_end, range_total = parse_content_range(
                    response.headers.get("Content-Range", "")
                )
                if range_start != 0 or range_end < range_start or range_total <= 0:
                    return None
                expected = range_end - range_start + 1
                received = 0
                for data in response.iter_content(64 * 1024):
                    raise_if_cancelled()
                    if data:
                        received += len(data)
                if received != expected:
                    return None
                return time.monotonic() - started, candidate, range_total
        except requests.RequestException:
            return None

    with ThreadPoolExecutor(max_workers=min(len(urls), 4)) as executor:
        for result in executor.map(probe, urls):
            if result is not None:
                successes.append(result)
    if not successes:
        logger(f"{label}流节点预检未返回数据，将由正式下载重试。")
        return urls, 0

    successes.sort(key=lambda item: item[0])
    exact_total = successes[0][2]
    verified = [url for _elapsed, url, total in successes if total == exact_total]
    ordered = verified + [url for url in urls if url not in verified]
    logger(
        f"{label}流节点已就绪：{len(verified)} 个可用，"
        f"最快首段约 {successes[0][0]:.1f} 秒。"
    )
    return ordered, exact_total


def media_request_headers(format_info: dict) -> dict[str, str]:
    headers = {str(key): str(value) for key, value in dict(format_info.get("http_headers") or {}).items()}
    headers["Accept-Encoding"] = "identity"
    headers.pop("Cookie", None)
    return headers


def unique_urls(urls) -> list[str]:
    output: list[str] = []
    seen: set[str] = set()
    for value in urls:
        url = str(value or "")
        if url.startswith(("http://", "https://")) and url not in seen:
            seen.add(url)
            output.append(url)
    return output


def parse_content_range(value: str) -> tuple[int, int, int]:
    match = re.fullmatch(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", str(value).strip(), re.IGNORECASE)
    if not match:
        return -1, -1, 0
    return int(match.group(1)), int(match.group(2)), 0 if match.group(3) == "*" else int(match.group(3))


def merge_streams(video_path: Path, audio_path: Path, output: Path, ffmpeg: str) -> None:
    result = subprocess.run(
        [
            ffmpeg,
            "-y",
            "-v",
            "error",
            "-i",
            str(video_path),
            "-i",
            str(audio_path),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c",
            "copy",
            str(output),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        check=False,
    )
    if result.returncode != 0 or not output.is_file():
        detail = (result.stderr or result.stdout or "未知错误").strip()
        raise BilibiliDownloadError(f"FFmpeg 合并音视频失败：{detail}")


def format_description(format_info: dict) -> str:
    width = _to_int(format_info.get("width"))
    height = _to_int(format_info.get("height"))
    resolution = f"{width}x{height}" if width and height else "纯音频"
    codec = str(
        format_info.get("vcodec")
        if format_info.get("vcodec") not in (None, "none")
        else format_info.get("acodec") or "未知编码"
    )
    bitrate = format_info.get("tbr") or format_info.get("abr")
    bitrate_text = f"，约 {float(bitrate):.0f} kbps" if bitrate else ""
    return f"格式 {format_info.get('format_id') or '未知'}，{resolution}，{codec}{bitrate_text}"


def safe_extension(value, fallback: str) -> str:
    extension = re.sub(r"[^A-Za-z0-9]", "", str(value or "").lower())
    return extension or fallback


def safe_filename(value: str, limit: int = 180) -> str:
    cleaned = re.sub(r"[<>:\"/\\|?*\x00-\x1f]", "_", str(value))
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    return (cleaned or "Bilibili_未命名视频")[:limit].rstrip(" .")


def probe_media(path: Path, ffprobe: str) -> dict:
    result = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type,codec_name,width,height,r_frame_rate",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=True,
    )
    return summarize_streams(json.loads(result.stdout or "{}"))


def summarize_streams(payload: dict) -> dict:
    streams = payload.get("streams") if isinstance(payload, dict) else []
    streams = streams if isinstance(streams, list) else []
    video = next((item for item in streams if isinstance(item, dict) and item.get("codec_type") == "video"), {})
    audio = next((item for item in streams if isinstance(item, dict) and item.get("codec_type") == "audio"), {})
    width = _to_int(video.get("width"))
    height = _to_int(video.get("height"))
    return {
        "has_video": bool(video),
        "has_audio": bool(audio),
        "width": width,
        "height": height,
        "resolution": f"{width}x{height}" if width and height else "未知分辨率",
        "fps": _parse_rate(video.get("r_frame_rate")),
        "video_codec": str(video.get("codec_name") or "未知"),
        "audio_codec": str(audio.get("codec_name") or "未知"),
    }


def build_report(info: dict, target: Path, probe: dict) -> dict:
    requested = info.get("requested_formats")
    if not isinstance(requested, list):
        requested = [info]
    format_ids = [str(item.get("format_id")) for item in requested if isinstance(item, dict) and item.get("format_id")]
    return {
        "platform": "Bilibili",
        "kind": "video",
        "video_id": _info_content_id(info),
        "title": _info_title(info),
        "author": _info_author(info),
        "webpage_url": str(info.get("webpage_url") or info.get("original_url") or ""),
        "output_dir": str(target.parent),
        "output_path": str(target),
        "filename": target.name,
        "filesize": target.stat().st_size,
        "resolution": probe.get("resolution", "未知分辨率"),
        "fps": probe.get("fps", 0.0),
        "video_codec": probe.get("video_codec", "未知"),
        "audio_codec": probe.get("audio_codec", "未知"),
        "format_ids": format_ids,
        "download_engine": "yt-dlp + FFmpeg",
    }


def download_cover_from_info(
    info: dict,
    output_root: str | Path,
    logger: LogFn | None = None,
) -> dict:
    video_id = _info_content_id(info)
    author = _info_author(info)
    raw_title = str(info.get("title") or video_id or "未命名视频")
    stem = safe_filename(f"Bilibili_{author}_{raw_title}_{video_id}", 150)
    referer = str(info.get("webpage_url") or info.get("original_url") or BILIBILI_HOME_URL)
    return covers.download_best_cover(
        covers.info_cover_candidates(info, source_prefix="bilibili"),
        output_root,
        stem,
        referer=referer,
        log=logger,
    )


def find_executable(name: str) -> str | None:
    executable = f"{name}.exe" if sys.platform == "win32" else name
    candidates = [
        shutil.which(executable),
        str(app_base_dir() / executable),
        str(Path(getattr(sys, "_MEIPASS", "")) / executable) if getattr(sys, "_MEIPASS", "") else None,
    ]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return str(Path(candidate).resolve())
    return None


def app_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[1]


def bilibili_browser_profile_dir() -> Path:
    return app_base_dir() / "Bilibili浏览器登录态"


def open_bilibili_login_browser() -> Path:
    browser_path = douyin.find_chromium_browser()
    if not browser_path:
        raise BilibiliDownloadError("未找到 Chrome 或 Edge，无法打开 Bilibili 登录窗口。")
    profile_dir = bilibili_browser_profile_dir()
    profile_dir.mkdir(parents=True, exist_ok=True)
    douyin.launch_chromium_cdp_browser(browser_path, profile_dir, visible=True, url=BILIBILI_LOGIN_URL)
    return profile_dir


def read_bilibili_login_context() -> dict:
    profile_dir = bilibili_browser_profile_dir()
    if not profile_dir.exists() or not (profile_dir / "Local State").is_file():
        return {"cookie": "", "logged_in": False, "vip": False}
    browser_path = douyin.find_chromium_browser()
    if not browser_path:
        raise BilibiliDownloadError("未找到 Chrome 或 Edge，无法读取 Bilibili 登录态。")
    try:
        import websocket  # type: ignore[import-not-found]
    except ImportError as exc:
        raise BilibiliDownloadError("缺少 websocket-client 依赖，无法读取 Bilibili 登录态。") from exc

    process = None
    reuse_existing = False
    cookie_header = ""
    try:
        port, process, reuse_existing = douyin.open_comment_cdp_port(browser_path, profile_dir)
        try:
            target = douyin.create_cdp_target(port)
        except Exception:
            if process is not None and not reuse_existing:
                douyin.terminate_process(process)
            process = None
            reuse_existing = False
            douyin.remove_devtools_port_file(profile_dir)
            port, process, reuse_existing = douyin.open_comment_cdp_port(
                browser_path, profile_dir, force_new=True
            )
            target = douyin.create_cdp_target(port)
        ws_url = str(target.get("webSocketDebuggerUrl") or "")
        if not ws_url:
            raise BilibiliDownloadError("Chrome DevTools 没有返回 WebSocket 地址。")
        ws = websocket.create_connection(ws_url, timeout=8)
        try:
            cdp = douyin.CdpClient(ws)
            cdp.call("Page.enable", timeout=8)
            cdp.call("Network.enable", timeout=8)
            cdp.call("Page.navigate", {"url": BILIBILI_HOME_URL}, timeout=8)
            douyin.evaluate_after_navigation(cdp, "(() => document.readyState)()", timeout=30)
            cookie_header = get_bilibili_cookie_header(cdp)
        finally:
            try:
                ws.close()
            except Exception:
                pass
    finally:
        if process is not None and not reuse_existing:
            douyin.terminate_process(process)

    context = {"cookie": cookie_header, "logged_in": "SESSDATA=" in cookie_header, "vip": False}
    if not cookie_header:
        return context
    try:
        response = requests.get(
            "https://api.bilibili.com/x/web-interface/nav",
            headers={"User-Agent": "Mozilla/5.0", "Referer": BILIBILI_HOME_URL, "Cookie": cookie_header},
            timeout=(10, 30),
        )
        response.raise_for_status()
        payload = response.json()
        data = payload.get("data") if isinstance(payload, dict) and isinstance(payload.get("data"), dict) else {}
        context["logged_in"] = bool(data.get("isLogin")) or context["logged_in"]
        vip = data.get("vip") if isinstance(data.get("vip"), dict) else {}
        context["vip"] = bool(data.get("vipStatus") == 1 or vip.get("status") == 1)
    except (requests.RequestException, ValueError):
        pass
    return context


def get_bilibili_cookie_header(cdp: "douyin.CdpClient") -> str:
    try:
        result = cdp.call("Network.getAllCookies", timeout=8)
    except Exception:
        return ""
    raw_cookies = result.get("cookies") if isinstance(result.get("cookies"), list) else []
    parts: list[str] = []
    seen: set[str] = set()
    for cookie in raw_cookies:
        if not isinstance(cookie, dict) or "bilibili.com" not in str(cookie.get("domain") or ""):
            continue
        name = str(cookie.get("name") or "")
        value = str(cookie.get("value") or "")
        if not name or name in seen:
            continue
        seen.add(name)
        parts.append(f"{name}={value}")
    return "; ".join(parts)


def load_bilibili_cookies(ydl: YoutubeDL, cookie_header: str) -> None:
    """Load browser cookies into yt-dlp without using a global Cookie header."""
    for part in cookie_header.split(";"):
        name, separator, value = part.strip().partition("=")
        if not separator or not name:
            continue
        ydl.cookiejar.set_cookie(
            http.cookiejar.Cookie(
                version=0,
                name=name,
                value=value,
                port=None,
                port_specified=False,
                domain=".bilibili.com",
                domain_specified=True,
                domain_initial_dot=True,
                path="/",
                path_specified=True,
                secure=True,
                expires=None,
                discard=True,
                comment=None,
                comment_url=None,
                rest={"HttpOnly": None},
                rfc2109=False,
            )
        )


def unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    for index in range(2, 10_000):
        candidate = path.with_name(f"{path.stem}_{index}{path.suffix}")
        if not candidate.exists():
            return candidate
    raise BilibiliDownloadError(f"无法为输出文件生成唯一名称：{path.name}")


def _friendly_download_error(exc: Exception) -> str:
    message = re.sub(r"\x1b\[[0-9;]*m", "", str(exc)).strip()
    lower = message.lower()
    if "geo" in lower or "restricted" in lower or "地区" in message:
        return f"当前番剧或视频存在地区限制，当前网络地区无法观看或下载：{message}"
    if "login" in lower or "cookie" in lower or "premium" in lower or "会员" in message:
        return f"当前视频或目标清晰度需要登录/大会员权限：{message}"
    return f"Bilibili 下载失败：{message}"


def _to_int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _parse_rate(value) -> float:
    text = str(value or "0")
    try:
        if "/" in text:
            numerator, denominator = text.split("/", 1)
            return round(float(numerator) / float(denominator), 3) if float(denominator) else 0.0
        return round(float(text), 3)
    except (TypeError, ValueError, ZeroDivisionError):
        return 0.0


class _YtDlpLogger:
    def __init__(self, logger: LogFn) -> None:
        self.logger = logger
        self._seen: set[tuple[str, str]] = set()

    def debug(self, message: str) -> None:
        if message.startswith("[download] Destination:"):
            self.logger(message.replace("[download] ", "", 1))

    def info(self, _message: str) -> None:
        pass

    def warning(self, message: str) -> None:
        if "only preview format is available" in message.lower():
            self._emit("提示", "当前账号权限仅能获取试看片段；如需完整正片，请确认已登录有效大会员账号。")
            return
        self._emit("提示", message)

    def error(self, message: str) -> None:
        if message.lstrip().startswith("Deprecated Feature:"):
            self._emit("提示", message)
            return
        self._emit("错误", message)

    def _emit(self, level: str, message: str) -> None:
        message = message.strip()
        key = ("提示" if message.startswith("Deprecated Feature:") else level, message)
        if not message or key in self._seen:
            return
        self._seen.add(key)
        self.logger(f"Bilibili {level}：{message}")
