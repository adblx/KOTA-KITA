import json
import tempfile
import unittest
from pathlib import Path

from bot.kota_fm import load_stations


class KotaFMStationConfigTests(unittest.TestCase):
    def test_loads_five_configured_stations(self):
        stations = load_stations()
        self.assertEqual(len(stations), 5)
        self.assertIn("KOTA_POP", stations)
        self.assertIn("KOTA_NOSTALGIA", stations)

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
