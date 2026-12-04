"""Unit tests for saved settings management."""

from __future__ import annotations

import unittest
import shutil
from pathlib import Path
from uuid import uuid4

from core.models import AppSettings, SettingsStore


TEST_TMP_ROOT = Path(__file__).resolve().parents[1] / "data" / ".test-tmp"
TEST_TMP_ROOT.mkdir(parents=True, exist_ok=True)


class SettingsStoreSavedConfigsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = TEST_TMP_ROOT / f"settings_store_{uuid4().hex}"
        self.root.mkdir(parents=True, exist_ok=False)

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def test_named_configs_can_be_saved_listed_and_loaded(self) -> None:
        store = SettingsStore(self.root / "default_settings.json", self.root / "saved_configs")
        settings = AppSettings(symbol="YM", volume=0.25)

        saved_name = store.save_saved("london_open", settings)

        self.assertEqual(saved_name, "london_open")
        self.assertEqual(store.list_saved_configs(), ["london_open"])
        self.assertEqual(store.load_saved("london_open").symbol, "YM")
        self.assertEqual(store.load().symbol, "EURUSD")

    def test_default_name_is_reserved_for_active_config(self) -> None:
        store = SettingsStore(self.root / "default_settings.json", self.root / "saved_configs")

        with self.assertRaisesRegex(ValueError, "reserved"):
            store.save_saved("default", AppSettings())


if __name__ == "__main__":
    unittest.main()
