"""Unit tests for config, downloader, and folder_picker modules."""

from __future__ import annotations

import os
import tempfile
import unittest
from unittest.mock import patch

import config
import downloader
import folder_picker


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
            created, err = folder_picker.create_subdirectory(tmpdir, "My Music")
            self.assertIsNone(err)
            self.assertIsNotNone(created)
            self.assertTrue(os.path.isdir(created))

            # Hidden folder should be ignored by list_subdirectories
            os.makedirs(os.path.join(tmpdir, ".hidden"), exist_ok=True)
            dirs, list_err = folder_picker.list_subdirectories(tmpdir)
            self.assertIsNone(list_err)
            self.assertEqual(dirs, ["My Music"])

            # Invalid name rejected
            bad_path, bad_err = folder_picker.create_subdirectory(tmpdir, "bad:name")
            self.assertIsNone(bad_path)
            self.assertIsNotNone(bad_err)

            # Parent and breadcrumbs
            parent = folder_picker.get_parent_dir(created)
            self.assertEqual(os.path.normcase(parent), os.path.normcase(os.path.normpath(tmpdir)))

            crumbs = folder_picker.get_breadcrumbs(created)
            self.assertTrue(len(crumbs) >= 2)
            self.assertEqual(crumbs[-1][0], "My Music")
            self.assertEqual(os.path.normcase(crumbs[-1][1]), os.path.normcase(created))


if __name__ == "__main__":
    unittest.main()
