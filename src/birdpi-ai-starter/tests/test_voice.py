import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from song_requests import SongCatalog, find_lms_track, request_song
from voice_intents import parse_intent
from voice_service import HELP_TEXT, REPEAT_SNARK, VoiceService, snark, vision_people

SONGS = json.loads((Path(__file__).resolve().parents[3] / 'config_multi_song_with_triggers.json').read_text())['songs']


def catalog():
    return SongCatalog(SONGS)


def title(intent):
    return intent.song.get('display_name') or intent.song.get('name')


class IntentTest(unittest.TestCase):
    def test_roast_examples(self):
        cases = {
            'hey polly roast me': {'roast_request'},
            'fuck you polly': {'direct_insult'},
            "Fuck you, Polly!": {'direct_insult'},
            'polly want a cracker': {'roast_challenge', 'roast_request'},
            'polly give me your worst': {'roast_request'},
            'come at me polly': {'roast_challenge', 'roast_request'},
            'screw you polly': {'direct_insult'},
            'polly you asshole': {'direct_insult'},
        }
        for text, tags in cases.items():
            intent = parse_intent(text, catalog())
            self.assertIsNotNone(intent, text)
            self.assertEqual(intent.kind, 'roast', text)
            self.assertEqual(set(intent.tags), tags, text)
            self.assertNotIn('adult_mode', intent.tags)

    def test_general_song_requests_are_random(self):
        for text in ('hey jose play a song', 'jose play something', 'jose sing', 'jose play us a song please'):
            intent = parse_intent(text, catalog())
            self.assertEqual(intent.kind, 'song', text)
            self.assertTrue(intent.random_song, text)

    def test_specific_song_requests(self):
        cases = {
            'jose play wellerman': 'Wellerman',
            'hey jose play the tiki room': 'In the Tiki Room',
            'jose play in the tiki room': 'In the Tiki Room',
            "jose play let's get it started": "Let's Get It Started",
            'jose play mele kalikimaka': 'Mele Kalikimaka',
            'jose play a sea shanty': 'Wellerman',
        }
        for text, expected in cases.items():
            intent = parse_intent(text, catalog())
            self.assertIsNotNone(intent, text)
            self.assertEqual(title(intent), expected, text)

    def test_unknown_song_is_ignored(self):
        self.assertIsNone(parse_intent('jose play stairway to heaven', catalog()))

    def test_roles_never_cross(self):
        for text in ('polly play a song', 'polly sing wellerman', 'jose roast me', 'fuck you jose',
                     'jose want a cracker', 'hey polly', 'play a song', 'roast me', 'the tiki room is great'):
            self.assertIsNone(parse_intent(text, catalog()), text)

    def test_custom_aliases(self):
        intent = parse_intent('hey hosay play wellerman', catalog())
        self.assertEqual(title(intent), 'Wellerman')
        self.assertIsNone(parse_intent('hey bob play wellerman', catalog(), jose_aliases=['jose']))

    def test_repeat_needs_no_name(self):
        for text in ('what was that', 'What did you say?', "Huh, what'd you say?", 'say that again',
                     'come again', 'polly repeat that', "I didn't catch that", 'one more time please', 'pardon?'):
            intent = parse_intent(text, catalog())
            self.assertEqual(intent.kind if intent else None, 'repeat', text)

    def test_help_needs_polly(self):
        for text in ('polly help', 'hey polly what can you do', 'polly how does this work', 'polly what can i say'):
            self.assertEqual(parse_intent(text, catalog()).kind, 'help', text)
        for text in ('help', 'what can you do', 'jose help'):
            self.assertIsNone(parse_intent(text, catalog()), text)

    def test_roast_wins_over_repeat_and_help(self):
        self.assertEqual(parse_intent('what did you say polly you idiot', catalog()).kind, 'roast')
        self.assertEqual(parse_intent('polly help me roast him', catalog()).kind, 'roast')


class FakeLms:
    def __init__(self, mode='stop', tracks=None):
        self.mode = mode
        self.tracks = tracks if tracks is not None else [{'id': 7, 'title': 'Wellerman', 'url': 'file:///m/wellerman.mp3'}]
        self.calls = []

    def rpc(self, pid, cmd):
        self.calls.append((pid, cmd))
        if cmd[0] == 'titles':
            return {'titles_loop': self.tracks}
        return {}

    def track_state(self, pid):
        return {'mode': self.mode, 'index': 0, 'time': 0.0}


class SongRequestTest(unittest.TestCase):
    def wellerman(self):
        return next(s for s in SONGS if s.get('name') == 'Wellerman')

    def test_idle_player_loads_and_plays(self):
        lms = FakeLms()
        result = request_song(lms, 'main', self.wellerman())
        self.assertEqual(result['action'], 'playing')
        self.assertIn(('main', ['playlistcontrol', 'cmd:load', 'track_id:7']), lms.calls)

    def test_busy_player_queues_next(self):
        lms = FakeLms(mode='play')
        result = request_song(lms, 'main', self.wellerman())
        self.assertEqual(result['action'], 'queued_next')
        self.assertIn(('main', ['playlistcontrol', 'cmd:insert', 'track_id:7']), lms.calls)

    def test_wrong_library_track_not_used(self):
        lms = FakeLms(tracks=[{'id': 9, 'title': 'Something Else', 'url': 'file:///m/other.mp3'}])
        self.assertIsNone(find_lms_track(lms, self.wellerman()))

    def test_match_by_file_name(self):
        lms = FakeLms(tracks=[{'id': 3, 'title': 'Track 01', 'url': 'file:///music/wellerman/wellerman.mp3'}])
        self.assertEqual(find_lms_track(lms, self.wellerman())['id'], 3)


class FakeClock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


class Dice:
    """random() always returns `roll`; choice() picks the first option."""

    def __init__(self, roll):
        self.roll = roll

    def random(self):
        return self.roll

    def choice(self, options):
        return options[0]


class VoiceServiceTest(unittest.TestCase):
    def make(self, count=4, adult=True, **kw):
        self.roasts, self.songs, self.clock = [], [], FakeClock()
        self.roast_calls = []
        cfg = {'bird_count': count, 'voice': {'adult_mode': adult, 'cooldown_s': 3}}

        def roast(tags, listeners, address):
            self.roasts.append(tags)
            self.roast_calls.append((tags, listeners, address))
            return {'played': True}
        return VoiceService(cfg, catalog(), roast_fn=roast,
                            song_fn=lambda song: self.songs.append(song['name']) or {'action': 'playing'},
                            spawn=lambda fn: fn(), clock=self.clock, **kw)

    def test_roast_adds_operator_adult_mode(self):
        svc = self.make()
        self.assertEqual(svc.handle('fuck you polly'), {'roast': 'adult_mode,direct_insult'})
        self.assertEqual(self.roasts, ['adult_mode,direct_insult'])

    def test_roast_refused_without_operator_adult_mode(self):
        for adult in (False, None, 'true'):
            svc = self.make(adult=adult)
            self.assertEqual(svc.handle('hey polly roast me')['ignored'], 'adult_mode_off')
            self.assertEqual(self.roasts, [])

    def test_roast_works_in_every_topology(self):
        for n in (1, 4, 5):
            svc = self.make(count=n)
            self.assertIn('roast', svc.handle('roast me polly'))

    def test_no_songs_in_single_bird_mode(self):
        svc = self.make(count=1)
        self.assertIn('error', svc.handle('jose play wellerman'))
        self.assertEqual(self.songs, [])

    def test_song_specific_and_random(self):
        svc = self.make(count=5)
        self.assertEqual(svc.handle('jose play wellerman')['song'], 'Wellerman')
        self.clock.t += 10
        result = svc.handle('hey jose play a song')
        self.assertTrue(result['random'])
        self.assertNotEqual(self.songs[-1], 'Wellerman')

    def test_cooldown_per_kind(self):
        svc = self.make()
        svc.handle('jose play wellerman')
        self.assertEqual(svc.handle('jose play ymca')['ignored'], 'cooldown')
        self.assertIn('roast', svc.handle('roast me polly'))

    def test_polly_busy_drops_overlapping_roast(self):
        svc = self.make()
        pending = []
        svc.spawn = pending.append
        svc.handle('roast me polly')
        self.clock.t += 10
        self.assertEqual(svc.handle('fuck you polly')['ignored'], 'polly_busy')
        pending[0]()
        self.clock.t += 10
        self.assertIn('roast', svc.handle('fuck you polly'))

    def test_chatter_is_ignored(self):
        self.assertIsNone(self.make().handle('what a nice party'))

    def make_talker(self, spoken='Jon, nice shirt.', played=True, roll=0.99, adult=True):
        self.said = []
        svc = self.make(adult=adult, say_fn=lambda text: self.said.append(text) or {'played': True}, rng=Dice(roll))
        svc.roast_fn = lambda *a: {'played': played, 'spoken': spoken}
        return svc

    def test_repeat_says_the_last_line_again(self):
        svc = self.make_talker()
        svc.handle('hey polly roast me')
        self.clock.t += 10
        self.assertEqual(svc.handle('what was that'), {'repeat': 'Jon, nice shirt.'})
        self.assertEqual(self.said, ['Jon, nice shirt.'])
        self.clock.t += 5
        svc.handle('say that again')
        self.assertEqual(self.said, ['Jon, nice shirt.'] * 2)

    def test_nothing_to_repeat_when_too_late_or_nothing_played(self):
        svc = self.make_talker()
        self.assertEqual(svc.handle('what was that')['ignored'], 'nothing_to_repeat')
        svc.handle('hey polly roast me')
        self.clock.t += 31
        self.assertEqual(svc.handle('what did you say')['ignored'], 'nothing_to_repeat')
        silent = self.make_talker(played=False)
        silent.handle('hey polly roast me')
        self.clock.t += 5
        self.assertEqual(silent.handle('what was that')['ignored'], 'nothing_to_repeat')
        self.assertEqual(self.said, [])

    def test_help_is_a_stub_line(self):
        svc = self.make_talker()
        self.assertEqual(svc.handle('polly what can you do'), {'help': HELP_TEXT})
        self.assertEqual(self.said, [HELP_TEXT])
        self.clock.t += 5
        svc.handle('what was that')
        self.assertEqual(self.said, [HELP_TEXT, HELP_TEXT])

    def test_repeat_and_help_wait_their_turn(self):
        svc = self.make_talker()
        svc.handle('hey polly roast me')
        pending = []
        svc.spawn = pending.append
        self.clock.t += 5
        svc.handle('what was that')
        self.clock.t += 5
        self.assertEqual(svc.handle('polly help')['ignored'], 'polly_busy')

    def test_sometimes_a_repeat_comes_with_attitude(self):
        svc = self.make_talker(spoken='Jon, nice shirt', roll=0.1)
        svc.handle('hey polly roast me')
        self.clock.t += 5
        self.assertEqual(svc.handle('what was that'), {'repeat': 'Are you deaf? I said: Jon, nice shirt.'})
        self.clock.t += 5
        svc.handle('what did you say')
        self.assertEqual(self.said[-1], 'Are you deaf? I said: Jon, nice shirt.')

    def test_no_attitude_without_adult_mode_or_when_dice_say_no(self):
        svc = self.make_talker(roll=0.1, adult=False)
        svc.last_said = ('Update installed.', self.clock())
        self.assertEqual(svc.handle('what was that'), {'repeat': 'Update installed.'})
        svc = self.make_talker(roll=0.3)
        svc.last_said = ('Nice shirt.', self.clock())
        self.assertEqual(svc.handle('what was that'), {'repeat': 'Nice shirt.'})

    def test_every_snark_line_includes_the_text(self):
        for template in REPEAT_SNARK:
            self.assertEqual(template.count('{text}'), 1, template)
        self.assertEqual(snark('Nice shirt!', Dice(0)), 'Are you deaf? I said: Nice shirt!')

    def test_roast_uses_who_the_camera_sees(self):
        svc = self.make(vision_fn=lambda: ({'jon': 'Jon', 'sam': 'Sam'}, 'jon'))
        svc.handle('hey polly roast me')
        self.assertEqual(self.roast_calls, [('adult_mode,roast_request', ['jon', 'sam'], 'Jon')])

    def test_vision_off_by_default(self):
        svc = self.make()
        svc.handle('hey polly roast me')
        self.assertEqual(self.roast_calls[0][1:], ([], None))

    def test_light_signals_heard_until_the_roast_is_done(self):
        events = []

        class Light:
            def hold(self, reason): events.append(('hold', reason))
            def release(self, reason): events.append(('release', reason))
        svc = self.make(light=Light())
        svc.roast_fn = lambda *a: events.append('roasting') or {'played': True}
        svc.handle('hey polly roast me')
        self.assertEqual(events, [('hold', 'heard'), 'roasting', ('release', 'heard')])

    def test_light_released_even_if_the_roast_fails(self):
        events = []

        class Light:
            def hold(self, reason): events.append(('hold', reason))
            def release(self, reason): events.append(('release', reason))
        svc = self.make(light=Light())
        svc.roast_fn = lambda *a: 1 / 0
        svc.handle('hey polly roast me')
        self.assertEqual(events, [('hold', 'heard'), ('release', 'heard')])

    def test_no_light_when_the_command_is_ignored(self):
        events = []

        class Light:
            def hold(self, reason): events.append(('hold', reason))
            def release(self, reason): events.append(('release', reason))
        self.make(adult=False, light=Light()).handle('hey polly roast me')
        self.make(light=Light()).handle('what a nice party')
        self.assertEqual(events, [])
        busy = self.make(light=Light())
        busy.spawn = lambda fn: None
        busy.handle('hey polly roast me')
        self.clock.t += 10
        self.assertEqual(busy.handle('fuck you polly')['ignored'], 'polly_busy')
        self.assertEqual(events, [('hold', 'heard')])


class GreetingTest(unittest.TestCase):
    """Polly greets recognized people by name as they come into view."""

    def make(self, adult=True, heard_ago=None):
        self.view = {}
        self.greeted = []
        self.clock = FakeClock()
        cfg = {'bird_count': 1, 'voice': {'adult_mode': adult}, 'vision': {'greet_cooldown_min': 30}}
        svc = VoiceService(cfg, catalog(), spawn=lambda fn: fn(), clock=self.clock,
                           vision_fn=lambda: (dict(self.view), None),
                           greet_fn=lambda pid, name: self.greeted.append(name) or {'played': True,
                                                                                   'spoken': f'{name}, hi.'},
                           roast_fn=lambda tags, listeners, address: {'played': True})
        svc.chirped_at = {pid: self.clock() - ago for pid, ago in (heard_ago or {}).items()}
        return svc

    def test_greets_by_name_once_per_arrival(self):
        svc = self.make()
        self.view = {'jon': 'Jon'}
        self.assertEqual(svc.greet_arrivals(), {'greet': 'jon'})
        self.assertIsNone(svc.greet_arrivals())
        self.assertEqual(self.greeted, ['Jon'])
        self.assertEqual(svc.last_said[0], 'Jon, hi.')

    def test_leaving_and_coming_back_is_a_new_arrival(self):
        svc = self.make()
        self.view = {'jon': 'Jon'}
        svc.greet_arrivals()
        self.view = {}
        svc.greet_arrivals()
        self.clock.t += 31 * 60
        self.view = {'jon': 'Jon'}
        svc.greet_arrivals()
        self.assertEqual(self.greeted, ['Jon', 'Jon'])

    def test_not_greeted_if_chirped_at_recently(self):
        svc = self.make(heard_ago={'jon': 29 * 60, 'sam': 31 * 60})
        self.view = {'jon': 'Jon', 'sam': 'Sam'}
        self.assertEqual(svc.greet_arrivals(), {'ignored': 'chirped_recently', 'person': 'jon'})
        self.assertEqual(svc.greet_arrivals(), {'greet': 'sam'})
        self.assertEqual(self.greeted, ['Sam'])

    def test_one_greeting_at_a_time_and_busy_arrivals_wait(self):
        svc = self.make()
        pending = []
        svc.spawn = pending.append
        self.view = {'jon': 'Jon', 'sam': 'Sam'}
        self.assertEqual(svc.greet_arrivals(), {'greet': 'jon'})
        self.assertEqual(svc.greet_arrivals(), {'ignored': 'polly_busy', 'person': 'sam'})
        pending.pop()()
        self.assertEqual(svc.greet_arrivals(), {'greet': 'sam'})

    def test_someone_who_left_before_their_turn_is_skipped(self):
        svc = self.make()
        svc.spawn = lambda fn: None
        self.view = {'jon': 'Jon', 'sam': 'Sam'}
        svc.greet_arrivals()
        self.view = {'jon': 'Jon'}
        self.assertEqual(svc._arrivals, ['sam'])
        svc.greet_arrivals()
        self.assertEqual(svc._arrivals, [])

    def test_no_greetings_without_adult_mode(self):
        svc = self.make(adult=False)
        self.view = {'jon': 'Jon'}
        self.assertIsNone(svc.greet_arrivals())
        self.assertEqual(self.greeted, [])

    def test_roasted_people_are_not_greeted_right_after(self):
        svc = self.make()
        svc.vision_fn = lambda: ({'jon': 'Jon'}, 'jon')
        svc.handle('hey polly roast me')
        svc.vision_fn = lambda: (dict(self.view), None)
        self.view = {'sam': 'Sam'}
        svc.greet_arrivals()
        self.view = {'jon': 'Jon'}
        self.assertEqual(svc.greet_arrivals(), {'ignored': 'chirped_recently', 'person': 'jon'})
        self.clock.t += 31 * 60
        self.view = {}
        svc.greet_arrivals()
        self.view = {'jon': 'Jon'}
        self.assertEqual(svc.greet_arrivals(), {'greet': 'jon'})

    def test_restart_forgets_who_was_greeted(self):
        svc = self.make()
        self.view = {'jon': 'Jon'}
        svc.greet_arrivals()
        restarted = self.make()
        self.view = {'jon': 'Jon'}
        self.assertEqual(restarted.greet_arrivals(), {'greet': 'jon'})


class LibraryImportTest(unittest.TestCase):
    def test_service_start_imports_libraries_and_keeps_history(self):
        import tempfile
        import chirp_engine
        from voice_service import LIBRARIES, import_libraries
        starter = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / 'data' / 'chirps.sqlite')
            paths = [str(starter / p) for p in LIBRARIES]
            counts = import_libraries(db_path, paths)
            self.assertEqual(counts[paths[1]], 20)
            db = chirp_engine.connect(db_path)
            ch = chirp_engine.select(db, 'polly', {'adult_mode', 'arrival'}, ['jon'], 's', types={'greeting'})
            chirp_engine.record(db, ch, 's', ['jon'])
            import_libraries(db_path, paths)
            self.assertIsNotNone(chirp_engine.last_heard(db, 'jon'))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM chirps').fetchone()[0], sum(counts.values()))


VOICE = {'spk': [1.0, 0.0], 'spk_frames': 150}


class FakePrints:
    def __init__(self, speaker, enrolled=('jon', 'sam', 'tom')):
        self.speaker, self.enrolled = speaker, enrolled

    def load(self):
        return {pid: [[1.0]] for pid in self.enrolled}

    def identify(self, vector):
        return self.speaker, {}


class SpeakerNamingTest(unittest.TestCase):
    """Party rules: name the person who asked, only if voice and camera agree."""

    def audience(self, speaker, people, closest='jon', voice=VOICE, **kw):
        svc = VoiceService({'bird_count': 1, 'voice': {'adult_mode': True}}, catalog(),
                           vision_fn=lambda: (people, closest), voiceprints=FakePrints(speaker, **kw))
        return svc.audience(voice)

    def test_speaker_in_view_is_named_even_if_not_closest(self):
        self.assertEqual(self.audience('sam', {'jon': 'Jon', 'sam': 'Sam'}), (['jon', 'sam'], 'Sam'))

    def test_speaker_out_of_view_is_a_listener_but_not_named(self):
        self.assertEqual(self.audience('tom', {'jon': 'Jon'}), (['jon', 'tom'], None))

    def test_unknown_voice_names_nobody(self):
        self.assertEqual(self.audience(None, {'jon': 'Jon', 'sam': 'Sam'}), (['jon', 'sam'], None))

    def test_too_short_to_tell_names_nobody(self):
        short = {'spk': [1.0, 0.0], 'spk_frames': 40}
        self.assertEqual(self.audience('jon', {'jon': 'Jon'}, voice=short), (['jon'], None))
        self.assertEqual(self.audience('jon', {'jon': 'Jon'}, voice=None), (['jon'], None))

    def test_no_voiceprints_falls_back_to_closest_face(self):
        self.assertEqual(self.audience('sam', {'jon': 'Jon', 'sam': 'Sam'}, enrolled=()), (['jon', 'sam'], 'Jon'))

    def test_roast_gets_the_voice_from_the_listener(self):
        calls = []
        svc = VoiceService({'bird_count': 1, 'voice': {'adult_mode': True}}, catalog(),
                           roast_fn=lambda *a: calls.append(a) or {'played': True}, spawn=lambda fn: fn(),
                           vision_fn=lambda: ({'jon': 'Jon', 'sam': 'Sam'}, 'jon'), voiceprints=FakePrints('sam'))
        svc.handle('hey polly roast me', VOICE)
        self.assertEqual(calls, [('adult_mode,roast_request', ['jon', 'sam'], 'Sam')])


class VisionClientTest(unittest.TestCase):
    def serve(self, payload, status=200):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = payload.encode()
                self.send_response(status)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f'http://127.0.0.1:{server.server_port}'

    def test_people_and_closest(self):
        url = self.serve(json.dumps({'people': [{'person_id': 'jon', 'display_name': 'Jon'},
                                                {'person_id': 'sam', 'display_name': 'Sam'}], 'closest': 'sam'}))
        self.assertEqual(vision_people(url), ({'jon': 'Jon', 'sam': 'Sam'}, 'sam'))

    def test_unknown_closest_face(self):
        url = self.serve(json.dumps({'people': [{'person_id': 'jon', 'display_name': 'Jon'}], 'closest': None}))
        self.assertEqual(vision_people(url), ({'jon': 'Jon'}, None))

    def test_vision_down_or_garbage_never_blocks_a_roast(self):
        self.assertEqual(vision_people('http://127.0.0.1:9', timeout=0.5), ({}, None))
        for payload, status in (('not json', 200), ('[]', 200), ('{}', 500)):
            self.assertEqual(vision_people(self.serve(payload, status)), ({}, None), payload)


if __name__ == '__main__':
    unittest.main()
