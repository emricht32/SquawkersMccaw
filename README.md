# Squawkers McCaw Tiki Room / BirdPi (Refactor in progress)

Animatronic multi-Pi "Tiki Room" system powered by piCorePlayer, featuring:

- **piCorePlayer** for UI, configuration, and audio playback
- **Logitech Media Server (LMS)** for synchronized multi-room audio  
- **Squeezelite** players running on each Raspberry Pi  
- **Squawkers McCaw animatronic birds** with LED-controlled beaks, body lights, and spotlights
- A **Main Pi** running LMS, coordinating audio, and hosting the **birdpi-main** service
- **Node Pis** running `bird_daemon.py` and controlling individual birds via GPIO

## Architecture Overview

This system uses a client/server architecture where:
1. **piCorePlayer + LMS** provide the web UI and manage synchronized audio playback
2. A **Main BirdPi** (`birdpi-main`) runs `bird_daemon.py` in "main" mode and coordinates choreography
3. **Node BirdPis** (`birdpi-*`) each auto-start `bird_daemon.py` on boot in "node" mode
4. On startup, all node BirdPis automatically connect to the main BirdPi
5. The main BirdPi drives GPIO patterns across nodes based on song choreography intervals

## Quick Start

### 1. Deploy on piCorePlayer
On your main piCorePlayer device (e.g., `birdpi-main.local`):

```bash
# Clone repository to persistent storage
cd /mnt/mmcblk0p2/tc
git clone https://github.com/emricht32/SquawkersMccaw.git
```

Repeat the clone step on each node BirdPi (`birdpi-fritz`, `birdpi-pierre`, etc.).

### 2. Configure Bird Roles and Auto-start
- Configure hostnames so one Pi is `birdpi-main` and the rest are `birdpi-*` nodes.
- Configure per-bird GPIO and choreography in `config_single_bird.json` and `config_multi_song_with_triggers.json`.
- Ensure your TinyCore/piCorePlayer boot configuration starts `bird_daemon.py` on boot on all Pis.

On each Pi, `bird_daemon.py` will detect whether it is the main or a node (based on hostname) and behave accordingly. Nodes will automatically connect to the main.

### 3. Test
From the main BirdPi:
```bash
cd /mnt/mmcblk0p2/tc/SquawkersMccaw
./birdctl status
```

You should see all node BirdPis reported as connected. Start a song via LMS and observe the birds.

## TinyCore / piCorePlayer Deployment Details

### Persistent Storage Layout
All persistent data lives on the SD card partition at `/mnt/mmcblk0p2`:
```
/mnt/mmcblk0p2/tc/
  ├── SquawkersMccaw/              (this repository)
  │   ├── music/
  │   └── src/
  └── birdpi-logs/                 (daemon and system logs)
```

### Configuration Files

**Bird Hardware Config**: `config_single_bird.json` (per node)
```json
{
  "on_light": 5,
  "beak": 17,
  "body": 10,
  "lights": [24,25],
  "on_time": 0.5
}
```

`lights` may be a single GPIO number (e.g. `25`) or a list of GPIO numbers (e.g. `[24,25]`); all configured spotlight LEDs will turn on/off together when the bird is dancing.

**Song Choreography**: `config_multi_song_with_triggers.json`
Defines singing and dancing intervals for each bird in each song.

### Optional Fallback Wi-Fi Access Point (AP)

On headless piCorePlayer installs, you can enable a small fallback AP so that if Wi-Fi does not connect on boot, the Pi brings up a `BirdPi` Wi-Fi network and you can still reach the piCorePlayer UI.

On a BirdPi (main or node):

```bash
cd /mnt/mmcblk0p2/tc/SquawkersMccaw
sudo sh birdpi_install_fallback_ap.sh
```

This script:
- Writes `hostapd.conf` and `dnsmasq.conf` into `/mnt/mmcblk0p2/tc/birdpi-ap/`
- Installs `birdpi-fallback-ap.sh` into `/mnt/mmcblk0p2/tc/birdpi-ap/`
- Appends a small check to `/opt/bootlocal.sh` so that on boot it waits for Wi-Fi to connect and, if it does not, starts an AP with SSID **BirdPi** (passphrase **squawkers**)
- Logs to `/mnt/mmcblk0p2/tc/birdpi-logs/fallback_ap.log`

Once active, connect to the `BirdPi` Wi-Fi network and open `http://192.168.4.1/` to reach the piCorePlayer UI and fix Wi-Fi settings. When normal Wi-Fi connects successfully on boot, the fallback AP will not be started.

## Testing & Troubleshooting

### Check Daemon Status
```bash
cd /mnt/mmcblk0p2/tc/SquawkersMccaw
./birdctl status
```

### View Logs
```bash
tail -f /mnt/mmcblk0p2/tc/birdpi-logs/daemon.log
```

If nodes do not appear as connected, verify hostname configuration and network connectivity between Pis.

### If You Lose Wi-Fi Access

If a BirdPi boots and fails to join your normal Wi-Fi (so you cannot reach the piCorePlayer UI):

1. On that Pi (via console/serial), install the fallback AP helper:
  ```bash
  cd /mnt/mmcblk0p2/tc/SquawkersMccaw
  sudo sh birdpi_install_fallback_ap.sh
  ```
2. Reboot. If Wi-Fi still does not connect within the timeout, the Pi will start an AP:
  - SSID: `BirdPi`
  - Passphrase: `squawkers`
3. Connect to that network from a laptop/phone and open `http://192.168.4.1/` to reach the piCorePlayer UI and fix Wi-Fi settings.

## Bird Setup

### Roles & Hostnames
- Main: `birdpi-main` (runs LMS, plus runs Jose)
- Node: `birdpi-fritz`, `birdpi-pierre`, `birdpi-michael`, etc.

Each node runs Squeezelite and controls one physical bird via GPIO.

### GPIO Pin Mapping
Default pins (BCM numbering):
- Beak LED: GPIO 17
- Body LED: GPIO 10  
- Spotlight: GPIO 25

Configure per-node in `config_single_bird.json`.

### Song Choreography Format
```json
{
  "name": "tiki",
  "individuals": [
    {
      "name": "Fritz",
      "singing": [[0, 5], [10, 15]],
      "dancing": [[5, 10]]
    }
  ]
}
```
- `singing`: Beak moves, body/spotlight on
- `dancing`: Body/spotlight on only

## Development

### Local Testing (Without GPIO)
The system gracefully degrades without `gpiozero`:
```bash
cd src
python3 -c "import bird; print('bird module imported successfully')"
```

### Adding New Songs
1. Place audio files in `music/<song_name>/`
2. Add choreography to `config_multi_song_with_triggers.json`
3. Add song metadata to LMS library

### Updating bird_daemon or bird.py
After editing `src/bird_daemon.py` or `src/bird.py`, redeploy your changes by pulling the latest code on each Pi and rebooting so `bird_daemon.py` is restarted with the new logic.

## API & Health Monitoring

The system no longer includes a custom web interface. Use:
- **piCorePlayer Web UI**: `http://birdpi-main.local` (port 80)
- **LMS Web UI**: `http://birdpi-main.local:9000`
- **Daemon logs**: `/mnt/mmcblk0p2/tc/birdpi-logs/daemon.log`

## Deprecated Features

The following components have been moved to `deprecated/` and are no longer actively maintained:
- Custom Python web interface (`web_interface.py`)
- Direct audio playback orchestration (`play_audio.py`)
- Bird registry and provisioning systems
- BLE song selector
- Voice input/speech recognition
- WiFi credential exchange

These are replaced by piCorePlayer's native UI and the `bird_daemon.py`-based architecture.

## Polly (Pi 5): roasting parrot with face and voice recognition

Polly is the comedian. She runs on a Raspberry Pi 5 (Raspberry Pi OS / Debian 13, 64-bit) from `src/birdpi-ai-starter/`: a Piper voice, Vosk speech recognition, a joke library, the beak on GPIO, and optionally the AI camera.

### Roles
- Comedy and roasts: **Polly only**. Singing: **José only**. No Polly-to-José dialogue, even when they are separate birds.
- The comedy library still contains old José/Michael/Fritz/Pierre jokes; Polly's bridge **never selects or plays them**.
- Polly roasts only when the operator has enabled adult mode **and** someone challenges her ("Hey Polly, roast me", an insult, "Polly want a cracker?").

| `bird_count` | Polly (comedy, Pi 5) | José (singing) | Other birds |
|--|--|--|--|
| 1 | Polly | none | none |
| 4 | shares the main bird with José | main bird | Michael, Fritz, Pierre |
| 5 | her own bird | his own bird | Michael, Fritz, Pierre |

`bird_count` is set explicitly in `config/birdpi_topology.json`. Roles never change because a node drops off Wi-Fi.

### Setup
```bash
cd ~/SquawkersMccaw/src/birdpi-ai-starter
./pi5_setup.sh --birds 1 --mic plughw:CARD=Device,DEV=0 --speaker plughw:CARD=Device_1,DEV=0 --adult-mode --vision
sudo reboot
```
- `--birds 1`: solo Polly, speaking straight through ALSA (no music server). `--birds 5` adds LMS and Polly's Squeezelite player (`--lms-deb` required).
- `--vision`: AI camera face recognition and voice recognition (see below).
- Services: `birdpi-tts` (Piper, :8081), `birdpi-voice` (mic + triggers), `birdpi-vision` (camera, :8090). Per-device settings go to the git-ignored `config/birdpi_topology.local.json`.
- Updates arrive by pushing to `deploy/polly` and rebooting Polly; she installs them at boot and says "Update installed." When there was nothing to install and she started fine, she says "Already up to date. Polly is now running." (offline: "I couldn't check for updates. Polly is now running."). No SSH needed for code, joke-library or updater changes: the voice service imports the libraries every time it starts, and after a healthy start the updater replaces its own script and systemd units with the ones from the verified commit (downloaded from GitHub, never copied from the checkout). Only dependency, music and setup-script changes still say "Some setup changes need a human." See `BACKLOG.md` (Milestone A) for the updater.

### Power
Polly needs the official Raspberry Pi 27 W USB-C supply (5.1 V / 5 A) and a short, thick cable. On a weaker supply the Pi browns out and restarts, usually in the first minute (speech models loading, the startup health check, talking) — that was the Dec 22 reboot loop.
- **She tells you:** after each start, if the supply sagged (`vcgencmd get_throttled`), she adds "My power supply is too weak. Some things may not work." `birdpi-update status` shows `"undervoltage": true`.
- **Motors and light:** power them from their own supply through the driver board (grounds joined), not from the Pi's 5 V pin. A USB speaker that gets loud is better on a powered hub.
- **Less peak load:** the camera is switched off while Polly talks or moves (roasts, greetings, announcements) and back on when she's done; people in view stay "present" meanwhile. It also waits until 30 s after boot before matching faces and runs at 2 fps (`vision_cli.py live --start-after 30 --fps 2`). Optionally cap the CPU in `/boot/firmware/config.txt` with `arm_freq=2000` (from 2400) and reboot.
- **Check:** `vcgencmd pmic_read_adc EXT5V_V` should stay at about 5 V or more, also while she talks; `vcgencmd get_throttled` should be `0x0`.

### Mic and speaker
They are **not auto-detected**. Setup saves fixed ALSA names, and Polly uses exactly those:

| Setting | Setup flag | Used by |
|--|--|--|
| `voice.mic_device` | `--mic plughw:CARD=<name>,DEV=0` | `birdpi-voice` (`arecord`) |
| `audio.aplay_device` | `--speaker plughw:CARD=<name>,DEV=0` | Polly's speech (`aplay`) |

Find the names with `arecord -l` and `aplay -l`; test with `arecord -D <dev> -d 3 /tmp/t.wav` and `aplay -D <dev> /usr/share/sounds/alsa/Front_Center.wav`. Without a flag the device falls back to ALSA `default`, which on a Pi 5 plays to HDMI (`audio open error: Unknown error 524`) and may not record (`capture slave is not defined`).

**Two generic USB audio devices swap names** (`Device`, `Device_1`) when you change ports or they're found in a different order; then Polly hears you, the light flashes, and nothing plays. Pin them by USB id instead, so the names never change:
```bash
for c in /proc/asound/card*/usbid; do echo "$c: $(cat $c)"; done   # which id is the mic, which the speaker
./pi5_setup.sh --birds 1 --mic-usb 08bb:2902 --speaker-usb 0c76:1203 --adult-mode --vision
sudo reboot
```
This writes `udev` rules (`/etc/udev/rules.d/85-birdpi-*.rules`) that name them `PollyMic` and `PollySpeaker`, and points the config at those names. Check with `cat /proc/asound/cards`. Re-run with new ids only when you swap in different hardware.

### Beak, body and light
Polly's three outputs (pins in `config_single_bird.json`: `beak`, `body`, `lights`) are separate:

| Output | Means | On when |
|---|---|---|
| beak | talking | short bursts in time with her speech: one `beak.pulse_s` (0.05 s) burst at the start of each vowel, again every `beak.pulse_interval_s` (0.3 s) during long ones, at least `beak.min_gap_s` (0.15 s) apart so the spring can close |
| body | moving | while she talks (`body.move_while_talking`, default `true`; set `false` in `config/birdpi_topology.local.json` to keep her still) |
| light | "I'm on it" | while she talks or moves, **and** from the moment she accepts a voice command ("Hey Polly, roast me") until that roast is done |

So the light comes on right away when she hears you, stays on while she thinks and talks, and goes off when she's finished. Ignored commands (adult mode off, already busy) don't light it. The song birds still use their old behaviour (singing also moves the body and lights the spotlight).

The voice service claims all of Polly's pins at startup and keeps them driven off between performances (a released Pi 5 pin floats, which can leave a light or motor on). If the light is on while she's idle and off while she talks, it's wired the other way round: set `"light": {"active_high": false}` in `config/birdpi_topology.local.json` and restart `birdpi-voice`. Because the voice service owns the pins, a separate `birdpi_bridge.py say` (update announcements, manual tests) plays audio without moving the beak or lighting up.

### Voice commands
| Say | Polly does |
|---|---|
| "Hey Polly, roast me", "Polly, give me your worst", "Polly want a cracker?", an insult with her name | a roast (adult mode only) |
| "What was that?", "What did you say?", "Say that again", "Come again?", "Pardon?", "I didn't catch that" | repeats her last line, if she spoke in the last 30 s (`voice.repeat_window_s`). No name needed. In adult mode, about 1 in 3 repeats comes with attitude ("Turn up your hearing aid. I said: ... Dummy."; `voice.repeat_snark_chance`, 0 to turn off; lines in `REPEAT_SNARK` in `voice_service.py`). |
| "Polly, help", "Polly, what can you do?" | a short help line (placeholder; real help is VOC-13 in the backlog) |
| "José, play Wellerman", "Hey José, play a song" | José sings (4/5 birds only) |

The light comes on as soon as she accepts a command. A repeat isn't counted as a new joke.

### Who is Polly roasting?
The camera sees who is there; the voice tells who asked.
- **Name:** Polly names the person who asked, only if their **voice** matches their voiceprint **and** their **face** is in view. Otherwise she roasts without a name: at a party a wrong name is worse than none.
- **No repeat jokes:** everyone she recognizes (plus the speaker, if known by voice) counts as having heard the joke, so nobody hears the same joke family twice.
- If the camera or vision service is down, roasts still work, just without names.

| Situation | Who Polly names |
|---|---|
| The voice is Sam's and Sam's face is in view | **Sam**, even if Jon is closer |
| The voice is Tom's but Tom isn't in view | nobody (Tom still counts as having heard it) |
| Unknown voice, e.g. a stranger off camera | nobody |
| Too short to tell | nobody |
| Nobody has enrolled a voice yet | the closest recognized face |

Short commands like "roast me" give weaker voiceprints than longer ones like "Hey Polly, give me your worst".

### Polly greets people who walk in
With `--vision` and adult mode, when a recognized person comes into view Polly greets them by name ("Jon, look who finally showed up."), unless she chirped at them (greeting or roast) in the last 30 minutes. That memory is cleared on every restart, so unplugging and replugging Polly lets you test a greeting again right away (about 30 s after boot). She never runs out of greetings: new lines first, then repeats. One greeting at a time; if a song is playing she waits at most 10 s, then skips it. Lines are in `libraries/polly_greetings.json`. Settings in `vision`: `greet` (`false` turns it off), `greet_cooldown_min` (30), `greet_poll_s` (2).

### Adding faces
Everything stays on the Pi; photos, voiceprints and the gallery are git-ignored. Each person has a folder `friends/<id>/` (letters, numbers, `_`, `-`).
- **With Polly's camera:** stand in front of her and run `python3 vision/vision_cli.py add jon --name Jon` (5 photos; turn your head a little).
- **From photos:** copy photos into `friends/jon/`, optionally add `friends/jon/profile.json` with `{"display_name": "Jon"}` (the name Polly says), then `python3 vision/vision_cli.py enroll`. Group photos work if the folder also has a photo of that person alone: only the matching face is learned. Formats: jpg, png, webp, bmp (export iPhone HEIC as JPEG).
- **From another computer** (mirrors your folders, keeps Polly's own photos, names and voiceprints):
  ```bash
  cd ~/Desktop && rsync -av --delete --exclude '.DS_Store' --exclude 'profile.json' --exclude 'voice.json' --exclude 'cam-*' jon sara tom polly@birdpi.local:SquawkersMccaw/src/birdpi-ai-starter/friends/ && ssh polly@birdpi.local 'cd SquawkersMccaw/src/birdpi-ai-starter && python3 vision/vision_cli.py enroll'
  ```
- **Check:** `curl -s localhost:8090/api/vision/people` on Polly lists who is seen. For a live picture with names and scores: `ssh -L 8090:127.0.0.1:8090 polly@birdpi.local`, then open http://localhost:8090. If strangers get names, raise `--threshold` (default 0.42) on `vision_cli.py live` in the `birdpi-vision` unit.

### Adding voices
Voiceprints are saved as `friends/<id>/voice.json`. Use the same id as the person's photo folder.
- **At Polly** (best: same mic she listens with). The mic can only be used by one program, so the voice service pauses while recording:
  ```bash
  sudo systemctl stop birdpi-voice && .venv/bin/python voice_id.py enroll jon; sudo systemctl start birdpi-voice
  ```
  It shows the script below and records 45 s. Run it again to add more; `--replace` starts over.
- **From a recorded clip** (someone sends a video or voice memo of them reading the script): extract the audio, copy it to Polly, enroll. File names = person ids (`jon.mov` → `jon.wav`).
  ```bash
  brew install ffmpeg
  cd ~/Desktop/voices && for f in *.*; do ffmpeg -y -i "$f" -vn -ac 1 -ar 16000 -sample_fmt s16 "${f%.*}.wav"; done
  ssh polly@birdpi.local 'mkdir -p /tmp/voices' && scp ~/Desktop/voices/*.wav polly@birdpi.local:/tmp/voices/
  ssh polly@birdpi.local 'cd SquawkersMccaw/src/birdpi-ai-starter && for f in /tmp/voices/*.wav; do .venv/bin/python voice_id.py enroll "$(basename "$f" .wav)" --file "$f"; done'
  ```
  `-vn` drops the video, `-ac 1 -ar 16000 -sample_fmt s16` makes 16 kHz mono 16-bit WAV. Works for `.mov`, `.mp4`, `.m4a` and most other formats. Without Homebrew, a voice memo converts with `afconvert -f WAVE -d LEI16@16000 -c 1 jon.m4a jon.wav`. Clips work, but a phone mic sounds different from Polly's; enrolling at Polly too gives the best matches.
  Enrolling from files doesn't use the mic, so `birdpi-voice` keeps running. It needs the speaker model, which `pi5_setup.sh --vision` downloads.
- **Test:** `sudo systemctl stop birdpi-voice && .venv/bin/python voice_id.py test; sudo systemctl start birdpi-voice` (or `voice_id.py test --file clip.wav`) prints who each sentence sounds like, with scores. Every roast also logs `Voice: speaker=... in_view=... scores=...` in `journalctl -u birdpi-voice`.
- **Tune:** `voice.speaker_threshold` (default 0.5) in `config/birdpi_topology.local.json`: raise it if strangers match someone, lower it if enrolled people come back unknown.

### Read-aloud script
Send this to people enrolling their voice. Read it in a normal voice, at normal party distance from the phone, with a short pause after each line (about 45 s):

```text
Hey Polly, roast me if you dare.
Polly, give me your worst. I can take it.
I came to this party for the snacks, the music, and the people.
My favourite drink is something cold with a tiny umbrella in it.
Polly want a cracker? Come on, I know you do.
The quick brown fox jumps over the lazy dog.
She sells seashells by the seashore on a sunny Saturday.
I have been to the Tiki Room more times than I can count.
Count with me: one, two, three, four, five, six, seven, eight, nine, ten.
That's all, Polly. Now say something nice about me.
```

Tips for clips: quiet room, no music, one person per clip, file named after the person (`jon.mov`).

### Manual tests on Polly
```bash
cd ~/SquawkersMccaw/src/birdpi-ai-starter
.venv/bin/python birdpi_bridge.py status
.venv/bin/python birdpi_bridge.py say --text "Testing"
.venv/bin/python birdpi_bridge.py roast --tags adult_mode,direct_insult --listeners guest7 --session party1
.venv/bin/python birdpi_bridge.py roast --tags adult_mode,direct_insult --session party1 --play --address Jon
.venv/bin/python birdpi_bridge.py song-route
journalctl -u birdpi-voice -u birdpi-vision -f
```
`roast` without `--play` only previews (nothing is recorded as heard). `song-route` returns José's routing plan and refuses in single-bird mode. Use `birdpi_bridge.py` rather than the older `chirp_engine.py select`: that CLI is only for testing library entries and doesn't enforce Polly/José roles.

Unit tests (Mac, no hardware): `cd src/birdpi-ai-starter && python3 -m unittest discover -s tests`, and `cd vision/tests && python3 -m unittest test_gallery test_vision_server`.

### Shared main bird (4 birds)
In 4-bird mode Polly and José share one physical bird: `birdpi_bridge.py` serializes Polly's audio with `data/birdpi-main-performance.lock` and the LMS gate (`lms_gate.py`) makes songs and roasts take turns. In 5-bird mode Polly never joins the LMS singing schedule.

## Roast Master Mode (single bird, AI)

The older standalone roast daemon (LLM-generated roasts via Ollama). Polly above is the current path.

An alternate, standalone mode where one bird becomes a trash-talking "Roast Master" parrot. It does not use LMS or the song choreography.

```
AI Camera (IMX500, on-sensor person detection)
   └─ person arrives ─> face ID on CPU (OpenCV YuNet + SFace, optional)
        └─> LLM roast (Ollama) ─> Piper TTS ─> speaker + beak synced to audio loudness
              └─> Vosk STT listens for comebacks ─> LLM ─> ... until they leave or go quiet
```

| Piece | Default | Where it runs |
|---|---|---|
| Presence | `imx500_network_ssd_mobilenetv2_fpnlite_320x320_pp.rpk` ("person" class) | On the AI Camera |
| Face ID | YuNet 2022mar + SFace 2021dec (OpenCV) | Pi CPU, once per arrival |
| Speech-to-text | Vosk `small-en-us` | Pi CPU |
| LLM | Ollama `qwen2.5:1.5b` | Pi, or any machine on the LAN via `llm.host` |
| Text-to-speech | Piper `en_US-ryan-medium` | Pi CPU |

**Hardware:** Raspberry Pi 5 (8 GB) or Pi 4 recommended, running **Raspberry Pi OS Bookworm 64-bit** (not piCorePlayer: the AI Camera needs `picamera2` + `imx500-all`). Add a USB mic and a speaker/amp. A Pi Zero 2 W can handle camera + STT + TTS, but only tiny LLMs (e.g. `smollm2:135m`) and the roasts get dumb; offload the LLM instead by running `INSTALL_OLLAMA=0` and pointing `llm.host` at a bigger machine running Ollama (`OLLAMA_HOST=0.0.0.0 ollama serve`).

### Setup
```bash
git clone https://github.com/emricht32/SquawkersMccaw.git && cd SquawkersMccaw
sh roast_install.sh                 # apt deps, models into ./models, venv, Ollama, systemd unit
sudo reboot
.roast-venv/bin/python src/roast_daemon.py --enroll "Jonathan"   # repeat per person
sudo systemctl start roast-bird && journalctl -u roast-bird -f
```

### Configuration: `config_roast_bird.json`
- `pins`: same GPIO keys as `config_single_bird.json` (`beak`, `body`, `lights`).
- `llm`: Ollama `host`, `model`, `temperature`, `max_tokens`, `max_sentences`.
- `persona.system_prompt`: the bird's personality (`{name}` is replaced with `name`). `fallback_lines` are used if the LLM is unreachable.
- `roast_notes`: per-person ammunition keyed by enrolled name, e.g. `"Jonathan": "built a robot parrot instead of doing yard work"`.
- `vision.recognition.enabled`: set `false` to just roast "strangers" without face ID.
- `conversation_idle_timeout`, `cooldown_seconds`, `max_turns`: conversation pacing.
- `tts.beak_frame_ms` / `beak_open_ratio`: tune beak flapping to the voice.

### Tuning the persona without hardware
Run Ollama on your laptop and chat with the bird in a terminal (no mic, camera, or speaker needed):
```bash
python3 src/roast_daemon.py --console
# type to talk, "/arrive Jonathan" to simulate a visitor, "/leave" to walk away
```

Enrolled face embeddings are stored in `faces/` (git-ignored). The daemon holds the camera, so stop it (`sudo systemctl stop roast-bird`) before enrolling.

## Version History

See [CHANGELOG.md](CHANGELOG.md) for detailed release notes.

Current version: **0.16.0** (Polly on the Pi 5; bird_daemon-based multi-Pi architecture for the other birds)

## License

See [LICENSE](LICENSE) file for details.

