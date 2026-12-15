from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from downloaders import bilibili
from services.task_runner import TaskOptions, extract_task_inputs, run_task


class BilibiliUrlTests(unittest.TestCase):
    def test_extracts_full_and_short_urls_without_duplicates(self) -> None:
        text = (
            "完整 https://www.bilibili.com/video/BV1oHNv6kEzB/?share_source=copy_web，"
            "重复 https://www.bilibili.com/video/BV1oHNv6kEzB/ "
            "短链 https://b23.tv/AbC123。"
        )

        self.assertEqual(
            bilibili.extract_urls(text),
            [
                "https://www.bilibili.com/video/BV1oHNv6kEzB/?share_source=copy_web",
                "https://b23.tv/AbC123",
            ],
        )

    def test_extracts_bangumi_ep_and_ss_urls_without_duplicates(self) -> None:
        text = (
            "【凡人修仙传：第17话 凡人风起天南17重制版】 "
            "https://www.bilibili.com/bangumi/play/ep733332/?share_source=copy_web，"
            "移动端重复 https://m.bilibili.com/bangumi/play/ep733332 "
            "番剧季 https://www.bilibili.com/bangumi/play/ss28747。"
        )

        self.assertEqual(
            bilibili.extract_urls(text),
            [
                "https://www.bilibili.com/bangumi/play/ep733332/?share_source=copy_web",
                "https://www.bilibili.com/bangumi/play/ss28747",
            ],
        )

    def test_normalizes_mobile_bangumi_url_for_yt_dlp(self) -> None:
        self.assertEqual(
            bilibili.normalize_url("https://m.bilibili.com/bangumi/play/ep733332?from=share"),
            "https://www.bilibili.com/bangumi/play/ep733332?from=share",
        )
        self.assertEqual(
            bilibili.normalize_url("https://m.bilibili.com/video/BV1oHNv6kEzB"),
            "https://m.bilibili.com/video/BV1oHNv6kEzB",
        )

    def test_rejects_non_video_page(self) -> None:
        with self.assertRaises(bilibili.BilibiliDownloadError):
            bilibili.extract_url("https://www.bilibili.com/")

    def test_task_input_dispatch_uses_bilibili_parser(self) -> None:
        urls = extract_task_inputs(
            "Bilibili",
            "【视频】https://www.bilibili.com/video/BV1oHNv6kEzB/\n"
            "【凡人修仙传：第17话】https://www.bilibili.com/bangumi/play/ep733332/?share_source=copy_web",
            single=False,
        )
        self.assertEqual(
            urls,
            [
                "https://www.bilibili.com/video/BV1oHNv6kEzB/",
                "https://www.bilibili.com/bangumi/play/ep733332/?share_source=copy_web",
            ],
        )


class BilibiliMediaTests(unittest.TestCase):
    def test_quality_strategy_is_not_capped_at_1080p(self) -> None:
        self.assertEqual(bilibili.FORMAT_SELECTOR, "bestvideo+bestaudio/best")
        self.assertEqual(bilibili.FORMAT_SORT, ("res", "fps", "br"))

    def test_cookie_header_only_keeps_bilibili_domains(self) -> None:
        class FakeCdp:
            def call(self, _method, timeout=8):
                self.timeout = timeout
                return {
                    "cookies": [
                        {"domain": ".bilibili.com", "name": "SESSDATA", "value": "member"},
                        {"domain": ".example.com", "name": "secret", "value": "ignore"},
                    ]
                }

        self.assertEqual(bilibili.get_bilibili_cookie_header(FakeCdp()), "SESSDATA=member")

    def test_media_cdn_headers_never_include_account_cookie(self) -> None:
        headers = bilibili.media_request_headers(
            {"http_headers": {"Referer": "https://www.bilibili.com/", "Cookie": "SESSDATA=member"}}
        )
        self.assertEqual(headers["Referer"], "https://www.bilibili.com/")
        self.assertNotIn("Cookie", headers)

    def test_yt_dlp_cookiejar_scopes_account_cookie_to_bilibili(self) -> None:
        with bilibili.YoutubeDL({"quiet": True}) as ydl:
            bilibili.load_bilibili_cookies(ydl, "SESSDATA=member; bili_jct=csrf=value")

            self.assertIn("SESSDATA=member", ydl.cookiejar.get_cookie_header("https://www.bilibili.com/video/BV1"))
            self.assertIn("bili_jct=csrf=value", ydl.cookiejar.get_cookie_header("https://api.bilibili.com/"))
            self.assertIsNone(ydl.cookiejar.get_cookie_header("https://example.com/video"))
            self.assertIsNone(ydl.cookiejar.get_cookie_header("https://cdn.bilivideo.com/video.m4s"))

    def test_yt_dlp_logger_deduplicates_deprecation_notice(self) -> None:
        messages: list[str] = []
        logger = bilibili._YtDlpLogger(messages.append)
        notice = "Deprecated Feature: Passing cookies as a header is a potential security risk"

        logger.warning(notice)
        logger.error(notice)
        logger.warning(notice)

        self.assertEqual(messages, [f"Bilibili 提示：{notice}"])

    def test_yt_dlp_logger_keeps_real_errors(self) -> None:
        messages: list[str] = []
        logger = bilibili._YtDlpLogger(messages.append)

        logger.error("Unable to extract video data")

        self.assertEqual(messages, ["Bilibili 错误：Unable to extract video data"])

    def test_yt_dlp_logger_translates_preview_warning(self) -> None:
        messages: list[str] = []
        logger = bilibili._YtDlpLogger(messages.append)

        logger.warning("Only preview format is available, you have to become a premium member")

        self.assertEqual(
            messages,
            ["Bilibili 提示：当前账号权限仅能获取试看片段；如需完整正片，请确认已登录有效大会员账号。"],
        )

    def test_friendly_download_error_distinguishes_premium_and_geo_restriction(self) -> None:
        self.assertIn(
            "需要登录/大会员权限",
            bilibili._friendly_download_error(Exception("This video is for premium members only")),
        )
        self.assertIn(
            "地区限制",
            bilibili._friendly_download_error(Exception("This video is restricted")),
        )

    def test_bangumi_metadata_uses_series_and_ep_id_without_duplicate_cover_prefix(self) -> None:
        info = {
            "id": "733332",
            "episode_id": "733332",
            "title": "17 凡人风起天南17重制版",
            "series": "凡人修仙传",
            "webpage_url": "https://www.bilibili.com/bangumi/play/ep733332/",
            "requested_formats": [{"format_id": "30080"}],
        }
        self.assertEqual(bilibili._info_content_id(info), "ep733332")
        self.assertEqual(bilibili._info_author(info), "凡人修仙传")
        self.assertEqual(bilibili._info_title(info), "凡人修仙传 17 凡人风起天南17重制版")

        with tempfile.TemporaryDirectory() as temp_name:
            target = Path(temp_name) / "Bilibili_凡人修仙传 17 凡人风起天南17重制版_ep733332.mp4"
            target.write_bytes(b"mp4")
            report = bilibili.build_report(
                info,
                target,
                {"resolution": "1920x1080", "fps": 25.0, "video_codec": "h264", "audio_codec": "aac"},
            )
            self.assertEqual(report["video_id"], "ep733332")
            self.assertEqual(report["author"], "凡人修仙传")
            self.assertEqual(report["title"], "凡人修仙传 17 凡人风起天南17重制版")

            with patch("downloaders.bilibili.covers.download_best_cover", return_value={"path": "c.jpg"}) as dl_cover:
                bilibili.download_cover_from_info(info, temp_name)
                self.assertEqual(
                    dl_cover.call_args.args[2],
                    "Bilibili_凡人修仙传_17 凡人风起天南17重制版_ep733332",
                )

    @patch("downloaders.bilibili.requests.get")
    def test_attach_backup_urls_supports_bangumi_playurl_and_dolby_audio(self, requests_get) -> None:
        response = MagicMock()
        response.json.return_value = {
            "code": 0,
            "result": {
                "video_info": {
                    "dash": {
                        "video": [
                            {
                                "id": 120,
                                "codecs": "hev1.1.6.L150.90",
                                "baseUrl": "https://main.cdn/30120.m4s?sig=1",
                                "backupUrl": ["https://backup.cdn/30120.m4s?sig=1"],
                            }
                        ],
                        "audio": [],
                        "dolby": {
                            "audio": [
                                {
                                    "id": 30250,
                                    "codecs": "ec-3",
                                    "baseUrl": "https://main.cdn/30250.m4s?sig=1",
                                    "backupUrl": ["https://backup.cdn/30250.m4s?sig=1"],
                                }
                            ]
                        },
                    }
                }
            },
        }
        requests_get.return_value = response
        info = {
            "id": "733332",
            "episode_id": "733332",
            "webpage_url": "https://www.bilibili.com/bangumi/play/ep733332/",
            "requested_formats": [
                {"format_id": "30120", "url": "https://main.cdn/30120.m4s?sig=1", "vcodec": "hev1.1.6.L150.90"},
                {"format_id": "30250", "url": "https://main.cdn/30250.m4s?sig=1", "acodec": "ec-3", "vcodec": "none"},
            ],
        }
        messages: list[str] = []

        bilibili.attach_backup_urls(info, MagicMock(), messages.append, cookie_header="SESSDATA=vip")

        self.assertEqual(
            requests_get.call_args.args[0],
            "https://api.bilibili.com/pgc/player/web/v2/playurl",
        )
        self.assertEqual(requests_get.call_args.kwargs["params"]["ep_id"], "733332")
        self.assertEqual(requests_get.call_args.kwargs["headers"]["Cookie"], "SESSDATA=vip")
        self.assertEqual(
            info["requested_formats"][0]["_download_urls"],
            ["https://main.cdn/30120.m4s?sig=1", "https://backup.cdn/30120.m4s?sig=1"],
        )
        self.assertEqual(
            info["requested_formats"][1]["_download_urls"],
            ["https://main.cdn/30250.m4s?sig=1", "https://backup.cdn/30250.m4s?sig=1"],
        )
        self.assertTrue(any("2 个" in message for message in messages))

    @patch("downloaders.bilibili.probe_media")
    @patch("downloaders.bilibili.download_selected_media")
    @patch("downloaders.bilibili.attach_backup_urls")
    @patch("downloaders.bilibili.YoutubeDL")
    @patch("downloaders.bilibili.find_executable")
    def test_download_video_limits_bangumi_season_url_to_first_episode(
        self,
        find_exe,
        ydl_cls,
        _attach_backups,
        download_media,
        probe_media,
    ) -> None:
        find_exe.side_effect = lambda name: f"C:/bin/{name}.exe"
        captured_options: dict = {}

        class FakeYdl:
            def __init__(self, options):
                captured_options.update(options)
                self.cookiejar = MagicMock()

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def extract_info(self, url, download=False):
                self.url = url
                self.download = download
                return {
                    "_type": "playlist",
                    "entries": [
                        {
                            "id": "733316",
                            "episode_id": "733316",
                            "title": "1 凡人风起天南1重制版",
                            "series": "凡人修仙传",
                            "webpage_url": "https://www.bilibili.com/bangumi/play/ep733316",
                        }
                    ],
                }

        ydl_cls.side_effect = FakeYdl

        def fake_download(_info, temp_dir, _ffmpeg, _logger, max_workers=4):
            path = Path(temp_dir) / "Bilibili_凡人修仙传 1 凡人风起天南1重制版_ep733316.mp4"
            path.write_bytes(b"video")
            return path

        download_media.side_effect = fake_download
        probe_media.return_value = {
            "has_video": True,
            "has_audio": True,
            "resolution": "1920x1080",
            "fps": 25.0,
            "video_codec": "h264",
            "audio_codec": "aac",
        }
        messages: list[str] = []

        with tempfile.TemporaryDirectory() as temp_name:
            report = bilibili.download_video(
                "https://m.bilibili.com/bangumi/play/ss28747",
                Path(temp_name),
                log=messages.append,
                organize_by_author=True,
            )

        self.assertEqual(captured_options.get("playlist_items"), "1")
        self.assertEqual(report["video_id"], "ep733316")
        self.assertEqual(report["author"], "凡人修仙传")
        self.assertTrue(Path(report["output_path"]).parent.name == "凡人修仙传")
        self.assertTrue(any("默认解析第 1 集" in message for message in messages))

    def test_extract_cid_from_initial_state(self) -> None:
        html = '<script>window.__INITIAL_STATE__ = {"videoData":{"cid":39966543072}};</script>'
        self.assertEqual(bilibili.extract_cid(html), 39966543072)

    def test_parse_content_range(self) -> None:
        self.assertEqual(bilibili.parse_content_range("bytes 0-4194303/250831695"), (0, 4194303, 250831695))
        self.assertEqual(bilibili.parse_content_range(""), (-1, -1, 0))

    def test_build_ranges_covers_file_without_overlap(self) -> None:
        self.assertEqual(bilibili.build_ranges(10, 4), [(0, 3), (4, 7), (8, 9)])

    @patch("downloaders.bilibili._RANGE_CHUNK_SIZE", 4)
    @patch("downloaders.bilibili._download_range_chunk")
    def test_parallel_range_download_writes_chunks_at_exact_offsets(self, download_chunk) -> None:
        def fake_chunk(_urls, _headers, start, end, _total):
            values = {0: b"ABCD", 4: b"EFGH", 8: b"IJ"}
            return start, values[start][: end - start + 1]

        download_chunk.side_effect = fake_chunk
        with tempfile.TemporaryDirectory() as temp_name:
            target = Path(temp_name) / "stream.m4s"
            messages: list[str] = []
            bilibili.download_parallel_stream(
                ["https://cdn.example/video.m4s"],
                {},
                target,
                "视频",
                10,
                messages.append,
                max_workers=3,
            )

            self.assertEqual(target.read_bytes(), b"ABCDEFGHIJ")
        self.assertTrue(any("3 路连接" in message for message in messages))

    @patch("downloaders.bilibili.time.sleep")
    @patch("downloaders.bilibili._thread_http_session")
    def test_range_chunk_rotates_to_backup_node(self, thread_session, _sleep) -> None:
        class FakeResponse:
            status_code = 206
            headers = {"Content-Range": "bytes 0-3/10"}

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def iter_content(self, _chunk_size):
                return [b"data"]

        session = MagicMock()
        session.get.side_effect = [
            bilibili.requests.ConnectionError("primary failed"),
            FakeResponse(),
        ]
        thread_session.return_value = session

        start, data = bilibili._download_range_chunk(
            ["https://primary.example/video", "https://backup.example/video"],
            {},
            0,
            3,
            10,
        )

        self.assertEqual((start, data), (0, b"data"))
        self.assertEqual(session.get.call_args_list[0].args[0], "https://primary.example/video")
        self.assertEqual(session.get.call_args_list[1].args[0], "https://backup.example/video")

    @patch("downloaders.bilibili.download_stream_sequential")
    @patch("downloaders.bilibili.download_parallel_stream")
    @patch("downloaders.bilibili.choose_working_urls")
    def test_parallel_failure_falls_back_to_sequential(
        self,
        choose_urls,
        parallel_download,
        sequential_download,
    ) -> None:
        choose_urls.return_value = (["https://cdn.example/video"], 10)
        parallel_download.side_effect = bilibili._ParallelDownloadUnavailable("range failed")
        messages: list[str] = []

        bilibili.download_stream(
            {"url": "https://cdn.example/video", "filesize": 10},
            Path("unused.m4s"),
            "视频",
            messages.append,
            max_workers=4,
        )

        parallel_download.assert_called_once()
        sequential_download.assert_called_once()
        self.assertTrue(any("自动切换到稳定模式" in message for message in messages))

    def test_stream_item_urls_includes_backups(self) -> None:
        urls = bilibili.stream_item_urls(
            {"baseUrl": "https://main.example/video.m4s", "backupUrl": ["https://backup.example/video.m4s"]}
        )
        self.assertEqual(urls, ["https://main.example/video.m4s", "https://backup.example/video.m4s"])

    def test_summarize_streams_requires_video_and_audio(self) -> None:
        summary = bilibili.summarize_streams(
            {
                "streams": [
                    {"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080, "r_frame_rate": "25/1"},
                    {"codec_type": "audio", "codec_name": "aac"},
                ]
            }
        )

        self.assertTrue(summary["has_video"])
        self.assertTrue(summary["has_audio"])
        self.assertEqual(summary["resolution"], "1920x1080")
        self.assertEqual(summary["fps"], 25.0)

    def test_unique_path_never_overwrites_existing_file(self) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            original = Path(temp_name) / "video.mp4"
            original.write_bytes(b"existing")
            self.assertEqual(bilibili.unique_path(original).name, "video_2.mp4")

    @patch("services.task_runner.bilibili.read_bilibili_login_context")
    @patch("services.task_runner.bilibili.download_video")
    def test_task_runner_aggregates_bilibili_success_and_failure(self, download_video, read_login) -> None:
        read_login.return_value = {"cookie": "", "logged_in": False, "vip": False}
        download_video.side_effect = [
            {"video_id": "BV1", "output_path": "one.mp4"},
            bilibili.BilibiliDownloadError("受限"),
        ]
        with tempfile.TemporaryDirectory() as temp_name:
            options = TaskOptions(
                platform="Bilibili",
                feature="视频媒体",
                inputs=["https://www.bilibili.com/video/BV1aaaa/", "https://www.bilibili.com/video/BV1bbbb/"],
                output_root=Path(temp_name),
            )
            report = run_task(options, log=lambda _message: None)

        self.assertEqual(len(report["items"]), 1)
        self.assertEqual(len(report["failures"]), 1)
        self.assertEqual(report["failures"][0]["error"], "受限")


if __name__ == "__main__":
    unittest.main()
