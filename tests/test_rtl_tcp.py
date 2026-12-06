"""rtl_tcp backend against a fake server on localhost (Phases 2 and 3)."""

from __future__ import annotations

import socket
import struct
import threading
import time

import numpy as np
import pytest

from config.settings import Settings
from core.audio import AudioOutput
from core.dsp.noise_blanker import NoiseBlanker
from core.dsp.pipeline import PipelineCallbacks
from core.sdr_backends import RtlTcpBackend
from ui.radio_controller import RadioController

FS = 2_400_000
OP_FREQ, OP_RATE, OP_GAIN_MODE, OP_GAIN = 0x01, 0x02, 0x03, 0x04
OP_RTL_AGC, OP_XTAL, OP_BIAS = 0x08, 0x0B, 0x0E


class FakeRtlTcpServer:
    """Minimal rtl_tcp: RTL0 handshake, command log, paced uint8 IQ stream."""

    def __init__(self, realtime: bool = True) -> None:
        self.cmds: list[tuple[int, int]] = []
        self._realtime = realtime
        self._lsock = socket.socket()
        self._lsock.bind(("127.0.0.1", 0))
        self._lsock.listen(1)
        self.port = self._lsock.getsockname()[1]
        self._stop = threading.Event()
        rng = np.random.default_rng(0)
        n = 16_384
        t = np.arange(n) / FS
        sig = 0.5 * (1 + 0.6 * np.sin(2 * np.pi * 1000 * t)) \
            + 0.02 * (rng.standard_normal(n) + 1j * rng.standard_normal(n))
        iq = np.empty(2 * n, np.uint8)
        iq[0::2] = np.clip(sig.real * 127.5 + 127.5, 0, 255)
        iq[1::2] = np.clip(sig.imag * 127.5 + 127.5, 0, 255)
        self._block, self._block_n = iq.tobytes(), n
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        try:
            conn, _ = self._lsock.accept()
        except OSError:
            return
        conn.sendall(b"RTL0" + struct.pack(">II", 5, 29))
        threading.Thread(target=self._read_cmds, args=(conn,), daemon=True).start()
        t0, sent = time.monotonic(), 0
        while not self._stop.is_set():
            if self._realtime:
                delay = t0 + sent / FS - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
            try:
                conn.sendall(self._block)
            except OSError:
                return
            sent += self._block_n
        conn.close()

    def _read_cmds(self, conn) -> None:
        buf = b""
        while True:
            try:
                data = conn.recv(64)
            except OSError:
                return
            if not data:
                return
            buf += data
            while len(buf) >= 5:
                self.cmds.append(struct.unpack(">BI", buf[:5]))
                buf = buf[5:]

    def ops(self, op: int) -> list[int]:
        return [p for o, p in self.cmds if o == op]

    def close(self) -> None:
        self._stop.set()
        self._lsock.close()


class NullAudio(AudioOutput):
    """AudioOutput without a sound card: counts written samples."""

    def __init__(self) -> None:
        super().__init__()
        self.samples_written = 0

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def write(self, audio: np.ndarray) -> None:
        self.samples_written += len(audio)


@pytest.fixture
def server():
    srv = FakeRtlTcpServer()
    yield srv
    srv.close()


def _settings(port: int, **kw) -> Settings:
    s = Settings()
    s.rtl_tcp_servers = [{"name": "fake", "host": "127.0.0.1", "port": port}]
    s.rtl_tcp_active = 0
    s.mode = "AM"
    s.frequency = 1_118_700
    s.agc_mode = True
    s.bias_tee = True
    s.tuner_bandwidth = 200_000
    for k, v in kw.items():
        setattr(s, k, v)
    return s


def _wait(pred, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


# ---------------------------------------------------------------------------

def test_handshake_parsed(server):
    be = RtlTcpBackend("127.0.0.1", server.port)
    assert be.open(0, {})
    assert (be._tuner_type, be._gain_count) == (5, 29)
    be.close()


def test_start_sends_only_the_real_configuration(server):
    s = _settings(server.port)
    errors = []
    radio = RadioController(s, NullAudio(), NoiseBlanker())
    radio.set_error_callback(errors.append)
    assert radio.start(PipelineCallbacks())
    radio.set_mode("USB")                      # used to send 0x0B again
    assert _wait(lambda: len(server.ops(OP_BIAS)) >= 2)
    time.sleep(0.2)
    radio.stop()

    freqs = server.ops(OP_FREQ)
    assert freqs[0] == s.frequency              # no 98.1 MHz default first
    assert set(freqs) == {s.frequency}
    assert server.ops(OP_XTAL) == []            # never "set RTL crystal"
    assert set(server.ops(OP_BIAS)) == {1}      # never switched off and on
    assert set(server.ops(OP_RTL_AGC)) == {1}   # AGC on → RTL AGC on (as local)
    assert set(server.ops(OP_GAIN_MODE)) == {0} # … and tuner auto gain
    assert errors == []


def test_manual_gain_is_sent_in_tenths_of_db(server):
    s = _settings(server.port, agc_mode=False, gain=19.7)
    radio = RadioController(s, NullAudio(), NoiseBlanker())
    assert radio.start(PipelineCallbacks())
    assert _wait(lambda: server.ops(OP_GAIN))
    radio.stop()
    assert set(server.ops(OP_RTL_AGC)) == {0}
    assert set(server.ops(OP_GAIN_MODE)) == {1}
    assert set(server.ops(OP_GAIN)) == {197}


def test_upconverter_offset_applied_to_first_tune(server):
    s = _settings(server.port, upconverter_offset=125_000_000)
    radio = RadioController(s, NullAudio(), NoiseBlanker())
    assert radio.start(PipelineCallbacks())
    assert _wait(lambda: server.ops(OP_FREQ))
    radio.stop()
    assert server.ops(OP_FREQ)[0] == 126_118_700


def test_streams_continuously_in_real_time(server):
    s = _settings(server.port)
    audio = NullAudio()
    errors = []
    radio = RadioController(s, audio, NoiseBlanker())
    radio.set_error_callback(errors.append)
    assert radio.start(PipelineCallbacks())
    time.sleep(0.5)
    before = audio.samples_written
    time.sleep(2.0)
    produced_s = (audio.samples_written - before) / 48_000
    alive = radio.sdr._thread.is_alive()
    radio.stop()
    assert errors == []
    assert alive
    assert produced_s == pytest.approx(2.0, abs=0.35)


def test_dsp_exception_does_not_stop_the_stream(server):
    be = RtlTcpBackend("127.0.0.1", server.port)
    assert be.open(0, {})
    calls = {"n": 0}
    errors = []
    stop = threading.Event()

    def on_samples(_iq):
        calls["n"] += 1
        if calls["n"] <= 3:
            raise RuntimeError("simulated DSP bug")
        if calls["n"] >= 10:
            stop.set()

    t = threading.Thread(
        target=be.stream_loop,
        args=(16_384, lambda: not stop.is_set(), on_samples, errors.append),
        daemon=True,
    )
    t.start()
    t.join(timeout=5.0)
    be.close()
    assert calls["n"] >= 10
    assert errors == []


def test_connection_refused_gives_a_specific_message():
    lsock = socket.socket()
    lsock.bind(("127.0.0.1", 0))
    port = lsock.getsockname()[1]
    lsock.close()                                   # nothing listening now
    s = _settings(port)
    radio = RadioController(s, NullAudio(), NoiseBlanker())
    assert radio.start(PipelineCallbacks()) is False
    assert "refused" in radio.last_open_error
    assert f"127.0.0.1:{port}" in radio.last_open_error


def test_timeout_message_explains_server_not_responding():
    be = RtlTcpBackend("192.0.2.1", 1234)
    msg = be._describe_connect_error(socket.timeout("timed out"))
    assert "not responding" in msg and "192.0.2.1:1234" in msg


def test_tuner_bandwidth_is_a_no_op_returning_auto(server):
    be = RtlTcpBackend("127.0.0.1", server.port)
    assert be.open(0, {"tuner_bandwidth": 300_000})
    assert be.set_tuner_bandwidth(300_000) == 0
    time.sleep(0.1)
    be.close()
    assert server.ops(OP_XTAL) == []
