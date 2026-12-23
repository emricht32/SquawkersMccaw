#!/usr/bin/env python3
"""Voice triggers for the show.

  "Hey Polly, roast me" / "Fuck you Polly" / "Polly want a cracker?"  -> Polly roast
  "What was that?" / "What did you say?" (soon after she spoke)     -> Polly repeats her last line
  "Polly, help" / "Polly, what can you do?"                          -> Polly help (stub)
  "Hey José, play a song" / "José play Wellerman"                    -> José song via LMS

Runs on Polly's host with a USB mic. Roasts go through birdpi_bridge (role checks,
song/roast queue gate, LMS audio + beak). With vision enabled, Polly asks the camera
who is there: they become the roast's listeners (no repeat jokes). Who gets named:
with voiceprints enrolled, the person whose voice it was, and only if their face is in
view; without voiceprints, the closest recognized face. Songs are started on the LMS
song player, so bird_daemon animates them as usual. Use --console to type transcripts.

With vision and adult mode on, Polly also greets a recognized person by name when they
come into view, unless she chirped at them in the last vision.greet_cooldown_min minutes
since this service started (kept in memory: a restart or power cycle forgets it).
"""
import argparse
import contextlib
import json
import logging
import os
import queue
import random
import sys
import threading
import time
import urllib.request
from pathlib import Path

import birdpi_bridge
import chirp_engine
from birdpi_roles import RoutingError, route
from lms_gate import GateUnavailable, make_client
from polly_performer import body_pins, default_body_factory
from song_requests import SongCatalog, request_song
from voice_id import VoicePrints, voiceprint
from voice_intents import parse_intent

log = logging.getLogger('birdpi.voice')

BASE_DIR = Path(__file__).resolve().parent
REPO_DIR = BASE_DIR.parent.parent
SONGS_PATH = REPO_DIR / 'config_multi_song_with_triggers.json'
# Stub until the real help (BACKLOG VOC-12) exists.
HELP_TEXT = "Say, hey Polly, roast me. If you missed it, ask, what was that? More tricks coming soon."
# Every so often a repeat comes with attitude (adult mode only). {text} is her previous line.
REPEAT_SNARK = [
    "Are you deaf? I said: {text}",
    "Turn up your hearing aid. I said: {text} Dummy.",
    "Ugh. Fine. {text}",
    "Clean out your ears. {text}",
    "I'll say it slower for you. {text}",
    "Seriously? {text} Try to keep up.",
    "Pay attention this time. {text}",
    "Polly said: {text} And Polly doesn't usually say things twice.",
]
# A greeting that waits out a whole song is no longer a greeting.
GREET_MAX_WAIT_S = 10.0
LIBRARIES = ['libraries/birdpi_comedy_library.json', 'libraries/polly_greetings.json']


def snark(text, rng):
    if text and text[-1] not in '.!?':
        text += '.'
    return rng.choice(REPEAT_SNARK).format(text=text)


def _spawn(fn):
    threading.Thread(target=fn, daemon=True).start()


_vision_down = set()


def vision_people(url, timeout=1.0):
    """({person_id: display name} in view, person_id of the closest recognized face) from the vision service.

    Empty when the service is down, so a camera problem never blocks a roast.
    """
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url.rstrip('/') + '/api/vision/people', timeout=timeout) as resp:
            data = json.load(resp)
        people = {p['person_id']: p.get('display_name') for p in data.get('people') or [] if p.get('person_id')}
    except (OSError, ValueError, AttributeError, TypeError) as exc:
        # Logged once per outage: the greeter polls every few seconds.
        if url not in _vision_down:
            log.warning('Vision unavailable at %s: %s', url, exc)
            _vision_down.add(url)
        return {}, None
    if url in _vision_down:
        log.info('Vision back at %s', url)
        _vision_down.discard(url)
    return people, data.get('closest')


class VoiceService:
    def __init__(self, cfg, catalog, roast_fn=None, song_fn=None, spawn=_spawn, clock=time.monotonic,
                 vision_fn=None, voiceprints=None, light=None, say_fn=None, rng=None, greet_fn=None):
        self.cfg = cfg
        self.count = cfg['bird_count']
        self.voice = cfg.get('voice', {})
        self.catalog = catalog
        self.roast_fn = roast_fn or self._default_roast
        self.song_fn = song_fn or self._default_song
        self.say_fn = say_fn or self._default_say
        self.greet_fn = greet_fn or self._default_greet
        vision = cfg.get('vision', {})
        if vision_fn is None:
            url = vision.get('url', 'http://127.0.0.1:8090')
            vision_fn = (lambda: vision_people(url)) if vision.get('enabled') is True else (lambda: ({}, None))
        self.vision_fn = vision_fn
        if voiceprints is None and self.voice.get('speaker_model'):
            voiceprints = VoicePrints(threshold=float(self.voice.get('speaker_threshold', 0.5)))
        self.voiceprints = voiceprints
        # One light per process: "heard you" and the performance share the same pins.
        self.light = light if light is not None else birdpi_bridge.build_light(cfg)
        self.spawn = spawn
        self.clock = clock
        self.cooldown_s = float(self.voice.get('cooldown_s', 3.0))
        self.repeat_window_s = float(self.voice.get('repeat_window_s', 30.0))
        self.repeat_snark_chance = float(self.voice.get('repeat_snark_chance', 0.3))
        self.rng = rng or random.Random()
        self.greet_cooldown_s = float(vision.get('greet_cooldown_min', 30)) * 60
        self.chirped_at = {}  # person_id -> clock() of Polly's last line they heard
        self._in_view = set()
        self._arrivals = []  # recognized people who came into view and haven't been greeted yet
        self.last_said = None  # (text, when): what "what was that?" repeats
        self._last = {}
        self._roast_busy = threading.Lock()

    def handle(self, transcript, voice=None):
        intent = parse_intent(transcript, self.catalog,
                              self.voice.get('polly_aliases'), self.voice.get('jose_aliases'))
        if intent is None:
            return None
        if self.clock() - self._last.get(intent.kind, float('-inf')) < self.cooldown_s:
            return {'ignored': 'cooldown', 'kind': intent.kind}
        self._last[intent.kind] = self.clock()
        try:
            if intent.kind == 'roast':
                return self._roast(intent, voice)
            if intent.kind == 'repeat':
                return self._repeat()
            if intent.kind == 'help':
                return self._help()
            return self._song(intent)
        except (RoutingError, GateUnavailable) as exc:
            log.warning('%s request %r refused: %s', intent.kind, transcript, exc)
            return {'error': str(exc), 'kind': intent.kind}

    def audience(self, voice):
        """(listener ids, name to address or None) for a roast asked for in this voice."""
        people, closest = self.vision_fn()
        if not self.voiceprints or not self.voiceprints.load():
            return list(people), people.get(closest)
        vector = voiceprint(voice or {})
        speaker, scores = self.voiceprints.identify(vector) if vector else (None, {})
        log.info('Voice: speaker=%s in_view=%s scores=%s', speaker, speaker in people, scores)
        listeners = list(people) + ([speaker] if speaker and speaker not in people else [])
        # Only name someone the voice AND the camera agree on; a wrong name is worse than none.
        return listeners, people.get(speaker)

    def _perform(self, kind, work):
        """Run work() in the background as Polly's one performance; the light says she heard."""
        if not self._roast_busy.acquire(blocking=False):
            return False
        self.light.hold('heard')

        def run():
            try:
                result = work()
                if result.get('played') and result.get('spoken'):
                    self.last_said = (result['spoken'], self.clock())
            except Exception:
                log.exception('%s failed', kind)
            finally:
                self.light.release('heard')
                # Cooldown counts from the end so Polly's own echo can't re-trigger her.
                self._last[kind] = self.clock()
                self._roast_busy.release()
        self.spawn(run)
        return True

    def _roast(self, intent, voice=None):
        route(self.count, 'polly', 'comedy')
        # Voice only supplies the challenge; permission for adult roasts is the operator's call.
        if self.voice.get('adult_mode') is not True:
            return {'ignored': 'adult_mode_off', 'kind': 'roast'}
        tags = ','.join(['adult_mode', *sorted(intent.tags)])

        def work():
            listeners, address = self.audience(voice)
            result = self.roast_fn(tags, listeners, address)
            log.info('Roast result: played=%s reason=%s listeners=%s addressed=%s',
                     result.get('played'), result.get('reason'), listeners, address)
            if result.get('played'):
                self._chirped(listeners)
            return result
        if not self._perform('roast', work):
            return {'ignored': 'polly_busy', 'kind': 'roast'}
        return {'roast': tags}

    def _repeat(self):
        route(self.count, 'polly', 'comedy')
        if not self.last_said or self.clock() - self.last_said[1] > self.repeat_window_s:
            return {'ignored': 'nothing_to_repeat', 'kind': 'repeat'}
        text = self.last_said[0]
        if self.voice.get('adult_mode') is True and self.rng.random() < self.repeat_snark_chance:
            line = snark(text, self.rng)
        else:
            line = text

        def work():
            result = self.say_fn(line)
            log.info('Repeat: played=%s text=%r', result.get('played'), line)
            # Remember the original, so asking again doesn't nest the snark.
            return {**result, 'spoken': text}
        if not self._perform('repeat', work):
            return {'ignored': 'polly_busy', 'kind': 'repeat'}
        return {'repeat': line}

    def _help(self):
        route(self.count, 'polly', 'comedy')
        if not self._perform('help', lambda: {**self.say_fn(HELP_TEXT), 'spoken': HELP_TEXT}):
            return {'ignored': 'polly_busy', 'kind': 'help'}
        return {'help': HELP_TEXT}

    def _song(self, intent):
        route(self.count, 'jose', 'sing')
        song = intent.song or self.catalog.pick_random()
        if song is None:
            return {'ignored': 'no_songs', 'kind': 'song'}
        result = self.song_fn(song)
        self.catalog.last = song
        return {'song': self.catalog.title(song), 'random': intent.song is None, **result}

    def greet_arrivals(self):
        """One camera poll: greet someone who just came into view, unless Polly chirped at them recently."""
        if self.voice.get('adult_mode') is not True:
            return None
        people, _ = self.vision_fn()
        self._arrivals = ([p for p in self._arrivals if p in people]
                          + [p for p in people if p not in self._in_view and p not in self._arrivals])
        self._in_view = set(people)
        if not self._arrivals:
            return None
        person = self._arrivals[0]
        last = self.chirped_at.get(person)
        if last is not None and self.clock() - last < self.greet_cooldown_s:
            self._arrivals.pop(0)
            return {'ignored': 'chirped_recently', 'person': person}
        name = people[person] or person

        def work():
            result = self.greet_fn(person, name)
            log.info('Greeting %s: played=%s reason=%s', person, result.get('played'), result.get('reason'))
            if result.get('played'):
                self._chirped([person])
            return result
        if not self._perform('greet', work):
            return {'ignored': 'polly_busy', 'person': person}
        self._arrivals.pop(0)
        return {'greet': person}

    def _chirped(self, people):
        for person in people:
            self.chirped_at[person] = self.clock()

    def _default_greet(self, person_id, name):
        session = f"greet-{time.strftime('%Y%m%d')}-{person_id}"
        return birdpi_bridge.play_greet(self.cfg, self.voice.get('db', 'data/chirps.sqlite'), person_id, name, session,
                                        self.voice.get('tts_url', 'http://127.0.0.1:8081'), GREET_MAX_WAIT_S,
                                        self.light)

    def _default_roast(self, tags, listeners, address):
        session = 'voice-' + time.strftime('%Y%m%d')
        return birdpi_bridge.play_roast(self.cfg, self.voice.get('db', 'data/chirps.sqlite'), tags, listeners, session,
                                        self.voice.get('tts_url', 'http://127.0.0.1:8081'), address, self.light)

    def _default_say(self, text):
        return birdpi_bridge.play_say(self.cfg, self.voice.get('db', 'data/chirps.sqlite'), text,
                                      self.voice.get('tts_url', 'http://127.0.0.1:8081'), 30.0, self.light)

    def _default_song(self, song):
        lms_cfg = self.cfg.get('lms', {})
        client = make_client(lms_cfg)
        name = lms_cfg.get('song_player', 'birdpi-main')
        player = client.find_player(name)
        if not player or str(player.get('connected', 0)) != '1':
            raise GateUnavailable(f'Song player {name!r} is not registered/connected on {client.host}')
        return request_song(client, player['playerid'], song)


def load_catalog(path=SONGS_PATH):
    return SongCatalog(json.loads(Path(path).read_text()).get('songs', []))


def import_libraries(db_path, paths=LIBRARIES):
    """Bring the joke database in line with the installed release, so updates need no manual import.

    A broken library stops the service on purpose: the updater sees that and rolls back.
    """
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(chirp_engine.connect(db_path)) as db:
        return {path: chirp_engine.import_file(db, path) for path in paths}


def main():
    p = argparse.ArgumentParser(description='BirdPi voice triggers (Polly roasts, José songs)')
    p.add_argument('--config', default=str(birdpi_bridge.default_config_path()))
    p.add_argument('--songs', default=str(SONGS_PATH))
    p.add_argument('--console', action='store_true', help='Type transcripts instead of using the mic')
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format='[%(asctime)s] %(name)s %(levelname)s: %(message)s')

    cfg = birdpi_bridge.load_config(args.config)
    os.chdir(BASE_DIR)  # bridge paths (data/, voices/) are relative to the starter dir
    log.info('Libraries imported: %s', import_libraries(cfg.get('voice', {}).get('db', 'data/chirps.sqlite')))
    service = VoiceService(cfg, load_catalog(args.songs))
    # Claim Polly's pins for good and drive them off, instead of leaving them floating until the first roast.
    service.light.open()
    default_body_factory(body_pins(birdpi_bridge.load_pins(cfg)))
    events = queue.Queue()

    if args.console:
        def read_stdin():
            for line in sys.stdin:
                if line.strip():
                    events.put(('speech', line.strip()))
            events.put(('eof', None))
        threading.Thread(target=read_stdin, daemon=True).start()
    else:
        if str(REPO_DIR / 'src') not in sys.path:
            sys.path.append(str(REPO_DIR / 'src'))
        from roast.speech import Listener
        voice = cfg.get('voice', {})
        (BASE_DIR / 'data').mkdir(exist_ok=True)
        # birdpi-update reads this to tell "listening" apart from "process alive".
        stt = {'vosk_model': str(REPO_DIR / voice.get('vosk_model', 'models/vosk-model-small-en-us-0.15')),
               'device': voice.get('mic_device', 'default'), 'min_chars': 3,
               'heartbeat_file': str(BASE_DIR / 'data' / 'voice.heartbeat')}
        if voice.get('speaker_model'):
            stt['speaker_model'] = str(REPO_DIR / voice['speaker_model'])
        Listener(stt, events).start()

    vision = cfg.get('vision', {})
    greeting = vision.get('enabled') is True and vision.get('greet', True) is not False
    if greeting:
        poll_s = float(vision.get('greet_poll_s', 2.0))

        def watch_arrivals():
            while True:
                try:
                    result = service.greet_arrivals()
                    if result:
                        log.info('Arrival -> %s', json.dumps(result))
                except Exception:
                    log.exception('Arrival check failed')
                time.sleep(poll_s)
        threading.Thread(target=watch_arrivals, daemon=True).start()

    log.info('Voice service ready: %d birds, adult_mode=%s, vision=%s, greet=%s, voice_id=%s, %d songs',
             cfg['bird_count'], cfg.get('voice', {}).get('adult_mode') is True,
             vision.get('enabled') is True, greeting,
             sorted(service.voiceprints.load()) if service.voiceprints else 'off', len(service.catalog.songs))
    while True:
        kind, text, *extra = events.get()
        if kind == 'eof':
            # Let any in-flight roast finish before exiting console mode.
            with service._roast_busy:
                return
        result = service.handle(text, extra[0] if extra else None)
        if result:
            log.info('%r -> %s', text, json.dumps(result, ensure_ascii=False))
        else:
            log.debug('No intent in %r', text)


if __name__ == '__main__':
    main()
