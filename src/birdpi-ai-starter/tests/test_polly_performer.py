import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from polly_performer import (AplaySink, Light, LmsSink, PollyPerformer, WavServer, aplay_command, body_pins,
                             default_body_factory)


class FakeLed:
    def __init__(self, log, name):
        self.log, self.name, self.closed = log, name, False

    def on(self):
        self.log.append((self.name, 'on'))

    def off(self):
        self.log.append((self.name, 'off'))

    def close(self):
        self.closed = True


class FakeBody:
    def __init__(self, log, beak=True):
        self.beak = FakeLed(log, 'beak') if beak else None
        self.body = FakeLed(log, 'body')
        self.lights = []


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


class FakePlayer:
    def __init__(self, clock, length, code=0, raise_at=None):
        self.clock, self.length, self.code, self.raise_at = clock, length, code, raise_at
        self.terminated = False

    def poll(self):
        if self.raise_at is not None and self.clock.t >= self.raise_at:
            raise RuntimeError('boom')
        return self.code if self.terminated or self.clock.t >= self.length else None

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.terminated = True


def make(log, clock, player, beak=True, **kw):
    sink = AplaySink(player_factory=lambda path: player, clock=clock)
    return PollyPerformer({}, sink, body_factory=lambda pins: FakeBody(log, beak),
                          clock=clock, sleep=clock.sleep, **kw)


class AplayPerformerTest(unittest.TestCase):
    def test_camera_is_off_exactly_while_she_performs(self):
        log, clock = [], FakeClock()

        class Camera:
            def pause(self, seconds):
                log.append(('camera', 'pause', seconds))

            def resume(self):
                log.append(('camera', 'resume'))
        make(log, clock, FakePlayer(clock, 1.0), camera=Camera()).perform(b'RIFF', [[0.1, 0.2]], 1.0)
        self.assertEqual(log[0], ('camera', 'pause', 5.0))
        self.assertEqual(log[-1], ('camera', 'resume'))
        self.assertIn(('beak', 'on'), log[1:-1])

    def test_camera_comes_back_even_if_playback_fails(self):
        log, clock = [], FakeClock()

        class Camera:
            def pause(self, seconds):
                log.append('pause')

            def resume(self):
                log.append('resume')
        with self.assertRaises(RuntimeError):
            make(log, clock, FakePlayer(clock, 1.0, raise_at=0.2), camera=Camera()).perform(b'RIFF', [], 1.0)
        self.assertEqual(log[-1], 'resume')

    def test_beak_follows_ranges_and_ends_closed(self):
        log, clock = [], FakeClock()
        result = make(log, clock, FakePlayer(clock, 1.0)).perform(b'RIFF', [[0.1, 0.2], [0.5, 0.6]], 1.0)
        self.assertTrue(result['played'])
        self.assertEqual(result['beak'], 'gpio')
        self.assertEqual(result['audio'], 'aplay')
        self.assertEqual(log.count(('beak', 'on')), 2)
        self.assertEqual(log[-2:], [('beak', 'off'), ('body', 'off')])

    def pulses(self, ranges, duration, **kw):
        """[(on_time, off_time)] of the beak, using the fake clock."""
        clock = FakeClock()
        events = []

        class TimedLed(FakeLed):
            def on(self):
                events.append(('on', clock.t))

            def off(self):
                events.append(('off', clock.t))
        body = FakeBody([])
        body.beak = TimedLed([], 'beak')
        sink = AplaySink(player_factory=lambda path: FakePlayer(clock, duration), clock=clock)
        PollyPerformer({}, sink, body_factory=lambda pins: body, clock=clock, sleep=clock.sleep, **kw) \
            .perform(b'RIFF', ranges, duration)
        result, opened = [], None
        for state, t in events:
            if state == 'on':
                opened = t
            elif opened is not None:
                result.append((round(opened, 2), round(t, 2)))
                opened = None
        return result

    def assertTimes(self, actual, expected):
        """Equal within one 10 ms tick (the fake clock drifts a little in floating point)."""
        self.assertEqual(len(actual), len(expected), actual)
        for a, e in zip(actual, expected):
            for x, y in zip(a if isinstance(a, tuple) else (a,), e if isinstance(e, tuple) else (e,)):
                self.assertAlmostEqual(x, y, delta=0.011, msg=actual)

    def test_each_vowel_gets_one_short_burst(self):
        self.assertTimes(self.pulses([[0.1, 0.2], [0.5, 0.6]], 1.0), [(0.1, 0.15), (0.5, 0.55)])

    def test_long_vowel_pulses_every_interval(self):
        self.assertTimes([on for on, _ in self.pulses([[0.0, 1.0]], 1.2)], [0.0, 0.3, 0.6, 0.9])

    def test_back_to_back_syllables_leave_time_for_the_spring(self):
        self.assertTimes([on for on, _ in self.pulses([[0.0, 0.08], [0.1, 0.2], [0.3, 0.4]], 0.6)], [0.0, 0.15, 0.3])

    def test_motor_never_held_longer_than_a_pulse(self):
        for on, off in self.pulses([[0.0, 2.0], [2.05, 2.5]], 2.6, pulse_s=0.05):
            self.assertLessEqual(off - on, 0.05 + 0.011)

    def test_abort_stops_and_not_played(self):
        log, clock = [], FakeClock()
        abort = threading.Event()
        abort.set()
        result = make(log, clock, FakePlayer(clock, 1.0)).perform(b'RIFF', [[0, 1]], 1.0, abort)
        self.assertFalse(result['played'])
        self.assertTrue(result['aborted'])

    def test_aplay_failure_not_played(self):
        log, clock = [], FakeClock()
        result = make(log, clock, FakePlayer(clock, 0.1, code=1)).perform(b'RIFF', [], 0.1)
        self.assertFalse(result['played'])
        self.assertIn('error', result)

    def test_beak_off_on_exception(self):
        log, clock = [], FakeClock()
        with self.assertRaises(RuntimeError):
            make(log, clock, FakePlayer(clock, 1.0, raise_at=0.15)).perform(b'RIFF', [[0.1, 0.5]], 1.0)
        self.assertEqual(log[-2], ('beak', 'off'))

    def test_hung_player_times_out(self):
        log, clock = [], FakeClock()
        result = make(log, clock, FakePlayer(clock, 99), timeout_margin_s=0.5).perform(b'RIFF', [], 0.2)
        self.assertTrue(result['aborted'])
        self.assertFalse(result['played'])

    def test_no_gpio_reports_unavailable(self):
        log, clock = [], FakeClock()
        result = make(log, clock, FakePlayer(clock, 0.1), beak=False).perform(b'RIFF', [[0, 0.1]], 0.1)
        self.assertEqual(result['beak'], 'unavailable')

    def test_aplay_command_uses_configured_device(self):
        self.assertEqual(aplay_command('/t.wav'), ['aplay', '-q', '/t.wav'])
        self.assertEqual(aplay_command('/t.wav', 'plughw:CARD=Device_1,DEV=0'),
                         ['aplay', '-q', '-D', 'plughw:CARD=Device_1,DEV=0', '/t.wav'])


class LightTest(unittest.TestCase):
    def make(self, pins={'lights': [24, 25]}):
        self.log = []
        self.leds = []

        def factory(pin, active_high):
            led = FakeLed(self.log, pin)
            led.active_high = active_high
            self.leds.append(led)
            return led
        return Light(pins, led_factory=factory)

    def test_on_while_any_reason_holds_it(self):
        light = self.make()
        light.hold('heard')
        light.hold('talking')
        light.release('heard')
        self.assertTrue(light.is_on)
        self.assertEqual(self.log, [(24, 'on'), (25, 'on')])
        light.release('talking')
        self.assertFalse(light.is_on)
        self.assertEqual(self.log[2:], [(24, 'off'), (25, 'off')])

    def test_pins_stay_claimed_and_driven_off(self):
        light = self.make()
        light.open()
        for _ in range(2):
            light.hold('talking')
            light.release('talking')
        self.assertEqual(len(self.leds), 2)
        self.assertFalse(any(led.closed for led in self.leds))
        self.assertEqual(self.log[-2:], [(24, 'off'), (25, 'off')])

    def test_busy_pin_is_retried_next_time(self):
        attempts = []

        def factory(pin, active_high):
            attempts.append(pin)
            return FakeLed([], pin) if len(attempts) > 1 else None
        light = Light({'light': 5}, led_factory=factory)
        light.open()
        self.assertEqual(light.leds, [])
        light.hold('heard')
        self.assertEqual(len(light.leds), 1)
        light.release('heard')
        light.hold('heard')
        self.assertEqual(attempts, [5, 5])

    def test_active_low_wiring_is_passed_to_the_pins(self):
        self.make()
        Light({'lights': [24]}, led_factory=lambda pin, active_high: self.leds.append(active_high), active_high=False).open()
        self.assertEqual(self.leds, [False])

    def test_releasing_unknown_reason_or_no_pins_is_harmless(self):
        light = self.make(pins={})
        light.release('heard')
        light.hold('heard')
        self.assertTrue(light.is_on)
        self.assertEqual(self.log, [])


class RecordingLight:
    def __init__(self, log):
        self.log, self.reasons = log, set()

    def hold(self, reason):
        self.reasons.add(reason)
        self.log.append(('light', 'hold', reason))

    def release(self, reason):
        self.reasons.discard(reason)
        self.log.append(('light', 'release', reason))


class OutputsTest(unittest.TestCase):
    def perform(self, **kw):
        log, clock = [], FakeClock()
        light = RecordingLight(log)
        seen = []
        sink = AplaySink(player_factory=lambda path: FakePlayer(clock, 0.3), clock=clock)
        perf = PollyPerformer({'beak': 17, 'body': 10, 'lights': [24]}, sink, light=light,
                              body_factory=lambda pins: seen.append(pins) or FakeBody(log),
                              clock=clock, sleep=clock.sleep, **kw)
        perf.perform(b'RIFF', [[0.1, 0.2]], 0.3)
        return log, light, seen[0]

    def test_light_on_while_talking_and_moving_then_off(self):
        log, light, pins = self.perform()
        self.assertNotIn('lights', pins)
        self.assertEqual(light.reasons, set())
        self.assertLess(log.index(('light', 'hold', 'talking')), log.index(('body', 'on')))
        self.assertIn(('light', 'hold', 'moving'), log)
        self.assertEqual(log[-2:], [('light', 'release', 'moving'), ('light', 'release', 'talking')])

    def test_body_can_stay_still_while_beak_talks(self):
        log, light, _ = self.perform(move_while_talking=False)
        self.assertNotIn(('body', 'on'), log)
        self.assertNotIn(('light', 'hold', 'moving'), log)
        self.assertIn(('beak', 'on'), log)
        self.assertIn(('light', 'hold', 'talking'), log)

    def test_beak_and_body_are_switched_off_not_released(self):
        log, clock = [], FakeClock()
        body = FakeBody(log)
        sink = AplaySink(player_factory=lambda path: FakePlayer(clock, 0.2), clock=clock)
        perf = PollyPerformer({}, sink, light=RecordingLight([]), body_factory=lambda pins: body,
                              clock=clock, sleep=clock.sleep)
        perf.perform(b'RIFF', [[0.0, 0.1]], 0.2)
        self.assertFalse(body.beak.closed or body.body.closed)
        self.assertEqual(log[-2:], [('beak', 'off'), ('body', 'off')])

    def test_one_body_per_pin_set_per_process(self):
        pins = body_pins({'beak': 917, 'body': 910, 'lights': [924]})
        self.assertEqual(pins, {'beak': 917, 'body': 910})
        self.assertIs(default_body_factory(pins), default_body_factory(dict(pins)))
        self.assertIsNot(default_body_factory(pins), default_body_factory({'beak': 918}))


class FakeLms:
    """Simulates LMS playing Polly's URL: starts after `latency`, runs for `length`."""

    def __init__(self, clock, length, latency=0.5, never_start=False, stop_at=None):
        self.clock, self.length, self.latency = clock, length, latency
        self.never_start, self.stop_at = never_start, stop_at
        self.calls = []
        self.started_at = None

    def play_url(self, pid, url, title):
        self.calls.append(('play_url', pid, url))
        self.started_at = self.clock.t + self.latency

    def status(self, pid):
        if self.never_start or self.clock.t < self.started_at:
            return 'stop', 0.0
        pos = self.clock.t - self.started_at
        if self.stop_at is not None and pos >= self.stop_at:
            return 'stop', 0.0
        return ('play', pos) if pos < self.length else ('stop', 0.0)

    def stop(self, pid):
        self.calls.append(('stop', pid))
        self.never_start = True


class FakeServer:
    def __init__(self, path, host, port):
        self.url = f'http://{host}/polly/x.wav'
        self.closed = False

    def shutdown(self):
        self.closed = True


def make_lms(log, clock, lms, **kw):
    servers = []

    def factory(*a):
        servers.append(FakeServer(*a))
        return servers[-1]
    sink = LmsSink(lms, 'polly-id', '10.0.0.5', clock=clock, server_factory=factory, **kw)
    perf = PollyPerformer({}, sink, body_factory=lambda pins: FakeBody(log), clock=clock, sleep=clock.sleep)
    return perf, servers


class LmsPerformerTest(unittest.TestCase):
    def test_beak_waits_for_lms_start_and_tracks_position(self):
        log, clock = [], FakeClock()
        lms = FakeLms(clock, length=1.0, latency=0.8)
        perf, servers = make_lms(log, clock, lms)
        on_times = []
        orig_on = FakeLed.on

        def spy(led):
            if led.name == 'beak':
                on_times.append(clock.t)
            orig_on(led)
        FakeLed.on = spy
        try:
            result = perf.perform(b'RIFF', [[0.1, 0.3]], 1.0)
        finally:
            FakeLed.on = orig_on
        self.assertTrue(result['played'])
        self.assertEqual(result['audio'], 'lms')
        self.assertEqual(lms.calls[0][:2], ('play_url', 'polly-id'))
        self.assertTrue(on_times and all(t >= 0.8 for t in on_times))
        self.assertTrue(servers[0].closed)
        self.assertEqual(log[-2:], [('beak', 'off'), ('body', 'off')])

    def test_before_play_refusal_never_reaches_lms_and_releases_gpio(self):
        log, clock = [], FakeClock()
        lms = FakeLms(clock, 1.0)
        perf, servers = make_lms(log, clock, lms)

        def refuse():
            raise RuntimeError('synced')
        perf.sink.before_play = refuse
        with self.assertRaisesRegex(RuntimeError, 'synced'):
            perf.perform(b'RIFF', [[0.1, 0.3]], 1.0)
        self.assertEqual((lms.calls, servers), ([], []))
        self.assertEqual(log[-1], ('body', 'off'))

    def test_lms_never_starts_fails_and_not_played(self):
        log, clock = [], FakeClock()
        perf, servers = make_lms(log, clock, FakeLms(clock, 1.0, never_start=True), start_timeout_s=1.0)
        result = perf.perform(b'RIFF', [[0, 1]], 1.0)
        self.assertFalse(result['played'])
        self.assertIn('did not start', result['error'])
        self.assertTrue(servers[0].closed)

    def test_stopped_early_is_not_played(self):
        log, clock = [], FakeClock()
        perf, _ = make_lms(log, clock, FakeLms(clock, 3.0, stop_at=0.6))
        result = perf.perform(b'RIFF', [], 3.0)
        self.assertFalse(result['played'])
        self.assertIn('early', result['error'])

    def test_abort_stops_lms_player(self):
        log, clock = [], FakeClock()
        lms = FakeLms(clock, 2.0)
        perf, _ = make_lms(log, clock, lms)
        abort = threading.Event()
        abort.set()
        result = perf.perform(b'RIFF', [], 2.0, abort)
        self.assertTrue(result['aborted'])
        self.assertIn(('stop', 'polly-id'), lms.calls)


class WavServerTest(unittest.TestCase):
    def test_serves_only_token_path(self):
        fd, path = tempfile.mkstemp(suffix='.wav')
        with os.fdopen(fd, 'wb') as f:
            f.write(b'RIFFdata')
        self.addCleanup(os.unlink, path)
        server = WavServer(path, '127.0.0.1')
        self.addCleanup(server.shutdown)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(server.url, timeout=2) as resp:
            self.assertEqual(resp.read(), b'RIFFdata')
            self.assertEqual(resp.headers['Content-Type'], 'audio/wav')
        base = server.url.rsplit('/', 1)[0]
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            opener.open(base + '/guess.wav', timeout=2)
        ctx.exception.close()
        self.assertEqual(ctx.exception.code, 404)


if __name__ == '__main__':
    unittest.main()
