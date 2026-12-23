# SquawkersMccaw / BirdPi Backlog

Single source of truth. Baseline: handoff dated 2026-12-01.

**Rules:** max 3 Ready, 1 In Progress. Tasks 15–60 min. States: Backlog → Ready → In Progress → Blocked / Awaiting Hardware Test → Done.
Physical tasks are Done only when confirmed by me. Software tasks are Done only when tested (note what was tested and where).
New ideas go to **Inbox**, never into the active task.

---

## Board

### In Progress
- **VIS-01 Face recognition on Polly (AI camera)** — **on the Pi 2026-12-04/05:** setup `--vision` OK, 5 people enrolled from photos (group photos supported), voice trigger → roast works. Remaining: hear a roast by name.
- **VIS-02 Who asked? (voice recognition)** — code done 2026-12-05 (Mac-tested: 192 starter tests). Vosk speaker model; `voice_id.py enroll/test`; name only if voice and face agree. **Awaiting Pi:** re-run setup with `--vision` (speaker model), enroll voices, tune `voice.speaker_threshold`.

### Paused (by choice, 2026-12-03)
- **Polly OTA (Milestone A)** — paused after step 8. Working on Polly (Pi 5, ssh polly@10.0.0.39): updater installed, offline-safe boot, real update installed at boot and announced ("Update installed."). `deploy/polly` = `77e169c` (good; Polly runs `6f9be52`, so her next reboot installs this backlog-only update). The broken test commit `fca954d` was pushed only to `deploy/polly` and removed again (force push); it was never installed.
  - Not done (step 9 / DEV-13): offline boot test, broken-commit rollback test on the real Pi. Until then, rollback is tested on the Mac only.
  - Audio: solo Polly uses no LMS. Mic `plughw:CARD=Device,DEV=0` (C-Media, USB port 1), speaker `plughw:CARD=Device_1,DEV=0` (SSS, USB port 2); names stayed the same after a reboot. Adult/roast mode ON (operator decision). No DHCP reservation (skipped by choice): Polly's IP can change (it went .40 → .39), so use `ssh polly@birdpi.local` or check the router for her current address.
  - Found + fixed: tracked `friends/self/profile.json` edited on the Pi blocked updates → untracked in v0.16.0. Health check doesn't play sound, so a silent Polly still passes (see Inbox).

### Ready (max 3)
1. **DEV-24** — Optionally re-audit once more with the second model. v0.14.0 and v0.15.0 must not be installed.

**Setup-session checklist (last SSH, Pi 5).** `<A>` = the `v0.15.2` commit. If anything goes wrong: `sudo systemctl disable birdpi-update birdpi-update-verify`, `git checkout --detach <SHA from step 1>`, restart `birdpi-tts birdpi-voice`.
1. DEV-01/02: `systemctl status birdpi-tts birdpi-voice lyrionmusicserver`; in the repo: `git status` (must be clean), `git rev-parse HEAD` + branch (write down = manual fallback). `ls config/*.local.json data/` (local state the updater will protect).
2. On the Pi: `git fetch https://github.com/emricht32/SquawkersMccaw v0.15.2 && git checkout --detach FETCH_HEAD` (= `<A>`), then `sudo systemctl restart birdpi-tts birdpi-voice`.
3. From the Mac: `git push https://github.com/emricht32/SquawkersMccaw.git 'v0.15.2^{commit}:refs/heads/deploy/polly'` (deploy branch = what the Pi now runs).
4. DEV-03: `git ls-remote https://github.com/emricht32/SquawkersMccaw deploy/polly` on the Pi.
5. `sudo ./src/birdpi-ai-starter/install_updater.sh --user $USER`.
6. `sudo birdpi-update check` → expect `status=up-to-date`. Check LMS sync format once: `curl -s -d '{"id":1,"method":"slim.request","params":["<polly mac>",["sync","?"]]}' localhost:9000/jsonrpc.js` → expect `"_sync":"-"`. Check the new health signals: `curl -s 'localhost:8081/health/speech?bird=polly'` → `"ok": true`; `cat src/birdpi-ai-starter/data/voice.heartbeat` twice, 10 s apart → `monotonic` grows.
7. Record the baseline now (saves the baseline-only reboot): `sudo birdpi-update verify` → expect `status=healthy` (~30 s); `sudo birdpi-update status` → `last_good` = `<A>`. If unhealthy, the printed `problems=` lines say what to fix before going on.
8. DEV-11: `sudo reboot`; after ~3 min `sudo birdpi-update status` (`last_boot=up-to-date`, `last_good` = `<A>`), `journalctl -u birdpi-update -u birdpi-update-verify -b`. Then push a harmless commit to `deploy/polly`, reboot, expect "Update installed."
9. DEV-13 (don't give up SSH until these pass on the real Pi): reboot with network unplugged (current release boots; note how long `network-online` waits); push a deliberately broken commit (e.g. `birdpi-voice` exits at start), reboot, confirm `git rev-parse HEAD` = previous SHA, both services running, Polly says the rollback line (or `notify_warning` in `birdpi-update status`). Then push a fixed commit (the broken SHA stays skipped) and leave `deploy/polly` on a good commit.

### Audit triage (DEV-17, 2026-12-02) — all fixed in v0.15.0 (DEV-19..22); v0.14.0 must not be installed
| Finding | Verdict | Ticket |
|---|---|---|
| Power cut between `current` and `pending_verify` writes skips verify | Real bug | DEV-19 |
| Interrupted revert resumes as a forward install / can reapply bad commit | Real bug | DEV-19 |
| Verify reports rollback that didn't happen; restart `TimeoutExpired` uncaught | Real bug | DEV-19 |
| Old SHA checkout doesn't restore venv packages / comedy catalog | Real — fix by *not* auto-running those steps in Milestone A | DEV-20 |
| Commit that starts tracking an ignored local file overwrites it | Real bug | DEV-20 |
| `say` can stop/restart other birds' songs; doesn't check Polly sync | Partly by design (roasts use the same gate), but wrong for announcements | DEV-21 |
| `pending_verify` not SHA-bound; clearing `bad` can flip-flop each reboot | Real | DEV-19 |
| Health passes with voice process up but not working | Fixed after re-audit: mic heartbeat + real synthesis check | DEV-23 |
| Music rsync edge cases | Moot once music is manual | DEV-20 |
| Notifications: `say` exits 0 when skipped; raw errors in public status | Real | DEV-21 |
| Low: ref validation, installer re-asserting modes, manual-path list, docs wording ("two oneshots", "never changes files") | Real, cheap | DEV-22 |

### Re-audit (DEV-23, 2026-12-02) of v0.15.0 — all fixed in v0.15.1 (see CHANGELOG); v0.15.0 must not be installed
| Finding | Fix |
|---|---|
| High: file in the way of a new directory deleted by forced checkout; rollback/resume unchecked | Collision check covers parents, dir→file, symlinks; runs before install, resume, rollback |
| High: revert op cleared before the fallback was started and checked | Op kept until verify checks the fallback |
| High: newer install could stack on an unverified one; rollback target unverified | Boot installs only on `last_good` |
| Medium: outcome and GitHub status written separately; stale "pending" could be posted last | Same write; one status per commit |
| Medium: sync checked before synthesis/wait only | Rechecked right before LMS play |
| Medium: health didn't prove speech or listening | Mic heartbeat + synthesis self-test |

### Blocked
- _(none)_

### Awaiting Hardware Test
- _(none)_

### Parked (by choice)
- **GAR-*** — garage work skipped for now. GAR-07/08 status still unconfirmed.

---

## Milestone A — Push-to-deploy for Polly (Pi 5)

**Goal:** while on VPN, `git push origin HEAD:deploy/polly` → power-cycle/reboot Polly → she installs it at boot → Polly says the result out loud. No SSH after one last setup session. Nothing on the bird needs credentials or reports back to GitHub, so the same setup works for any number of birds.

- **Plan A (build now):** check + apply on startup only. Deploy = push, then reboot.
- **Plan B (only if Plan A gets annoying):** same updater on a 1–2 min timer, no reboot needed (DEV-16).

**Order:** ~~DEV-04 → DEV-08 → DEV-10 → DEV-07 → DEV-09 → DEV-12 → DEV-14 → DEV-15 → DEV-17 audit → DEV-20 → DEV-19 → DEV-21 → DEV-22 → tag v0.15.0~~ → DEV-23 re-audit → **setup session** (checklist above incl. DEV-13 — last time off VPN)

**Design decisions**
- Pull, not push: the Pi polls GitHub (repo is public → anonymous HTTPS, no credentials to pull). Pushing to `deploy/polly` *is* the manual trigger, so normal commits on working branches never deploy.
- The updater lives outside the git checkout (`/usr/local/sbin`) so a bad commit can't break it. Since 2026-12-22 it replaces itself (and its units) after a healthy verify, with the file from GitHub at the verified SHA, after a self-test.
- Plan A runs as two units: `birdpi-update.service` (oneshot; after `network-online`, `Before=birdpi-tts birdpi-voice`; ordering only, so a failed update never stops the app, but an offline boot can still wait for `network-online` before the 30 s fetch timeout starts) and `birdpi-update-verify.service` (`Type=exec`, after the app services; health check + rollback). `flock` guards both. git runs as the app user.
- Milestone A updates **code only**. Python deps, the comedy library, and music are reported as "needs manual setup" (re-run `pi5_setup.sh`) because checking out an old commit can't undo them (audit).
- Updating before the app starts means no mid-performance restarts in Plan A. Plan B must ask LMS (9090) whether `birdpi-polly` / the song player is playing and defer if so.
- Local state is already gitignored (`config/*.local.json`, `data/`, `.venv/`, `output/`, models). Tracked edits block an update, and so does a commit that would start tracking a path that already exists untracked/ignored on the Pi.
- GitHub unreachable → log and boot the current release.
- The Pi's checkout runs on a detached HEAD at the deploy commit (no local branch gets rewritten). State lives in `/var/lib/birdpi-update/state.json` (`op` = in-flight install/revert, `current`, `pending_verify` (a SHA), `rollback_to`, `last_good`, `bad`, `needs_manual`, `last_boot`, `history`); one fsynced write per transition. `birdpi-update status` prints it.
- Rollback: stop app → check out `rollback_to` (= `last_good`; updates are only installed on top of it) → start app → re-verify. Any failure = `rollback-failed`, never marked good; the revert finishes at next boot. A rejected SHA stays skipped until the branch moves (push a new commit — even an empty one — to retry), even if the old version is unhealthy too.
- Python deps live in `src/birdpi-ai-starter/requirements-pi5.txt` (used by `pi5_setup.sh`).
- Prefer `sudo reboot` over yanking power when possible (SD-card writes during git checkout); if power-cycling is the only option, the interrupted switch is finished at the next boot.
- Scope: Pi 5 only. The pCP Zeros (no systemd, different filesystem) come later.

**Out of scope for Milestone A:** phone admin page, voice admin, RGB LED, the Zeros.

---

## Inbox (unsorted ideas)
- Pull TST-10 forward: → next after the audit fixes.
- If Polly can't speak (TTS down), there is no remote signal; the result is only in `birdpi-update status` / journald. A per-bird signal that scales (e.g. LED pattern) could come later.
- Health check can't tell that Polly is silent (wrong/missing speaker passed as healthy on 2026-12-03). Possible check: `aplay` on the configured device opens it OK (no sound needed).
- Vision and the updater: `birdpi-vision` isn't in the updater's health check or rollback restart list (only `birdpi-tts`/`birdpi-voice`), so a broken vision change isn't caught or rolled back by itself. Add it once vision is proven on the Pi.
- Vision: the AI camera's on-sensor person detection (IMX500) isn't used yet; faces are found on the CPU at 3 fps. Use the IMX500 to wake face matching only when a person is in view, if CPU/heat matters.
- Vision: greet known people on arrival — on Polly 2026-12-22 (c67bec0). First try was silent (lines imported after the service started); fixed by automatic library import. **Awaiting Pi:** retest after the next update.
- Power (2026-12-22): Polly boot-looped 21:50–21:58 (boots of 1–1.5 min, `throttled=0x50000`). **Hardware:** official 27 W supply, motors/light on their own supply, speaker on a powered hub. Software done: under-voltage announcement + status, camera starts 90 s after boot at 2 fps, verify saved before announcing. 2026-12-22 22:57: a brownout right after self-update left 0-byte updater + units (masked) — fixed (fsync + stricter self-test); Polly needs `install_updater.sh` to recover.
- No-SSH updates (2026-12-22): libraries imported by the voice service at start; updater self-installs script + units from GitHub after a healthy verify. Still manual: deps (`requirements-pi5.txt`), music, setup/install scripts — see the "reversible deps/catalog/music" item below.
- Pins: since 2026-12-05 `birdpi-voice` owns Polly's beak/body/light pins for good (fixes the light staying on). Side effect: `birdpi_bridge.py say` in another process (update announcements, manual tests) plays audio without beak or light. Fix by sending those lines to the voice service (small local endpoint or queue) instead of opening GPIO themselves.
- Later: make deps/catalog/music updates reversible (per-release venv, transactional catalog) so they can move back from "manual" to automatic.
- Pre-deploy check on the Mac: run unit tests before `git push origin HEAD:deploy/polly` (git alias or a tiny script; only if it's actually forgotten).
- Voice admin later reuses the updater: "Polly, what version are you?" / "check for updates" → existing `voice_intents` → `systemctl start birdpi-update`.
- Auto-detect mic/speaker: `auto` setting resolved at service start / each `say` (first USB capture card from `arecord -l`, first non-HDMI USB playback card from `aplay -l`), default for `--birds 1`. Fixes the card-name swap after reboot and new hardware without re-running setup. Offered 2026-12-03, not started. 2026-12-14: the swap happened (USB ports changed); fixed instead by pinning names via udev (`--mic-usb`/`--speaker-usb` → `PollyMic`/`PollySpeaker`). Polly: mic C-Media `08bb:2902`, speaker SSS `0c76:1203`.
- Updater for the pCP Zeros (same `deploy/*` branch idea, `bootlocal.sh` + cron, check git is available on pCP).
- Considered and rejected for now: self-hosted GitHub Actions runner on the Pi (GitHub advises against self-hosted runners on public repos; heavier), Tailscale/tunnels (may conflict with corporate VPN policy).

---

## Backlog

Legend: `[ ]` not done · `[x]` done · P0 foundation · P1 enabling · P2 entertainment

### GAR — Garage & Workstation (P0, parked)
- [ ] GAR-01 Clear and clean workbench (30)
- [ ] GAR-02 Sort tools and electronics components (30)
- [ ] GAR-03 Remove trash and unnecessary items (15)
- [ ] GAR-04 Determine mounting locations for birds (15)
- [ ] GAR-05 Install bird mounting hardware (30) — after GAR-04
- [ ] GAR-06 Hang the birds (30) — after GAR-05
- [ ] GAR-07 Determine new garage light location (15) — _confirm status_
- [ ] GAR-08 Move garage light safely (45) — after GAR-07, _confirm status_
- [ ] GAR-09 Organize power supplies and extension cords (20)
- [ ] GAR-10 Set up dedicated electronics testing area (30)
- [ ] GAR-11 Organize USB cables, SD cards and adapters (20)
- [ ] GAR-12 Verify power and network access for all Pis (15)

### DEV — Development Workflow (P0)
- [ ] DEV-01 Document current Pi startup configuration (15) — Pi 5 known from `pi5_setup.sh` (systemd: LMS, `birdpi-squeezelite-polly`, `birdpi-tts`, `birdpi-voice`; logs in journald). Confirm on the Pi during the setup session.
- [ ] DEV-02 Identify Git branches and deployed versions (15) — setup session: record the Pi's branch + SHA, create `deploy/polly` from it
- [ ] DEV-03 Verify Pi can access GitHub independently of VPN (15) — setup session: `git ls-remote https://github.com/emricht32/SquawkersMccaw`
- [x] DEV-04 Updater, check-only (30) — `src/birdpi-ai-starter/birdpi_update.py check`; exit 0 / 10 available / 20 blocked by local edits / 1 error
- [ ] DEV-05 ~~Add Git commit/version comparison~~ → merged into DEV-04
- [ ] DEV-06 ~~Add protection against overwriting local changes~~ → merged into DEV-04
- [x] DEV-07 Diff-aware post-update steps (30) — `python-deps` (requirements-pi5.txt), `comedy-library`, `music` rsync (root), `lms-rescan` (optional); `pi5_setup.sh` / `install*.sh` / updater changes reported as `manual`
- [x] DEV-08 Updater, boot-time apply + post-boot health check (30) — `boot` (detached checkout, resumes after power cut) + `verify` (wait ≤120 s, then 20 s settle with no restarts)
- [x] DEV-09 Update logging (20) — last 20 runs in `state.json` `history` + journald stdout
- [x] DEV-10 Rollback + bad-commit memo (45) — boot step failure reverts before the app starts; failed `verify` reverts, restarts, re-verifies
- [x] DEV-11 Setup session: install updater on the Pi, dry-run, then one real update (20) — done 2026-12-03 on Polly (v0.16.0 and `6f9be52` installed at boot, "Update installed." heard)
- [x] DEV-12 Boot units + `install_updater.sh` (30) — `systemd/birdpi-update.service` (oneshot, Before app) + `birdpi-update-verify.service` (Type=exec, After app); installer has `--prefix` for tests
- [ ] DEV-13 End-to-end test from the Mac while on VPN: push good commit + reboot, push broken commit + reboot (expect rollback), reboot with network unplugged (expect current release boots) (20) — good-commit part done 2026-12-03; offline + rollback parts **paused** (checklist step 9)
- [x] ~~DEV-14 NEW: GitHub commit status on the deployed SHA~~ — removed: not needed, needs a token per bird, doesn't scale past one bird
- [x] DEV-15 NEW: Polly announces the update result (20) — via new `birdpi_bridge.py say` (LMS player + beak + song gate). No prerecorded WAV fallback: squeezelite owns the audio device
- [x] DEV-17 NEW: Independent audit of Milestone A by a second model (30) — 6 High, 4 Medium, 1 Low; triaged into DEV-19..22
- [ ] ~~DEV-18 NEW: Create the GitHub token~~ — dropped with DEV-14
- [x] DEV-19 NEW: Power-cut-safe, honest update/rollback state machine (60)
- [x] DEV-20 NEW: Code-only updates + block collisions with untracked/ignored local files (30)
- [x] DEV-21 NEW: `say` never touches other players, checks Polly sync, honest exit code; fixed public status text; retried statuses (30)
- [x] DEV-22 NEW: Audit Lows: `git check-ref-format`, https/absolute remote only, installer re-asserts modes, manual-path list, settle-window polling, `check` takes the lock, docs wording (30)
- [x] DEV-23 NEW: Re-audit v0.15.0 (30) — fixed in v0.15.1
- [ ] DEV-16 NEW, Plan B: 1–2 min `birdpi-update.timer` reusing the same updater; adds restart of the app services + defer while LMS is playing (30) — only if reboot-to-deploy is too slow

### OBS — Headless Status & Diagnostics (P0)
- [ ] OBS-01 Define application lifecycle states (15)
- [ ] OBS-02 Create independent status service (45) — deferred: on the Pi 5, systemd + updater state file cover this for now
- [ ] OBS-03 Add startup audio notification (20)
- [ ] OBS-04 Add application-ready audio notification (20)
- [ ] OBS-05 Add update-started notification (15) — Pi 5: covered by DEV-15
- [ ] OBS-06 Add update-completed notification (15) — Pi 5: covered by DEV-15
- [ ] OBS-07 Add failure notification (20) — Pi 5: covered by DEV-15
- [ ] OBS-08 Expose application version and uptime (20) — version via `birdpi-update status` (`current`)
- [ ] OBS-09 Add application health check (30) — first version lives in DEV-08
- [ ] OBS-10 Add crash detection and recovery (30) — Pi 5 already has systemd `Restart=always`; remaining work: restart-loop limit + notification
- [ ] OBS-11 Persist recent errors across reboots (30) — Pi 5: `install_updater.sh` writes the journald drop-in (`Storage=persistent`, 100 MB cap); **Awaiting setup session**
- [ ] OBS-12 Test intentional startup and update failures (30)

### CTL — Remote Administration Without SSH (P1, deferred: Milestone A covers update + version without a phone page)
- [ ] CTL-01 Evaluate phone-accessible local admin page (20)
- [ ] CTL-02 Create independent administration server (45)
- [ ] CTL-03 Display online/offline status (30)
- [ ] CTL-04 Display installed Git version (15)
- [ ] CTL-05 Add Check for Updates action (20)
- [ ] CTL-06 Add Install Update action (30) — requires CTL-10
- [ ] CTL-07 Add Restart BirdPi action (20) — requires CTL-10
- [ ] CTL-08 Add recent log viewer (30)
- [ ] CTL-09 Add rollback action (30) — requires CTL-10
- [ ] CTL-10 Secure administrative actions (45) — prerequisite for any state-changing endpoint
- [ ] CTL-11 Test administration from phone while computer uses VPN (15)

### VOC — Voice Administration (P1)
- [ ] VOC-01 Define supported administrative commands (15)
- [ ] VOC-02 Choose administration wake phrase (15)
- [ ] VOC-03 Connect existing speech recognition to command handler (45)
- [ ] VOC-04 Implement voice status command (20)
- [ ] VOC-05 Implement voice version command (15)
- [ ] VOC-06 Implement voice update-check command (20)
- [ ] VOC-07 Implement voice update command with confirmation (30) — needs safe DEV update
- [ ] VOC-08 Implement voice restart command (20) — needs safe restart
- [ ] VOC-09 Implement voice error-reporting command (30)
- [ ] VOC-10 Prevent birds from triggering their own commands (30)
- [ ] VOC-11 Test commands with background music and noise (30)
- [ ] VOC-12 "What was that?" repeat (20) — **code done 2026-12-05** (Mac-tested): "what was that / what did you say / say that again / come again / pardon / I didn't catch that" (no name needed) within `voice.repeat_window_s` (30 s) replays her last spoken line from the audio cache, light on, not counted as a new joke. Adult mode: ~1 in 3 repeats snarky (`voice.repeat_snark_chance` 0.3, `REPEAT_SNARK` lines). **Awaiting Pi:** check it doesn't trigger on party chatter; tune phrases/window.
- [ ] VOC-13 Help (30) — **stub 2026-12-05:** "Polly, help / what can you do / how does this work / what can I say" says one fixed line (`HELP_TEXT` in `voice_service.py`). To do: decide the content (list of commands, maybe tailored to adult mode / vision / who's enrolled), keep it short and in character, maybe a second "tell me more" level; README section to match.

### TST — Testing & Development Tools (P1)
- [ ] TST-01 Create development mode configuration (20)
- [ ] TST-02 Create individual beak motor test (15) — verified wiring + bounded actuation
- [ ] TST-03 Create individual body motor test (15)
- [ ] TST-04 Create spotlight test (15)
- [ ] TST-05 Create speaker and microphone test (20)
- [ ] TST-06 Create camera test (20)
- [ ] TST-07 Create TTS and beak synchronization test (30)
- [ ] TST-08 Create full-system smoke test (45)
- [ ] TST-09 Add tests to administration interface (30)
- [ ] TST-10 Add simulated GPIO mode for computer development (45)
- [ ] TST-11 Create separate development and stable release branches (20) — partly covered by the `deploy/polly` branch

### AI — BirdPi AI & Entertainment (P2)
- [ ] AI-01 Establish current AI performance baseline (30)
- [ ] AI-02 Verify Polly voice configuration (15)
- [ ] AI-03 Validate latest comedy library (30)
- [ ] AI-04 Test listener-based joke repeat prevention (30)
- [ ] AI-05 Verify camera image capture (20)
- [ ] AI-06 Test audience attribute detection (30)
- [ ] AI-07 Connect audience tags to chirp selection (30)
- [ ] AI-08 Measure speech generation latency (30)
- [ ] AI-09 Improve dynamic beak synchronization (60)
- [ ] AI-10 Verify Polly isolation from other birds (20)

---

## Done log
| Date | ID | Notes / what was verified |
|---|---|---|
| 2026-12-01 | DEV-04 | Mac only: 13 unit tests against throwaway bare/dev/Pi repos (up to date, update available w/o touching checkout, force-push rollback, tracked edit blocks, untracked ok, unreachable remote, bad branch, bad config, CLI). Full starter suite 98/98. **Not yet run on the Pi.** |
| 2026-12-01 | DEV-08 | Mac only: 37 updater tests (boot apply/up-to-date/blocked/offline, power-cut resume online + offline, corrupt state, lock contention, verify with fake clock: slow start, never starts, restart loop, early restarts tolerated, health down/optional, systemctl parsing, real local HTTP probe). Full suite 122/122. **Not yet run on the Pi; systemd units are DEV-12.** |
| 2026-12-01 | DEV-07, DEV-09, DEV-10 | Mac only: 56 updater tests (+19): steps run only on matching paths, in order, in `cwd`; manual paths reported; optional step failure = warning; required step failure reverts at boot then `skipped-bad` until a new commit; verify rollback to last_good / previous, reverse steps rerun, services restarted; no rollback without fresh update; both-unhealthy clears `bad`; history recorded/capped/errors; `status`; LMS rescan vs local TCP server; default step paths exist in repo. Full suite 141/141; `bash -n pi5_setup.sh` OK. **Not yet run on the Pi.** |
| 2026-12-02 | DEV-12, DEV-14, DEV-15 | Mac only: unit files parsed (ordering, types, ExecStart); installer run with `--prefix` (files, 0600 config/token, config kept on re-run, refuses root/no user); GitHub status mapping + POST to local fake API (auth header, 140-char cap, 401 doesn't leak token, no token = skip); announcement mapping; end-to-end boot→verify via `main()` (pending→success, "Update installed.", blocked reported, notify failures = warnings only); bridge `say` (Polly voice, gate respected, no play recorded). Full suite 162/162. **`systemd-analyze verify` and real install not run (no Linux).** |
| 2026-12-02 | DEV-17 | Second-model audit: 162/162 reproduced on Py 3.13, files parse under 3.11 grammar, `bash -n` OK. Verdict: don't install v0.14.0. Triage above; fixes in DEV-19..22. |
| 2026-12-02 | DEV-19..22 | Mac only. Updater rewritten (code-only). Tests per audit scenario: one-write apply (asserted on the write sequence), power cut mid-install / after checkout / mid-revert, revert never reapplies bad, failed stop/checkout/start = `rollback-failed` + resumed at boot, SHA-bound `pending_verify`, baseline init, `bad` kept when both unhealthy, collisions protect ignored files, settle polled, status retry queue, token never echoed, `check` locked, installer re-asserts modes; bridge `say` via CLI (synced → exit 2, song playing → exit 3, no stop/play sent); `sync_partners` fails closed. Full suite 158/158; 3.11 grammar; `bash -n`. **Not yet on a Pi.** |
| 2026-12-03 | DEV-11 | **On Polly (Pi 5).** Updater installed; baseline verify healthy; headless reboot `up-to-date` + healthy; v0.16.0 and `6f9be52` installed at boot from `deploy/polly`; Polly said "Update installed." and status agreed. Also: solo Polly without LMS, `--mic`/`--speaker` set, adult mode on. Offline + rollback tests (DEV-13) paused by choice. |
