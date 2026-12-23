import contextlib
import io
import json
import os
import tempfile
import types
import unittest
from unittest import mock

import birdpi_bridge
import chirp_engine
from birdpi_roles import RoutingError

CHIRP = {
    'id': 'polly_test_1', 'family_id': 'fam1', 'text': 'Nice shirt, did it come free with the haircut?',
    'speaker': 'polly', 'type': 'roast', 'required_tags': ['adult_mode', 'direct_insult'],
    'optional_tags': [], 'excluded_tags': [], 'tags': [], 'trigger': 'interaction',
    'audience': 'adults', 'min_age': 18,
}
META = {'duration': 1.0, 'singing_ranges': [[0.1, 0.3]], 'voice_model': 'en_GB-semaine-medium', 'speaker_id': 3}
GREETING = {**CHIRP, 'id': 'polly_hi_1', 'family_id': 'hi1', 'text': 'Look who finally showed up.',
            'type': 'greeting', 'required_tags': ['adult_mode', 'arrival'], 'trigger': 'person_detected'}


class Gate:
    kind = 'fake'

    def __init__(self, allow=True):
        self.allow, self.released, self.waits = allow, False, []

    def acquire(self, max_wait_s=0.0):
        self.waits.append(max_wait_s)
        return self.allow

    def release(self):
        self.released = True


class Performer:
    def __init__(self, played=True):
        self.played, self.calls = played, 0

    def perform(self, wav, ranges, duration, abort=None):
        self.calls += 1
        return {'played': self.played, 'beak': 'gpio', 'aborted': False}


class BridgeRoastTest(unittest.TestCase):
    def setUp(self):
        self.old = os.getcwd()
        self.tmp = tempfile.TemporaryDirectory()
        os.chdir(self.tmp.name)
        lib = os.path.join(self.tmp.name, 'lib.json')
        with open(lib, 'w') as f:
            json.dump({'chirps': [CHIRP, GREETING]}, f)
        self.db = os.path.join(self.tmp.name, 'c.sqlite')
        chirp_engine.import_file(chirp_engine.connect(self.db), lib)
        patcher = mock.patch.object(chirp_engine, 'render', return_value=(b'RIFF', META, 'k'))
        self.render = patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        os.chdir(self.old)
        self.tmp.cleanup()

    def plays(self):
        return chirp_engine.connect(self.db).execute('SELECT COUNT(*) FROM plays').fetchone()[0]

    def run_roast(self, gate, performer, count=4, play=True, tags='adult_mode,direct_insult', wait=0.0):
        return birdpi_bridge.roast(count, self.db, tags, ['g1'], 's1', 'http://x', play, gate, performer, wait)

    def test_queue_wait_is_passed_to_gate(self):
        gate = Gate()
        self.run_roast(gate, Performer(), wait=120.0)
        self.assertEqual(gate.waits, [120.0])

    def test_requires_adult_mode_and_challenge(self):
        for tags in ('adult_mode', 'direct_insult', 'adult_mode,red_shirt'):
            with self.assertRaises(RoutingError):
                self.run_roast(Gate(), Performer(), tags=tags)

    def test_preview_never_performs_or_records(self):
        perf = Performer()
        result = self.run_roast(Gate(), perf, play=False)
        self.assertFalse(result['recorded'])
        self.assertEqual(perf.calls, 0)
        self.render.assert_not_called()

    def test_song_playing_blocks_and_does_not_record(self):
        perf = Performer()
        result = self.run_roast(Gate(allow=False), perf)
        self.assertEqual(result['reason'], 'song_playing')
        self.assertEqual(perf.calls, 0)
        self.assertEqual(self.plays(), 0)

    def test_success_records_and_releases_gate(self):
        gate = Gate()
        result = self.run_roast(gate, Performer())
        self.assertTrue(result['played'] and result['recorded'])
        self.assertTrue(gate.released)
        self.assertEqual(self.plays(), 1)
        self.assertEqual(result['audio_cues']['speaker_id'], 3)

    def test_failed_playback_not_recorded(self):
        gate = Gate()
        result = self.run_roast(gate, Performer(played=False))
        self.assertFalse(result['recorded'])
        self.assertTrue(gate.released)
        self.assertEqual(self.plays(), 0)

    def test_roast_by_name_and_listeners_recorded(self):
        result = birdpi_bridge.roast(4, self.db, 'adult_mode,direct_insult', ['jon'], 's1', 'http://x', True,
                                     Gate(), Performer(), 0.0, 'Jon')
        self.assertEqual(self.render.call_args.args[2], 'Jon, nice shirt, did it come free with the haircut?')
        self.assertEqual(result['spoken'], 'Jon, nice shirt, did it come free with the haircut?')
        self.assertEqual(result['addressed'], 'Jon')
        heard = chirp_engine.connect(self.db).execute('SELECT listener_id FROM listeners').fetchall()
        self.assertEqual([r[0] for r in heard], ['jon'])

    def run_greet(self, gate=None, performer=None, person='jon', session='greet-jon'):
        return birdpi_bridge.greet(1, self.db, person, 'Jon', session, 'http://x', gate or Gate(),
                                   performer or Performer())

    def test_greet_by_name_records_the_person(self):
        result = self.run_greet()
        self.assertEqual(result['spoken'], 'Jon, look who finally showed up.')
        self.assertEqual(result['selected']['type'], 'greeting')
        self.assertTrue(result['recorded'])
        db = chirp_engine.connect(self.db)
        self.assertIsNotNone(chirp_engine.last_heard(db, 'jon'))

    def test_regular_gets_an_old_greeting_but_not_twice_a_day(self):
        self.assertTrue(self.run_greet(session='day1')['played'])
        self.assertTrue(self.run_greet(session='day2')['played'])
        self.assertEqual(self.run_greet(session='day2')['reason'], 'no_greeting')

    def test_greet_waits_for_songs_and_does_not_record(self):
        result = self.run_greet(gate=Gate(allow=False))
        self.assertEqual((result['played'], result['reason'], self.plays()), (False, 'song_playing', 0))

    def test_addressed_keeps_casing_that_matters(self):
        self.assertEqual(birdpi_bridge.addressed(None, 'Nice.'), 'Nice.')
        self.assertEqual(birdpi_bridge.addressed('Jon', "I can't."), "Jon, I can't.")
        self.assertEqual(birdpi_bridge.addressed('Jon', 'OK then.'), 'Jon, OK then.')

    def test_invalid_topologies_rejected(self):
        for n in (0, 2, 3, 6):
            with self.assertRaises(RoutingError):
                self.run_roast(Gate(), Performer(), count=n)

    def test_say_speaks_as_polly_without_recording(self):
        perf = Performer()
        result = birdpi_bridge.say('Update installed.', self.db, 'http://x', perf)
        self.assertEqual((result['played'], result['text']), (True, 'Update installed.'))
        self.assertEqual(self.render.call_args.args[1:3], ('polly', 'Update installed.'))
        self.assertEqual((perf.calls, self.plays()), (1, 0))

    def test_say_waits_for_other_songs_and_never_stops_them(self):
        clock = [0.0]
        playing = {'jose': True}
        perf = Performer()
        sleep = lambda s: clock.__setitem__(0, clock[0] + s) or (clock[0] >= 3 and playing.clear())
        result = birdpi_bridge.say('Hi.', self.db, 'http://x', perf, lambda: list(playing), 30.0,
                                   sleep=sleep, clock=lambda: clock[0])
        self.assertTrue(result['played'])
        self.assertGreaterEqual(clock[0], 3)

    def test_say_gives_up_when_songs_keep_playing(self):
        clock = [0.0]
        perf = Performer()
        result = birdpi_bridge.say('Hi.', self.db, 'http://x', perf, lambda: ['jose'], 5.0,
                                   sleep=lambda s: clock.__setitem__(0, clock[0] + s), clock=lambda: clock[0])
        self.assertEqual((result['played'], result['reason'], perf.calls), (False, 'song_playing', 0))


class FakeLmsClient:
    def __init__(self, partners=(), playing=()):
        self.partners, self.playing, self.commands = list(partners), list(playing), []

    def sync_partners(self, player_id):
        return self.partners

    def playing_players(self):
        return self.playing

    def stop(self, player_id):
        self.commands.append(('stop', player_id))

    def play(self, player_id):
        self.commands.append(('play', player_id))


class SayCliTest(unittest.TestCase):
    """`birdpi_bridge.py say` end to end, with LMS, sink, performer and TTS faked."""

    def setUp(self):
        self.old = os.getcwd()
        self.tmp = tempfile.TemporaryDirectory()
        os.chdir(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(os.chdir, self.old)
        with open('cfg.json', 'w') as f:
            json.dump({'bird_count': 5, 'lms': {'host': '127.0.0.1'}, 'audio': {'output': 'lms'}}, f)
        for target, value in (('render', (b'RIFF', META, 'k')),):
            patcher = mock.patch.object(chirp_engine, target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.sink = types.SimpleNamespace(before_play=None)
        sink = mock.patch.object(birdpi_bridge, 'build_sink', return_value=(self.sink, 'polly-mac'))
        sink.start()
        self.addCleanup(sink.stop)
        self.perf = Performer()
        perf = mock.patch.object(birdpi_bridge, 'build_performer', return_value=self.perf)
        perf.start()
        self.addCleanup(perf.stop)

    def run_say(self, client):
        out = io.StringIO()
        with mock.patch.object(birdpi_bridge, 'make_client', return_value=client), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()) as err:
            try:
                birdpi_bridge.main(['--config', 'cfg.json', '--db', 'c.sqlite', 'say', '--text', 'Hi.',
                                    '--max-wait', '0'])
                code = 0
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue()

    def test_speaks_and_exits_zero(self):
        client = FakeLmsClient()
        code, out, _ = self.run_say(client)
        self.assertEqual((code, json.loads(out)['played'], self.perf.calls), (0, True, 1))
        self.assertEqual(client.commands, [])

    def test_refuses_when_polly_is_synced(self):
        client = FakeLmsClient(partners=['jose-mac'])
        code, _, err = self.run_say(client)
        self.assertEqual((code, self.perf.calls), (2, 0))
        self.assertIn('synced', err)

    def test_sync_is_rechecked_when_lms_is_told_to_play(self):
        client = FakeLmsClient()
        self.run_say(client)
        self.sink.before_play()
        client.partners = ['jose-mac']
        with self.assertRaisesRegex(birdpi_bridge.GateUnavailable, 'synced'):
            self.sink.before_play()

    def test_song_playing_exits_three_and_touches_no_player(self):
        client = FakeLmsClient(playing=['jose-mac', 'polly-mac'])
        code, out, _ = self.run_say(client)
        self.assertEqual((code, json.loads(out)['reason'], self.perf.calls), (3, 'song_playing', 0))
        self.assertEqual(client.commands, [])


class ConfigTest(unittest.TestCase):
    def test_shipped_config_and_pins_load(self):
        cfg = birdpi_bridge.load_config(birdpi_bridge.BASE_DIR / 'config' / 'birdpi_topology.json')
        self.assertIn(cfg['bird_count'], (1, 4, 5))
        self.assertIn('beak', birdpi_bridge.load_pins(cfg))

    def test_bad_count_rejected(self):
        with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False) as f:
            json.dump({'bird_count': 3}, f)
        self.addCleanup(os.unlink, f.name)
        with self.assertRaises(RoutingError):
            birdpi_bridge.load_config(f.name)

    def test_aplay_sink_uses_configured_device(self):
        sink, player_id = birdpi_bridge.build_sink({'audio': {'output': 'aplay', 'aplay_device': 'plughw:CARD=Device_1,DEV=0'}})
        self.assertIsNone(player_id)
        self.assertEqual(sink.device, 'plughw:CARD=Device_1,DEV=0')
        self.assertIsNone(birdpi_bridge.build_sink({'audio': {'output': 'aplay'}})[0].device)

    def test_light_polarity_from_config(self):
        self.assertTrue(birdpi_bridge.build_light({}).active_high)
        self.assertFalse(birdpi_bridge.build_light({'light': {'active_high': False}}).active_high)


if __name__ == '__main__':
    unittest.main()
