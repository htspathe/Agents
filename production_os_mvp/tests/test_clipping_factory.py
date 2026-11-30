import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import clipping_factory


class ClippingFactoryUnitTests(unittest.TestCase):
    def test_validate_segments_accepts_multiple_valid_clips(self):
        result = clipping_factory.validate_segments([
            {"start": 1, "end": 12, "label": "Hook"},
            {"start": 20, "end": 48, "label": "Conclusion"},
        ], source_duration=60)
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0]["label"], "Hook")

    def test_validate_segments_rejects_invalid_ranges_and_limits(self):
        with self.assertRaises(ValueError):
            clipping_factory.validate_segments([{"start": 10, "end": 5}])
        with self.assertRaises(ValueError):
            clipping_factory.validate_segments([{"start": 0, "end": 121}])
        with self.assertRaises(ValueError):
            clipping_factory.validate_segments([{"start": 0, "end": 5}] * 11)
        with self.assertRaises(ValueError):
            clipping_factory.validate_segments([{"start": 0, "end": 80}], source_duration=60)

    def test_candidate_suggestions_are_bounded_and_labelled(self):
        cues = []
        for index in range(30):
            start = index * 2.0
            text = "Pourquoi cette méthode fonctionne ? Voici une erreur à éviter."
            cues.append({"start": start, "end": start + 1.8, "text": text})
        result = clipping_factory.suggest_clips(cues, 60, limit=5)
        self.assertLessEqual(len(result), 5)
        self.assertTrue(all(0 <= item["start"] < item["end"] <= 60 for item in result))
        self.assertTrue(all(item["score"] <= 100 for item in result))
        self.assertTrue(all(item["id"].startswith("candidate-") for item in result))

    def test_sidecar_srt_is_shifted_to_clip_time_zero(self):
        cues = [
            {"start": 9.0, "end": 11.0, "text": "Avant le clip"},
            {"start": 10.5, "end": 13.0, "text": "Dans le clip"},
            {"start": 14.0, "end": 15.0, "text": "Après le clip"},
        ]
        srt = clipping_factory._sidecar_srt(cues, 10.0, 14.0)
        self.assertIn("00:00:00,500 --> 00:00:03,000", srt)
        self.assertIn("Dans le clip", srt)
        self.assertNotIn("Après le clip", srt)

    def test_status_does_not_require_whisper_for_manual_clipping(self):
        status = clipping_factory.get_status()
        self.assertIn("ffmpeg_ready", status)
        self.assertIn("transcription_ready", status)
        self.assertEqual(status["publication"], "disabled")


if __name__ == "__main__":
    unittest.main()
