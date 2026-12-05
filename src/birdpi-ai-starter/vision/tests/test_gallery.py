import json
import sys
import tempfile
import unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from recognition import load_gallery, validate_person_id, enroll_folder

class FakeCV2:
    def imread(self, path): return object()
class FakeEngine:
    cv2 = FakeCV2()
    def faces(self, image): return [[1]*15]
    def embedding(self,image,face):
        class E:
            def tolist(self): return [0.1,0.2]
        return E()

class GalleryTests(unittest.TestCase):
    def test_ids(self):
        self.assertEqual(validate_person_id('buddy-1'), 'buddy-1')
        for bad in ('../abc','hello there','.secret','a'*49):
            with self.assertRaises(ValueError): validate_person_id(bad)
    def test_empty_gallery(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(load_gallery(Path(d)/'absent.json'), {})
    def test_enrollment_uses_profile_name_or_folder_name(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            for pid in ('alex','sam'):
                (root/'friends'/pid).mkdir(parents=True)
                (root/'friends'/pid/'a.jpg').write_bytes(b'fake')
            (root/'friends'/'alex'/'profile.json').write_text(json.dumps({'display_name':'Alex'}))
            out=root/'gallery.json'
            self.assertEqual(enroll_folder(FakeEngine(),root/'friends',out)['enrolled'], {'alex':1,'sam':1})
            gallery=load_gallery(out)
            self.assertEqual((gallery['alex']['display_name'],gallery['sam']['display_name']),('Alex','sam'))
            self.assertEqual(len(gallery['alex']['embeddings']),1)

    def test_group_photos_use_the_face_matching_solo_photos(self):
        class Emb:
            def __init__(self, who): self.who = who
            def tolist(self): return [self.who]
        class GroupEngine:
            class cv2:
                @staticmethod
                def imread(path): return Path(path).name
            photos = {'solo.jpg': ['jon'], 'pair.jpg': ['sara', 'jon'], 'strangers.jpg': ['a', 'b'], 'empty.jpg': []}
            def faces(self, image): return self.photos[image]
            def embedding(self, image, face): return Emb(face)
            def best_match(self, feature, gallery):
                ok = feature.who == 'jon' and gallery['jon']['embeddings'] == [['jon']]
                return {'person_id': 'jon' if ok else None, 'similarity': 0.9 if ok else 0.1, 'recognized': ok}
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            for pid, names in (('jon', GroupEngine.photos), ('sam', ['pair.jpg'])):
                (root/'friends'/pid).mkdir(parents=True)
                for name in names:
                    (root/'friends'/pid/name).write_bytes(b'fake')
            result=enroll_folder(GroupEngine(),root/'friends',root/'gallery.json')
            self.assertEqual(result['enrolled'], {'jon': 2})
            self.assertEqual(load_gallery(root/'gallery.json')['jon']['embeddings'], [['jon'], ['jon']])
            warnings='\n'.join(result['warnings'])
            for expected in ('jon/strangers.jpg: 2 faces', 'jon/empty.jpg: no face', 'sam/pair.jpg: 2 faces', 'sam: no usable'):
                self.assertIn(expected, warnings)

if __name__=='__main__': unittest.main()
