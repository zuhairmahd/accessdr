"""core/dsp/squelch_metric.py — Hardware-style squelch metrics.

Three strategies:

* **FMNoiseMetric** (carrier squelch) — for WFM/NFM.  Measures noise energy
  *above* the audio band in the FM discriminator output.  When a valid FM
  signal is present the discriminator is quiet above the audio passband;
  when only noise is received the discriminator is wideband white noise.
  Lower ``noise_db`` ⇒ stronger signal.

* **AMChannelSNR** (in-channel SNR) — for AM.  Compares the power inside
  the channel to the noise floor of the surrounding baseband (median of the
  power spectrum, which ignores the station itself).  Independent of
  modulation depth and RF gain.  Higher ``cnr_db`` ⇒ stronger signal.

* **AdaptiveNoiseFloor** — for SSB/CW (no carrier to detect).  Tracks the
  RSSI noise floor with a slow IIR follower and returns an automatic
  squelch threshold (noise floor + configurable headroom).
"""

from __future__ import annotations

import numpy as np
from scipy import signal as sp_signal

from .filters import make_bandpass_iir


# ---------------------------------------------------------------------------
# Sensitivity → margin mapping
# ---------------------------------------------------------------------------

def sensitivity_to_margins(sensitivity: int) -> dict[str, float]:
    """Map a sensitivity level (0–10) to per-strategy margin/headroom values.

    0 = most sensitive (weakest signals open squelch).
    10 = tightest (only strong signals).
    """
    s = max(0, min(10, sensitivity))
    return {
        "fm_margin": 2.0 + s * 1.5,      # 2–17 dB
        # AM in-channel SNR threshold: 0 → 0 dB, 5 → 3 dB, 10 → 12 dB.
        "am_margin": 0.6 * s if s <= 5 else 3.0 + 1.8 * (s - 5),
        "rssi_headroom": 4.0 + s * 2.0,  # 4–24 dB
    }


# ---------------------------------------------------------------------------
# FM carrier squelch
# ---------------------------------------------------------------------------

# Default noise-measurement bands (Hz) per mode — chosen to sit above the
# audio passband but below interfering subcarriers.
_NOISE_BANDS: dict[str, tuple[float, float]] = {
    "NFM": (4_000.0, 6_000.0),   # above 3 kHz voice, below 8 kHz LPF
    "WFM": (16_000.0, 18_500.0), # above 15 kHz audio, below 19 kHz pilot
}


class FMNoiseMetric:
    """Stateful above-audio noise power meter for FM carrier squelch."""

    def __init__(self, baseband_rate: int, mode: str,
                 noise_band: tuple[float, float] | None = None) -> None:
        lo, hi = noise_band if noise_band is not None else _NOISE_BANDS[mode]
        self._sos = make_bandpass_iir(lo, hi, baseband_rate, order=3)
        self._zi = sp_signal.sosfilt_zi(self._sos) * 0.0
        # IIR-smoothed noise power (dB).  Start high so squelch is closed
        # until the first few chunks settle the estimate.
        self._smooth_db: float = 20.0
        # Smoothing alpha — ~70 ms time constant at ~37 chunks/s
        self._alpha: float = 0.15

    def process(self, discriminator: np.ndarray) -> float:
        """Feed discriminator output, return smoothed noise power in dB.

        Lower values ⇒ stronger FM signal (less above-audio noise).
        """
        filtered, self._zi = sp_signal.sosfilt(
            self._sos, discriminator, zi=self._zi,
        )
        rms_power = float(np.mean(np.square(filtered)))
        noise_db = 10.0 * np.log10(max(rms_power, 1e-20))
        self._smooth_db += self._alpha * (noise_db - self._smooth_db)
        return self._smooth_db

    def reset(self) -> None:
        self._zi = sp_signal.sosfilt_zi(self._sos) * 0.0
        # Reset to a high value (noise-like) so the squelch starts closed
        # and must detect a real signal to open.
        self._smooth_db = 20.0


# ---------------------------------------------------------------------------
# AM carrier-to-noise squelch
# ---------------------------------------------------------------------------

class AMChannelSNR:
    """In-channel signal-to-noise meter for AM squelch.

    Works on the *unfiltered* baseband IQ (so the spectrum around the
    channel is visible):

    * ``N0``  — noise power per FFT bin, estimated as ``median(PSD) / ln 2``.
      Noise bins are exponentially distributed, so the median is ``ln 2``
      times the mean; the median also ignores the station and any
      neighbouring stations as long as they cover < 50 % of the baseband.
    * ``P_ch`` — total power in the bins inside ``±channel_bw``.
    * ``snr_db = 10·log10((P_ch − N0·B) / (N0·B))``.

    Pure noise reads well below 0 dB; any receivable AM signal reads above
    it whatever its modulation depth.  (The previous ``mean²/var`` envelope
    metric read 5.6 dB on noise and only ~7 dB on a strong 60 %-modulated
    station, so no threshold could separate them.)

    Until the first chunk is measured the metric reports :data:`FLOOR_DB`,
    so the squelch stays closed instead of opening on a start-up transient.
    """

    FLOOR_DB: float = -30.0
    CEIL_DB: float = 60.0

    def __init__(self, sample_rate: float, channel_bw: float,
                 alpha: float = 0.15) -> None:
        self._rate = float(sample_rate)
        self._bw = float(channel_bw)
        self._alpha = alpha  # ~70 ms time constant at ~37 chunks/s
        self._smooth_db: float | None = None
        # Per-length cache of (window, in-channel mask) — the decimator
        # alternates between two chunk lengths, so this stays tiny.
        self._cache: dict[int, tuple[np.ndarray, np.ndarray]] = {}

    @property
    def value_db(self) -> float:
        """Smoothed SNR in dB (``FLOOR_DB`` before the first reading)."""
        return self.FLOOR_DB if self._smooth_db is None else self._smooth_db

    def _setup(self, n: int) -> tuple[np.ndarray, np.ndarray]:
        cached = self._cache.get(n)
        if cached is None:
            window = np.hanning(n).astype(np.float32)
            freqs = np.fft.fftfreq(n, d=1.0 / self._rate)
            mask = np.abs(freqs) <= self._bw
            cached = (window, mask)
            if len(self._cache) > 8:
                self._cache.clear()
            self._cache[n] = cached
        return cached

    def process(self, iq: np.ndarray) -> float:
        """Feed one chunk of baseband IQ, return the smoothed SNR in dB."""
        n = len(iq)
        if n < 64:
            return self.value_db
        window, mask = self._setup(n)
        psd = np.abs(np.fft.fft(iq * window)) ** 2
        n0 = float(np.median(psd)) / np.log(2.0)
        bins = int(np.count_nonzero(mask))
        noise = max(n0 * bins, 1e-30)
        p_ch = float(np.sum(psd[mask]))
        snr = (p_ch - noise) / noise
        snr_db = 10.0 * np.log10(snr) if snr > 1e-3 else self.FLOOR_DB
        snr_db = min(max(snr_db, self.FLOOR_DB), self.CEIL_DB)
        if self._smooth_db is None:
            self._smooth_db = snr_db
        else:
            self._smooth_db += self._alpha * (snr_db - self._smooth_db)
        return self._smooth_db

    def reset(self) -> None:
        self._smooth_db = None


# ---------------------------------------------------------------------------
# Adaptive thresholds
# ---------------------------------------------------------------------------

class FMAutoThreshold:
    """Adaptive threshold for FM carrier squelch.

    Tracks the *noise ceiling* — the noise_db level when no signal is
    present — and sets the squelch threshold below it by ``margin_db``.
    Squelch opens when noise_db drops below the threshold (signal present
    pushes noise down).

    The ceiling eagerly chases *upward* (toward noise-only levels) and
    drifts downward very slowly, so it adapts to environmental changes
    without chasing signals.
    """

    def __init__(self, margin_db: float = 9.5) -> None:
        self._margin = margin_db
        self._ceiling: float | None = None
        self._alpha_up: float = 0.08     # chase upward quickly (noise appeared)
        self._alpha_down: float = 0.0005 # drift downward very slowly

    def set_margin(self, margin_db: float) -> None:
        self._margin = margin_db

    def update(self, noise_db: float) -> float:
        """Feed noise_db, return the auto squelch threshold.

        The threshold sits *below* the noise ceiling.  noise_db < threshold
        means a signal is present (noise dropped).
        """
        if self._ceiling is None:
            self._ceiling = noise_db
        elif noise_db > self._ceiling:
            # Noise level rose — track up quickly
            self._ceiling += self._alpha_up * (noise_db - self._ceiling)
        else:
            # Signal present or environment quieter — drift down slowly
            self._ceiling += self._alpha_down * (noise_db - self._ceiling)
        return self._ceiling - self._margin

    def reset(self) -> None:
        self._ceiling = None


class AMSnrThreshold:
    """Fixed AM squelch threshold on the in-channel SNR.

    :class:`AMChannelSNR` is already referenced to the measured noise floor,
    so the threshold is simply the sensitivity margin (dB above noise).  It
    deliberately does **not** learn from the signal: the previous adaptive
    "noise ceiling" learned whatever was on frequency at start-up — the
    station itself — and closed the squelch on it about a second later.
    """

    def __init__(self, margin_db: float = 3.0) -> None:
        self._margin = margin_db

    def set_margin(self, margin_db: float) -> None:
        self._margin = margin_db

    def update(self, snr_db: float) -> float:
        """Return the squelch threshold (dB) — independent of *snr_db*."""
        return self._margin

    def reset(self) -> None:
        """Nothing to reset (kept for interface parity with the others)."""


class AdaptiveNoiseFloor:
    """Tracks the RSSI noise floor and returns an automatic squelch threshold.

    The floor estimate converges quickly when the channel is quiet and
    drifts slowly downward when a signal is present, so the threshold
    adapts to changing environmental conditions without manual adjustment.
    """

    def __init__(self, headroom_db: float = 14.0, guard_db: float = 6.0) -> None:
        self._headroom = headroom_db
        self._guard = guard_db
        self._floor: float | None = None
        # Fast alpha — used when measured RSSI is near the current floor
        self._alpha_fast: float = 0.05
        # Slow alpha — lets the floor drift down when signal is present
        self._alpha_slow: float = 0.001

    def set_headroom(self, headroom_db: float) -> None:
        self._headroom = headroom_db

    def update(self, rssi_db: float) -> float:
        """Feed an RSSI reading, return the auto squelch threshold (dB)."""
        if self._floor is None:
            self._floor = rssi_db
        elif rssi_db < self._floor + self._guard:
            # Near or below current floor — track quickly
            self._floor += self._alpha_fast * (rssi_db - self._floor)
        else:
            # Signal present — let the floor drift down very slowly
            self._floor += self._alpha_slow * (rssi_db - self._floor)
        return self._floor + self._headroom

    def reset(self) -> None:
        self._floor = None
