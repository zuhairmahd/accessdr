# Remediation plan: audio starts briefly then stops on a remote rtl_tcp source

Branch: `fix-remote-rtl-source` · Status: **approved 2026-12-06, all phases (1a, 1b, 2, 3). Implemented and validated; not yet committed. Awaiting the listening test (§5.3).**

Decisions:
- Q1: the problem also happens on a local dongle, so it is not remote-specific.
- Q2: yes, turn off the RTL digital AGC for remote sources. **Reversed after validation; see §7.**
- Q3: all phases.
- Q4: 3 dB default threshold, tuned by ear.
- Q5: squelch off by default on AM Radio and the SW broadcast bands only.
- Q6: apply the new default to existing bands and fresh installs.

## 1. Summary

Audio stops because **the AM auto-squelch closes about 1–1.5 s after start**. The remote link is healthy: IQ keeps arriving at full rate and the demodulator keeps producing audio. The squelch gate then mutes it.

The AM squelch cannot hold open on a normal AM signal:

- **The metric barely separates signal from noise.** `AMCarrierMetric` computes `mean²/var` of the envelope. Pure noise always reads about **5.6 dB**. A strong AM signal at 60 % modulation reads only about **7.4 dB**.
- **The threshold learns the signal as noise.** `AMAutoThreshold` treats whatever is present at start as the "noise ceiling" and adds a margin (5 dB at the default sensitivity). The threshold settles at about **11 dB**, above every realistic AM signal.
- **The brief burst of audio is a start-up transient.** The metric's smoother starts at 0 dB, so the gate opens for about 1 s until the ceiling catches up.

None of this is remote-specific. The same closure happens with no network at all.

The remote path is probably where you notice it because AM/HF listening only happens on the `rtl-v4` server. **Please confirm (see §6).**

There is also a design question behind the bug: **squelch adds nothing on broadcast bands.** An AM or shortwave broadcast station is a continuous carrier, so you hear either the station or static, and squelch can only mute a station you deliberately tuned to. Squelch on AM modulation is still needed for intermittent services (Airband, CB) and for the scanner, which uses the squelch gate to decide whether a frequency is active.

The fix therefore has two parts:
- **Phase 1a:** a per-band and per-channel squelch on/off setting, defaulting to **off** on broadcast AM and shortwave bands. This fixes what you're hearing.
- **Phase 1b:** a working AM squelch measurement, for Airband, CB and scanning.

The investigation also found three genuine rtl_tcp bugs that should be fixed alongside it (§4, Phase 2).

## 2. How it was investigated

The validation harness is `C:\Users\zuhai\AppData\Local\Temp\claude\s\357905482412\scratchpad\rtltcp_harness.py`. It drives the real `RadioController`, `DSPPipeline`, `AMDemodulator` and `AudioOutput._callback` (squelch included). A timer thread stands in for the sound card.

It can use three sources:
- a fake rtl_tcp server that streams a synthetic AM signal at real-time 2.4 MS/s and logs every command;
- a local in-process source with no network, used as the control;
- the real servers from your saved settings (`rtl-v4`, `rtl-v3`), with saved settings unchanged.

It prints a per-second timeline: IQ chunks received, audio produced, output RMS, gate-open %, squelch metric vs threshold, and RF level. Candidate fixes can be patched in at runtime without editing the repo.

## 3. Evidence

### 3.1 The transport is fine

Measured on all three remote setups (fake server, `rtl-v3`, `rtl-v4`):
- 36–38 IQ chunks/s, which is the full 2.4 MS/s;
- about 1.0 s of demodulated audio produced per second;
- 0 audio-queue overruns;
- no stream errors, and the capture thread stays alive.

The network is not dropping out, and the DSP keeps up.

### 3.2 The squelch closes. Real `rtl-v4`, saved settings (AM, 1118.7 kHz, AGC on, sensitivity 5)

| sec | audio produced | output RMS | gate open | metric (dB) | threshold (dB) |
|---|---|---|---|---|---|
| 0 | 0.98 s | 0.73 | 92 % | 8.9 | −0.3 |
| 1 | 0.98 s | 0.31 | 42 % | 6.0 | 9.8 |
| 2–9 | 0.98 s/s | **0.00** | **0 %** | 6.1 | 11.1 |

The table shows audio being produced every second while the output is silent from second 2 on. That matches the reported symptom exactly.

### 3.3 Controls

| Run | Result |
|---|---|
| Local synthetic AM signal, **no network** | Same as §3.2: gate 83 % → 0 % after 1 s. Metric 6.3, threshold 11.3. |
| `rtl-v3`, squelch **on** | Gate closes after about 1.5 s. |
| `rtl-v3`, squelch **off** | Audio continuous for the whole 10 s. |
| Fake rtl_tcp server, squelch off | Audio continuous. |

### 3.4 Prototype fix validated (runtime patch only)

The prototype metric is in-channel SNR: channel power (±5 kHz) against a noise floor taken from the median of the baseband power spectrum. It uses a fixed threshold instead of learning one.

| Input | Prototype metric | Gate (threshold 6 dB) |
|---|---|---|
| Strong synthetic AM | 42 dB | 100 % open, continuous |
| Weak synthetic AM (−20 dB) | 22 dB | 100 % open |
| Very weak synthetic AM (−34 dB) | 8 dB | 100 % open |
| Synthetic noise only | −8 to −22 dB | closed |
| Real `rtl-v3` (V3 can't receive 1.1 MHz, so noise) | −12 to −23 dB | closed |
| Real `rtl-v4`, AM station, manual gain 0 / 9 / 20 dB | 6–10 dB | open, continuous |
| Real `rtl-v4`, AGC on (current saved setting) | 3–5 dB | closes after about 5 s |

Signal and noise are separated by 20 dB or more. On `rtl-v4` the station reads only 6–10 dB, and 3–5 dB with AGC on. That points to the gain-staging issue in §4 Phase 2c. The default threshold therefore needs to be lower than 6 dB (about 3 dB).

### 3.5 rtl_tcp protocol findings

These were checked against upstream `rtl_tcp.c` in both osmocom/rtl-sdr and rtlsdrblog/rtl-sdr-blog; their command tables are identical.

- **Opcode `0x0B` is `rtlsdr_set_xtal_freq(dev, param, 0)`, the RTL crystal frequency, not the tuner bandwidth.** `RtlTcpBackend.set_tuner_bandwidth()` sends it on every radio start and every modulation change. With param 0, librtlsdr re-derives the tuner crystal setting. With a non-zero bandwidth (for example 200 000), it attempts to set a 200 kHz RTL crystal, which is rejected. Upstream rtl_tcp has no tuner-bandwidth command at all.
- **`SDRDevice.open()` sends a stale configuration first.** It sends a full burst built from `SDRDevice` defaults (98.1 MHz, manual gain 30 dB, AGC off, **bias-tee off**). `RadioController.start()` then immediately sends the real one (1118.7 kHz, AGC on, **bias-tee on**). That briefly retunes the remote dongle to FM and power-cycles any bias-tee-fed LNA on every start.
- **Gain staging runs the V4 hot.** With AGC on (RTL digital AGC plus tuner auto gain), IQ power sits at −8.8 dBFS. Manual 30 dB gives −2.3 dBFS, close to clipping. Manual 0–20 dB gives −33 to −11 dBFS.
- **The `rtl-v4` server once stopped accepting connections** (TCP connect timeout) for a few minutes after a client disconnected, while `rtl-v3` on the same host stayed up. This was not reproduced in the 12 sessions that followed. It's on the server side (upstream rtl_tcp cancels, joins and loops back to `accept()` with a listen backlog of 1). It's noted here but out of scope, apart from a clearer client error message.

## 4. Remediation plan

### Phase 1a: per-band / per-channel squelch on/off (resolves the reported bug)

Squelch on/off is currently a single global setting (`Settings.squelch_enabled`). Bands and channels already override **sensitivity** (`squelch_sensitivity`, applied by `MainWindow._apply_sensitivity_override`) but not on/off.

Files: `config/scenes.py`, `config/channels.py`, `config/bands.py`, `ui/main_window.py`, `ui/panels/scenes_panel.py`, `ui/panels/channels_panel.py`, `core/scanner.py`, locale files, tests.

1. **Model.** Add `squelch_enabled: Optional[bool] = None` to `Scene` and `Channel`. `None` means "use the global setting". Older `scenes.json` and `channels.json` files without the field load as `None`.
2. **Shipped defaults.** In `config/bands.py`, add a `{"squelch_enabled": False}` override to **AM Radio** and every shortwave broadcast band (90m, 75m, 60m, 49m, 41m, 31m, 25m, 22m, 19m, 16m, 13m SW). Airband, CB 27m and all FM/SSB bands stay `None`, so they keep the global setting.
3. **Migration for existing users.** `SceneStore._merge_new_defaults()` only adds bands that are missing by name, so your existing "AM Radio" band would never get the new default. Add a one-time step:
   - for a band whose name matches a shipped default and whose `squelch_enabled` is missing from the JSON, take the shipped default;
   - record a schema version in `scenes.json`, so a later user choice of "Default" is never overwritten.
4. **Applying it.** Add `_apply_squelch_override(value)` next to `_apply_sensitivity_override` in `_apply_scene` and `_load_channel`.
   - It sets the **effective** live state (`AudioOutput.squelch_enabled`, the toolbar "Squelch off" toggle and the status bar) without changing the global `Settings.squelch_enabled`.
   - Leaving the band or channel for one with `None` restores the global setting.
   - The manual toggle (toolbar or key) still works while you're on the band. It changes the live state for that session; it doesn't edit the band.
5. **Accessibility and UI.**
   - The Bands dialog and the Channels tab each get a "Squelch" choice with three values: **Default / On / Off**. Each has a proper label, so NVDA and JAWS read it, and it sits in a logical tab order.
   - When a band or channel switches squelch off, the existing band and channel announcement adds "squelch off", so a screen-reader user knows why static is audible.
   - New strings use `_()`. Then run `invoke i18n-build` and add pt_PT translations, plus fr where known.
6. **Scanner independence.** The scanner currently reads `audio._sq_open`, which is forced to `True` whenever squelch is disabled. With squelch off it would treat every frequency as active.
   - Fix: `AudioOutput` keeps evaluating the gate decision (`_sq_detect`) even when squelch is disabled; "disabled" only skips the muting.
   - The scanner reads `_sq_detect`, so scanning behaves the same whatever the audible squelch setting.
   - This also fixes the same problem that already exists today with the global "Squelch off".

### Phase 1b: fix the AM squelch measurement (Airband, CB, scanner)

Files: `core/dsp/squelch_metric.py`, `core/dsp/demodulator.py` (`AMDemodulator`), `core/dsp/pipeline.py`, tests.

1. Replace `AMCarrierMetric` with an `AMChannelSNR` metric computed inside `AMDemodulator.process()` on the baseband IQ (240 kS/s, about 6.5 k samples per chunk):
   - `P_ch` = power in |f| ≤ channel BW;
   - `N0` = median(PSD) / ln 2, a noise-floor estimate that ignores the station itself;
   - `snr_db = 10·log10((P_ch − N0·B) / (N0·B))`, smoothed with the existing EMA.

   The cost is one FFT of about 6.5 k points per chunk (well under 1 ms). Keep the `cnr_db` property name so the pipeline and audio plumbing stay unchanged.
2. Replace `AMAutoThreshold` (which learns from the signal) with a **fixed threshold per sensitivity level**. Proposed `am_margin` in `sensitivity_to_margins()`: sensitivity 0 → 0 dB, 5 → 3 dB, 10 → 12 dB, linear in between. To be tuned by ear in §5.3.
3. Start the metric smoother in a "no reading yet" state (not 0 dB), so the gate doesn't open on start-up transients. The current 0 dB start is what causes the false open in the first second.
4. Correct the `AMCarrierMetric` docstring, which says noise reads 1–5 dB; Rayleigh noise is a constant 5.6 dB. Remove the class if nothing else uses it.

FM (WFM/NFM) and SSB/CW squelch are not touched.

### Phase 2: rtl_tcp correctness (`core/sdr_backends.py`, `core/sdr_device.py`, `ui/radio_controller.py`)

1. **Stop sending `0x0B`.** `RtlTcpBackend.set_tuner_bandwidth()` becomes a no-op that logs once at debug level and returns 0 (auto). Optionally disable the tuner-bandwidth control in the RF dialog when a remote source is active.
2. **Open with the real configuration.** `RadioController.start()` copies frequency (via `_hw_freq`), sample rate, gain, AGC, PPM, offset tuning, direct sampling, bias tee and GPIO from `Settings` into `SDRDevice` *before* `open()`. The burst at open is then the correct one, and there is no 98.1 MHz retune or bias-tee off/on cycle. The follow-up setter calls in `start()` stay; they're idempotent.
3. **Gain staging for rtl_tcp.** When `agc_mode` is on, send tuner gain-mode auto but leave the RTL2832 digital AGC (`0x08`) off. That combination ran the V4 at −8.8 dBFS. **Decision needed (§6)**: alternatively, leave behaviour as-is and only document it.

### Phase 3: robustness (small, optional)

1. In `RtlTcpBackend.stream_loop`, catch exceptions from `on_samples` (DSP bugs) separately from socket errors. Log them with a traceback and keep streaming, instead of reporting "Stream error" and stopping the radio.
2. When the connect times out, give a specific message: "Remote server not responding (it may still be releasing the previous session)". Currently the user hears the generic "Could not open SDR device."

Out of scope: the two failing `tests/test_rds.py::TestConstruction` tests. They're out of date since the RDS rewrite in `1decd99` and need their own small fix.

## 5. Validation plan

### 5.1 Automated tests (new)

- `tests/test_squelch_overrides.py` (Phase 1a)
  - Shipped AM Radio and SW broadcast bands default to `squelch_enabled=False`; Airband and CB 27m default to `None`.
  - Migration: an old `scenes.json` with an "AM Radio" band and no field loads as `False`; a user-set `None` ("Default") after migration is preserved on reload; a user-created band is untouched.
  - Channels round-trip `None`, `True` and `False` through `channels.json`.
  - Applying a band with `False` disables the live squelch but leaves the global setting unchanged. Switching to a `None` band restores the global setting.
  - Scanner: with squelch disabled, `_sq_detect` is still false on noise and true on a signal.
- `tests/test_am_squelch.py` (Phase 1b)
  - The metric reads ≥ 15 dB for synthetic AM at 30 %, 60 % and 100 % modulation, and ≤ 0 dB for pure noise.
  - The gate stays open for 10 simulated seconds on a steady AM carrier. **This test fails on current code** (closes after about 1 s), which proves the regression.
  - The gate stays closed on noise, including the first second.
- `tests/test_rtl_tcp.py`: a fake rtl_tcp server on localhost (ported from the harness).
  - The handshake is parsed.
  - **No `0x0B` command is ever sent**, including after a modulation change.
  - The first frequency command equals the configured hardware frequency (not 98.1 MHz).
  - Bias-tee is sent once, with the configured value.
  - Real-time streaming for 5 s gives about 1 s of audio per second with no overruns.
  - A DSP exception in `on_samples` doesn't stop the stream (Phase 3).
- Full suite: `.venv\Scripts\python.exe -m pytest tests/ -v`. The only expected failures are the two known RDS tests.

### 5.2 Harness re-run against real hardware

Run the harness against both real servers with the **fixed code** (no runtime patches):
- `rtl-v4` on the saved AM station for 60 s, with squelch on at sensitivity 5: gate open for at least 95 % of the time, output RMS above 0 every second.
- `rtl-v4` tuned to an empty frequency: gate closed after the first second.
- `rtl-v3`, where 1.1 MHz is noise: gate closed.

### 5.3 Listening test (you)

On `rtl-v4`:
1. **Phase 1a.** Select the AM Radio band. You hear "squelch off" in the announcement and the toolbar toggle shows squelch off. Listen to the station for at least 2 minutes with no drop-outs. Your global squelch setting is unchanged afterwards.
2. In the Bands dialog, set AM Radio's Squelch to "Default", then back to "Off". Confirm NVDA reads the control's label and value.
3. **Phase 1b.** Select Airband, or set AM Radio to Squelch "On" for the test, with sensitivity at its default:
   - start on the AM station: it plays continuously;
   - tune to an empty frequency: audio mutes;
   - tune back: audio opens within about 0.5 s;
   - step sensitivity 0 → 10 with Shift+F11/F12: the gate tightens progressively.
4. Run the scanner across part of the AM band with squelch off. It stops only on active stations.
5. Play one WFM station to confirm FM squelch is unchanged.

## 6. Open questions for approval

1. **Do you hear this on a local dongle too, when listening to AM?** If so, that confirms this isn't remote-specific. If you only use AM on `rtl-v4`, that explains why it looked like a remote bug.
2. **Phase 2c, gain staging:** turn off the RTL digital AGC for remote sources when AGC is on? (Recommended: yes.)
3. **Scope:** Phases 1a + 1b + 2 (recommended), or also Phase 3?
4. Proposed default AM threshold: **3 dB** at sensitivity 5. OK to tune it by ear in §5.3?
5. ~~Which bands default to squelch off?~~ **Decided:** only AM Radio and the 11 SW broadcast bands. CB 27m and Airband keep squelch.
6. ~~Migration?~~ **Decided:** apply the new default to existing bands (once, through the migration in Phase 1a step 3) as well as to fresh installs.

## 7. Implementation notes and deviations from the plan

What was built, file by file:

| Phase | Change | Files |
|---|---|---|
| 1b | `AMChannelSNR` (in-channel SNR against a median-PSD noise floor, measured on unfiltered baseband) replaces `AMCarrierMetric`. `AMSnrThreshold` (fixed, from sensitivity: 0 → 0 dB, 5 → 3 dB, 10 → 12 dB) replaces `AMAutoThreshold`. | `core/dsp/squelch_metric.py`, `core/dsp/demodulator.py`, `core/dsp/pipeline.py` |
| 1b | `AudioOutput.reset_squelch_metrics()` starts the gate closed on radio start and modulation change. | `core/audio.py`, `ui/radio_controller.py` |
| 1a | `squelch_enabled` on `Scene` and `Channel`. Squelch off by default on AM Radio and the 11 SW broadcast bands. One-time migration of existing bands. Session-only override applied on band or channel load; the band/channel announcement adds "squelch off". Squelch Default/On/Off choice in the Bands dialog and on the Channels tab. | `config/scenes.py`, `config/channels.py`, `config/bands.py`, `ui/main_window.py`, `ui/panels/squelch_override.py` (new), `ui/panels/scenes_panel.py`, `ui/panels/channels_panel.py` |
| 1a | The gate decision (`_sq_detect`) is always evaluated, and the scanner reads it, so scanning works with squelch off. | `core/audio.py`, `ui/main_window.py`, `ui/radio_controller.py` |
| 2 | `0x0B` is never sent; `set_tuner_bandwidth` is a no-op for rtl_tcp, and the IF Bandwidth control is disabled for remote devices in the RF dialog. `SDRDevice` is seeded with the real settings before `open()`. Direct sampling is sent first. | `core/sdr_backends.py`, `ui/radio_controller.py`, `ui/dialogs/rf_dialog.py` |
| 3 | DSP exceptions are logged and streaming continues; only network errors end the stream. Specific messages for timeout, refused, and unknown host. | `core/sdr_backends.py`, `core/sdr_device.py`, `ui/radio_controller.py`, `ui/main_window.py` |
| i18n | `invoke i18n-build`; pt_PT and fr translations for the 8 new strings. | `locale/` |

Deviations, each driven by validation data:

1. **Migration marker (Phase 1a step 3).** There's no schema version. A band saved before this change has no `squelch_enabled` key in `scenes.json`, and every later save writes the key (`null` = Default). The migration applies only where the key is absent, so it never overrides a later user choice and older app versions can still read the file.
2. **Phase 2c reversed (Q2).** Turning the RTL digital AGC off while leaving tuner auto gain on put `rtl-v4` at **−1.0 dBFS (clipping)**, against −8.8 dBFS with it on. The rtl_tcp backend now matches the local backend: AGC on means RTL digital AGC plus tuner auto gain. The real gain-staging improvement is a user setting: manual gain of 9–20 dB gave −20 to −11 dBFS on MW.
3. **Start-up settle added (not in the plan).** On real hardware, the first 0.2–0.7 s after start reads as a signal: gain/AGC settling, plus data captured before the new settings landed. That opened the squelch on empty frequencies. After radio start or a modulation change, the AM squelch now stays closed until the wideband RF level is steady: within 1.5 dB for 0.1 s, no sooner than 0.2 s and no later than 1.5 s. A jump of more than 3 dB within the first 1.5 s re-arms it. There is deliberately **no settle on retune**, because the scanner dwells only 0.3 s per step.

## 8. Validation results

Automated: **168 passed, 2 failed.** The 2 failures are the known, out-of-date `tests/test_rds.py::TestConstruction` tests, unrelated to this change. New tests:
- `tests/test_am_squelch.py` (20): metric, threshold, gate on station / weak station / noise, start transient, late AGC step, retune, scanner dwell.
- `tests/test_squelch_overrides.py` (17): defaults, migration, channels, live override.
- `tests/test_rtl_tcp.py` (9): fake server. Against the original code, the rtl_tcp tests fail as expected: first tune at 98.1 MHz, and a DSP exception stopping the stream.

Real hardware (harness, fixed code, no runtime patches, saved settings: AM, AGC on, sensitivity 5):

| Run | Result |
|---|---|
| `rtl-v4` AM station 1118.7 kHz, 60 s, squelch on | **0 silent seconds**, gate open throughout. Metric about 4.5 dB against the 3 dB threshold. |
| `rtl-v4` station, repeated short runs | Gate opens within the first second and stays open (100 % from second 1). |
| `rtl-v4` empty: 1705 / 1615 / 535 kHz | Gate closed from the start (0 % in every second, every run after the settle fix). |
| `rtl-v3` (V3 can't tune 1.1 MHz without direct sampling) | Closed from second 1. **Residual:** in 2 of 4 runs it opened for up to about 0.25 s in the first second. |

Known residual and follow-ups:
- The `rtl-v3` first-second blip above is from a device emitting garbage at an untunable frequency. An "open delay" would remove it, but would eat into the scanner's 0.3 s dwell, so it hasn't been added.
- On `rtl-v4` with AGC on, the station's SNR margin is small (about 4.5 dB against 3 dB). Lower manual gain gives more margin; the listening test (§5.3) should confirm the 3 dB default by ear.
- The `rtl-v4` server once stopped accepting connections for a few minutes after a disconnect. It is now reported as "not responding … try again".
