#!/usr/bin/env bash
# BirdPi Pi 5 setup: Piper + voice triggers; with 5 birds also LMS + Polly's Squeezelite player.
#
#   ./pi5_setup.sh --birds 1 --adult-mode          # solo Polly: speaks straight to ALSA, no LMS
#   ./pi5_setup.sh --birds 1 --vision              # + AI camera: roasts people by name
#   ./pi5_setup.sh --birds 5 --lms-deb ~/lyrionmusicserver_9.1.1_arm.deb --set-hostname
#
# Safe to re-run: it only installs what is missing and re-syncs music + config.
set -euo pipefail
cd "$(dirname "$0")"
STARTER_DIR="$(pwd)"
REPO_DIR="$(cd ../.. && pwd)"
RUN_USER="$(id -un)"

BIRDS=""
LMS_DEB=""
SET_HOSTNAME=0
ADULT_MODE=""
SONG_PLAYER=""
MIC_DEVICE=""
SPEAKER_DEVICE=""
MIC_USB=""
SPEAKER_USB=""
VISION=0
MUSIC_DIR="/srv/birdpi/music"
VOSK_MODEL="vosk-model-small-en-us-0.15"
SPEAKER_MODEL="vosk-model-spk-0.4"

usage() {
    sed -n '2,8p' "$0"
    cat <<EOF
Options:
  --birds 1|5            Installed physical birds (4 is not supported by this script yet)
  --lms-deb PATH         Lyrion Music Server .deb (Raspberry Pi) from https://lyrion.org/getting-started/
                         (5 birds only; ignored for --birds 1)
  --set-hostname         Rename this Pi to birdpi-main so the Zeros find LMS here
  --adult-mode           Allow Polly's adult roasts (operator decision)
  --no-adult-mode        Disable Polly's adult roasts
  --song-player NAME     LMS player José sings on (default birdpi-jose for 5 birds)
  --mic DEVICE           ALSA capture device for voice (default: ALSA default)
  --speaker DEVICE       ALSA playback device for Polly with --birds 1, e.g. plughw:CARD=X,DEV=0
                         (default: ALSA default, which is HDMI on a Pi 5)
  --mic-usb VID:PID      Pin the USB mic to the fixed name PollyMic, whatever port it's in
  --speaker-usb VID:PID  Pin the USB speaker to the fixed name PollySpeaker
                         (IDs: for c in /proc/asound/card*/usbid; do echo "\$c: \$(cat \$c)"; done)
  --vision               AI camera face recognition + voice recognition: installs both, adds the
                         birdpi-vision service, and Polly roasts the person who asked by name
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --birds) BIRDS="$2"; shift 2 ;;
        --lms-deb) LMS_DEB="$2"; shift 2 ;;
        --set-hostname) SET_HOSTNAME=1; shift ;;
        --adult-mode) ADULT_MODE=true; shift ;;
        --no-adult-mode) ADULT_MODE=false; shift ;;
        --song-player) SONG_PLAYER="$2"; shift 2 ;;
        --mic) MIC_DEVICE="$2"; shift 2 ;;
        --speaker) SPEAKER_DEVICE="$2"; shift 2 ;;
        --mic-usb) MIC_USB="$2"; shift 2 ;;
        --speaker-usb) SPEAKER_USB="$2"; shift 2 ;;
        --vision) VISION=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) echo "Unknown option: $1" >&2; usage; exit 2 ;;
    esac
done

if [[ "$BIRDS" != "1" && "$BIRDS" != "5" ]]; then
    echo "ERROR: --birds must be 1 or 5" >&2
    exit 2
fi
if [[ "$(uname -m)" != "aarch64" ]]; then
    echo "ERROR: expected 64-bit Raspberry Pi OS (aarch64)" >&2
    exit 1
fi
if [[ "$BIRDS" == "5" && -z "$SONG_PLAYER" ]]; then
    SONG_PLAYER="birdpi-jose"
fi
for id in "$MIC_USB" "$SPEAKER_USB"; do
    if [[ -n "$id" && ! "$id" =~ ^[0-9a-f]{4}:[0-9a-f]{4}$ ]]; then
        echo "ERROR: USB ids look like 08bb:2902 (see /proc/asound/card*/usbid), got: $id" >&2
        exit 2
    fi
done
[[ -n "$MIC_USB" ]] && MIC_DEVICE="plughw:CARD=PollyMic,DEV=0"
[[ -n "$SPEAKER_USB" ]] && SPEAKER_DEVICE="plughw:CARD=PollySpeaker,DEV=0"
USE_LMS=0
AUDIO_OUTPUT=aplay
if [[ "$BIRDS" == "5" ]]; then
    USE_LMS=1
    AUDIO_OUTPUT=lms
fi

echo "== apt packages"
sudo apt-get update
APT_PKGS=(alsa-utils python3-venv python3-pip python3-gpiozero python3-lgpio python3-numpy libsndfile1 curl unzip rsync)
if [[ "$USE_LMS" == "1" ]]; then
    APT_PKGS+=(squeezelite)
fi
sudo apt-get install -y "${APT_PKGS[@]}"

LMS_SERVICE=""
if [[ "$USE_LMS" == "1" ]]; then
    echo "== Lyrion Music Server"
    for svc in lyrionmusicserver logitechmediaserver; do
        if systemctl list-unit-files "${svc}.service" --no-legend 2>/dev/null | grep -q "$svc"; then
            LMS_SERVICE="$svc"
        fi
    done
    if [[ -z "$LMS_SERVICE" ]]; then
        if [[ -z "$LMS_DEB" ]]; then
            echo "ERROR: LMS is not installed. Download the Raspberry Pi .deb from" >&2
            echo "       https://lyrion.org/getting-started/ and re-run with --lms-deb PATH" >&2
            exit 1
        fi
        sudo apt-get install -y "$(realpath "$LMS_DEB")"
        LMS_SERVICE="lyrionmusicserver"
    fi
    sudo systemctl enable --now "$LMS_SERVICE"

    echo "== music library -> $MUSIC_DIR (LMS cannot read files inside a private home directory)"
    sudo mkdir -p "$MUSIC_DIR"
    sudo rsync -a --delete --include='*/' --include='*.mp3' --include='*.flac' --include='*.wav' \
        --include='*.m4a' --exclude='*' "$REPO_DIR/music/" "$MUSIC_DIR/"
    sudo chmod -R a+rX "$(dirname "$MUSIC_DIR")"
fi

echo "== Python venv, Piper voices, Vosk"
if [[ ! -x .venv/bin/python ]]; then
    ./install.sh
fi
# gpiozero/lgpio come from apt; the venv must be able to see them for Polly's beak.
sed -i 's/^include-system-site-packages = false/include-system-site-packages = true/' .venv/pyvenv.cfg
.venv/bin/python -m pip install --quiet -r requirements-pi5.txt
if [[ ! -f voices/en_GB-semaine-medium.onnx ]]; then
    ./install_polly_voice.sh
fi
mkdir -p "$REPO_DIR/models"
if [[ ! -d "$REPO_DIR/models/$VOSK_MODEL" ]]; then
    (cd "$REPO_DIR/models" && curl -fLO "https://alphacephei.com/vosk/models/$VOSK_MODEL.zip" \
        && unzip -q "$VOSK_MODEL.zip" && rm "$VOSK_MODEL.zip")
fi
mkdir -p data
.venv/bin/python chirp_engine.py import libraries/birdpi_comedy_library.json
.venv/bin/python chirp_engine.py import libraries/polly_greetings.json

if [[ "$VISION" == "1" ]]; then
    echo "== vision: AI camera packages + face models"
    sh vision/install_vision.sh
    echo "== voice recognition: Vosk speaker model"
    if [[ ! -d "$REPO_DIR/models/$SPEAKER_MODEL" ]]; then
        (cd "$REPO_DIR/models" && curl -fLO "https://alphacephei.com/vosk/models/$SPEAKER_MODEL.zip" \
            && unzip -q "$SPEAKER_MODEL.zip" && rm "$SPEAKER_MODEL.zip")
    fi
fi

pin_usb_audio() {
    # USB audio devices get Device/Device_1 in plug-in order; a fixed name survives port and order changes.
    local name="$1" id="$2"
    echo "== $name = USB $id"
    printf 'SUBSYSTEM=="sound", ACTION=="add", KERNEL=="card*", ATTRS{idVendor}=="%s", ATTRS{idProduct}=="%s", ATTR{id}="%s"\n' \
        "${id%%:*}" "${id##*:}" "$name" | sudo tee "/etc/udev/rules.d/85-birdpi-$name.rules" >/dev/null
}
if [[ -n "$MIC_USB" || -n "$SPEAKER_USB" ]]; then
    [[ -n "$MIC_USB" ]] && pin_usb_audio PollyMic "$MIC_USB"
    [[ -n "$SPEAKER_USB" ]] && pin_usb_audio PollySpeaker "$SPEAKER_USB"
    sudo udevadm control --reload-rules
    sudo udevadm trigger --subsystem-match=sound --action=add
    sudo udevadm settle
fi

echo "== per-device config -> config/birdpi_topology.local.json"
BIRDS="$BIRDS" ADULT_MODE="$ADULT_MODE" SONG_PLAYER="$SONG_PLAYER" MIC_DEVICE="$MIC_DEVICE" AUDIO_OUTPUT="$AUDIO_OUTPUT" \
SPEAKER_DEVICE="$SPEAKER_DEVICE" VISION="$VISION" SPEAKER_MODEL="$SPEAKER_MODEL" .venv/bin/python - <<'EOF'
import json, os
from pathlib import Path
local = Path('config/birdpi_topology.local.json')
cfg = json.loads((local if local.exists() else Path('config/birdpi_topology.json')).read_text())
cfg['bird_count'] = int(os.environ['BIRDS'])
cfg.setdefault('lms', {})['host'] = 'localhost'
cfg.setdefault('audio', {})['output'] = os.environ['AUDIO_OUTPUT']
if os.environ['SONG_PLAYER']:
    cfg['lms']['song_player'] = os.environ['SONG_PLAYER']
if os.environ['ADULT_MODE']:
    cfg.setdefault('voice', {})['adult_mode'] = os.environ['ADULT_MODE'] == 'true'
if os.environ['MIC_DEVICE']:
    cfg.setdefault('voice', {})['mic_device'] = os.environ['MIC_DEVICE']
if os.environ['SPEAKER_DEVICE']:
    cfg['audio']['aplay_device'] = os.environ['SPEAKER_DEVICE']
if os.environ['VISION'] == '1':
    cfg.setdefault('vision', {}).update(enabled=True)
    cfg['vision'].setdefault('url', 'http://127.0.0.1:8090')
    cfg.setdefault('voice', {})['speaker_model'] = 'models/' + os.environ['SPEAKER_MODEL']
local.write_text(json.dumps(cfg, indent=2) + '\n')
print(json.dumps({k: cfg.get(k) for k in ('bird_count', 'audio', 'lms', 'voice', 'vision')}, indent=2))
EOF

write_unit() {
    sudo tee "/etc/systemd/system/$1.service" >/dev/null
}

VOICE_AFTER="birdpi-tts.service sound.target"
VOICE_WANTS="birdpi-tts.service"
if [[ "$USE_LMS" == "1" ]]; then
    echo "== Squeezelite player birdpi-polly"
    # Stable locally-administered MAC so LMS always sees the same Polly player.
    POLLY_MAC="02:$(sha256sum /etc/machine-id | cut -c1-10 | sed 's/../&:/g; s/:$//')"
    sudo systemctl disable --now squeezelite.service 2>/dev/null || true
    VOICE_AFTER="$VOICE_AFTER birdpi-squeezelite-polly.service ${LMS_SERVICE}.service"
    VOICE_WANTS="$VOICE_WANTS birdpi-squeezelite-polly.service"

    write_unit birdpi-squeezelite-polly <<EOF
[Unit]
Description=BirdPi Polly Squeezelite player
After=network-online.target sound.target ${LMS_SERVICE}.service
Wants=network-online.target

[Service]
User=$RUN_USER
SupplementaryGroups=audio
ExecStart=/usr/bin/squeezelite -n birdpi-polly -m $POLLY_MAC -s 127.0.0.1 -o default -C 1
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF
else
    # Polly plays through ALSA directly; a leftover player from an LMS setup would hold the device.
    if systemctl list-unit-files birdpi-squeezelite-polly.service --no-legend 2>/dev/null | grep -q birdpi-squeezelite-polly; then
        echo "== solo Polly: disabling leftover birdpi-squeezelite-polly"
        sudo systemctl disable --now birdpi-squeezelite-polly
    fi
fi

write_unit birdpi-tts <<EOF
[Unit]
Description=BirdPi Piper speech server
After=network-online.target

[Service]
User=$RUN_USER
WorkingDirectory=$STARTER_DIR
ExecStart=$STARTER_DIR/.venv/bin/python server.py
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

write_unit birdpi-voice <<EOF
[Unit]
Description=BirdPi voice triggers (Polly roasts, José songs)
After=$VOICE_AFTER
Wants=$VOICE_WANTS

[Service]
User=$RUN_USER
SupplementaryGroups=gpio audio
WorkingDirectory=$STARTER_DIR
ExecStart=$STARTER_DIR/.venv/bin/python voice_service.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

if [[ "$VISION" == "1" ]]; then
    # System python: Picamera2 and OpenCV come from apt. After the updater so it runs the checked-out code.
    write_unit birdpi-vision <<EOF
[Unit]
Description=BirdPi vision (AI camera face recognition)
After=birdpi-update.service

[Service]
User=$RUN_USER
SupplementaryGroups=video
WorkingDirectory=$STARTER_DIR
ExecStart=/usr/bin/python3 vision/vision_cli.py live
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
fi

sudo systemctl daemon-reload
if [[ "$USE_LMS" == "1" ]]; then
    sudo systemctl enable --now birdpi-squeezelite-polly
fi
sudo systemctl enable --now birdpi-tts
if [[ "$VISION" == "1" ]]; then
    sudo systemctl enable birdpi-vision
    sudo systemctl restart birdpi-vision
fi
# Restart so a changed unit or config (e.g. audio output, --mic) takes effect on re-runs.
sudo systemctl enable birdpi-voice
sudo systemctl restart birdpi-voice

if [[ "$SET_HOSTNAME" == "1" ]]; then
    echo "== hostname -> birdpi-main"
    sudo hostnamectl set-hostname birdpi-main
    sudo sed -i 's/^127\.0\.1\.1.*/127.0.1.1\tbirdpi-main/' /etc/hosts
    echo "Hostname changed: reboot so mDNS announces birdpi-main.local"
fi

if [[ "$USE_LMS" == "0" ]]; then
    cat <<EOF

Done (solo Polly, direct ALSA audio). Next:
  1. Check config:              .venv/bin/python birdpi_bridge.py status
  2. Hear Polly:                .venv/bin/python birdpi_bridge.py say --text "Testing"
  3. Watch voice triggers:      journalctl -u birdpi-voice -f
EOF
    if [[ "$VISION" == "1" ]]; then
        cat <<EOF
  4. Vision (reboot first if imx500-all was just installed):
     add a person:   python3 vision/vision_cli.py add jon --name Jon
     their voice:    sudo systemctl stop birdpi-voice && .venv/bin/python voice_id.py enroll jon; sudo systemctl start birdpi-voice
     who is seen:    curl -s localhost:8090/api/vision/people
     live preview:   ssh -L 8090:127.0.0.1:8090 polly@birdpi.local, then open http://localhost:8090
EOF
    fi
    if systemctl is-enabled lyrionmusicserver.service >/dev/null 2>&1; then
        echo "  Solo Polly does not use LMS; to stop it: sudo systemctl disable --now lyrionmusicserver"
    fi
else
cat <<EOF

Done. Remaining one-time steps:
  1. Open http://$(hostname -I | awk '{print $1}'):9000 -> Settings -> Basic Settings -> Media Folders:
     add $MUSIC_DIR, then "Rescan". (Re-run this script after adding songs to music/.)
  2. Check Polly's player registered:  .venv/bin/python birdpi_bridge.py status
  3. Watch voice triggers:             journalctl -u birdpi-voice -f
EOF
fi
if [[ "$BIRDS" == "5" ]]; then
    cat <<EOF
  4. 5 birds: point every Zero's Squeezelite "LMS IP" (pCP Squeezelite Settings) at this Pi,
     disable LMS on José's Zero, and sync José/Michael/Fritz/Pierre in LMS. Do NOT sync birdpi-polly.
EOF
fi
for pinned in ${MIC_USB:+PollyMic} ${SPEAKER_USB:+PollySpeaker}; do
    if ! grep -q "\[$pinned " /proc/asound/cards 2>/dev/null; then
        echo "  NOTE: $pinned isn't active yet (or the USB id is wrong). Reboot, then check: cat /proc/asound/cards"
    fi
done
