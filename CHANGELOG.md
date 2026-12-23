# Changelog

All notable changes to this project are documented here. Follow semantic versioning: MAJOR.MINOR.PATCH.

## Unreleased
### Added
- **Polly warns about a weak power supply.** After each start the updater reads `vcgencmd get_throttled`; if the supply sagged since boot she adds "My power supply is too weak. Some things may not work." and `birdpi-update status` records `undervoltage`.
- **Less power at boot:** the camera service starts matching faces 30 s after boot (`--start-after`) and runs at 2 fps instead of 3 (`--fps`).
- **Camera off while Polly talks or moves.** Every performance (roast, greeting, announcement) pauses the camera through `POST /api/vision/pause` and resumes it afterwards; the pause ends by itself if the voice service dies. People in view stay present during the pause, so nobody is greeted again just because the camera was off.

### Changed
- **Greeting cooldown is kept in memory, not in the database.** A restart or power cycle forgets who was greeted, so greetings can be tested by replugging. Greetings never run out (any line once the new ones are used up).
- **Updates need no SSH for code, jokes or the updater itself.** The voice service imports `libraries/birdpi_comedy_library.json` and `libraries/polly_greetings.json` on every start (0.02 s; play history kept; a broken library stops the service so the updater rolls back). After a healthy verify, `birdpi-update` replaces its own script and its two systemd units with the versions from the verified commit, downloaded from GitHub (raw, pinned to the SHA). The checkout is only used to notice a change, so the app user can't get code run as root. A new updater must pass a self-test (`status`) before it is installed. The libraries, `birdpi_update.py` and `systemd/` are no longer "needs a human" paths.
- **Face recognition with the AI camera.** `pi5_setup.sh --vision` installs it and adds the `birdpi-vision` service (camera + `127.0.0.1:8090`). On "roast me", the voice service asks who is there: recognized people become the roast's listeners (no repeat jokes per person) and the closest recognized face is roasted by name. Vision being down never blocks a roast.
- `vision_cli.py add <id> --name <Name>` photographs someone with Polly's camera through the running service; `vision_cli.py enroll` rebuilds from photos copied into `friends/<id>/`. Group photos are used too: only the face matching the person's single-face photos is learned.
- `birdpi_bridge.py roast --address NAME` for testing.
- **Voice recognition: Polly names the person who asked.** With `--vision`, setup also downloads the Vosk speaker model. `voice_id.py enroll <id>` saves voiceprints to `friends/<id>/voice.json`; each "roast me" is matched to a voice and the name is used only if that person's face is in view (unknown, short or out-of-view voices: no name). Without any voiceprints, the closest recognized face is named as before.
- `voice_id.py enroll <id> --file clip.wav` (and `test --file`) enroll from recorded clips; the README has the ffmpeg command to pull the audio out of a video and a read-aloud script to send people.
- **"What was that?"** Shortly after Polly speaks (30 s, `voice.repeat_window_s`), "what was that / what did you say / say that again / come again / pardon" makes her repeat her last line. No name needed; replayed from the audio cache; not counted as a new joke. In adult mode about 1 in 3 repeats is snarky ("Are you deaf? I said: ..."; `voice.repeat_snark_chance`).
- **Help (stub):** "Polly, help" / "Polly, what can you do?" says one placeholder line. Real help is VOC-13.
- **Polly says she started fine.** After a boot with nothing to install and a healthy app, the updater's verify step has her say "Already up to date. Polly is now running." (or "I couldn't check for updates. Polly is now running." when GitHub was unreachable). Still silent if the app didn't come up without an update.
- **Polly greets people by name when they walk in.** With vision and adult mode on, a recognized person coming into view gets a greeting by name, unless Polly chirped at them in the last 30 min (`vision.greet_cooldown_min`; any recorded chirp they were a listener of counts). 20 new lines in `libraries/polly_greetings.json` (imported by `pi5_setup.sh`; existing Pis import it once by hand). `vision.greet: false` turns it off.

### Docs
- One project README: `src/birdpi-ai-starter/README_V10.md` merged into the root `README.md` (new "Polly (Pi 5)" section).

### Changed
- **Polly's beak, body and light are separate.** Beak = talking, body = moving (while talking; `body.move_while_talking`), light = talking or moving, plus a "heard you" signal from the moment the voice service accepts a roast until it's done. Before, her light never came on. Song birds are unchanged.

### Fixed
- **Self-update left a 0-byte updater and units after a brownout** (units then show as `masked`). New files are now fsynced before they replace the old ones (and the directory after). An updater is only installed if its self-test prints the state as JSON, so an empty file can't pass; a unit only if it has `[Service]` and `ExecStart=`.
- **A crash while Polly announced the result erased it.** Verify now saves its result before she speaks (announce warnings are added afterwards). During the Dec 22 brownout loop no verify was recorded because each restart hit mid-announcement.
- **Greetings silent after the update that added them.** The new voice service started before the greeting lines were imported, so the first arrival found none (light flickered, nothing said). Fixed by the automatic library import above.
- **Polly's beak motor was held on.** The beak is spring-loaded and only needs a short burst, but it was powered for up to 0.4 s per syllable with 60 ms gaps, so it looked stuck open. It now gets 0.05 s bursts at each vowel (`beak.pulse_s`), repeated every 0.3 s during long ones (`beak.pulse_interval_s`), at least 0.15 s apart (`beak.min_gap_s`). `beak.max_open_s` / `min_closed_s` are gone.
- **Polly's light stayed on after she talked.** Pins were released after each line, and a released Pi 5 pin floats. The voice service now claims the beak, body and light pins at startup and keeps them driven off. New `light.active_high` (default `true`) for lights wired to turn on when the pin is low.
- **Mic and speaker swapped after changing USB ports.** `pi5_setup.sh --mic-usb VID:PID --speaker-usb VID:PID` writes udev rules that give them the fixed ALSA names `PollyMic` and `PollySpeaker`, so port and plug-in order no longer matter.

### Changed
- Recognition no longer requires `consent_to_recognition` (private birds); `profile.json` is optional and only sets the display name.
- The profile template moved to `friends/profile.example.json`, so the repo no longer creates an empty `friends/self` person.

## 0.16.0 - 2026-12-03
### Changed
- **`friends/self/profile.json` is no longer tracked** (it was already in `.gitignore`). The template is now `friends/self/profile.example.json`. A local edit to the tracked file blocked every Polly update.
- **Solo Polly no longer needs a music server.** `pi5_setup.sh --birds 1` skips LMS, the music sync and the `birdpi-squeezelite-polly` player, and sets `audio.output` to `aplay`, so Polly speaks directly through ALSA as before. On a re-run it disables a leftover Polly player and suggests disabling LMS. `--lms-deb` is only needed for `--birds 5`. Re-runs now restart `birdpi-voice` so `--mic` and audio changes take effect.

### Added
- **`pi5_setup.sh --speaker DEVICE`** sets `audio.aplay_device`, the ALSA playback device Polly speaks on with `--birds 1`. On a Pi 5, ALSA `default` is HDMI, so a USB speaker needs this (e.g. `plughw:CARD=Device_1,DEV=0`).

## 0.15.2 - 2026-12-02
### Removed
- **GitHub commit statuses.** The updater no longer posts ✅/❌ to GitHub, so no bird needs a token and the same setup works for any number of birds. Removed: the `github_*` / `status_context` config keys (old configs still load; the keys are ignored), the retry queue (`unposted`), and `install_updater.sh --github-token-file`. Polly's spoken line is the result signal; details stay in `birdpi-update status` and journald.

### Added
- Polly also speaks when an update is waiting for a second reboot ("An update is waiting. Reboot me again to install it.") and when a fresh update is unhealthy with nothing to roll back to.

## 0.15.1 - 2026-12-02
Fixes from the re-audit of 0.15.0 (DEV-23). **0.15.0 should not be installed.**

### Fixed
- **Local files are protected on every checkout.** The collision check now also catches a local file or symlink in the way of a new directory, and untracked files inside a directory that becomes a file. It runs before installs, interrupted-install resumes, and rollbacks. A resume accepts files the interrupted checkout already wrote. A rollback refuses (`rollback-failed`, nothing touched) when tracked files were edited or local files are in the way.
- **A rollback stays recorded until the restored release is health-checked.** The `revert` op is kept through stop, checkout, start, and the second health check. After a power cut, boot redoes the checkout, and verify checks the fallback and reports `rolled-back` or `rollback-unhealthy`.
- **Updates only land on a verified release.** Boot installs only when the current commit is `last_good`, so the rollback target is always known-good. An install that was never verified is checked before anything newer (`unverified`, GitHub "pending"). The first boot after installing the updater only records the baseline.
- **GitHub statuses can't be lost or go stale.** Each outcome is queued in the same write as the state change. The retry queue keeps only the newest status per commit, so an old "pending" can never be posted over the result.
- **`say` rechecks Polly's sync group at the moment LMS is told to play**, not only before synthesis and waiting.

### Added
- Health check: the voice service writes `data/voice.heartbeat` (boot id + monotonic time) while it is reading mic audio; verify requires it to be under 15 s old. After the settle window, verify asks TTS for a real synthesis with Polly's voice (`GET /health/speech?bird=polly`, new; nothing is written or played).

### Internal
- 180 starter tests on macOS (1 skipped: needs numpy). Python 3.11 grammar check. **Not yet run on a Pi.**

## 0.15.0 - 2026-12-02
Fixes from an independent audit of 0.14.0. **0.14.0 should not be installed.**

### Changed
- **Updater is code only.** The automatic post-update steps (pip, comedy-library import, music rsync, LMS rescan) and the `lms-rescan` command are removed. Changes to `requirements-pi5.txt`, the comedy library, `music/`, and the setup/install scripts (now including `setup_llm.sh`, `vision/install_vision.sh`, `voice/install_voice.sh`) are reported as "needs manual setup", because checking out an older commit could not undo them.
- **Power-cut-safe state machine.** Each transition is a single fsynced write, and the state directory is fsynced too. An interrupted install or revert is recorded as `op: {kind, from, target}` and finished exactly as recorded on the next boot, without fetching again. A revert can no longer turn into a reinstall of the rejected commit.
- **Honest rollback.** The app is stopped before the checkout changes and started afterwards. A failed stop, checkout or start (including `systemctl` timeouts) reports `rollback-failed` and never marks anything good. The interrupted revert finishes at the next boot.
- `pending_verify` now holds the SHA it is for. A healthy ordinary boot records the baseline (`last_good`, `current`). When the previous version is also unhealthy, the rejected commit stays marked bad (`rollback-unhealthy`); to retry, push a new commit.
- The health check polls through the whole settle window and takes its restart baseline from the same probe that first passed.
- `check` takes the same lock as `boot` and `verify`. Its only write is the private ref `refs/birdpi/deploy`.
- Config: branch names are validated with `git check-ref-format`, `remote_url` must be `https://` or an absolute path, and the GitHub repo is inferred only from `https://github.com/...`.
- GitHub commit statuses use fixed descriptions only (the repo is public). Failed posts are queued and retried on the next run. The token is format-checked and never echoed.
- `birdpi_bridge.py say` never stops or starts another LMS player: it waits for other songs to finish. It refuses to speak if `birdpi-polly` is synced with any player, and exits with code 3 when nothing was played. Roasts are unchanged.
- `install_updater.sh` re-asserts `/etc/birdpi` ownership and permissions (0700, files 0600) on every run.

### Added
- The updater blocks a commit that would overwrite untracked or ignored local files (e.g. `config/*.local.json`, `data/`).
- `LmsClient.sync_partners()`, which raises an error instead of guessing when LMS gives no answer.

### Internal
- Updater tests rewritten around the audit scenarios: power cut at each transition, interrupted revert, failed stop/checkout/start, SHA binding, collisions, retried statuses, and token handling. Bridge `say` is now tested through the CLI. Full starter suite: 158 tests on macOS, Python 3.11 grammar check. **Not yet run on a Pi.**

## 0.14.0 - 2026-12-02
### Added
- **Push-to-deploy updater for the Pi 5 / Polly** (`src/birdpi-ai-starter/birdpi_update.py`, stdlib only, installed as `/usr/local/sbin/birdpi-update`). Deploy = `git push origin HEAD:deploy/polly`, then reboot Polly; no SSH needed.
  - `check`: fetches the deploy branch over anonymous HTTPS and compares it with the Pi's checkout; never changes files. Local edits to tracked files block updates; untracked files (voices, models) do not.
  - `boot` (before the app starts): checks out the deploy commit on a detached HEAD, then runs only the post-update steps whose files changed: `python-deps` (`requirements-pi5.txt`), `comedy-library` import, `music` rsync to `/srv/birdpi/music` + LMS rescan. Changes to setup scripts, systemd units, or the updater itself are reported as "needs manual setup", never run. A failed required step reverts to the old commit before the app starts. A power cut mid-update is finished on the next boot. Offline boots run the current release.
  - `verify` (after the app starts): waits for `birdpi-tts` and `birdpi-voice` to be active and TTS `/health` to answer, then requires 20 s with no restarts. If a fresh update is unhealthy, it rolls back to the last good commit, restarts the services, and re-checks. The rolled-back commit is skipped until the branch moves. If the old version is unhealthy too, the update is not blamed.
  - `status`: prints `/var/lib/birdpi-update/state.json` (current/previous/last good/bad commits and the last 20 runs).
  - `lms-rescan`: asks LMS to rescan its library, waiting for LMS to come up.
  - Optional GitHub commit status (`birdpi/polly` context) on the deployed commit: pending → success / failure. Needs a fine-grained token in `/etc/birdpi/github_token`; skipped when absent; failures never block an update.
  - Polly announces update results ("Update installed.", "Update failed. I went back to the previous version.", …) via the new bridge `say` action; silent when nothing changed.
- `src/birdpi-ai-starter/systemd/birdpi-update.service` (oneshot, ordered before the app units) and `birdpi-update-verify.service` (after the app units, does not hold up boot).
- `src/birdpi-ai-starter/install_updater.sh`: idempotent installer (updater, units, root-only `/etc/birdpi/update.conf`, optional token, persistent journald capped at 100 MB). Keeps an existing config.
- `birdpi_bridge.py say --text "..."`: Polly speaks a system line through her LMS player with beak sync; respects the song gate; nothing is recorded as a joke play.
- `src/birdpi-ai-starter/requirements-pi5.txt`: Polly's venv Python packages.
- `BACKLOG.md`: project backlog.

### Changed
- `pi5_setup.sh` installs Python packages from `requirements-pi5.txt` (same packages as before).
- `birdpi_bridge.py`: the per-host performance lock + LMS gate logic moved into `_perform_exclusive()`, shared by `roast` and `say`.

### Internal
- `tests/test_birdpi_update.py`: updater tests using throwaway git repos, a fake clock/systemd, a local fake GitHub API, and the installer run with `--prefix`. Two `say` tests in `tests/test_bridge_roast.py`. Full starter suite: 162 tests on macOS. **Not yet run on a Pi.**

## 0.13.0 - 2026-10-13
### Added
- **Roast Master mode** (`src/roast_daemon.py`, `src/roast/`): standalone single-bird mode that roasts whoever walks up.
  - Person detection offloaded to the Raspberry Pi AI Camera (IMX500); optional face ID with OpenCV YuNet + SFace.
  - Vosk speech-to-text, Ollama LLM (local or remote host), Piper text-to-speech with beak synced to audio loudness.
  - `--console` text mode for persona tuning and `--enroll NAME` for face enrollment.
  - `config_roast_bird.json`, `roast-requirements.txt`, and `roast_install.sh` (Raspberry Pi OS Bookworm + systemd).

## 0.12.1 - 2025-12-27
### Added
- **Fallback Wi-Fi Access Point (AP) Installer**: Added `birdpi_install_fallback_ap.sh` for piCorePlayer-based BirdPis.
  - Installs `hostapd.conf` and `dnsmasq.conf` under `/mnt/mmcblk0p2/tc/birdpi-ap/`.
  - Writes `birdpi-fallback-ap.sh` and appends a small hook to `/opt/bootlocal.sh` so that, if Wi-Fi does not connect within a timeout, the Pi starts an AP with SSID `BirdPi` (passphrase `squawkers`).
  - Logs activity to `/mnt/mmcblk0p2/tc/birdpi-logs/fallback_ap.log`.

## 0.12.0 - 2025-11-29
### Changed
- **Architecture**: Removed dependency on the LMS Event Trigger / `event_listener.py` flow in favor of a persistent `bird_daemon.py` process.
- **Startup**: All BirdPis now auto-start `bird_daemon.py` on boot (role determined by hostname).
- **Connectivity**: All node BirdPis automatically discover and connect to the `birdpi-main` instance.
- **Docs**: Updated `README.md` to describe the new bird_daemon-based architecture and startup behavior.

## 0.11.0 - 2025-11-16
### Added
- **piCorePlayer Event Listener Integration**: Added LMS Event Trigger plugin support for bird movement triggers via `deployment/picoreplayer_event_listener/`.
  - `event_listener.py`: Receives LMS playlist events and invokes `bird.py` with song metadata.
  - `lmseventtrigger.json`: Configuration file for LMS Event Trigger plugin.
  - `bird.py` now accepts `--time` and `--duration` arguments for mid-song sync.
  - Comprehensive testing suite: `validate_lms_config.py`, `test_event_trigger.sh`, `deploy_and_test.sh`.
- Event listener logging to persistent storage: `/mnt/mmcblk0p2/tc/birdpi-logs/event_listener.log`.
- Setup script with remote deployment support via scp: `setup_picoreplayer_event_listener.sh`.

### Changed
- **Architecture Shift**: System now relies on piCorePlayer for UI, audio playback, and bird movement triggers instead of custom Python web interface.
- `bird.py` refactored with improved error handling, standalone operation without `utils` module, and better hostname parsing.
- Moved deprecated/unused files to `deprecated/` folder for cleaner project structure.
- Updated deployment documentation with piCorePlayer-specific paths and troubleshooting.

### Removed
- Custom web UI components (now handled by piCorePlayer/LMS web interface).
- Python-based audio playback orchestration (delegated to LMS/Squeezelite).
- Direct bird registry and provisioning systems (simplified to event-driven model).

### Fixed
- Corrected `.lowercase()` to `.lower()` in `bird.py`.
- Fixed hostname parsing to properly handle `birdpi-*` prefix and `.local` suffix.
- Prevented negative LED oscillation durations.
- Added defensive handling for missing configs and song data.

### Internal
- Enhanced testing infrastructure for LMS integration validation.
- Added JSON validation tools for event trigger configuration.

## 0.10.1 - 2025-11-14
### Changed
- Renamed role terminology from 'master' to 'main' across scripts, config, and docs.
- Added backward compatibility for legacy 'master' key ('main' now preferred).

### Internal
- Log file names updated (master.log -> main.log).

## 0.10.0 - 2025-11-13
### Added
- TinyCore / piCorePlayer deployment documentation (persistent layout, bootlocal usage).
- `bootlocal.sh` automatic role-based startup script.

### Changed
- Rewrote `run_main.sh` and `run_node.sh` for TinyCore persistent storage strategy, eliminating apt-based steps.
- Updated README to reflect static hostname mapping and validation timings.

### Removed
- Legacy provisioning flow (WiFi credential exchange).
- BLE song selector (bluezero dependency).
- Voice input / speech recognition (vosk + pyaudio usage).
- Remote input experimental module (`remote_input.py`) and `evdev` dependency to slim footprint.

### Internal
- Version bump to 0.10.0 surfaced via `/api/health`.

## 0.9.0 - 2025-11 (previous)
- Initial removal of provisioning and BLE + voice features; introduced startup/periodic validation; added version reporting.

---
Older history available in prior branches/tags.