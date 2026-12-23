import json,sqlite3,unittest
from chirp_engine import connect,validate,import_file,select,record,last_heard
from pathlib import Path

SAMPLE=Path(__file__).resolve().parents[1]/'examples/sample_chirps.json'
GREETINGS=Path(__file__).resolve().parents[1]/'libraries/polly_greetings.json'
class ChirpTests(unittest.TestCase):
    def setUp(self):
        self.db=connect(':memory:');import_file(self.db,SAMPLE)
    def test_import(self):self.assertEqual(self.db.execute('select count(*) from chirps').fetchone()[0],3)
    def test_hat(self):
        ch=select(self.db,'jose',['hat'],[], 's1',seed=7)
        self.assertIsNotNone(ch)
    def test_polly_requires_adult(self):self.assertIsNone(select(self.db,'polly',['direct_insult'],[], 's1'))
    def test_polly_valid(self):self.assertIsNotNone(select(self.db,'polly',['adult_mode','direct_insult'],[], 's1'))
    def test_no_repeats(self):
        ch=select(self.db,'polly',['adult_mode','direct_insult'],['guest7'],'s1')
        record(self.db,ch,'s1',['guest7'])
        self.assertIsNone(select(self.db,'polly',['adult_mode','direct_insult'],['guest7'],'s2'))
    def test_polly_dialogue_rejected(self):
        ch=json.loads(self.db.execute("select body from chirps where speaker='polly'").fetchone()[0]);ch['dialogue']=[{'speaker':'polly','text':ch['text']}]
        with self.assertRaises(ValueError):validate(ch)
    def test_no_main_mentions_polly(self):
        ch=json.loads(self.db.execute("select body from chirps where speaker='jose' limit 1").fetchone()[0]);ch['text']='Hello Polly'
        with self.assertRaises(ValueError):validate(ch)
    def test_main_bird_no_polly_dialogue(self):
        ch=json.loads(self.db.execute("select body from chirps where speaker='jose' limit 1").fetchone()[0]);ch['type']='banter';ch['dialogue']=[{'speaker':'jose','text':ch['text']},{'speaker':'polly','text':'Hi'}]
        with self.assertRaises(ValueError):validate(ch)
    def test_last_heard(self):
        self.assertIsNone(last_heard(self.db,'guest7'))
        ch=select(self.db,'polly',['adult_mode','direct_insult'],['guest7'],'s1')
        record(self.db,ch,'s1',['guest7','guest8'])
        self.assertIsNotNone(last_heard(self.db,'guest7'))
        self.assertIsNone(last_heard(self.db,'guest9'))
    def test_types_filter(self):
        self.assertIsNone(select(self.db,'polly',['adult_mode','direct_insult'],[],'s1',types={'greeting'}))
    def test_polly_greetings_import_and_never_answer_a_roast(self):
        import_file(self.db,GREETINGS)
        ch=select(self.db,'polly',['adult_mode','arrival'],[],'s1',types={'greeting'})
        self.assertEqual(ch['type'],'greeting')
        for _ in range(20):
            self.assertNotEqual(select(self.db,'polly',['adult_mode','direct_insult'],[],'s1')['type'],'greeting')
if __name__=='__main__':unittest.main()
