import json
import tempfile
import unittest
from pathlib import Path

from voice_id import VoicePrints, collect, cosine, save, voiceprint


class FakeRec:
    """Each chunk is the JSON Vosk would return for a finished sentence, or b'' mid-sentence."""

    def __init__(self, final):
        self.final, self.last = final, None

    def AcceptWaveform(self, data):
        self.last = data
        return bool(data)

    def Result(self):
        return self.last

    def FinalResult(self):
        return self.final


class VoiceIdTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.friends = Path(self.tmp.name)

    def test_cosine(self):
        self.assertAlmostEqual(cosine([1, 0], [1, 0]), 1.0)
        self.assertAlmostEqual(cosine([1, 0], [0, 1]), 0.0)
        self.assertEqual(cosine([0, 0], [1, 0]), 0.0)

    def test_voiceprint_needs_enough_speech(self):
        self.assertEqual(voiceprint({'spk': [0.1], 'spk_frames': 150}), [0.1])
        for result in ({'spk': [0.1], 'spk_frames': 50}, {'spk_frames': 150}, {}):
            self.assertIsNone(voiceprint(result))

    def test_save_appends_or_replaces(self):
        self.assertEqual(save(self.friends, 'jon', [[1, 0]]), 1)
        self.assertEqual(save(self.friends, 'jon', [[0.9, 0.1]]), 2)
        self.assertEqual(save(self.friends, 'jon', [[1, 0]], replace=True), 1)
        self.assertEqual(json.loads((self.friends / 'jon' / 'voice.json').read_text())['xvectors'], [[1, 0]])

    def test_identify_needs_threshold_and_clear_winner(self):
        save(self.friends, 'jon', [[1, 0, 0]])
        save(self.friends, 'sam', [[0, 1, 0]])
        prints = VoicePrints(self.friends, threshold=0.5, margin=0.05)
        self.assertEqual(prints.identify([0.9, 0.1, 0])[0], 'jon')
        self.assertIsNone(prints.identify([0, 0, 1])[0], 'stranger')
        self.assertIsNone(prints.identify([1, 1, 0])[0], 'too close to call')
        self.assertEqual(set(prints.identify([1, 0, 0])[1]), {'jon', 'sam'})

    def test_people_without_voiceprints_are_ignored(self):
        (self.friends / 'tom').mkdir()
        (self.friends / 'tom' / 'profile.json').write_text('{}')
        self.assertEqual(VoicePrints(self.friends).load(), {})

    def test_collect_keeps_long_enough_sentences_and_the_tail(self):
        long_ = json.dumps({'text': 'hey polly roast me', 'spk': [1, 0], 'spk_frames': 200})
        short = json.dumps({'text': 'hi', 'spk': [0, 1], 'spk_frames': 30})
        tail = json.dumps({'text': 'that is all', 'spk': [0.5, 0.5], 'spk_frames': 120})
        vectors = collect(FakeRec(tail), [long_, b'', short])
        self.assertEqual(vectors, [[1, 0], [0.5, 0.5]])


if __name__ == '__main__':
    unittest.main()
