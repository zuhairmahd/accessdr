# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What is this?

AccessDR — accessible SDR radio app for blind/visually impaired users. Windows-only, wxPython UI, full keyboard navigation, screen reader support (NVDA/JAWS), spectrum sonification. Python 3.12+, pyrtlsdr, RTL-SDR hardware.

## Commands

```bash
# Run from source
.venv\Scripts\python.exe main.py

# Tests
.venv\Scripts\python.exe -m pytest tests/ -v
.venv\Scripts\python.exe -m pytest tests/test_rds.py -v              # single file
.venv\Scripts\python.exe -m pytest tests/test_rds.py::test_name -v   # single test

# i18n (always run i18n-build before release or after changing translatable strings)
invoke i18n-build          # full pipeline: extract → update → compile
invoke i18n-extract        # extract strings to .pot
invoke i18n-update         # merge .pot into .po files
invoke i18n-compile        # compile .po → .mo

# Build & package
invoke fetch-dlls          # download librtlsdr DLLs
invoke build               # DLLs + i18n + PyInstaller freeze
invoke installer           # full build + NSIS installer
invoke clean               # remove build artifacts
```

## Architecture

### Threading model

Three threads communicate via `queue.Queue` + `wx.CallAfter`:
- **Main thread**: wxPython UI, keyboard dispatch, dialogs
- **SDR capture thread**: reads IQ samples at 2.4 MSPS via `read_samples_async`, feeds DSP pipeline callback
- **Audio thread**: sounddevice callback drains sample queue, outputs via WASAPI

### DSP pipeline (`core/dsp/`)

```
IQ @ 2.4 MSPS → noise_blanker → decimate ×10 → 240 kSPS → mixer (VFO offset)
  → demodulator (WFM/NFM/AM/SSB/CW) → resample_poly → 48 kHz → audio output
```

- Demodulators are **stateful** — carry `lfilter` zi between chunks to avoid boundary crackling
- Filters pre-computed once at construction via `make_demodulator(mode, baseband_rate)`
- `zero_phase=False` everywhere (True doubles cost, non-causal)
- Use `resample_poly` not `resample` for the 240k→48k step

### SDR backends (`core/sdr_backends.py`) — strategy pattern

`PyRtlSdrBackend`, `SoapySDRBackend`, `RtlTcpBackend`, `DummyBackend` — each implements `open()`, `close()`, `stream_loop()`, `set_frequency()`, etc.

rtl_tcp (`RtlTcpBackend`): opcodes follow upstream `rtl_tcp.c`. **There is no tuner-bandwidth command, and `0x0B` is "set RTL crystal", so never send it.** `RadioController.start()` seeds `SDRDevice` with the real settings before `open()`, so the first command burst is correct. Exceptions raised by `on_samples` (DSP) are logged without ending the stream.

HF support: `set_direct_sampling(mode)` (RTL-only, `settings.direct_sampling`) and an **upconverter** offset (`settings.upconverter_offset`, e.g. 125 MHz Ham It Up). The upconverter offset is applied at the single tuning chokepoint `RadioController._hw_freq()` — the rest of the app keeps the real HF frequency.

### Keyboard handling

`ui/keyboard_handler.py` maps `(keycode, modifiers) → action_name` → dispatched in `MainWindow._on_key()`.

### Settings

`config/settings.py` — `@dataclass` with JSON persistence (`settings.json`). All app state survives restarts.

### Channels, bands & operating mode (Baofeng-style VFO/MR)

The main window is a `wx.Notebook` with two tabs, **VFO** and **Channels**; the active tab **is** the operating mode (`core/operating_mode.py` `OperatingState`, `OpMode.VFO`/`MR`). The window title carries a live context anchor (`_update_context_anchor`). `V` toggles tabs/mode; PageUp/Down step channel (MR) or band-clamped frequency (VFO).

- **Bands** = VFO presets. Model `Scene`/`SceneStore` in `config/scenes.py` (kept named "Scene" internally to avoid colliding with `config/bands.py`, which is the default-band seed table `(lo, hi, mode, bw, step, group[, overrides])`). User-facing term is **"Band"**. Persisted to `scenes.json`. The VFO tab picks a band via a button → grouped menu; the full editor is the **Bands dialog** (`ui/dialogs/bands_dialog.py` hosting `ui/panels/scenes_panel.py`, a `wx.TreeCtrl` grouped by service via `ui/panels/band_tree.py`). Ctrl+Shift+B.
- **Channels** = numbered memory slots in named maps. `Channel`/`ChannelMap`/`ChannelMapStore` in `config/channels.py`, persisted to `channels.json`. Edited on the **Channels tab** (`ui/panels/channels_panel.py`). Ctrl+B.
- Both `SceneStore.load()` and `ChannelMapStore.load()` **merge newly-shipped defaults by name**, so updates add bands/maps without clobbering user edits (trade-off: a deleted default reappears).
- **Modulation settings are per-band/per-channel, not global.** `config/mode_params.py` declares each modulation's params; `Scene`/`Channel`/`Settings` share the attribute names. A `ModeSettingsDialog` (`ui/dialogs/mode_settings_dialog.py`) edits them — concrete for the VFO/live settings, `(default)`-aware overrides on a band/channel. Loading a band/channel pushes its non-None overrides into live `Settings` (`_apply_mode_overrides`). The UI says **"Modulation"**, not "Mode".
- Bookmarks are **removed** (replaced by channels). The old global WFM/NFM dialogs are gone.
- **Squelch on/off can be overridden per band/channel** (`squelch_enabled`: `None` = global). Broadcast AM/SW bands ship with squelch off. The override is session-only in `MainWindow` (`_effective_squelch()`); it never writes `Settings.squelch_enabled`. The scanner reads `AudioOutput._sq_detect`, which is evaluated even when squelch is off.

### Squelch metrics (`core/dsp/squelch_metric.py`)

- AM uses `AMChannelSNR` (in-channel power against a median-PSD noise floor, on *unfiltered* baseband) with a **fixed** threshold from sensitivity (`AMSnrThreshold`). Don't reintroduce a threshold that learns from the signal: the old one learned the station as "noise" and closed after about 1 s.
- `DSPPipeline` holds the AM squelch closed after radio start or modulation change until the RF level settles (`SETTLE_*`). It does **not** do this on retune — a retune ends any settle in progress and stops it re-arming — because the scanner dwells only 0.3 s per step.
- Known limitation: the per-chunk mean DC removal also removes an *unmodulated* AM carrier within a few Hz of the tuned frequency, so squelch/scanner can miss a centred carrier during silent passages. A slow DC tracker was tried and rejected (hardware DC steps leak and open the squelch on noise); the real fix is offset tuning.

## pyrtlsdr quirks (critical)

- Import: `from rtlsdr.rtlsdr import RtlSdr` (base class). Do NOT use `rtlsdr.RtlSdr` — resolves to `RtlSdrAio` (async, breaks sync reads).
- Device handle attribute is `dev_p` (not `dev`) in pyrtlsdr 0.3.0.
- Skip `freq_correction = 0` — causes `LIBUSB_ERROR_INVALID_PARAM`.
- Live tuning during capture uses raw C calls — pyrtlsdr wrappers call `self.close()` on error, unsafe from UI thread.
- Cross-thread `rtlsdr_cancel_async` causes access violation on Windows/WinUSB — cancel only from callback thread.

## RDS decoder (`core/dsp/rds.py`)

- Real-only product demodulation (differential BPSK XOR cancels carrier phase offset)
- Pilot-derived carrier: `cos(3θ) = 4cos³(θ) − 3cos(θ)`
- FIR BPF 55.5–58.5 kHz (501-tap Kaiser, 97 dB rejection) — previous IIR had only 10.5 dB
- CRC-10 polynomial `0x5B9`, shift `i-10`
- Decodes PS, PTY, RT from groups 0A/0B and 2A/2B

## i18n

Babel-based gettext. Strings marked with `_("...")` and `N_("...")`. Portuguese (pt_PT) included. Locale files in `locale/<lang>/LC_MESSAGES/`. Always compile `.mo` files before release.
