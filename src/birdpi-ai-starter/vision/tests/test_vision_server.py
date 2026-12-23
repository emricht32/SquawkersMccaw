import json
import sys
import tempfile
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from recognition import load_gallery
from vision_server import Presence, Vision, startup_wait


def face(x, size):
    return [x, 0, size, size] + [0] * 11


class FakeCV2:
    def __init__(self):
        self.written = []

    def imread(self, path):
        return 'photo'

    def imwrite(self, path, frame):
        self.written.append(path)
        Path(path).write_bytes(b'jpg')
        return True


class FakeEngine:
    """Frames are lists of (person_id or None, size); embeddings carry the person through."""

    def __init__(self):
        self.cv2 = FakeCV2()

    def faces(self, frame):
        if frame == 'photo':
            return [face(0, 50)]
        return [face(i, size) + [pid] for i, (pid, size) in enumerate(frame)]

    def embedding(self, frame, f):
        class E:
            def tolist(self):
                return [0.1, 0.2]
        e = E()
        e.pid = f[15] if len(f) > 15 else None
        return e

    def best_match(self, feature, gallery):
        pid = feature.pid if feature.pid in gallery else None
        return {'person_id': pid, 'similarity': 0.8 if pid else 0.1, 'recognized': pid is not None}


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


class PresenceTest(unittest.TestCase):
    def test_people_expire_after_hold(self):
        p = Presence(hold_s=8)
        p.update(0, [{'person_id': 'jon', 'display_name': 'Jon', 'size': 10}])
        self.assertEqual([x['person_id'] for x in p.snapshot(8)['people']], ['jon'])
        self.assertEqual(p.snapshot(9), {'people': [], 'closest': None})

    def test_closest_is_biggest_face_and_unknown_means_no_name(self):
        p = Presence()
        p.update(0, [{'person_id': 'jon', 'display_name': 'Jon', 'size': 10},
                     {'person_id': 'sam', 'display_name': 'Sam', 'size': 40}])
        self.assertEqual(p.snapshot(1)['closest'], 'sam')
        p.update(2, [{'person_id': None, 'display_name': None, 'size': 90},
                     {'person_id': 'jon', 'display_name': 'Jon', 'size': 10}])
        snap = p.snapshot(3)
        self.assertIsNone(snap['closest'])
        self.assertEqual({x['person_id'] for x in snap['people']}, {'jon', 'sam'})

    def test_empty_frames_keep_recent_people(self):
        p = Presence()
        p.update(0, [{'person_id': 'jon', 'display_name': 'Jon', 'size': 10}])
        p.update(3, [])
        self.assertEqual(p.snapshot(4)['closest'], 'jon')


class VisionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.friends, self.gallery = root / 'friends', root / 'gallery.json'
        self.friends.mkdir()
        self.gallery.write_text(json.dumps({'version': 1, 'people': {
            'jon': {'display_name': 'Jon', 'embeddings': [[0.1]]}}}))
        self.clock = Clock()
        self.vision = Vision(FakeEngine(), self.gallery, self.friends, clock=self.clock, sleep=lambda s: None)

    def test_process_names_known_faces_only(self):
        faces = self.vision.process([('jon', 30), ('stranger', 60)])
        self.assertEqual([(f['person_id'], f['display_name']) for f in faces], [('jon', 'Jon'), (None, None)])
        people = self.vision.people()
        self.assertEqual([p['display_name'] for p in people['people']], ['Jon'])
        self.assertIsNone(people['closest'])
        self.assertEqual(people['faces_in_view'], 2)

    def test_gallery_reloads_when_file_changes(self):
        self.vision.process([('sam', 30)])
        self.assertEqual(self.vision.people()['people'], [])
        self.gallery.write_text(json.dumps({'version': 1, 'people': {
            'sam': {'display_name': 'Sam', 'embeddings': [[0.1]]}}}))
        self.vision.gallery_mtime = -1
        self.vision.process([('sam', 30)])
        self.assertEqual(self.vision.people()['closest'], 'sam')

    def test_enroll_saves_single_face_photos_and_rebuilds(self):
        frames = iter([[('a', 1), ('b', 1)], 'photo', [], 'photo', 'photo'])
        result = self.vision.enroll(lambda: next(frames), 'sam', 'Sam', photos=3)
        self.assertEqual(result['photos_saved'], 3)
        self.assertEqual(len(list((self.friends / 'sam').glob('cam-*.jpg'))), 3)
        self.assertEqual(json.loads((self.friends / 'sam' / 'profile.json').read_text()), {'display_name': 'Sam'})
        self.assertEqual(load_gallery(self.gallery)['sam']['display_name'], 'Sam')

    def test_enroll_gives_up_without_a_face(self):
        result = self.vision.enroll(lambda: [], 'sam', None, photos=2)
        self.assertEqual(result['photos_saved'], 0)
        self.assertNotIn('sam', result['enrolled'])

    def test_enroll_keeps_existing_name_when_none_given(self):
        (self.friends / 'sam').mkdir()
        (self.friends / 'sam' / 'profile.json').write_text(json.dumps({'display_name': 'Samantha'}))
        self.vision.enroll(lambda: 'photo', 'sam', None, photos=1)
        self.assertEqual(load_gallery(self.gallery)['sam']['display_name'], 'Samantha')

    def test_enroll_rejects_bad_input(self):
        for args in (('../x', None, 1), ('sam', '', 1), ('sam', 'x' * 71, 1), ('sam', None, 0), ('sam', None, 21)):
            with self.assertRaises(ValueError, msg=args):
                self.vision.enroll(lambda: 'photo', *args)
        self.assertFalse((self.friends / 'sam').exists())

    def test_pause_keeps_people_present_until_resume(self):
        self.vision.process([('jon', 30)])
        self.vision.pause(30)
        self.clock.t += 20
        people = self.vision.people()
        self.assertTrue(people['paused'])
        self.assertEqual([p['person_id'] for p in people['people']], ['jon'])
        self.vision.resume()
        self.assertFalse(self.vision.is_paused())
        self.clock.t += 5
        self.assertEqual([p['person_id'] for p in self.vision.people()['people']], ['jon'])
        self.clock.t += 5
        self.assertEqual(self.vision.people()['people'], [])

    def test_pause_ends_by_itself(self):
        self.vision.pause(10)
        self.assertTrue(self.vision.is_paused())
        self.clock.t += 10
        self.assertFalse(self.vision.is_paused())

    def test_pause_length_is_limited(self):
        for seconds in (0, -1, 121):
            with self.assertRaises(ValueError, msg=seconds):
                self.vision.pause(seconds)
        self.assertFalse(self.vision.is_paused())


class StartupWaitTest(unittest.TestCase):
    def uptime(self, text):
        f = tempfile.NamedTemporaryFile('w', delete=False)
        f.write(text)
        f.close()
        self.addCleanup(Path(f.name).unlink)
        return f.name

    def test_waits_only_until_boot_has_settled(self):
        self.assertEqual(startup_wait(90, self.uptime('30.5 100.0\n')), 59.5)
        self.assertEqual(startup_wait(90, self.uptime('600.0 100.0\n')), 0.0)

    def test_unknown_uptime_never_blocks(self):
        self.assertEqual(startup_wait(90, '/nonexistent/uptime'), 0.0)
        self.assertEqual(startup_wait(90, self.uptime('garbage')), 0.0)


if __name__ == '__main__':
    unittest.main()
