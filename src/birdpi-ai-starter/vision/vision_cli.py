#!/usr/bin/env python3
"""Polly's face recognition. Runs on system Python (apt Picamera2/OpenCV), not the venv."""
import argparse
import json
import logging
import time
import urllib.error
import urllib.request
from pathlib import Path
from recognition import FaceEngine, enroll_folder, load_gallery, recognize_image

ROOT = Path(__file__).resolve().parent.parent
SERVICE_URL = 'http://127.0.0.1:8090'


def add_person(url, person_id, display_name, photos):
    """Ask the running vision service to photograph someone (it owns the camera)."""
    body = json.dumps({'person_id': person_id, 'display_name': display_name, 'photos': photos}).encode()
    request = urllib.request.Request(url.rstrip('/') + '/api/vision/enroll', body, {'Content-Type': 'application/json'})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=120) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        raise SystemExit(json.load(exc).get('error', str(exc)))
    except OSError as exc:
        raise SystemExit(f'Vision service not reachable at {url} ({exc}). Is birdpi-vision running?')


def main():
    p = argparse.ArgumentParser(description="Polly's face recognition")
    p.add_argument('--friends', default=str(ROOT / 'friends'))
    p.add_argument('--gallery', default=str(ROOT / 'vision' / 'gallery.json'))
    p.add_argument('--threshold', type=float, default=0.42, help='Match threshold (cosine); raise it if strangers get names')
    sub = p.add_subparsers(dest='command', required=True)
    a = sub.add_parser('add', help="Photograph someone with Polly's camera and add them (needs birdpi-vision running)")
    a.add_argument('person_id', help='Folder name under friends/: letters, numbers, _ or -')
    a.add_argument('--name', help='Name Polly says (default: person_id)')
    a.add_argument('--photos', type=int, default=5)
    a.add_argument('--url', default=SERVICE_URL)
    sub.add_parser('enroll', help='Rebuild the gallery from photos in friends/<person_id>/')
    r = sub.add_parser('recognize', help='Identify faces in a saved image')
    r.add_argument('image')
    c = sub.add_parser('capture', help='Save one camera image (stop birdpi-vision first; it owns the camera)')
    c.add_argument('--output', default=str(ROOT / 'vision' / 'capture.jpg'))
    l = sub.add_parser('live', help='Run the vision service: camera + API on 127.0.0.1:8090')
    l.add_argument('--host', default='127.0.0.1')
    l.add_argument('--port', type=int, default=8090)
    l.add_argument('--fps', type=float, default=2)
    l.add_argument('--start-after', type=float, default=30, help='Seconds after boot before face matching starts')
    args = p.parse_args()
    if args.command == 'add':
        print(json.dumps(add_person(args.url, args.person_id, args.name, args.photos), indent=2))
        return
    if args.command == 'capture':
        from picamera2 import Picamera2
        camera = Picamera2()
        camera.configure(camera.create_still_configuration(main={'size': (1280, 720)}))
        camera.start()
        try:
            time.sleep(1.5)
            destination = Path(args.output)
            destination.parent.mkdir(parents=True, exist_ok=True)
            camera.capture_file(str(destination))
            print(destination)
        finally:
            camera.stop()
        return
    engine = FaceEngine(match_threshold=args.threshold)
    if args.command == 'enroll':
        result = enroll_folder(engine, args.friends, args.gallery)
    elif args.command == 'recognize':
        result = {'faces': recognize_image(engine, args.image, load_gallery(args.gallery))}
    else:
        from vision_server import serve
        logging.basicConfig(level=logging.INFO, format='[%(asctime)s] %(name)s %(levelname)s: %(message)s')
        serve(engine, args.gallery, args.friends, host=args.host, port=args.port, fps=args.fps,
              start_after_s=args.start_after)
        return
    print(json.dumps(result, indent=2))

if __name__ == '__main__':
    main()
