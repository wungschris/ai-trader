from __future__ import annotations

import tempfile
from pathlib import Path
from unittest import TestCase

from services.demo_execution import blend_scores
from services.local_model import FEATURES, LocalModel


def sample(gap: float, hour: float) -> dict:
    row = {name: 0.0 for name in FEATURES}
    row.update(
        gap_span_atr=gap, hour_sin=hour, retrace=0.2, stop_atr=1.2, reward_multiple=1.5
    )
    return row


class LocalModelTests(TestCase):
    def setUp(self):
        self.model = LocalModel(
            Path(tempfile.mkdtemp()) / "model.sqlite3",
            min_samples=20,
            l2=0.5,
            archive_dir=None,
        )

    def test_untrained_until_minimum_samples(self):
        self.assertIsNone(self.model.predict(sample(3.0, 0.1)))
        for i in range(10):
            self.model.add_sample(f"a{i}", sample(3.0, 0.1), 1, "test")
        self.assertIsNone(self.model.predict(sample(3.0, 0.1)))
        self.assertFalse(self.model.info()["trained"])

    def test_learns_a_separable_rule_and_persists(self):
        for i in range(30):
            self.model.add_sample(f"big{i}", sample(3.0 + i * 0.01, 0.2), 1, "test")
            self.model.add_sample(f"small{i}", sample(1.0 + i * 0.01, -0.2), 0, "test")
        self.assertFalse(self.model.add_sample("big0", sample(3.0, 0.2), 1, "test"))
        high = self.model.predict(sample(3.2, 0.2))
        low = self.model.predict(sample(0.9, -0.2))
        self.assertGreater(high, 0.8)
        self.assertLess(low, 0.2)
        info = self.model.info()
        self.assertTrue(info["trained"])
        self.assertEqual(info["samples"], 60)
        self.assertGreater(info["cv_accuracy"], 0.9)
        reloaded = LocalModel(self.model.path, min_samples=20)
        self.assertAlmostEqual(reloaded.predict(sample(3.2, 0.2)), high, places=6)


class BlendTests(TestCase):
    def test_blend_modes(self):
        self.assertEqual(blend_scores(0.6, 0.8, {}), (0.7, "jev+local"))
        self.assertEqual(blend_scores(0.6, None, {}), (0.6, "jev"))
        self.assertEqual(blend_scores(None, 0.8, {}), (0.8, "local"))
        self.assertEqual(blend_scores(None, 0.8, {"jev_required": True})[0], None)
        self.assertEqual(blend_scores(0.6, 0.8, {"score_mode": "jev"}), (0.6, "jev"))
        self.assertEqual(blend_scores(0.6, None, {"score_mode": "local"})[0], None)
        score, _ = blend_scores(0.6, 0.9, {"jev_weight": 1.0, "local_weight": 3.0})
        self.assertAlmostEqual(score, 0.825)
        self.assertEqual(blend_scores(None, None, {})[0], None)


class ArchiveTests(TestCase):
    def test_samples_are_archived_and_restored(self):
        root = Path(tempfile.mkdtemp())
        model = LocalModel(
            root / "a.sqlite3", min_samples=20, archive_dir=root / "archive"
        )
        for i in range(5):
            model.add_sample(f"k{i}", sample(2.0 + i, 0.1), i % 2, "test")
        model.fit()
        lines = (root / "archive" / "samples.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 5)
        self.assertIn("trained", (root / "archive" / "model.json").read_text())
        restored = LocalModel(
            root / "b.sqlite3", min_samples=20, archive_dir=root / "archive"
        )
        self.assertEqual(restored.sample_count(), 5)
        self.assertFalse(restored.add_sample("k0", sample(2.0, 0.1), 0, "test"))
        self.assertEqual(restored.export_archive()["samples"], 5)
        self.assertEqual(
            len((root / "archive" / "samples.jsonl").read_text().splitlines()), 5
        )
