import json
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from server import make_handler


class FakeService:
    load_s = 0.5

    def __init__(self, error=None):
        self.error, self.birds = error, []

    def self_test(self, bird):
        self.birds.append(bird)
        if self.error:
            raise self.error
        return {'voice_model': 'en_GB-semaine-medium', 'synthesis_s': 0.1}


class SpeechHealthTest(unittest.TestCase):
    def get(self, service, path):
        class Quiet(make_handler(service)):
            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(('127.0.0.1', 0), Quiet)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(f'http://127.0.0.1:{server.server_address[1]}{path}', timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read())

    def test_synthesizes_with_the_requested_bird(self):
        service = FakeService()
        status, body = self.get(service, '/health/speech?bird=polly')
        self.assertEqual((status, body['ok'], service.birds), (200, True, ['polly']))

    def test_synthesis_failure_is_503_without_details(self):
        with self.assertLogs('birdpi.tts', 'ERROR'):
            status, body = self.get(FakeService(RuntimeError('/home/pi/voices missing')), '/health/speech')
        self.assertEqual((status, body), (503, {'error': 'Speech synthesis failed'}))

    def test_unknown_bird_is_400(self):
        self.assertEqual(self.get(FakeService(ValueError('Unknown bird')), '/health/speech?bird=x')[0], 400)


if __name__ == '__main__':
    unittest.main()
