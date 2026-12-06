"""AM squelch: in-channel SNR metric, fixed threshold, gate behaviour.

Regression for "audio starts briefly then stops": the old envelope
``mean²/var`` metric read ~5.6 dB on noise and ~7 dB on a strong AM station,
and the adaptive threshold learned the station as the noise ceiling, so the
gate closed about a second after start on any steady AM signal.
"""

from __future__ import annotations

import numpy as np
import pytest

from core.audio import AudioOutput
from core.dsp.noise_blanker import NoiseBlanker
from core.dsp.pipeline import DSPPipeline, PipelineCallbacks
from core.dsp.squelch_metric import (
    AMChannelSNR, AMSnrThreshold, sensitivity_to_margins,
)

FS = 2_400_000
CHUNK = 65_536
BB_RATE = 240_000


def _am_iq(n: int, start: int, amp: float, depth: float, rng,
           carrier_hz: float = 0.0) -> np.ndarray:
    """Synthetic AM (1 kHz tone) near DC + complex noise, as uint8-scaled IQ.

    *carrier_hz* offsets the carrier from the tuned frequency (tuning error).
    """
    t = (np.arange(n) + start) / FS
    sig = amp * (1.0 + depth * np.sin(2 * np.pi * 1000.0 * t))
    if carrier_hz:
        sig = sig * np.exp(2j * np.pi * carrier_hz * t)
    noise = 0.02 * (rng.standard_normal(n) + 1j * rng.standard_normal(n))
    return (sig + noise).astype(np.complex64)


def _bb_am(n: int, amp: float, depth: float, rng) -> np.ndarray:
    """Baseband-rate AM for direct metric tests."""
    t = np.arange(n) / BB_RATE
    sig = amp * (1.0 + depth * np.sin(2 * np.pi * 1000.0 * t))
    noise = 0.02 * (rng.standard_normal(n) + 1j * rng.standard_normal(n))
    return (sig + noise).astype(np.complex64)


# ---------------------------------------------------------------------------
# Metric
# ---------------------------------------------------------------------------

class TestAMChannelSNR:
    @pytest.mark.parametrize("depth", [0.3, 0.6, 1.0])
    def test_am_signal_reads_high_whatever_the_modulation_depth(self, depth):
        rng = np.random.default_rng(1)
        m = AMChannelSNR(BB_RATE, 5_000)
        for _ in range(20):
            m.process(_bb_am(6554, 0.5, depth, rng))
        assert m.value_db >= 15.0

    def test_noise_reads_below_zero(self):
        rng = np.random.default_rng(2)
        m = AMChannelSNR(BB_RATE, 5_000)
        for _ in range(40):
            noise = 0.02 * (rng.standard_normal(6554) + 1j * rng.standard_normal(6554))
            m.process(noise.astype(np.complex64))
        assert m.value_db <= 0.0

    def test_floor_before_first_reading_and_after_reset(self):
        m = AMChannelSNR(BB_RATE, 5_000)
        assert m.value_db == AMChannelSNR.FLOOR_DB
        m.process(_bb_am(6554, 0.5, 0.6, np.random.default_rng(3)))
        assert m.value_db > AMChannelSNR.FLOOR_DB
        m.reset()
        assert m.value_db == AMChannelSNR.FLOOR_DB

    def test_threshold_is_fixed_and_does_not_learn_the_signal(self):
        thr = AMSnrThreshold()
        thr.set_margin(sensitivity_to_margins(5)["am_margin"])
        values = {thr.update(x) for x in (40.0, 40.0, 40.0, -10.0, 25.0)}
        assert values == {3.0}

    @pytest.mark.parametrize("sens,expected", [(0, 0.0), (5, 3.0), (10, 12.0)])
    def test_sensitivity_mapping(self, sens, expected):
        assert sensitivity_to_margins(sens)["am_margin"] == pytest.approx(expected)

    def test_sensitivity_mapping_is_monotonic(self):
        margins = [sensitivity_to_margins(s)["am_margin"] for s in range(11)]
        assert margins == sorted(margins)


# ---------------------------------------------------------------------------
# Full chain: pipeline → AudioOutput gate
# ---------------------------------------------------------------------------

def _run_chain(amp, seconds: float, squelch_enabled: bool = True,
               retune_at: float | None = None, depth: float = 0.6,
               carrier_hz: float = 0.0):
    """Feed synthetic AM through the real pipeline + squelch gate.

    *amp* is a float or a callable ``amp(t_seconds)``.  When *retune_at* is
    given, ``notify_retune()`` is called at that time (like the controller).
    Returns per-chunk (time_s, sq_open, sq_detect) after each audio block.
    """
    amp_at = amp if callable(amp) else (lambda _t, a=amp: a)
    rng = np.random.default_rng(7)
    audio = AudioOutput()
    audio.current_mode = "AM"
    audio.squelch_enabled = squelch_enabled
    audio.reset_squelch_metrics()
    cb = PipelineCallbacks(
        noise_db_setter=lambda db: setattr(audio, "noise_db", db),
        auto_squelch_threshold_setter=lambda db: setattr(audio, "auto_squelch_threshold", db),
    )
    written = []
    pipe = DSPPipeline(
        sample_rate=FS, chunk_size=CHUNK, mode="AM",
        noise_blanker=NoiseBlanker(),
        audio_write=lambda a: written.append(len(a)),
        signal_db_setter=lambda db: None,
        audio_underruns_getter=lambda: 0,
        audio_overruns_getter=lambda: 0,
        callbacks=cb,
    )
    pipe.set_squelch_sensitivity(5)
    out = []
    n_chunks = int(seconds * FS / CHUNK)
    for k in range(n_chunks):
        t = k * CHUNK / FS
        if retune_at is not None and abs(t - retune_at) < CHUNK / FS / 2:
            pipe.notify_retune()
            audio._sq_detect = False          # as RadioController.set_frequency
        a = amp_at(t)
        if a > 0:
            iq = _am_iq(CHUNK, k * CHUNK, a, depth, rng, carrier_hz)
        else:
            iq = (0.02 * (rng.standard_normal(CHUNK) + 1j * rng.standard_normal(CHUNK))).astype(np.complex64)
        pipe.process(iq)
        frames = written[-1]
        buf = np.zeros((frames, 2), np.float32)
        audio._callback(buf, frames, None, None)
        out.append(((k + 1) * CHUNK / FS, audio._sq_open, audio._sq_detect))
    return out


class TestGate:
    def test_gate_stays_open_on_a_steady_am_station(self):
        """The reported bug: the old code closed the gate after ~1 s."""
        timeline = _run_chain(amp=0.5, seconds=4.0)
        # allow the 0.3 s AM settle period + one chunk
        after_start = [open_ for t, open_, _d in timeline if t > 0.5]
        assert after_start and all(after_start)

    def test_gate_stays_open_on_a_weak_station(self):
        timeline = _run_chain(amp=0.02, seconds=3.0)
        # allow the 0.3 s AM settle period + one chunk
        after_start = [open_ for t, open_, _d in timeline if t > 0.5]
        assert all(after_start)

    def test_gate_closed_on_noise_including_first_second(self):
        timeline = _run_chain(amp=0.0, seconds=3.0)
        assert not any(open_ for _t, open_, _d in timeline)

    def test_detect_still_works_with_squelch_disabled(self):
        """Scanner relies on _sq_detect even when the audible gate is held open."""
        noise = _run_chain(amp=0.0, seconds=1.5, squelch_enabled=False)
        assert all(open_ for _t, open_, _d in noise)          # audible: open
        assert not any(det for _t, _o, det in noise)          # detect: no signal
        station = _run_chain(amp=0.5, seconds=1.5, squelch_enabled=False)
        assert any(det for t, _o, det in station if t > 0.5)


def test_reset_squelch_metrics_closes_gate_for_each_mode():
    audio = AudioOutput()
    for mode in ("AM", "USB", "WFM", "NFM"):
        audio.current_mode = mode
        audio.reset_squelch_metrics()
        buf = np.zeros((512, 2), np.float32)
        audio._callback(buf, 512, None, None)
        assert audio._sq_open is False, mode


def test_start_transient_does_not_open_gate_on_empty_frequency():
    """Real dongles deliver 0.2–0.7 s of settling IQ (AGC / old tuning) first.

    Modelled as a level that keeps changing (decaying to nothing over 0.4 s);
    the squelch must stay closed until the RF level is steady.
    """
    timeline = _run_chain(amp=lambda t: max(0.0, 0.3 * (1 - t / 0.4)), seconds=2.0)
    assert not any(open_ for _t, open_, _d in timeline)


def test_settle_is_bounded_on_a_constantly_changing_level():
    """Even if the RF level never settles, the squelch works after SETTLE_MAX_S."""
    import math
    timeline = _run_chain(
        amp=lambda t: 0.3 * (1.6 + math.sin(2 * math.pi * 3 * t)), seconds=2.5)
    assert all(o for t, o, _d in timeline if t > DSPPipeline.SETTLE_MAX_S + 0.2)


def test_retune_from_station_to_empty_frequency_closes_and_stays_closed():
    timeline = _run_chain(amp=lambda t: 0.5 if t < 1.5 else 0.0,
                          seconds=3.0, retune_at=1.5)
    before = [o for t, o, _d in timeline if 0.5 < t < 1.5]
    after = [o for t, o, _d in timeline if t > 1.55]
    assert before and all(before)
    assert after and not any(after)


def test_retune_onto_station_detected_within_scanner_dwell():
    """No settle on retune: the scanner checks _sq_detect after a 0.3 s dwell."""
    from core.scanner import DWELL_SECONDS
    timeline = _run_chain(amp=lambda t: 0.0 if t < 1.0 else 0.5,
                          seconds=1.6, retune_at=1.0)
    assert any(det for t, _o, det in timeline if 1.0 < t <= 1.0 + DWELL_SECONDS)


def test_late_gain_step_after_a_steady_patch_rearms_settle():
    """rtl_tcp: steady low level, then the AGC step lands ~0.7 s after start."""
    def amp(t):
        if t < 0.65:
            return 0.0                    # steady noise (settle may end here)
        if t < 0.95:
            # level step that keeps changing while the AGC acts (as measured:
            # −43 → −21 → −17 → −11 → −8 dBFS), decaying into plain noise
            return 0.6 * (1 - (t - 0.65) / 0.3)
        return 0.0                        # then empty frequency
    timeline = _run_chain(amp=amp, seconds=2.0)
    assert not any(open_ for _t, open_, _d in timeline)


def test_early_retune_onto_a_varying_station_is_detected_within_dwell():
    """A retune during the start-up window must not re-arm the settle.

    Settle ends on noise (~0.6 s), then the scanner retunes onto a strong
    station whose RF level keeps moving (fading); it must be detected within
    the scanner dwell, not held closed until SETTLE_MAX_S.
    """
    import math
    from core.scanner import DWELL_SECONDS

    def amp(t):
        if t < 0.6:
            return 0.0
        return 0.5 * (1.0 + 0.8 * math.sin(2 * math.pi * 4 * t))

    timeline = _run_chain(amp=amp, seconds=1.2, retune_at=0.6)
    assert any(det for t, _o, det in timeline if 0.6 < t <= 0.6 + DWELL_SECONDS)


def test_unmodulated_carrier_slightly_off_centre_keeps_gate_open():
    """A silent passage (carrier only, a few Hz off-centre) is still a signal."""
    timeline = _run_chain(amp=0.5, seconds=3.0, depth=0.0, carrier_hz=3.0)
    after_start = [o for t, o, _d in timeline if t > 0.5]
    assert after_start and all(after_start)


@pytest.mark.xfail(strict=True, reason=(
    "Known limitation: per-chunk DC removal (~27 ms mean) also removes an "
    "unmodulated carrier sitting within a few Hz of the tuned frequency "
    "(exactly centred, or weak). Needs offset tuning; see PR discussion."))
@pytest.mark.parametrize("amp,carrier_hz", [(0.5, 0.0), (0.01, 3.0)])
def test_unmodulated_carrier_at_centre_keeps_gate_open(amp, carrier_hz):
    timeline = _run_chain(amp=amp, seconds=2.0, depth=0.0, carrier_hz=carrier_hz)
    after_start = [o for t, o, _d in timeline if t > 0.5]
    assert after_start and all(after_start)
