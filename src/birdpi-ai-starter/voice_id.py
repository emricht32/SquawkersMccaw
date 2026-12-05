#!/usr/bin/env python3
"""Who is talking: Vosk speaker voiceprints (x-vectors) matched against friends/<id>/voice.json.

Enroll (the mic is exclusive, so stop the voice service while recording):
  sudo systemctl stop birdpi-voice && .venv/bin/python voice_id.py enroll jon; sudo systemctl start birdpi-voice
"""
import argparse
import json
import math
import subprocess
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
REPO_DIR = BASE_DIR.parent.parent
FRIENDS_DIR = BASE_DIR / 'friends'
SAMPLE_RATE = 16000
MIN_FRAMES = 100  # Vosk frames are 10 ms; shorter utterances give unreliable voiceprints
PROMPT = """Read this out loud in your normal voice, with short pauses between sentences:
  Hey Polly, roast me if you dare.
  I came to this party for the snacks and the music.
  My favourite colour is blue and I like long walks on the beach.
  Polly want a cracker? I bet you do.
  The quick brown fox jumps over the lazy dog.
  One, two, three, four, five, six, seven, eight, nine, ten.
"""


def cosine(a, b):
    dot = sum(x * y for x, y in zip(a, b))
    norm = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return dot / norm if norm else 0.0


def voiceprint(result):
    """The x-vector from one Vosk result, or None if it is missing or too short."""
    if len(result.get('spk') or []) and result.get('spk_frames', 0) >= MIN_FRAMES:
        return result['spk']
    return None


class VoicePrints:
    def __init__(self, friends_dir=FRIENDS_DIR, threshold=0.5, margin=0.05):
        self.friends_dir, self.threshold, self.margin = Path(friends_dir), threshold, margin

    def load(self):
        prints = {}
        for path in sorted(self.friends_dir.glob('*/voice.json')):
            vectors = json.loads(path.read_text()).get('xvectors') or []
            if vectors:
                prints[path.parent.name] = vectors
        return prints

    def identify(self, vector):
        """(person_id or None, {person_id: score}). Needs a clear winner, like face matching."""
        scores = {pid: round(max(cosine(vector, v) for v in vectors), 3) for pid, vectors in self.load().items()}
        ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
        if not ranked or ranked[0][1] < self.threshold:
            return None, scores
        if len(ranked) > 1 and ranked[0][1] - ranked[1][1] < self.margin:
            return None, scores
        return ranked[0][0], scores


def save(friends_dir, person_id, vectors, replace=False):
    folder = Path(friends_dir) / person_id
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / 'voice.json'
    old = [] if replace or not path.exists() else json.loads(path.read_text()).get('xvectors', [])
    path.write_text(json.dumps({'version': 1, 'xvectors': old + vectors}) + '\n')
    return len(old) + len(vectors)


def record_prints(model_path, speaker_model_path, device, seconds):
    from vosk import KaldiRecognizer, Model, SetLogLevel, SpkModel
    SetLogLevel(-1)
    rec = KaldiRecognizer(Model(str(model_path)), SAMPLE_RATE)
    rec.SetSpkModel(SpkModel(str(speaker_model_path)))
    cmd = ['arecord', '-D', device, '-f', 'S16_LE', '-r', str(SAMPLE_RATE), '-c', '1', '-t', 'raw', '-q', '-d', str(seconds)]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    vectors = []
    while True:
        data = proc.stdout.read(4000)
        if not data:
            break
        if rec.AcceptWaveform(data):
            result = json.loads(rec.Result())
            if voiceprint(result):
                vectors.append(voiceprint(result))
                print(f"  heard: {result.get('text', '')!r}", flush=True)
    result = json.loads(rec.FinalResult())
    if voiceprint(result):
        vectors.append(voiceprint(result))
    if proc.wait() != 0:
        raise SystemExit(f"arecord failed: {proc.stderr.read().decode().strip()} (is birdpi-voice still running?)")
    return vectors


def main():
    sys.path.insert(0, str(BASE_DIR))
    import birdpi_bridge
    cfg = birdpi_bridge.load_config(birdpi_bridge.default_config_path())
    voice = cfg.get('voice', {})
    p = argparse.ArgumentParser(description="Polly's voice recognition")
    sub = p.add_subparsers(dest='command', required=True)
    e = sub.add_parser('enroll', help='Record someone talking and save their voiceprints')
    e.add_argument('person_id', help='Same name as their friends/<person_id>/ photo folder')
    e.add_argument('--seconds', type=int, default=30)
    e.add_argument('--replace', action='store_true', help='Forget their earlier voiceprints')
    t = sub.add_parser('test', help='Record a few seconds and say who it sounds like')
    t.add_argument('--seconds', type=int, default=6)
    args = p.parse_args()
    model = REPO_DIR / voice.get('vosk_model', 'models/vosk-model-small-en-us-0.15')
    speaker_model = REPO_DIR / voice.get('speaker_model', 'models/vosk-model-spk-0.4')
    if not speaker_model.is_dir():
        raise SystemExit(f'Speaker model missing: {speaker_model}. Re-run pi5_setup.sh with --vision.')
    device = voice.get('mic_device', 'default')
    if args.command == 'enroll':
        print(PROMPT, flush=True)
        vectors = record_prints(model, speaker_model, device, args.seconds)
        if len(vectors) < 3:
            raise SystemExit(f'Only {len(vectors)} usable sentences; speak more (and louder) and try again.')
        total = save(FRIENDS_DIR, args.person_id, vectors, args.replace)
        print(f'Saved {len(vectors)} voiceprints for {args.person_id} ({total} total).')
    else:
        prints = VoicePrints(threshold=float(voice.get('speaker_threshold', 0.5)))
        print('Say something...', flush=True)
        for vector in record_prints(model, speaker_model, device, args.seconds):
            print(json.dumps(dict(zip(('speaker', 'scores'), prints.identify(vector)))))


if __name__ == '__main__':
    main()
