from __future__ import annotations

from contextlib import nullcontext
import hashlib
import ssl
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from services import network_policy, updater


class FakeResponse:
    def __init__(self, *, json_data=None, content: bytes = b"", status_code: int = 200) -> None:
        self._json_data = json_data
        self._content = content
        self.status_code = status_code

    def json(self):
        return self._json_data

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise updater.requests.HTTPError(f"HTTP {self.status_code}")

    def iter_content(self, chunk_size: int):
        for index in range(0, len(self._content), chunk_size):
            yield self._content[index:index + chunk_size]

    def __enter__(self):
        return self

    def __exit__(self, *_args) -> None:
        return None


class VersionTests(unittest.TestCase):
    def test_release_tags_are_compared_numerically(self) -> None:
        self.assertEqual(updater.normalized_version("v2.1"), "2.1")
        self.assertGreater(updater.compare_versions("2.10", "2.9.9"), 0)
        self.assertEqual(updater.compare_versions("2.1", "2.1.0"), 0)


class ReleaseTests(unittest.TestCase):
    def test_selects_release_exe_and_github_digest(self) -> None:
        asset = updater.select_release_asset(
            [
                {
                    "name": "Fusion.Downloader.exe",
                    "browser_download_url": "https://github.com/demo/repo/releases/download/v2.2/Fusion.Downloader.exe",
                    "size": 123,
                    "digest": "sha256:" + "a" * 64,
                }
            ]
        )

        self.assertIsNotNone(asset)
        self.assertEqual(asset.sha256, "a" * 64)

    @patch("services.updater.bypass_unreachable_loopback_proxy", return_value=nullcontext())
    @patch("services.updater.create_trusted_session")
    def test_check_for_update_parses_latest_release(self, session_type, _bypass) -> None:
        session = session_type.return_value
        session.get.return_value = FakeResponse(
            json_data={
                "tag_name": "v2.3.0",
                "name": "Fusion Downloader 2.3",
                "body": "修复解析",
                "html_url": "https://github.com/demo/repo/releases/tag/v2.3.0",
                "published_at": "2026-08-01T00:00:00Z",
                "draft": False,
                "prerelease": False,
                "assets": [
                    {
                        "name": "Fusion.Downloader.exe",
                        "browser_download_url": "https://github.com/demo/repo/releases/download/v2.3.0/Fusion.Downloader.exe",
                        "size": 321,
                        "digest": "sha256:" + "b" * 64,
                    }
                ],
            }
        )

        info = updater.check_for_update("2.2.0")

        self.assertTrue(info.update_available)
        self.assertEqual(info.latest_version, "2.3.0")
        self.assertEqual(info.asset.sha256, "b" * 64)


class DownloadTests(unittest.TestCase):
    @patch("services.updater.bypass_unreachable_loopback_proxy", return_value=nullcontext())
    @patch("services.updater.create_trusted_session")
    def test_download_is_size_and_sha256_verified(self, session_type, _bypass) -> None:
        content = b"verified update bytes"
        digest = hashlib.sha256(content).hexdigest()
        session_type.return_value.get.return_value = FakeResponse(content=content)
        info = updater.UpdateInfo(
            current_version="2.2.0",
            latest_version="2.3.0",
            title="v2.3.0",
            notes="",
            release_url="https://github.com/demo/repo/releases/tag/v2.3.0",
            published_at="",
            asset=updater.ReleaseAsset(
                name="Fusion.Downloader.exe",
                download_url="https://github.com/demo/repo/releases/download/v2.3.0/Fusion.Downloader.exe",
                size=len(content),
                sha256=digest,
            ),
        )
        progress: list[tuple[int, int]] = []
        with tempfile.TemporaryDirectory() as temp_name:
            path = updater.download_update(info, Path(temp_name), progress=lambda done, total: progress.append((done, total)))

            self.assertEqual(path.read_bytes(), content)
            self.assertEqual(updater.sha256_file(path), digest)
            self.assertFalse(path.with_suffix(".exe.part").exists())
        self.assertEqual(progress[-1], (len(content), len(content)))

    @patch("services.updater.bypass_unreachable_loopback_proxy", return_value=nullcontext())
    @patch("services.updater.create_trusted_session")
    def test_bad_digest_is_deleted_and_not_installed(self, session_type, _bypass) -> None:
        content = b"tampered"
        session_type.return_value.get.return_value = FakeResponse(content=content)
        info = updater.UpdateInfo(
            current_version="2.2.0",
            latest_version="2.3.0",
            title="v2.3.0",
            notes="",
            release_url="https://github.com/demo/repo/releases/tag/v2.3.0",
            published_at="",
            asset=updater.ReleaseAsset(
                name="Fusion.Downloader.exe",
                download_url="https://github.com/demo/repo/releases/download/v2.3.0/Fusion.Downloader.exe",
                size=len(content),
                sha256="0" * 64,
            ),
        )
        with tempfile.TemporaryDirectory() as temp_name:
            update_dir = Path(temp_name) / "更新临时文件"
            with self.assertRaisesRegex(updater.UpdateError, "SHA-256"):
                updater.download_update(info, Path(temp_name))
            self.assertEqual(list(update_dir.glob("*.part")), [])


class TrustedCertificateTests(unittest.TestCase):
    """Locks in the fix for Steam++/corporate TLS interception (2.4.1)."""

    def setUp(self) -> None:
        # The context is cached process-wide; isolate each test from the cache.
        self._saved = network_policy._SSL_CONTEXT
        network_policy._SSL_CONTEXT = None
        self.addCleanup(self._restore_context)

    def _restore_context(self) -> None:
        network_policy._SSL_CONTEXT = self._saved

    def test_context_loads_certifi_and_os_store(self) -> None:
        with patch.object(network_policy.ssl, "create_default_context") as factory:
            context = MagicMock()
            factory.return_value = context
            with patch("certifi.where", return_value="C:/fake/cacert.pem"):
                built = network_policy.build_trusted_ssl_context()

        self.assertIs(built, context)
        # certifi bundle must be loaded...
        self.assertIn("cafile", context.load_verify_locations.call_args.kwargs)
        # ...and the OS trust store must be appended on top of it, otherwise
        # locally installed roots (Steam++, corporate proxy) stay untrusted.
        context.load_default_certs.assert_called_once_with(ssl.Purpose.SERVER_AUTH)

    def test_context_survives_missing_certifi(self) -> None:
        """A broken certifi install must not stop the OS store from loading."""
        with patch.object(network_policy.ssl, "create_default_context") as factory:
            context = MagicMock()
            context.load_verify_locations.side_effect = OSError("no bundle")
            factory.return_value = context
            built = network_policy.build_trusted_ssl_context()

        self.assertIs(built, context)
        context.load_default_certs.assert_called_once_with(ssl.Purpose.SERVER_AUTH)

    def test_trusted_ssl_context_is_cached(self) -> None:
        with patch.object(
            network_policy, "build_trusted_ssl_context", return_value=MagicMock()
        ) as builder:
            first = network_policy.trusted_ssl_context()
            second = network_policy.trusted_ssl_context()

        self.assertIs(first, second)
        builder.assert_called_once()

    def test_adapter_injects_context_into_pool_manager(self) -> None:
        sentinel = MagicMock()
        with patch.object(network_policy, "trusted_ssl_context", return_value=sentinel):
            with patch.object(network_policy, "PoolManager") as pool_manager:
                adapter = network_policy.TrustedHTTPSAdapter()
                adapter.init_poolmanager(4, 4, block=False)

        self.assertIs(pool_manager.call_args.kwargs["ssl_context"], sentinel)

    def test_mount_trusted_https_covers_both_schemes(self) -> None:
        session = MagicMock()
        session.adapters = {}
        network_policy.mount_trusted_https(session)

        mounted = {call.args[0] for call in session.mount.call_args_list}
        self.assertEqual(mounted, {"https://", "http://"})
        https_adapter = next(
            call.args[1] for call in session.mount.call_args_list if call.args[0] == "https://"
        )
        self.assertIsInstance(https_adapter, network_policy.TrustedHTTPSAdapter)

    def test_update_checks_use_the_trusted_session(self) -> None:
        """The release check must build its session through the trusting helper."""
        session = MagicMock()
        session.get.return_value = FakeResponse(
            json_data={
                "tag_name": "v2.5.0",
                "name": "v2.5.0",
                "body": "",
                "html_url": "https://github.com/demo/repo/releases/tag/v2.5.0",
                "published_at": "",
                "draft": False,
                "prerelease": False,
                "assets": [],
            }
        )
        with patch(
            "services.updater.create_trusted_session", return_value=session
        ) as factory:
            with patch(
                "services.updater.bypass_unreachable_loopback_proxy",
                return_value=nullcontext(),
            ):
                updater.check_for_update("2.4.0")

        factory.assert_called_once_with()


class HelperLaunchTests(unittest.TestCase):
    @patch("services.updater.subprocess.Popen")
    def test_helper_is_copied_beside_update_before_launch(self, popen) -> None:
        with tempfile.TemporaryDirectory() as temp_name:
            app_dir = Path(temp_name)
            current = app_dir / "Fusion Downloader.exe"
            current.write_bytes(b"old")
            update_dir = app_dir / "更新临时文件"
            update_dir.mkdir()
            staged = update_dir / "Fusion.Downloader-v2.3.0.exe"
            staged.write_bytes(b"new")
            helper_source = app_dir / "source-helper.ps1"
            helper_source.write_text("exit 0", encoding="utf-8")

            updater.launch_update_helper(
                staged,
                helper_source,
                "2.3.0",
                current_version="2.2.0",
                current_executable=current,
            )

            helper_copy = update_dir / "fusion_update_helper.ps1"
            self.assertEqual(helper_copy.read_text(encoding="utf-8"), "exit 0")
            command = popen.call_args.args[0]
            self.assertIn(str(helper_copy), command)
            self.assertIn(str(current.resolve()), command)

    def test_update_helper_script_is_pure_ascii_for_powershell_51(self) -> None:
        helper_path = Path(__file__).resolve().parents[1] / "fusion_update_helper.ps1"
        raw = helper_path.read_bytes()
        try:
            raw.decode("ascii")
        except UnicodeDecodeError as exc:
            self.fail(
                f"fusion_update_helper.ps1 must stay pure ASCII so Windows PowerShell 5.1 "
                f"does not mis-decode UTF-8 without BOM as GBK: {exc}"
            )

    def test_update_helper_accepts_unicode_owned_dir_from_python(self) -> None:
        import os
        import subprocess

        if os.name != "nt":
            self.skipTest("Windows PowerShell helper test")
        helper_path = Path(__file__).resolve().parents[1] / "fusion_update_helper.ps1"
        with tempfile.TemporaryDirectory() as temp_name:
            app_dir = Path(temp_name)
            update_dir = app_dir / "更新临时文件"
            update_dir.mkdir()
            current = app_dir / "Fusion Downloader.exe"
            staged = update_dir / "Fusion.Downloader-v2.4.4.exe"
            staged.write_bytes(b"staged")
            # Intentionally omit `current` so helper stops right after passing
            # the owned-directory prefix check without launching any process.
            result = subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(helper_path),
                    "-CurrentPath",
                    str(current),
                    "-StagedPath",
                    str(staged),
                    "-ParentPid",
                    "999999",
                    "-CurrentVersion",
                    "2.4.3",
                    "-LatestVersion",
                    "2.4.4",
                ],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            log_file = app_dir / "更新日志" / "latest-update.log"
            self.assertTrue(log_file.is_file(), f"Expected Unicode 更新日志 dir; got {list(app_dir.iterdir())}")
            self.assertTrue((app_dir / "更新备份").is_dir())
            log_text = log_file.read_text(encoding="utf-8")
            self.assertIn("Current executable does not exist.", log_text)
            self.assertNotIn("outside the owned update directory", log_text)


if __name__ == "__main__":
    unittest.main()
