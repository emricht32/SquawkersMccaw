# BirdPi AI v10 — Polly/José physical bird topology

## Important separation
- Comedy/roasts (including chirp selection, TTS and any pre/post squawks): **Polly only**.
- Singing (existing LMS/song scheduler): **José only**.
- No Polly-to-José dialogue, even when physically separate.
- The imported comedy library may contain old José/Michael/Fritz/Pierre jokes. This bridge **never selects or plays them**.
- Polly roasts only when operator has explicitly enabled `adult_mode` and audience member has challenged her (`direct_insult`, `roast_request` or `roast_challenge`).

## Physical topologies

| bird_count | Polly comedy / Pi 5 | José singing / BirdPi main | Other birds |
|--|--|--|--|
| 1 | main bird | disabled | none |
| 4 | main bird | same main bird | Michael, Fritz, Pierre |
| 5 | dedicated Polly bird | distinct José bird | Michael, Fritz, Pierre |

Configure `config/birdpi_topology.json`: `bird_count` = `1`, `4`, or `5`. Explicit configuration is intentional. Do not switch roles just because a Wi-Fi node temporarily disconnects. Changing count requires deliberate reconfiguration.

## Mic and speaker (Pi 5, solo Polly)

The mic and speaker are **not auto-detected**. `pi5_setup.sh` saves fixed ALSA device names in `config/birdpi_topology.local.json`, and Polly uses exactly those:

| Setting | Setup flag | Used by |
|--|--|--|
| `voice.mic_device` | `--mic plughw:CARD=<name>,DEV=0` | `birdpi-voice` (`arecord`) |
| `audio.aplay_device` | `--speaker plughw:CARD=<name>,DEV=0` | Polly's speech (`aplay`) |

Find the names with `arecord -l` (mic) and `aplay -l` (speaker), and test them with `arecord -D <dev> -d 3 /tmp/t.wav` and `aplay -D <dev> /usr/share/sounds/alsa/Front_Center.wav`. Leave a flag out and that device falls back to ALSA `default`. On a Pi 5, `default` plays to HDMI (`audio open error: Unknown error 524` with no HDMI audio) and may not be able to record (`capture slave is not defined`).

Re-run `pi5_setup.sh` with new `--mic`/`--speaker` values when:
- you plug in a different mic or speaker, or
- the card names change. Two generic USB audio devices are named `Device` and `Device_1` in the order Linux finds them, so the names can swap after a reboot. Compare `cat /proc/asound/cards` before and after a reboot.

## Face recognition (AI camera)

With the AI camera, Polly knows who she is roasting:
- **Roast by name:** Polly names the person who asked. Their voice is matched against enrolled voiceprints, and the name is used only if that person's face is also in view. If the voice is unknown, too short to tell, or belongs to someone out of view, she roasts without a name: at a party a wrong name is worse than none. Until anyone has voiceprints, she falls back to the closest recognized face.
- **No repeat jokes:** everyone she recognizes counts as a listener (plus the speaker if recognized by voice), so the same person never hears the same joke family twice.

It doesn't change *when* she roasts: that still needs adult mode plus "roast me" or an insult. If the camera or vision service is down, roasts still work, just without names.

Setup: `./pi5_setup.sh --birds 1 --vision` (plus your usual `--mic`/`--speaker`/`--adult-mode`). It installs `imx500-all`, `python3-picamera2` and `python3-opencv`, downloads the YuNet/SFace face models, sets `vision.enabled` in `config/birdpi_topology.local.json`, and adds the `birdpi-vision` service. That service owns the camera, runs on system Python and serves `127.0.0.1:8090`. Reboot once after the first install.

Adding people (private; nothing leaves the Pi, and photos and the gallery are git-ignored):
- **With Polly's camera:** stand in front of her and run `python3 vision/vision_cli.py add jon --name Jon` (takes 5 photos, turn your head a little).
- **From photos:** copy photos into `friends/jon/`, optionally add `friends/jon/profile.json` with `{"display_name": "Jon"}`, then `python3 vision/vision_cli.py enroll`. Group photos work if the folder also has at least one photo of the person alone: Polly learns only the face in the group shot that matches those single-face photos.

Check it: `curl -s localhost:8090/api/vision/people` lists who is seen (`closest` is who gets named). For a live picture, run `ssh -L 8090:127.0.0.1:8090 polly@birdpi.local` and open http://localhost:8090. If strangers get names, raise `--threshold` (default 0.42) on `vision_cli.py live` in the `birdpi-vision` unit.

Voices (same `friends/<id>/` folder, saved as `voice.json`; `--vision` setup downloads the Vosk speaker model `vosk-model-spk-0.4`). The mic can only be used by one program, so stop the voice service while recording:
- **Enroll:** `sudo systemctl stop birdpi-voice && .venv/bin/python voice_id.py enroll jon; sudo systemctl start birdpi-voice`. Read the printed sentences for 30 s; run it again later to add more (`--replace` starts over). Use the same id as the photo folder.
- **Test:** `sudo systemctl stop birdpi-voice && .venv/bin/python voice_id.py test; sudo systemctl start birdpi-voice` prints who each sentence sounds like, with scores. Each roast also logs `Voice: speaker=... scores=...` in `journalctl -u birdpi-voice`.
- **Tune:** `voice.speaker_threshold` (default 0.5) in `config/birdpi_topology.local.json`: raise it if strangers match, lower it if enrolled people come back unknown. Short commands like "roast me" give weaker voiceprints than full sentences.
- If you rsync photos from another computer, add `--exclude 'voice.json'` so `--delete` keeps the voiceprints.

Tests (Mac, no camera): `cd vision/tests && python3 -m unittest test_gallery test_vision_server`.

## Quick run

```sh
cd ~/SquawkersMccaw/src/birdpi-ai-starter
.venv/bin/python chirp_engine.py import libraries/birdpi_comedy_library.json
.venv/bin/python birdpi_bridge.py status
.venv/bin/python birdpi_bridge.py roast --tags adult_mode,direct_insult --listeners guest7 --session party1
# With running Piper server on :8081 and working ALSA default:
.venv/bin/python birdpi_bridge.py roast --tags adult_mode,direct_insult --listeners guest7 --session party1 --play
.venv/bin/python birdpi_bridge.py song-route
```

`roast` without `--play` is a preview, without recording it as heard. `--play` sends Polly speech to the Pi 5's configured ALSA output and then logs the joke as played. It **does not currently drive the beak motor**; its metadata includes the mouth cues for integration. `song-route` does not actually start playback, and in single-bird mode intentionally fails. Existing songs should remain managed by your BirdPi main application and timing system.

## Next hardware/API integration

The existing `SquawkersMccaw` main controller / node firmware was not included in this ZIP. To synchronize physical beak motion and make shared physical main-bird playback safe, we still need to connect the Pi 5 service to the actual controller/song callbacks and implement an **exclusive audio-and-motor lock**. In 4-bird mode, a song and roast must not play simultaneously on the shared main bird. In 5-bird mode, Polly does not join the LMS singing schedule. Add a verified real-device-count source and a discovery UI after controller integration; do not infer count from stale registration.

### Concurrency and legacy CLI

`birdpi_bridge.py roast --play` serializes bridge-driven Polly audio using `data/birdpi-main-performance.lock`. This **does not yet prevent the existing BirdPi song engine** from starting a José song: the real song scheduler must acquire the same lock (or exchange explicit begin/end/busy events) in 4-bird mode. For now do not test concurrent songs and Polly comedy on the shared bird. Use `birdpi_bridge.py` instead of the legacy `chirp_engine.py select` CLI: the legacy CLI remains available for testing library entries and does **not** enforce new stage roles.
