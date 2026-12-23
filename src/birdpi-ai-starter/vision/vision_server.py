"""Polly's vision service: the AI camera reports who is in front of her.

Local only (127.0.0.1). GET /api/vision/people is what the voice service asks before a roast.
POST /api/vision/enroll takes photos of someone with the camera and rebuilds the gallery.
POST /api/vision/pause {"seconds": N} stops the camera while Polly talks (power); it
resumes on POST /api/vision/resume or by itself after N seconds.
The page at / is a live preview for checking recognition (open it through an SSH tunnel).
"""
import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from recognition import enroll_folder, load_gallery, validate_person_id

log = logging.getLogger('birdpi.vision')
HOLD_S = 8.0  # a person still counts as present this long after their face was last seen
MAX_PHOTOS = 20
MAX_BODY = 4096
MAX_PAUSE_S = 120.0

HTML = '''<!doctype html><html lang="en"><meta charset="utf-8"><title>BirdPi Vision Preview</title>
<style>body{background:#101820;color:#f1f5f9;font:16px system-ui;margin:3vw}img{max-width:100%;border-radius:12px}pre{white-space:pre-wrap;background:#1d2935;padding:1em;border-radius:12px} .hint{color:#9fb1c3}</style>
<h1>BirdPi Vision · Polly's camera</h1><p class="hint">Local-only. Polly uses these names in roasts. Nothing is saved except photos you enroll.</p>
<img id="frame" alt="Live camera preview"><h2>Latest detections</h2><pre id="result">Starting camera…</pre>
<script>setInterval(()=>{document.getElementById('frame').src='/frame.jpg?t='+Date.now();fetch('/api/vision/people').then(r=>r.json()).then(j=>document.getElementById('result').textContent=JSON.stringify(j,null,2)).catch(e=>document.getElementById('result').textContent=e.message)},700)</script></html>'''


class Presence:
    """Recognized people seen in the last hold_s seconds, and whose face was biggest (closest)."""

    def __init__(self, hold_s=HOLD_S):
        self.hold_s = hold_s
        self.seen = {}
        self.closest = None  # (time, person_id or None when the biggest face was unknown)

    def update(self, now, faces):
        for face in faces:
            if face['person_id']:
                self.seen[face['person_id']] = (face['display_name'], now)
        if faces:
            self.closest = (now, max(faces, key=lambda f: f['size'])['person_id'])

    def snapshot(self, now):
        people = sorted(({'person_id': pid, 'display_name': name, 'seen_s_ago': round(now - at, 1)}
                         for pid, (name, at) in self.seen.items() if now - at <= self.hold_s),
                        key=lambda p: p['seen_s_ago'])
        closest = self.closest[1] if self.closest and now - self.closest[0] <= self.hold_s else None
        return {'people': people, 'closest': closest}

    def shift(self, seconds):
        """Move every sighting later, so time with the camera paused doesn't age anyone out."""
        self.seen = {pid: (name, at + seconds) for pid, (name, at) in self.seen.items()}
        if self.closest:
            self.closest = (self.closest[0] + seconds, self.closest[1])


class Vision:
    def __init__(self, engine, gallery_path, friends_dir, clock=time.monotonic, sleep=time.sleep):
        self.engine = engine
        self.gallery_path, self.friends_dir = Path(gallery_path), Path(friends_dir)
        self.clock, self.sleep = clock, sleep
        self.presence = Presence()
        self.camera_lock = threading.Lock()  # the camera and the OpenCV models serve one caller at a time
        self.state_lock = threading.Lock()
        self.faces, self.error = [], None
        self.gallery, self.gallery_mtime = {}, None
        self.paused_at, self.paused_until = None, 0.0

    def reload_gallery(self):
        mtime = self.gallery_path.stat().st_mtime_ns if self.gallery_path.is_file() else None
        if mtime != self.gallery_mtime:
            self.gallery, self.gallery_mtime = load_gallery(self.gallery_path), mtime

    def process(self, frame):
        """Recognize the faces in one BGR frame and update who is present."""
        self.reload_gallery()
        faces = []
        for face in self.engine.faces(frame):
            x, y, w, h = [int(v) for v in face[:4]]
            match = self.engine.best_match(self.engine.embedding(frame, face), self.gallery)
            pid = match['person_id']
            faces.append({'person_id': pid, 'display_name': self.gallery[pid]['display_name'] if pid else None,
                          'similarity': match['similarity'], 'size': w * h, 'bbox': [x, y, w, h]})
        with self.state_lock:
            self.presence.update(self.clock(), faces)
            self.faces, self.error = faces, None
        return faces

    def people(self):
        with self.state_lock:
            now = self._expire_pause()
            result = self.presence.snapshot(self.paused_at if self.paused_at is not None else now)
            result.update(faces_in_view=len(self.faces), error=self.error, paused=self.paused_at is not None)
        return result

    def pause(self, seconds):
        """Stop looking for `seconds` at most; a voice service that dies mid-line can't leave the camera off."""
        if not 0 < seconds <= MAX_PAUSE_S:
            raise ValueError(f'seconds must be 0-{MAX_PAUSE_S:g}')
        with self.state_lock:
            now = self.clock()
            if self.paused_at is None:
                self.paused_at = now
            self.paused_until = max(self.paused_until, now + seconds)

    def resume(self):
        with self.state_lock:
            self._resume(self.clock())

    def is_paused(self):
        with self.state_lock:
            self._expire_pause()
            return self.paused_at is not None

    def _expire_pause(self):
        now = self.clock()
        if self.paused_at is not None and now >= self.paused_until:
            self._resume(now)
        return now

    def _resume(self, now):
        if self.paused_at is not None:
            self.presence.shift(now - self.paused_at)
            self.paused_at, self.paused_until = None, 0.0
            self.faces = []

    def enroll(self, capture, person_id, display_name=None, photos=5):
        """Save camera photos with exactly one face to friends/<person_id>/, then rebuild the gallery."""
        validate_person_id(person_id)
        if display_name is not None and not (isinstance(display_name, str) and 0 < len(display_name.strip()) <= 70):
            raise ValueError('display_name must be 1-70 characters')
        if not 1 <= photos <= MAX_PHOTOS:
            raise ValueError(f'photos must be 1-{MAX_PHOTOS}')
        folder = self.friends_dir / person_id
        folder.mkdir(parents=True, exist_ok=True)
        profile = folder / 'profile.json'
        if display_name or not profile.exists():
            profile.write_text(json.dumps({'display_name': (display_name or person_id).strip()}, indent=2) + '\n')
        stamp = time.strftime('%Y%m%d-%H%M%S')
        saved = 0
        for _ in range(photos * 10):
            if saved == photos:
                break
            frame = capture()
            if len(self.engine.faces(frame)) == 1:
                saved += 1
                self.engine.cv2.imwrite(str(folder / f'cam-{stamp}-{saved}.jpg'), frame)
                self.sleep(0.7)  # time to turn the head a little between photos
            else:
                self.sleep(0.2)
        result = enroll_folder(self.engine, self.friends_dir, self.gallery_path)
        result['photos_saved'] = saved
        return result


def startup_wait(start_after_s, uptime_path='/proc/uptime'):
    """Seconds left until `start_after_s` after boot; 0 if already past or uptime is unknown."""
    try:
        uptime = float(Path(uptime_path).read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return 0.0
    return max(0.0, start_after_s - uptime)


def serve(engine, gallery_path, friends_dir, host='127.0.0.1', port=8090, fps=2, start_after_s=30):
    from picamera2 import Picamera2
    import cv2
    if fps <= 0 or fps > 10:
        raise ValueError('fps must be between 0 and 10')
    camera = Picamera2()
    camera.configure(camera.create_preview_configuration(main={'size': (960, 540), 'format': 'RGB888'}))
    camera.start()
    running = {'camera': True}
    vision = Vision(engine, gallery_path, friends_dir)
    preview = {'jpeg': b'', 'wanted_until': 0.0}
    stop = threading.Event()
    wake = threading.Event()  # a pause should turn the camera off now, not after the frame wait

    def set_camera(on):
        if running['camera'] != on:
            with vision.camera_lock:
                if on:
                    camera.start()
                else:
                    camera.stop()
                running['camera'] = on
            log.info('Camera %s', 'on' if on else 'off while Polly talks')

    def loop():
        # Boot is the power peak (speech models, health check); a weak supply can't take face matching too.
        delay = startup_wait(start_after_s)
        if delay:
            log.info('Waiting %.0f s after boot before watching for faces', delay)
            stop.wait(delay)
        while not stop.is_set():
            started = time.monotonic()
            try:
                if vision.is_paused():
                    set_camera(False)
                    wake.wait(0.1)
                    wake.clear()
                    continue
                set_camera(True)
                with vision.camera_lock:
                    # Picamera2's RGB888 arrays are BGR-ordered, which is what OpenCV expects.
                    frame = camera.capture_array()
                    faces = vision.process(frame)
                if started < preview['wanted_until']:
                    for face in faces:
                        x, y, w, h = face['bbox']
                        label = f"{face['display_name'] or 'Unknown'} {face['similarity'] or ''}"
                        cv2.rectangle(frame, (x, y), (x + w, y + h), (50, 220, 120), 2)
                        cv2.putText(frame, label, (x, max(22, y - 8)), cv2.FONT_HERSHEY_SIMPLEX, .55, (50, 220, 120), 2)
                    ok, data = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, 78])
                    if ok:
                        preview['jpeg'] = data.tobytes()
            except Exception as exc:
                log.exception('Vision frame failed')
                with vision.state_lock:
                    vision.error = str(exc)
            wake.wait(max(0.02, 1 / fps - (time.monotonic() - started)))
            wake.clear()

    class Handler(BaseHTTPRequestHandler):
        def send_body(self, code, body, mime='application/json'):
            self.send_response(code)
            self.send_header('Content-Type', mime)
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            route = urlparse(self.path).path
            if route == '/':
                self.send_body(200, HTML.encode(), 'text/html; charset=utf-8')
            elif route == '/api/vision/people':
                self.send_body(200, json.dumps(vision.people()).encode())
            elif route == '/frame.jpg':
                preview['wanted_until'] = time.monotonic() + 5  # only draw/encode frames while someone watches
                self.send_body(200, preview['jpeg'], 'image/jpeg')
            else:
                self.send_error(404)

        def do_POST(self):
            route = urlparse(self.path).path
            if route not in ('/api/vision/enroll', '/api/vision/pause', '/api/vision/resume'):
                self.send_error(404)
                return
            try:
                length = int(self.headers.get('Content-Length') or 0)
                if route == '/api/vision/resume':
                    vision.resume()
                    wake.set()
                    self.send_body(200, b'{"paused": false}')
                    return
                if not 0 < length <= MAX_BODY:
                    raise ValueError('JSON body required (max 4 KB)')
                request = json.loads(self.rfile.read(length))
                if not isinstance(request, dict):
                    raise ValueError('JSON object required')
                if route == '/api/vision/pause':
                    vision.pause(float(request.get('seconds', 0)))
                    wake.set()
                    self.send_body(200, b'{"paused": true}')
                    return
                with vision.camera_lock:
                    if not running['camera']:
                        raise ValueError('camera is off while Polly talks; try again in a moment')
                    result = vision.enroll(camera.capture_array, str(request.get('person_id', '')),
                                           request.get('display_name'), int(request.get('photos', 5)))
            except (ValueError, TypeError) as exc:
                self.send_body(400, json.dumps({'error': str(exc)}).encode())
                return
            except Exception as exc:
                log.exception('Enrollment failed')
                self.send_body(500, json.dumps({'error': str(exc)}).encode())
                return
            log.info('Enrolled %s: %s', request.get('person_id'), result.get('enrolled'))
            self.send_body(200, json.dumps(result).encode())

        def log_message(self, *_):
            pass

    thread = threading.Thread(target=loop, daemon=True)
    thread.start()
    log.info('BirdPi vision at http://%s:%d', host, port)
    try:
        ThreadingHTTPServer((host, port), Handler).serve_forever()
    finally:
        stop.set()
        wake.set()
        thread.join(timeout=2)
        if running['camera']:
            camera.stop()
