"""Play Polly's speech and drive the beak from mouth cues on the playback position.

Audio goes through a sink: LmsSink (Polly's own LMS/Squeezelite player) or
AplaySink (local ALSA fallback). Three separate outputs: the beak is talking, the
body is moving, and the light is on while she talks, moves, or has just heard a
command. Pins are claimed once per process and always left driven off: a released
Pi 5 pin floats, which can leave a light or motor on.
"""
import json
import logging
import os
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

log = logging.getLogger('birdpi.performer')

SRC_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_bodies = {}
_bodies_lock = threading.Lock()


def body_pins(pins):
    """Beak and body pins only; the light is driven separately by Light."""
    return {k: v for k, v in (pins or {}).items() if k not in ('lights', 'light')}


def default_body_factory(pins):
    """One BirdBody per pin set per process, so pins stay claimed between performances."""
    key = tuple(sorted((k, str(v)) for k, v in pins.items()))
    with _bodies_lock:
        if key not in _bodies:
            if SRC_DIR not in sys.path:
                sys.path.append(SRC_DIR)
            from roast.body import BirdBody
            _bodies[key] = BirdBody(pins)
        return _bodies[key]


def default_led_factory(pin, active_high=True):
    try:
        from gpiozero import LED
    except ImportError:
        return None
    try:
        return LED(pin, active_high=active_high, initial_value=False)
    except Exception as exc:
        log.warning('Could not open light GPIO %s: %s', pin, exc)
        return None


def light_pins(pins):
    lights = (pins or {}).get('lights', (pins or {}).get('light'))
    if lights is None:
        return []
    return list(lights) if isinstance(lights, (list, tuple)) else [lights]


def aplay_command(wav_path, device=None):
    return ['aplay', '-q', *(['-D', device] if device else []), wav_path]


def default_player_factory(wav_path, device=None):
    return subprocess.Popen(aplay_command(wav_path, device), stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


def _close(device):
    if device is not None:
        try:
            device.off()
        finally:
            close = getattr(device, 'close', None)
            if close:
                close()


class CameraPause:
    """Turns the vision service's camera off while Polly talks, to save power. Best effort."""

    MAX_S = 120.0

    def __init__(self, url, timeout=0.5):
        self.url = url.rstrip('/')
        self.timeout = timeout
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _post(self, path, body=b'{}'):
        request = urllib.request.Request(self.url + path, body, {'Content-Type': 'application/json'})
        try:
            with self.opener.open(request, timeout=self.timeout):
                pass
        except OSError as exc:
            log.debug('Camera %s failed: %s', path, exc)

    def pause(self, seconds):
        self._post('/api/vision/pause', json.dumps({'seconds': min(max(seconds, 1.0), self.MAX_S)}).encode())

    def resume(self):
        self._post('/api/vision/resume')


class Light:
    """Polly's light: on while any reason holds it ('heard', 'talking', 'moving').

    Once opened, the pins stay claimed and driven: a released Pi 5 pin floats, which can leave
    the light on. active_high=False is for lights wired to turn on when the pin is low.
    """

    def __init__(self, pins, led_factory=default_led_factory, active_high=True):
        self.pins = light_pins(pins)
        self.led_factory = led_factory
        self.active_high = active_high
        self.reasons = set()
        self.leds = []
        self.lock = threading.Lock()

    @property
    def is_on(self):
        return bool(self.reasons)

    def open(self):
        """Claim the pins and drive the light off; retried later if a pin is busy."""
        with self.lock:
            self._open()

    def _open(self):
        if len(self.leds) < len(self.pins):
            for led in self.leds:
                _close(led)
            self.leds = [led for led in (self.led_factory(p, self.active_high) for p in self.pins) if led]

    def hold(self, reason):
        with self.lock:
            if not self.reasons:
                self._open()
                for led in self.leds:
                    led.on()
            self.reasons.add(reason)

    def release(self, reason):
        with self.lock:
            self.reasons.discard(reason)
            if self.reasons:
                return
            for led in self.leds:
                try:
                    led.off()
                except Exception:
                    log.exception('Failed to switch off light %s', led)


class AplaySink:
    name = 'aplay'
    start_timeout_s = 0.0

    def __init__(self, player_factory=None, clock=time.monotonic, device=None):
        self.device = device
        self.player_factory = player_factory or (lambda path: default_player_factory(path, device))
        self.clock = clock
        self.proc = None

    def start(self, wav_path, duration):
        self.proc = self.player_factory(wav_path)
        self.t0 = self.clock()

    def position(self):
        return self.clock() - self.t0

    def poll(self):
        code = self.proc.poll()
        if code is None:
            return None
        if code == 0:
            return True, None
        err = self.proc.stderr.read().decode('utf-8', 'replace').strip() if getattr(self.proc, 'stderr', None) else ''
        return False, f'aplay exited {code}: {err}'

    def stop(self):
        self.proc.terminate()

    def close(self):
        if self.proc:
            self.proc.kill()


class WavServer:
    """Serves one WAV at an unguessable URL so LMS can fetch it; lives only for one performance."""

    def __init__(self, wav_path, bind_host, port=0):
        with open(wav_path, 'rb') as f:
            data = f.read()
        path = f'/polly/{secrets.token_urlsafe(16)}.wav'

        class Handler(BaseHTTPRequestHandler):
            def _head(self):
                if self.path != path:
                    self.send_error(404)
                    return False
                self.send_response(200)
                self.send_header('Content-Type', 'audio/wav')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                return True

            def do_HEAD(self):
                self._head()

            def do_GET(self):
                if self._head():
                    self.wfile.write(data)

            def log_message(self, fmt, *args):
                log.debug('wav server: ' + fmt, *args)

        self.httpd = ThreadingHTTPServer((bind_host, port), Handler)
        self.url = f'http://{bind_host}:{self.httpd.server_address[1]}{path}'
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def shutdown(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class LmsSink:
    name = 'lms'

    def __init__(self, client, player_id, bind_host, port=0, start_timeout_s=8.0,
                 resync_s=0.25, end_tolerance_s=0.75, clock=time.monotonic, server_factory=WavServer):
        self.client = client
        self.player_id = player_id
        self.bind_host = bind_host
        self.port = port
        self.start_timeout_s = start_timeout_s
        self.resync_s = resync_s
        self.end_tolerance_s = end_tolerance_s
        self.clock = clock
        self.server_factory = server_factory
        self.server = None
        self.mode = None
        # Called right before LMS is told to play; raise to refuse.
        self.before_play = None

    def start(self, wav_path, duration):
        if self.before_play:
            self.before_play()
        self.duration = duration or 0.0
        self.mode = None
        self.anchor = None
        self.seen_play = False
        self.last_poll = float('-inf')
        self.server = self.server_factory(wav_path, self.bind_host, self.port)
        self.client.play_url(self.player_id, self.server.url, 'Polly')
        self.t0 = self.clock()

    def _refresh(self):
        now = self.clock()
        if now - self.last_poll < self.resync_s:
            return
        self.last_poll = now
        self.mode, pos = self.client.status(self.player_id)
        if self.mode == 'play':
            self.seen_play = True
            if pos is not None and pos > 0:
                # Re-anchor every poll so the beak tracks LMS's view of the playhead.
                self.anchor = now - pos

    def position(self):
        self._refresh()
        return None if self.anchor is None else self.clock() - self.anchor

    def poll(self):
        self._refresh()
        if not self.seen_play:
            if self.clock() - self.t0 > self.start_timeout_s:
                return False, 'LMS did not start Polly audio'
            return None
        if self.mode == 'play':
            return None
        reached = self.anchor is not None and self.clock() - self.anchor >= self.duration - self.end_tolerance_s
        return (True, None) if reached else (False, f'Polly player went to {self.mode!r} early')

    def stop(self):
        self.client.stop(self.player_id)
        self.mode = 'stop'

    def close(self):
        try:
            if self.mode == 'play':
                self.client.stop(self.player_id)
        finally:
            if self.server:
                self.server.shutdown()


class PollyPerformer:
    def __init__(self, pins, sink, audio_latency_s=0.0, pulse_s=0.05, pulse_interval_s=0.3, min_gap_s=0.15,
                 tick_s=0.01, timeout_margin_s=2.0, body_factory=default_body_factory,
                 clock=time.monotonic, sleep=time.sleep, light=None, move_while_talking=True, camera=None):
        self.pins = pins or {}
        self.sink = sink
        self.audio_latency_s = audio_latency_s
        # The beak is spring-loaded: a short burst opens it and the spring closes it.
        self.pulse_s = pulse_s
        self.pulse_interval_s = pulse_interval_s
        self.min_gap_s = min_gap_s
        self.tick_s = tick_s
        self.timeout_margin_s = timeout_margin_s
        self.body_factory = body_factory
        self.clock = clock
        self.sleep = sleep
        self.light = light if light is not None else Light(self.pins)
        self.move_while_talking = move_while_talking
        self.camera = camera

    def perform(self, wav, ranges, duration, abort=None):
        """Return {'played': bool, 'beak': 'gpio'|'unavailable', ...}; never leaves the beak on."""
        body = self.body_factory(body_pins(self.pins))
        beak = getattr(body, 'beak', None)
        result = {'played': False, 'beak': 'gpio' if beak else 'unavailable',
                  'aborted': False, 'audio': self.sink.name}
        fd, wav_path = tempfile.mkstemp(prefix='polly-', suffix='.wav')
        deadline = (duration or 0) + self.timeout_margin_s + self.sink.start_timeout_s
        try:
            if self.camera:
                self.camera.pause(deadline + 2)
            with os.fdopen(fd, 'wb') as f:
                f.write(wav)
            self.light.hold('talking')
            if self.move_while_talking:
                self.light.hold('moving')
                if getattr(body, 'body', None):
                    body.body.on()
            self.sink.start(wav_path, duration)
            start = self.clock()
            pulsing = False
            pulsed_at = float('-inf')
            pulsed_range = None
            while True:
                done = self.sink.poll()
                if done is not None:
                    ok, err = done
                    break
                now = self.clock()
                if (abort is not None and abort.is_set()) or now - start > deadline:
                    result['aborted'] = True
                    self.sink.stop()
                    ok, err = False, None
                    break
                if pulsing and now - pulsed_at >= self.pulse_s:
                    pulsing = False
                    if beak:
                        beak.off()
                pos = self.sink.position()
                current = None if pos is None else next(
                    (i for i, (a, b) in enumerate(ranges) if a <= pos - self.audio_latency_s < b), None)
                # One burst per vowel, more during long ones, never faster than the spring can close.
                due = (current != pulsed_range and now - pulsed_at >= self.min_gap_s) or \
                      now - pulsed_at >= self.pulse_interval_s
                if current is not None and not pulsing and due:
                    pulsing, pulsed_at, pulsed_range = True, now, current
                    if beak:
                        beak.on()
                self.sleep(self.tick_s)
            if err:
                result['error'] = err
            result['played'] = ok and not result['aborted']
            return result
        finally:
            for device in [beak, getattr(body, 'body', None)]:
                try:
                    if device is not None:
                        device.off()
                except Exception:
                    log.exception('Failed to switch off GPIO device %s', device)
            self.light.release('moving')
            self.light.release('talking')
            try:
                self.sink.close()
            except Exception:
                log.exception('Failed to close %s audio sink', self.sink.name)
            os.unlink(wav_path)
            if self.camera:
                self.camera.resume()
