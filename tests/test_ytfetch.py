"""Unit tests for config, downloader, and folder_picker modules."""

from __future__ import annotations

import contextlib
import io
import os
import tempfile
import unittest
import zipfile
from types import SimpleNamespace
from unittest.mock import patch

import app as ytf_app
import auth
import config
import downloader
import folder_picker
import player


class TestConfig(unittest.TestCase):
    """Tests for persistent DownloadSettings and config.json helpers."""

    def test_save_and_load_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "config.json")
            settings = config.load_settings(cfg_path)
            self.assertTrue(os.path.exists(cfg_path))
            self.assertEqual(settings.audio_format, "mp3")

            settings.audio_format = "flac"
            settings.audio_quality = "320"
            settings.download_playlist = True
            settings.playlist_max_items = 15
            settings.embed_metadata = False
            settings.crop_thumbnail_square = False
            settings.add_recent_dir(tmpdir)
            config.save_settings(settings, cfg_path)

            reloaded = config.load_settings(cfg_path)
            self.assertEqual(reloaded.audio_format, "flac")
            self.assertEqual(reloaded.audio_quality, "320")
            self.assertTrue(reloaded.download_playlist)
            self.assertEqual(reloaded.playlist_max_items, 15)
            self.assertFalse(reloaded.embed_metadata)
            self.assertFalse(reloaded.crop_thumbnail_square)
            self.assertEqual(reloaded.recent_dirs[0], os.path.normpath(tmpdir))

    def test_recent_dirs_dedup_and_limit(self) -> None:
        settings = config.DownloadSettings(download_dir=r"C:\Temp\A")
        for i in range(10):
            settings.add_recent_dir(rf"C:\Temp\Dir{i}", max_items=6)
        self.assertEqual(len(settings.recent_dirs), 6)
        self.assertEqual(settings.recent_dirs[0], os.path.normpath(r"C:\Temp\Dir9"))

        settings.add_recent_dir(r"c:\temp\dir7", max_items=6)
        self.assertEqual(len(settings.recent_dirs), 6)
        self.assertEqual(settings.recent_dirs[0], os.path.normpath(r"c:\temp\dir7"))

    def test_reset_settings(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "config.json")
            modified = config.DownloadSettings(audio_format="opus", download_playlist=True)
            config.save_settings(modified, cfg_path)

            reset = config.reset_settings(cfg_path)
            self.assertEqual(reset.audio_format, "mp3")
            self.assertFalse(reset.download_playlist)

    def test_env_var_overrides(self) -> None:
        with patch.dict(os.environ, {"YTFETCH_DOWNLOAD_DIR": "/downloads", "YTFETCH_COOKIES_PATH": "/data/cookies.txt"}):
            self.assertEqual(config.get_default_download_dir(), os.path.normpath("/downloads"))
            self.assertEqual(config.resolve_cookies_path(), os.path.normpath("/data/cookies.txt"))

    def test_delivery_mode_validation_and_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "config.json")
            settings = config.DownloadSettings(delivery_mode="client")
            config.save_settings(settings, cfg_path)
            loaded = config.load_settings(cfg_path)
            self.assertEqual(loaded.delivery_mode, "client")

            invalid = config.DownloadSettings.from_dict({"delivery_mode": "invalid_mode"})
            self.assertEqual(invalid.delivery_mode, "local")

    def test_history_persistence_and_clear(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            hist_path = os.path.join(tmpdir, "history.json")
            self.assertEqual(config.load_history(hist_path), [])

            entries = [
                {
                    "title": f"Song {i}",
                    "format": "MP3",
                    "download_dir": tmpdir,
                    "status": "success",
                    "download_token": f"tok-{i}",
                    "download_filename": f"song-{i}.mp3",
                    "timestamp": "03/12/2026 23:00",
                }
                for i in range(5)
            ]
            config.save_history(entries, hist_path, max_items=3)
            # In-memory entries remain untouched
            self.assertIn("download_token", entries[0])

            loaded = config.load_history(hist_path)
            self.assertEqual(len(loaded), 3)
            self.assertEqual(loaded[0]["title"], "Song 0")
            self.assertNotIn("download_token", loaded[0])
            self.assertNotIn("download_filename", loaded[0])

            # Corrupt JSON falls back cleanly
            with open(hist_path, "w", encoding="utf-8") as fh:
                fh.write("{not valid json")
            self.assertEqual(config.load_history(hist_path), [])

            config.clear_history(hist_path)
            self.assertEqual(config.load_history(hist_path), [])


class TestDownloader(unittest.TestCase):
    """Tests for yt-dlp option building and URL helpers."""

    def test_single_mp3_full_metadata_and_square_crop(self) -> None:
        settings = config.DownloadSettings(
            download_dir=r"C:\Music\Test",
            audio_format="mp3",
            audio_quality="192",
            download_playlist=False,
            embed_metadata=True,
            embed_thumbnail=True,
            crop_thumbnail_square=True,
        )
        opts = downloader.build_ydl_opts(settings, is_playlist=False)
        self.assertTrue(opts["noplaylist"])
        self.assertTrue(opts["noprogress"])
        self.assertTrue(opts["writethumbnail"])
        keys = [pp["key"] for pp in opts["postprocessors"]]
        self.assertEqual(
            keys,
            ["FFmpegExtractAudio", "FFmpegMetadata", "FFmpegThumbnailsConvertor", "EmbedThumbnail"],
        )
        self.assertIn("ThumbnailsConvertor", opts["postprocessor_args"])
        self.assertNotIn("%(playlist_title", opts["outtmpl"])

    def test_playlist_mode_subfolder_and_limit(self) -> None:
        settings = config.DownloadSettings(
            download_dir=r"C:\Music\Test",
            download_playlist=True,
            playlist_subfolder=True,
            playlist_max_items=10,
        )
        opts_pl = downloader.build_ydl_opts(settings, is_playlist=True)
        self.assertFalse(opts_pl["noplaylist"])
        self.assertEqual(opts_pl["playlistend"], 10)
        self.assertTrue(opts_pl["ignoreerrors"])
        self.assertIn("%(playlist_title,Playlist)s", opts_pl["outtmpl"])

        # Single video downloaded while playlist mode is ON must NOT create NA/ subfolder
        opts_single = downloader.build_ydl_opts(settings, is_playlist=False)
        self.assertNotIn("%(playlist_title", opts_single["outtmpl"])

    def test_metadata_and_thumbnail_disabled(self) -> None:
        settings = config.DownloadSettings(
            download_dir=r"C:\Music\Test",
            embed_metadata=False,
            embed_thumbnail=False,
        )
        opts = downloader.build_ydl_opts(settings)
        keys = [pp["key"] for pp in opts["postprocessors"]]
        self.assertEqual(keys, ["FFmpegExtractAudio"])
        self.assertNotIn("writethumbnail", opts)

    def test_wav_skips_thumbnail_and_bitrate(self) -> None:
        settings = config.DownloadSettings(
            download_dir=r"C:\Music\Test",
            audio_format="wav",
            audio_quality="320",
            embed_thumbnail=True,
        )
        opts = downloader.build_ydl_opts(settings)
        keys = [pp["key"] for pp in opts["postprocessors"]]
        self.assertNotIn("EmbedThumbnail", keys)
        self.assertNotIn("writethumbnail", opts)
        self.assertNotIn("preferredquality", opts["postprocessors"][0])

    def test_cookies_and_player_client(self) -> None:
        settings_default = config.DownloadSettings(
            download_dir=r"C:\Music\Test",
            player_client="default",
            use_cookies=True,
        )
        opts = downloader.build_ydl_opts(settings_default)
        self.assertNotIn("extractor_args", opts)
        if os.path.exists(config.COOKIES_PATH):
            self.assertEqual(opts.get("cookiefile"), config.COOKIES_PATH)

    def test_url_has_playlist_param(self) -> None:
        self.assertFalse(downloader.url_has_playlist_param("https://www.youtube.com/watch?v=dQw4w9WgXcQ"))
        self.assertTrue(downloader.url_has_playlist_param("https://www.youtube.com/watch?v=abc&list=PL123"))
        self.assertTrue(downloader.url_has_playlist_param("https://music.youtube.com/watch?v=abc&list=RDAMVMabc"))
        self.assertTrue(downloader.url_has_playlist_param("https://www.youtube.com/playlist?list=PL123"))


class TestFolderPickerHelpers(unittest.TestCase):
    """Tests for pure filesystem helpers used by FolderPickerDialog."""

    def test_list_create_parent_and_breadcrumbs(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            created, err = folder_picker.create_subdirectory(tmpdir, "My Music", root_dir=tmpdir)
            self.assertIsNone(err)
            self.assertIsNotNone(created)
            self.assertTrue(os.path.isdir(created))

            # Hidden folder should be ignored by list_subdirectories
            os.makedirs(os.path.join(tmpdir, ".hidden"), exist_ok=True)
            dirs, list_err = folder_picker.list_subdirectories(tmpdir, root_dir=tmpdir)
            self.assertIsNone(list_err)
            self.assertEqual(dirs, ["My Music"])

            # Invalid name rejected
            bad_path, bad_err = folder_picker.create_subdirectory(tmpdir, "bad:name", root_dir=tmpdir)
            self.assertIsNone(bad_path)
            self.assertIsNotNone(bad_err)

            # Parent and breadcrumbs confined to root_dir
            parent = folder_picker.get_parent_dir(created, root_dir=tmpdir)
            self.assertEqual(os.path.normcase(parent), os.path.normcase(os.path.realpath(tmpdir)))
            clamped_parent = folder_picker.get_parent_dir(tmpdir, root_dir=tmpdir)
            self.assertEqual(os.path.normcase(clamped_parent), os.path.normcase(os.path.realpath(tmpdir)))

            crumbs = folder_picker.get_breadcrumbs(created, root_dir=tmpdir)
            self.assertTrue(len(crumbs) >= 2)
            self.assertEqual(crumbs[-1][0], "My Music")
            self.assertEqual(os.path.normcase(crumbs[-1][1]), os.path.normcase(os.path.realpath(created)))


class TestAppExplorerHelpers(unittest.TestCase):
    """Tests for Windows Explorer and desktop detection helpers in app.py."""

    def test_empty_path_rejected(self) -> None:
        ok, msg = ytf_app._open_folder_in_explorer("")
        self.assertFalse(ok)
        self.assertIn("Nessuna cartella", msg)

    def test_isolated_desktop_returns_helpful_message(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            with (
                patch.dict(os.environ, {"YTFETCH_DOWNLOAD_DIR": tmpdir}),
                patch.object(ytf_app.os, "name", "nt"),
                patch.object(ytf_app, "_is_interactive_windows_desktop", return_value=False),
            ):
                ok, msg = ytf_app._open_folder_in_explorer(tmpdir)
            self.assertFalse(ok)
            self.assertIn("start-ytfetch.bat", msg)

    def test_interactive_desktop_launches_explorer(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            with (
                patch.dict(os.environ, {"YTFETCH_DOWNLOAD_DIR": tmpdir}),
                patch.object(ytf_app.os, "name", "nt"),
                patch.object(ytf_app, "_is_interactive_windows_desktop", return_value=True),
                patch.object(ytf_app.subprocess, "Popen") as mock_popen,
            ):
                ok, msg = ytf_app._open_folder_in_explorer(tmpdir)
            self.assertTrue(ok)
            expected = os.path.realpath(os.path.abspath(os.path.normpath(tmpdir)))
            self.assertIn(expected, msg)
            mock_popen.assert_called_once()
            self.assertEqual(mock_popen.call_args[0][0], ["explorer.exe", expected])


class TestClientDeliveryHelpers(unittest.TestCase):
    """Tests for client file packaging and temporary artifact cleanup."""

    def test_prepare_client_artifact_single_and_zip(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            file_one = os.path.join(tmpdir, "track1.mp3")
            with open(file_one, "wb") as fh:
                fh.write(b"audio1")

            artifact_path, filename, zip_temp = downloader.prepare_client_artifact([file_one], "Track 1")
            self.assertEqual(artifact_path, os.path.abspath(file_one))
            self.assertEqual(filename, "track1.mp3")
            self.assertIsNone(zip_temp)

            sub_dir = os.path.join(tmpdir, "sub")
            os.makedirs(sub_dir, exist_ok=True)
            file_dup = os.path.join(sub_dir, "track1.mp3")
            with open(file_dup, "wb") as fh:
                fh.write(b"audio2")

            zip_path, zip_name, created_temp = downloader.prepare_client_artifact(
                [file_one, file_dup],
                "My: Playlist?",
                temp_dir=os.path.join(tmpdir, "outzip"),
            )
            self.assertIsNotNone(created_temp)
            self.assertTrue(os.path.isfile(zip_path))
            self.assertEqual(zip_name, "My_ Playlist_.zip")
            with zipfile.ZipFile(zip_path, "r") as zf:
                names = zf.namelist()
                self.assertEqual(len(names), 2)
                self.assertIn("track1.mp3", names)
                self.assertIn("track1 (1).mp3", names)

    def test_register_and_cleanup_expired_client_files(self) -> None:
        with tempfile.TemporaryDirectory() as perm_dir:
            perm_file = os.path.join(perm_dir, "keep.mp3")
            with open(perm_file, "wb") as fh:
                fh.write(b"keep")
            temp_dl_dir = tempfile.mkdtemp(prefix="ytfetch_test_dl_")
            temp_file = os.path.join(temp_dl_dir, "temp.mp3")
            with open(temp_file, "wb") as fh:
                fh.write(b"temp")

            tok = ytf_app._register_client_artifact(temp_file, "temp.mp3", [temp_dl_dir])
            with ytf_app.CLIENT_FILES_LOCK:
                ytf_app.PENDING_CLIENT_FILES[tok]["created_at"] -= ytf_app.CLIENT_FILE_TTL_SECONDS + 10

            ytf_app._cleanup_expired_client_files()
            self.assertFalse(os.path.exists(temp_dl_dir))
            self.assertTrue(os.path.isfile(perm_file))


class TestClientLoggingHelpers(unittest.TestCase):
    """Tests for device/IP parsing and structured terminal logging."""

    def test_parse_device_label(self) -> None:
        self.assertEqual(
            ytf_app._parse_device_label(
                "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148 Safari/604.1"
            ),
            "iPhone (Safari)",
        )
        self.assertEqual(
            ytf_app._parse_device_label(
                "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 Chrome/124.0.0.0 Mobile Safari/537.36"
            ),
            "Android (Chrome)",
        )
        self.assertEqual(
            ytf_app._parse_device_label(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36 Edg/124.0.0.0"
            ),
            "Windows (Edge)",
        )
        self.assertEqual(ytf_app._parse_device_label("curl/8.4.0"), "curl")
        self.assertEqual(ytf_app._parse_device_label(""), "Unknown")

    def test_extract_client_info_and_log_event(self) -> None:
        req = SimpleNamespace(
            headers={
                "user-agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) Safari/604.1",
            },
            client=SimpleNamespace(host="172.20.10.4"),
        )
        info = ytf_app._extract_client_info(req, client_id="abcdef1234567890")
        self.assertEqual(info["ip"], "172.20.10.4")
        self.assertEqual(info["device"], "iPhone (Safari)")
        self.assertEqual(info["id"], "abcdef12")
        self.assertEqual(info["label"], "172.20.10.4 | iPhone (Safari) | id:abcdef12")

        # X-Forwarded-For takes precedence when behind a proxy/tunnel
        req_xff = SimpleNamespace(
            headers={"x-forwarded-for": "192.168.1.50, 10.0.0.1", "user-agent": "curl/8.4.0"},
            client=SimpleNamespace(host="127.0.0.1"),
        )
        info_xff = ytf_app._extract_client_info(req_xff)
        self.assertEqual(info_xff["ip"], "192.168.1.50")
        self.assertEqual(info_xff["id"], "api")

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            ytf_app._log_event("DOWNLOAD", info, "Avvio test")
        line = buf.getvalue().strip()
        self.assertIn("[DOWNLOAD]", line)
        self.assertIn("172.20.10.4 | iPhone (Safari) | id:abcdef12 -> Avvio test", line)


class TestPlayerEngine(unittest.TestCase):
    """Tests for lightweight audio scanning, sorting, filtering, and player state persistence."""

    def test_scan_filter_and_sort_tracks(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            sub = os.path.join(tmpdir, "SubAlbum")
            os.makedirs(sub, exist_ok=True)
            f_root = os.path.join(tmpdir, "Beta Track.mp3")
            f_sub = os.path.join(sub, "Alpha Track.flac")
            f_ignored = os.path.join(tmpdir, "notes.txt")
            for p in (f_root, f_sub, f_ignored):
                with open(p, "wb") as fh:
                    fh.write(b"dummy")

            # Non-recursive should only see root mp3
            tracks_flat, err_flat = player.scan_audio_folder(tmpdir, recursive=False, allowed_root=tmpdir)
            self.assertIsNone(err_flat)
            self.assertEqual(len(tracks_flat), 1)
            self.assertEqual(tracks_flat[0].title, "Beta Track")

            # Recursive should see both mp3 and flac, ignoring .txt
            tracks_rec, err_rec = player.scan_audio_folder(tmpdir, recursive=True, allowed_root=tmpdir)
            self.assertIsNone(err_rec)
            self.assertEqual(len(tracks_rec), 2)

            sorted_alpha = player.sort_tracks(tracks_rec, sort_by="title", descending=False)
            self.assertEqual([t.title for t in sorted_alpha], ["Alpha Track", "Beta Track"])

            sorted_desc = player.sort_tracks(tracks_rec, sort_by="title", descending=True)
            self.assertEqual([t.title for t in sorted_desc], ["Beta Track", "Alpha Track"])

            filtered_q = player.filter_tracks(tracks_rec, query="alpha")
            self.assertEqual([t.title for t in filtered_q], ["Alpha Track"])

            favs = {sorted_alpha[1].track_id}
            filtered_fav = player.filter_tracks(tracks_rec, favorites_only=True, favorite_ids=favs)
            self.assertEqual([t.title for t in filtered_fav], ["Beta Track"])

            # Missing folder error
            missing_tracks, missing_err = player.scan_audio_folder(os.path.join(tmpdir, "nope"), allowed_root=tmpdir)
            self.assertEqual(missing_tracks, [])
            self.assertIsNotNone(missing_err)

    def test_player_state_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = os.path.join(tmpdir, "player_state.json")
            initial = config.load_player_state(state_path, default_dir=tmpdir)
            self.assertEqual(initial["player_dir"], os.path.normpath(tmpdir))
            self.assertTrue(initial["recursive"])

            initial["sort_by"] = "recent"
            initial["sort_desc"] = True
            initial["favorites"] = ["abc123def456"]
            config.save_player_state(initial, state_path)

            reloaded = config.load_player_state(state_path, default_dir=tmpdir)
            self.assertEqual(reloaded["sort_by"], "recent")
            self.assertTrue(reloaded["sort_desc"])
            self.assertEqual(reloaded["favorites"], ["abc123def456"])

            with open(state_path, "w", encoding="utf-8") as fh:
                fh.write("{corrupt")
            fallback = config.load_player_state(state_path, default_dir=tmpdir)
            self.assertEqual(fallback["sort_by"], "title")


class TestAuthAndSecurity(unittest.TestCase):
    """Tests for authentication, localhost-only user checks, and Music root jail."""

    def test_user_lifecycle_and_session_tokens(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            users_path = os.path.join(tmpdir, "users.json")
            secret = b"test-secret-bytes-0123456789abcdef"

            self.assertFalse(auth.has_any_users(users_path))
            ok, _ = auth.create_user("LoryAdmin", "pass1234", path=users_path)
            self.assertTrue(ok)
            self.assertTrue(auth.has_any_users(users_path))

            # Duplicate (case-insensitive) rejected
            dup_ok, _ = auth.create_user("loryadmin", "otherpass", path=users_path)
            self.assertFalse(dup_ok)

            # Invalid username/password rejected
            bad_u, _ = auth.create_user("x", "pass1234", path=users_path)
            self.assertFalse(bad_u)
            bad_p, _ = auth.create_user("ValidUser", "12", path=users_path)
            self.assertFalse(bad_p)

            # Authenticate
            self.assertEqual(auth.authenticate_user("loryadmin", "pass1234", path=users_path), "LoryAdmin")
            self.assertIsNone(auth.authenticate_user("LoryAdmin", "wrong", path=users_path))

            # Session token sign & verify
            tok = auth.create_session_token("LoryAdmin", secret=secret, ttl_seconds=600)
            self.assertEqual(auth.verify_session_token(tok, users_path=users_path, secret=secret), "LoryAdmin")
            self.assertIsNone(auth.verify_session_token(tok + "tamper", users_path=users_path, secret=secret))

            # Create second user, then delete first -> token revoked immediately
            ok2, _ = auth.create_user("GuestUser", "guest1234", path=users_path)
            self.assertTrue(ok2)
            del_ok, _ = auth.delete_user("LoryAdmin", path=users_path)
            self.assertTrue(del_ok)
            self.assertIsNone(auth.verify_session_token(tok, users_path=users_path, secret=secret))

            # Cannot delete last remaining user
            last_del, _ = auth.delete_user("GuestUser", path=users_path)
            self.assertFalse(last_del)

    def test_is_localhost_request_blocks_remote_and_spoofed_proxy_headers(self) -> None:
        req_local = SimpleNamespace(headers={}, client=SimpleNamespace(host="127.0.0.1"))
        self.assertTrue(auth.is_localhost_request(req_local))

        req_lan = SimpleNamespace(headers={}, client=SimpleNamespace(host="192.168.1.25"))
        self.assertFalse(auth.is_localhost_request(req_lan))

        req_spoof = SimpleNamespace(
            headers={"x-forwarded-for": "172.20.10.2"},
            client=SimpleNamespace(host="127.0.0.1"),
        )
        self.assertFalse(auth.is_localhost_request(req_spoof))

    def test_music_root_jail_blocks_escape(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            music_dir = os.path.join(tmpdir, "Music")
            outside_dir = os.path.join(tmpdir, "SecretDocs")
            sub_music = os.path.join(music_dir, "HipHop")
            os.makedirs(sub_music, exist_ok=True)
            os.makedirs(outside_dir, exist_ok=True)

            self.assertTrue(config.is_path_within_root(music_dir, music_dir))
            self.assertTrue(config.is_path_within_root(sub_music, music_dir))
            self.assertFalse(config.is_path_within_root(outside_dir, music_dir))
            self.assertFalse(
                config.is_path_within_root(os.path.join(music_dir, "..", "SecretDocs"), music_dir)
            )

            _, picker_err = folder_picker.list_subdirectories(outside_dir, root_dir=music_dir)
            self.assertIsNotNone(picker_err)

            tracks, scan_err = player.scan_audio_folder(outside_dir, allowed_root=music_dir)
            self.assertEqual(tracks, [])
            self.assertIsNotNone(scan_err)


if __name__ == "__main__":
    unittest.main()
