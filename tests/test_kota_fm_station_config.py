import json
import tempfile
import unittest
from pathlib import Path

from unittest.mock import patch, Mock

from bot import kota_fm
from bot.kota_fm import load_stations


class KotaFMStationConfigTests(unittest.TestCase):
    def test_loads_five_configured_stations(self):
        stations = load_stations()
        self.assertEqual(len(stations), 5)
        self.assertIn("KOTA_POP", stations)
        self.assertIn("KOTA_NOSTALGIA", stations)

    @patch("bot.kota_fm.subprocess.run")
    @patch("imageio_ffmpeg.get_ffmpeg_exe", return_value="/bundled/ffmpeg")
    def test_uses_bundled_ffmpeg_by_default(self, _get_ffmpeg, run):
        run.return_value = Mock(stdout="ffmpeg version test")
        with patch.object(kota_fm, "FFMPEG_PATH", ""):
            self.assertEqual(kota_fm.resolve_ffmpeg_path(), "/bundled/ffmpeg")
        run.assert_called_once_with(
            ["/bundled/ffmpeg", "-version"],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )

    @patch("bot.kota_fm.subprocess.run")
    @patch("imageio_ffmpeg.get_ffmpeg_exe", return_value="/bundled/ffmpeg")
    def test_falls_back_to_bundled_ffmpeg_when_override_is_missing(self, _get_ffmpeg, run):
        run.side_effect = [FileNotFoundError("ffmpeg not found"), Mock(stdout="ffmpeg version test")]
        with patch.object(kota_fm, "FFMPEG_PATH", "ffmpeg"):
            self.assertEqual(kota_fm.resolve_ffmpeg_path(), "/bundled/ffmpeg")
        self.assertEqual(run.call_count, 2)

    def test_rejects_non_https_streams(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "stations.json"
            path.write_text(json.dumps({
                "TEST": {
                    "name": "Test",
                    "stream_url": "http://example.com/radio",
                    "website": "https://example.com",
                }
            }), encoding="utf-8")
            with self.assertRaises(RuntimeError):
                load_stations(path)

    def test_rejects_more_than_fifteen_station_buttons(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "stations.json"
            data = {
                f"STATION_{index}": {
                    "name": f"Station {index}",
                    "stream_url": f"https://radio{index}.example.com/live",
                    "website": f"https://radio{index}.example.com",
                }
                for index in range(16)
            }
            path.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaises(RuntimeError):
                load_stations(path)


if __name__ == "__main__":
    unittest.main()
