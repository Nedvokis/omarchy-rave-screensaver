"""Rave screensaver for Omarchy: lasers, haze, strobes and a crowd waving penlights,
all driven by whatever is playing on the default audio output.

Frames are rendered with numpy and shown through the kitty graphics protocol
(shared memory transfer), so it only runs inside kitty.

Environment:
  RAVE_STROBE=0      disable strobe flashes
  RAVE_WIDTH=640     internal render width in pixels (kitty scales it to the window)
  RAVE_FPS=60        target frame rate
  RAVE_NO_EXIT=1     do not exit on focus loss (for testing in a normal window)
  RAVE_STATS=file    append frame timing statistics to this file
"""

import base64
import fcntl
import json
import math
import os
import select
import signal
import socket
import struct
import subprocess
import sys
import termios
import threading
import time
import tty

# Small matrices: a few BLAS threads are faster than one per core.
os.environ.setdefault("OPENBLAS_NUM_THREADS", "4")

import numpy as np  # noqa: E402

STROBE = os.environ.get("RAVE_STROBE", "1") != "0"
RENDER_W = int(os.environ.get("RAVE_WIDTH", "640")) // 4 * 4
FPS = float(os.environ.get("RAVE_FPS", "60"))
NO_EXIT = os.environ.get("RAVE_NO_EXIT") == "1"
STATS = os.environ.get("RAVE_STATS")
SCREENSAVER_CLASS = "org.omarchy.screensaver"

running = True
F32 = np.float32


# ---------------------------------------------------------------- audio

class Audio(threading.Thread):
    RATE = 44100
    N = 2048

    def __init__(self):
        super().__init__(daemon=True)
        self.buf = np.zeros(self.N, F32)
        self.lock = threading.Lock()
        self.proc = None

    def run(self):
        cmd = ["parec", "--device=@DEFAULT_MONITOR@", "--format=s16le",
               f"--rate={self.RATE}", "--channels=1", "--latency-msec=15", "--raw",
               "--client-name=rave-screensaver"]
        while running:
            try:
                self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                fd = self.proc.stdout.fileno()
                rest = b""
                while running:
                    data = os.read(fd, 4096)
                    if not data:
                        break
                    data = rest + data
                    usable = len(data) & ~1
                    rest = data[usable:]
                    s = np.frombuffer(data[:usable], "<i2").astype(F32) / 32768.0
                    with self.lock:
                        if len(s) >= self.N:
                            self.buf[:] = s[-self.N:]
                        else:
                            self.buf[:-len(s)] = self.buf[len(s):]
                            self.buf[-len(s):] = s
            except Exception:
                pass
            finally:
                self.stop_proc()
            # The default output changed or the stream died: reconnect.
            with self.lock:
                self.buf[:] = 0
            time.sleep(1.0)

    def stop_proc(self):
        if self.proc and self.proc.poll() is None:
            self.proc.kill()

    def samples(self):
        with self.lock:
            return self.buf.copy()


class Analyzer:
    """Normalized bass / mid / high levels, a spectrum, beats, tempo and a smooth beat phase."""

    SPECTRUM_BANDS = 48
    ENV_RATE = 60.0          # onset envelope is resampled to this rate for tempo search
    ENV_SECONDS = 6.0

    def __init__(self):
        self.window = np.hanning(Audio.N).astype(F32)
        freqs = np.fft.rfftfreq(Audio.N, 1.0 / Audio.RATE)
        self.bands = {
            "bass": (freqs >= 35) & (freqs < 160),
            "mid": (freqs >= 250) & (freqs < 2500),
            "high": (freqs >= 4000) & (freqs < 14000),
        }
        self.onset_mask = (freqs >= 30) & (freqs < 3000)
        self.kick_mask = (freqs >= 30) & (freqs < 220)
        edges = np.geomspace(40, 14000, self.SPECTRUM_BANDS + 1)
        self.spec_idx = np.clip(np.searchsorted(freqs, edges), 1, len(freqs) - 1)
        self.spectrum = np.zeros(self.SPECTRUM_BANDS, F32)
        self.spec_peak = np.full(self.SPECTRUM_BANDS, 0.05, F32)
        self.peak = {k: 1e-3 for k in self.bands}
        self.level = {k: 0.0 for k in self.bands}
        self.prev_log = None
        self.env_t = []
        self.env_v = []
        self.next_tempo = 0.0
        self.last_beat = -10.0
        self.beat_count = 0
        self.loudness = 0.0
        self.silent_since = time.monotonic()
        self.silent = True
        self.period = 0.5            # seconds per beat
        self.phase = 0.0             # grows by 1 per beat, integer on the beat
        self.rms_s = 0.0             # smoothed loudness
        self.track_level = 0.003     # loud level of the current track, forgotten slowly
        self.tempo_conf = 0.0
        self.locked = False          # True once a confident tempo was taken
        self.cand, self.cand_n = None, 0  # tempo waiting for confirmation
        self.rel = 0.0               # rms_s / track_level: drops when a track fades out

    MIN_CONF = 0.4
    LOCK_CONF = 0.5
    SWITCH_AFTER = 4            # estimates, 0.5 s apart
    SWITCH_FAR_AFTER = 16       # for jumps over 15% (often half or double tempo)

    def _tempo(self, now):
        """Beat period from the autocorrelation of the onset envelope over the last seconds."""
        t = np.array(self.env_t)
        if len(t) < 120 or t[-1] - t[0] < 3.0:
            return
        grid = np.arange(t[-1] - min(self.ENV_SECONDS, t[-1] - t[0]), t[-1], 1.0 / self.ENV_RATE)
        env = np.interp(grid, t, np.array(self.env_v))
        # Widen the sharp onset spikes so beat periods that fall between samples still match.
        env = np.convolve(env, np.array([1, 3, 4, 3, 1], float) / 12.0, mode="same")
        env = env - env.mean()
        if env.std() < 1e-6:
            return
        n = len(env)
        f = np.fft.rfft(env, 2 * n)
        ac = np.fft.irfft(f * np.conj(f))[:n]
        ac /= np.arange(n, 0, -1)                  # unbiased: fewer overlapping samples at long lags
        lags = np.arange(self.ENV_RATE * 60 / 200, self.ENV_RATE * 60 / 70, 0.25)
        bpm = 60.0 * self.ENV_RATE / lags
        idx = np.arange(n)
        # Prefer tempos around 140 bpm (dance music); a true beat period also lines up at 2 and 3 beats.
        prior = np.exp(-0.5 * (np.log2(bpm / 140.0) / 0.6) ** 2)
        score = (np.interp(lags, idx, ac) + 0.6 * np.interp(lags * 2, idx, ac)
                 + 0.4 * np.interp(lags * 3, idx, ac)) * prior
        i = int(np.argmax(score))
        period = lags[i] / self.ENV_RATE
        # Confidence: how strongly the envelope repeats at the chosen beat period.
        conf = float(np.interp(lags[i], idx, ac) / ac[0])
        self.tempo_conf = conf
        if conf < self.MIN_CONF:
            return                                 # weak beat (break, fade): keep the tempo we have
        if not self.locked:
            # First tempo of a track: only a clear beat that repeats over several estimates.
            if conf < self.LOCK_CONF:
                self.cand, self.cand_n = None, 0
                return
            if self.cand is not None and abs(period - self.cand) / self.cand < 0.04:
                self.cand_n += 1
            else:
                self.cand, self.cand_n = period, 1
            if self.cand_n >= self.SWITCH_AFTER:
                self.period, self.locked = period, True
                self.cand, self.cand_n = None, 0
            return
        rel = abs(period - self.period) / self.period
        for k in (0.5, 2.0):
            if abs(period / (self.period * k) - 1) < 0.04:
                return                             # half or double of the current tempo: same beat grid, keep it
        if rel > 0.06:
            # A different tempo must repeat over several estimates before we switch to it.
            if self.cand is not None and abs(period - self.cand) / self.cand < 0.04:
                self.cand_n += 1
            else:
                self.cand, self.cand_n = period, 1
            if self.cand_n < (self.SWITCH_FAR_AFTER if rel > 0.15 else self.SWITCH_AFTER):
                return
            self.period = period
            self.cand, self.cand_n = None, 0
            return
        self.cand, self.cand_n = None, 0
        self.period += (period - self.period) * 0.3

    def update(self, samples, now, dt):
        rms = float(np.sqrt(np.mean(samples * samples)))
        if rms > 0.003:
            self.silent_since = now
        self.silent = now - self.silent_since > 1.5
        if self.silent:
            self.locked = False      # next track starts from scratch

        spec = np.abs(np.fft.rfft(samples * self.window))
        for name, mask in self.bands.items():
            v = float(np.mean(spec[mask]))
            # Slow automatic gain so quiet and loud tracks both fill the range.
            self.peak[name] = max(v, self.peak[name] * 0.996, 0.05)
            norm = min(1.0, v / self.peak[name])
            self.level[name] = norm if norm > self.level[name] else self.level[name] * 0.85 + norm * 0.15

        bands = np.add.reduceat(spec, self.spec_idx[:-1])[: self.SPECTRUM_BANDS].astype(F32)
        bands /= np.maximum(np.diff(self.spec_idx), 1)
        self.spec_peak = np.maximum(bands, np.maximum(self.spec_peak * 0.997, 0.02))
        norm = np.minimum(bands / self.spec_peak, 1.0)
        self.spectrum = np.where(norm > self.spectrum, norm, self.spectrum * 0.85 + norm * 0.15)

        # Onset strength: spectral flux of the log spectrum.
        # Kick drums carry the beat, so the low band weighs most.
        log = np.log1p(spec * 10.0)
        if self.prev_log is None:
            flux = 0.0
        else:
            rise = np.maximum(log - self.prev_log, 0)
            flux = float(rise[self.kick_mask].sum() * 4.0 + rise[self.onset_mask].sum() * 0.3)
        self.prev_log = log
        self.env_t.append(now)
        self.env_v.append(flux)
        while self.env_t and now - self.env_t[0] > self.ENV_SECONDS:
            self.env_t.pop(0)
            self.env_v.pop(0)
        if now >= self.next_tempo and not self.silent:
            self.next_tempo = now + 0.5
            self._tempo(now)

        # Beat: onset well above the recent level, not sooner than about half a period.
        beat = False
        recent = np.array(self.env_v[-90:])
        if (not self.silent and len(recent) > 30 and flux > recent.mean() + 1.3 * recent.std()
                and now - self.last_beat > self.period * 0.55):
            beat = True
            self.last_beat = now
            self.beat_count += 1

        # Phase-locked loop: advance at the tempo, nudge towards the beat when one lands.
        self.phase += dt / (2.4 if self.silent else self.period)
        if beat:
            self.phase += (round(self.phase) - self.phase) * 0.35

        self.rms_s += (rms - self.rms_s) * min(1.0, dt * 3.0)
        self.track_level = max(self.rms_s, self.track_level * math.exp(-dt / 20.0), 0.003)
        self.rel = 0.0 if self.silent else min(1.0, self.rms_s / self.track_level)

        target = 0.0 if self.silent else min(1.0, rms * 6.0)
        self.loudness += (target - self.loudness) * 0.05
        return beat


# ---------------------------------------------------------------- terminal

def term_size():
    try:
        rows, cols, xpix, ypix = struct.unpack(
            "HHHH", fcntl.ioctl(sys.stdout.fileno(), termios.TIOCGWINSZ, b"\0" * 8))
    except OSError:
        rows, cols, xpix, ypix = 24, 80, 0, 0
    if not xpix or not ypix:
        xpix, ypix = cols * 10, rows * 20
    return rows, cols, xpix, ypix


def out(s):
    os.write(sys.stdout.fileno(), s.encode())


class KittyOutput:
    SLOTS = 64

    def __init__(self):
        self.n = 0
        self.prefix = f"rave-{os.getpid()}-"

    def show(self, rgb, cols, rows):
        h, w, _ = rgb.shape
        name = f"{self.prefix}{self.n % self.SLOTS}"
        self.n += 1
        with open(f"/dev/shm/{name}", "wb") as f:
            f.write(rgb.data)
        payload = base64.standard_b64encode(("/" + name).encode()).decode()
        out(f"\x1b[H\x1b_Ga=T,f=24,t=s,s={w},v={h},S={rgb.nbytes},i=1,p=1,c={cols},r={rows},C=1,q=2;{payload}\x1b\\")

    def cleanup(self):
        for i in range(self.SLOTS):
            try:
                os.unlink(f"/dev/shm/{self.prefix}{i}")
            except OSError:
                pass
        try:
            out("\x1b_Ga=d,d=A,q=2\x1b\\")
        except OSError:
            pass


# ---------------------------------------------------------------- helpers

def hsv(h, s=1.0, v=1.0):
    h = h % 1.0
    i = int(h * 6)
    f = h * 6 - i
    p, q, t = v * (1 - s), v * (1 - s * f), v * (1 - s * (1 - f))
    return np.array([(v, t, p), (q, v, p), (p, v, t), (p, q, v), (t, p, v), (v, p, q)][i % 6], F32)


def rgb(*c):
    return np.array(c, F32)


LASER_COLORS = [rgb(0.1, 1.0, 0.2), rgb(0.0, 0.85, 1.0), rgb(1.0, 0.1, 0.75), rgb(1.0, 0.15, 0.1),
                rgb(0.55, 0.2, 1.0), rgb(1.0, 0.85, 0.1)]
PENLIGHT_COLORS = [rgb(1.0, 0.1, 0.15), rgb(1.0, 0.45, 0.05), rgb(1.0, 0.9, 0.1), rgb(0.2, 1.0, 0.25),
                   rgb(0.1, 0.9, 1.0), rgb(0.15, 0.3, 1.0), rgb(0.65, 0.2, 1.0), rgb(1.0, 0.3, 0.75),
                   rgb(0.9, 0.95, 1.0)]


def bilinear_matrix(n_out, n_in):
    """Matrix that upsamples n_in samples (cell centered) to n_out samples."""
    pos = np.clip((np.arange(n_out) + 0.5) * n_in / n_out - 0.5, 0, n_in - 1)
    i0 = np.floor(pos).astype(int)
    i1 = np.minimum(i0 + 1, n_in - 1)
    f = pos - i0
    m = np.zeros((n_out, n_in), F32)
    m[np.arange(n_out), i0] += 1 - f
    m[np.arange(n_out), i1] += f
    return m


def gauss_matrix(n, sigma):
    i = np.arange(n)
    m = np.exp(-0.5 * ((i[:, None] - i[None, :]) / sigma) ** 2)
    return (m / m.sum(1, keepdims=True)).astype(F32)


def down4(a):
    r = a[:, 0::4] + a[:, 1::4] + a[:, 2::4] + a[:, 3::4]
    return (r[:, :, 0::4] + r[:, :, 1::4] + r[:, :, 2::4] + r[:, :, 3::4]) * (1.0 / 16)


def smooth_noise(h, w, cell, rng):
    gh, gw = h // cell + 3, w // cell + 3
    g = rng.random((gh, gw)).astype(F32)
    ys = np.linspace(0, gh - 2.001, h)
    xs = np.linspace(0, gw - 2.001, w)
    y0, x0 = ys.astype(int), xs.astype(int)
    fy, fx = (ys - y0)[:, None], (xs - x0)[None, :]
    fy, fx = fy * fy * (3 - 2 * fy), fx * fx * (3 - 2 * fx)
    a = g[y0][:, x0]
    b = g[y0][:, x0 + 1]
    c = g[y0 + 1][:, x0]
    d = g[y0 + 1][:, x0 + 1]
    return ((a * (1 - fx) + b * fx) * (1 - fy) + (c * (1 - fx) + d * fx) * fy).astype(F32)


# ---------------------------------------------------------------- scene

class Scene:
    BEAM_R = 7

    def __init__(self, w, h):
        h = h // 4 * 4
        self.w, self.h = w, h
        self.w4, self.h4 = w // 4, h // 4
        self.rng = rng = np.random.default_rng()

        # Low resolution grid (in full resolution pixel units) for the soft lighting layer.
        sx = (np.arange(self.w4, dtype=F32) + 0.5) * 4
        sy = (np.arange(self.h4, dtype=F32) + 0.5) * 4
        self.SX, self.SY = np.meshgrid(sx, sy)
        self.Uy, self.Ux_t = bilinear_matrix(h, self.h4), bilinear_matrix(w, self.w4).T.copy()
        self.Gy, self.Gx_t = gauss_matrix(self.h4, 1.3), gauss_matrix(self.w4, 1.3).T.copy()

        haze = (smooth_noise(self.h4, self.w4 * 2, 10, rng) * 0.65
                + smooth_noise(self.h4, self.w4 * 2, 4, rng) * 0.35)
        self.haze_small = 0.35 + 0.9 * haze
        depth = (1.0 - 0.45 * np.arange(h, dtype=F32) / h)
        hz_full = bilinear_matrix(h, self.h4) @ self.haze_small @ bilinear_matrix(w * 2, self.w4 * 2).T
        self.hz_flat = (hz_full * depth[:, None]).astype(F32).ravel()
        self.haze_off = 0.0

        r = np.sqrt(((self.SX - w * 0.5) / (w * 0.55)) ** 2 + ((self.SY - h * 1.05) / (h * 0.55)) ** 2)
        self.stage_glow = np.exp(-r * r * 1.6).astype(F32)
        vx, vy = (self.SX / w - 0.5) * 2, (self.SY / h - 0.5) * 2
        self.vignette = np.clip(1.15 - 0.4 * (vx * vx + vy * vy), 0.3, 1.0).astype(F32)

        self.beam_offs = np.arange(-self.BEAM_R, self.BEAM_R + 1, dtype=np.int32)[None, :]
        self.ceiling = [(w * f, -h * 0.02) for f in (0.07, 0.24, 0.41, 0.59, 0.76, 0.93)]

        self.pattern = 0
        self.laser_scheme = 0
        self.stick_scheme = 0
        self.unison_color = PENLIGHT_COLORS[0]
        self.split_colors = (PENLIGHT_COLORS[0], PENLIGHT_COLORS[4])
        self.hue = rng.random()
        self.flash = 0.0
        self.kick = 0.0

        self.crowd_top = int(h * 0.5) // 4 * 4
        self.hc = h - self.crowd_top
        self.Uyc = bilinear_matrix(self.hc, self.hc // 4)
        self.Gyc, self.Gxc_t = gauss_matrix(self.hc // 4, 1.8), gauss_matrix(self.w4, 1.8).T.copy()
        self.ar_x = np.arange(w, dtype=F32)
        self.ar_y = np.arange(h, dtype=F32)
        self.people = self._make_crowd()
        self._setup_centre()

    # -- crowd setup

    def _make_crowd(self):
        w, h, rng = self.w, self.h, self.rng
        people = []
        for row, (count, scale, base) in enumerate([(17, 0.72, 0.89), (12, 1.0, 1.0)]):
            xs = np.linspace(-0.03, 1.03, count) * w + rng.normal(0, w / count * 0.2, count)
            for x in xs:
                r = h * 0.032 * scale * rng.uniform(0.88, 1.12)
                p = {
                    "x": float(x), "r": float(r), "row": row,
                    "y0": float(h * base - r * rng.uniform(4.0, 5.0)),
                    "delay": float(rng.uniform(0.0, 0.12)),
                    "amp": float(r * rng.uniform(0.4, 0.8)),
                    "sway": float(rng.uniform(0.45, 0.7)),
                    "sticks": int(rng.choice([0, 0, 0, 0, 0, 1, 1, 1, 2, 2])),
                    "pump": bool(rng.random() < 0.45),
                    # Stops dancing when the track drops below this share of its loud level.
                    "keen": float(rng.uniform(0.15, 0.6)),
                    "react": float(rng.uniform(0.6, 2.5)),     # seconds to settle
                    "act": 0.0,
                    "right": bool(rng.random() < 0.6),
                    "color": PENLIGHT_COLORS[int(rng.integers(len(PENLIGHT_COLORS)))],
                }
                p["sprites"], p["top_off"], p["x0"] = self._body_sprites(p)
                people.append(p)
        return people

    def _body_sprites(self, p):
        """Anti-aliased head+shoulders+torso, pre-rendered at 8 vertical sub-pixel offsets."""
        r, hx = p["r"], p["x"]
        x0 = int(math.floor(hx - r * 2.3))
        x1 = int(math.ceil(hx + r * 2.3)) + 1
        top_off = int(math.ceil(r * 1.3)) + 1
        length = int(self.h - (p["y0"] - p["amp"] * 1.2) + top_off) + 2
        xs = (np.arange(x0, x1, dtype=F32) - hx)[None, :]
        sprites = []
        for k in range(8):
            ys = (np.arange(length, dtype=F32) - top_off - k / 8.0)[:, None]
            head = (np.sqrt((xs / r) ** 2 + (ys / (r * 1.12)) ** 2) - 1.0) * r
            neck = np.maximum(np.abs(xs) - r * 0.45, np.maximum(-ys, ys - r * 1.8))
            sh_c = r * 2.3
            shoulders = (np.sqrt((xs / (r * 1.75)) ** 2 + ((ys - sh_c) / (r * 0.75)) ** 2) - 1.0) * r * 0.75
            torso = np.maximum(np.abs(xs) - (r * 1.75 + np.maximum(ys - sh_c, 0) * 0.08), sh_c - ys)
            sd = np.minimum(np.minimum(head, neck), np.minimum(shoulders, torso))
            sprites.append(np.clip(0.5 - sd, 0, 1).astype(F32))
        return sprites, top_off, x0

    # -- events

    def on_beat(self, an):
        self.kick = 1.0
        self.hue = (self.hue + 0.05) % 1.0
        if STROBE and an.level["bass"] > 0.8 and an.loudness > 0.25 and an.beat_count % 4 == 0:
            self.flash = 0.45
        if an.beat_count % 16 == 0:
            self.pattern = (self.pattern + 1 + int(self.rng.integers(2))) % 6
            self.laser_scheme = int(self.rng.integers(4))
        if an.beat_count % 32 == 0:
            self.stick_scheme = int(self.rng.integers(4))
            self.split_colors = tuple(PENLIGHT_COLORS[i] for i in self.rng.choice(len(PENLIGHT_COLORS), 2, replace=False))
        if self.stick_scheme == 1 and an.beat_count % 8 == 0:
            self.unison_color = PENLIGHT_COLORS[int(self.rng.integers(len(PENLIGHT_COLORS)))]

    # -- lasers

    def _beam(self, ox, oy, ang, width):
        """Rows, columns and intensities of one beam, computed only in a strip around it."""
        dx, dy = math.sin(ang), math.cos(ang)
        if abs(dy) >= 0.45:      # mostly vertical: walk the rows
            t = (self.ar_y - oy) / dy
            ok = t > 0
            centre = ox + t[ok] * dx
            lane = np.nonzero(ok)[0].astype(np.int32)
            across = np.rint(centre).astype(np.int32)[:, None] + self.beam_offs
            d = (across - centre[:, None]) * (abs(dy) / width)
            rows = np.broadcast_to(lane[:, None], across.shape)
            cols = across
            inside = (cols >= 0) & (cols < self.w)
        else:                    # mostly horizontal: walk the columns
            t = (self.ar_x - ox) / dx
            ok = t > 0
            centre = oy + t[ok] * dy
            lane = np.nonzero(ok)[0].astype(np.int32)
            across = np.rint(centre).astype(np.int32)[:, None] + self.beam_offs
            d = (across - centre[:, None]) * (abs(dx) / width)
            rows = across
            cols = np.broadcast_to(lane[:, None], across.shape)
            inside = (rows >= 0) & (rows < self.h)
        d2 = d * d
        core = 1.0 / (1.0 + d2)
        val = core * core + 0.05 / (1.0 + d2 * 0.15)
        return rows[inside], cols[inside], val[inside]

    def _laser_color(self, k, j):
        s = self.laser_scheme
        if s == 0:
            return LASER_COLORS[(k + int(self.hue * 6)) % len(LASER_COLORS)]
        if s == 1:
            return LASER_COLORS[0] if (k + j) % 3 else LASER_COLORS[1]
        if s == 2:
            return LASER_COLORS[1] if k % 2 else LASER_COLORS[2]
        return hsv(self.hue + j * 0.12 + k * 0.03, 0.9, 1.0)

    def lasers(self, an, t):
        lv = (0.3 + 0.7 * max(an.level["mid"], an.level["high"] * 0.8)) * (0.3 + 0.7 * an.loudness)
        if an.silent:
            lv = 0.15
        lv *= 1.0 + 0.6 * self.kick
        w, h, pat = self.w, self.h, self.pattern
        width = 0.75 + 0.45 * self.kick
        beams = []
        n = 5
        for k, (ox, oy) in enumerate(self.ceiling):
            side = -1 if ox < w / 2 else 1
            for j in range(n):
                s = j - (n - 1) / 2
                if pat == 0:      # fans sweeping together
                    ang = 0.5 * math.sin(t * 0.8 + k * 0.5) + s * 0.13
                elif pat == 1:    # crossing over the middle
                    ang = -side * (0.35 + 0.22 * math.sin(t * 1.2 + j * 0.7)) + s * 0.07
                elif pat == 2:    # fan breathing with the mids
                    ang = s * (0.1 + 0.3 * an.level["mid"]) + 0.12 * math.sin(t * 1.7 + k)
                elif pat == 3:    # every beam scanning on its own
                    ang = 0.75 * math.sin(t * (0.6 + 0.25 * j) + k * 1.3)
                elif pat == 4:    # all beams meet in a wandering point
                    tx = w * (0.5 + 0.3 * math.sin(t * 0.5))
                    ty = h * (0.55 + 0.1 * math.sin(t * 0.9))
                    ang = math.atan2(tx - ox, ty - oy) + s * 0.035 * (1 + 2 * self.kick)
                else:             # curtain of near-parallel beams
                    ang = 0.3 * math.sin(t * 1.1) + s * 0.02 + (k - 2.5) * 0.03
                beams.append((ox, oy, ang, self._laser_color(k, j)))

        rows, cols, vals, colors = [], [], [], []
        for ox, oy, ang, color in beams:
            r_, c_, v_ = self._beam(ox, oy, ang, width)
            rows.append(r_)
            cols.append(c_)
            vals.append(v_)
            colors.append(np.broadcast_to(color, (len(v_), 3)))
        rows = np.concatenate(rows)
        cols = np.concatenate(cols)
        vals = np.concatenate(vals)
        colors = np.concatenate(colors)
        off = int(self.haze_off)
        vals = vals * np.take(self.hz_flat, rows * (self.w * 2) + (cols + off) % (self.w * 2)) * lv
        idx = rows * w + cols
        planes = np.empty((3, h, w), F32)
        for c in range(3):
            planes[c] = np.bincount(idx, weights=vals * colors[:, c], minlength=h * w).reshape(h, w)
        return planes

    # -- centre of the stage: a ring with the spectrum around it

    def _setup_centre(self):
        w, h = self.w, self.h
        self.c_x, self.c_y = w * 0.5, h * 0.34
        self.c_r0 = h * 0.1
        reach = self.c_r0 * 2.0
        self.c_box = (max(0, int(self.c_y - reach)), min(h, int(self.c_y + reach) + 1),
                      max(0, int(self.c_x - reach)), min(w, int(self.c_x + reach) + 1))
        y0, y1, x0, x1 = self.c_box
        yy, xx = np.meshgrid(np.arange(y0, y1, dtype=F32) - self.c_y, np.arange(x0, x1, dtype=F32) - self.c_x,
                             indexing="ij")
        self.c_rad = np.sqrt(xx * xx + yy * yy)
        self.c_ang = np.arctan2(yy, xx)
        self.c_bars = Analyzer.SPECTRUM_BANDS          # half the bands on each side, mirrored
        self.c_rot = 0.0

    def centre(self, planes, an, dt):
        y0, y1, x0, x1 = self.c_box
        bass = an.level["bass"] * an.loudness
        self.c_rot += dt * (0.15 + 0.6 * an.loudness)
        radius = self.c_r0 * (1.0 + 0.15 * bass + 0.12 * self.kick)
        rad = self.c_rad
        gain = 0.25 if an.silent else 0.5 + 1.0 * an.loudness

        ring = np.clip(1.4 - np.abs(rad - radius), 0, 1) * (1.2 + self.kick)
        inner = np.clip(1.0 - np.abs(rad - radius * 0.72), 0, 1) * 0.35

        # Bars: spectrum from the bottom up on both sides, slowly rotating.
        n = self.c_bars
        a = (self.c_ang + math.pi / 2 + self.c_rot) % (2 * math.pi)
        pos = a / (2 * math.pi) * n
        k = np.minimum(pos.astype(np.int32), n - 1)
        half = n // 2
        band = np.where(k < half, k, n - 1 - k)
        spec = an.spectrum.reshape(half, -1).max(axis=1)
        level = spec[band] if not an.silent else np.full_like(rad, 0.08)
        length = 2.0 + level * self.c_r0 * 0.95
        start = radius + 2.5
        along = np.minimum(rad - start, start + length - rad)
        # Each bar fills 55% of its slot; distance to the bar edge in pixels.
        across = (0.275 - np.abs(pos - k - 0.5)) * (2 * math.pi / n) * rad
        bars = np.clip(along + 0.5, 0, 1) * np.clip(across + 0.5, 0, 1)

        hue = (band / half * 0.5 + self.hue) % 1.0
        # Per-pixel colour from hue (cheap HSV with full saturation).
        h6 = hue * 6.0
        r_ = np.clip(np.abs(h6 - 3.0) - 1.0, 0, 1)
        g_ = np.clip(2.0 - np.abs(h6 - 2.0), 0, 1)
        b_ = np.clip(2.0 - np.abs(h6 - 4.0), 0, 1)
        ring_col = hsv(self.hue + 0.5, 0.35, 1.0)
        for c, bar_c in enumerate((r_, g_, b_)):
            planes[c, y0:y1, x0:x1] += (ring * ring_col[c] + inner * ring_col[c] + bars * bar_c * 1.3) * gain

    # -- soft light (low resolution)

    def soft_light(self, an, t):
        haze_pos = self.haze_off / 4
        o = int(haze_pos)
        f = haze_pos - o
        o %= self.w4
        hs = self.haze_small
        haze = hs[:, o:o + self.w4] * (1 - f) + hs[:, o + 1:o + 1 + self.w4] * f

        img = np.empty((3, self.h4, self.w4), F32)
        img[:] = hsv(self.hue + 0.75, 0.9, 0.03)[:, None, None]
        img += (haze * 0.04 * (0.3 + an.loudness))[None] * hsv(self.hue + 0.6, 0.8, 1.0)[:, None, None]
        glow = 0.1 + 0.55 * an.level["bass"] * an.loudness + 0.25 * self.kick
        if an.silent:
            glow = 0.08 + 0.04 * math.sin(t * 0.8)
        img += (self.stage_glow * glow * (0.6 + 0.4 * haze))[None] * hsv(self.hue, 0.85, 1.0)[:, None, None]

        g = (0.1 + 0.35 * an.level["mid"]) * (0.3 + 0.7 * an.loudness) * 0.5
        if an.silent:
            g = 0.05
        for k, (ox, phase) in enumerate([(self.w * 0.02, 0.0), (self.w * 0.98, 2.1), (self.w * 0.5, 4.2)]):
            ang = 0.6 * math.sin(t * 0.35 + phase) + (0.45 if k == 0 else -0.45 if k == 1 else 0.0)
            dx, dy = math.sin(ang), math.cos(ang)
            px, py = self.SX - ox, self.SY + self.h * 0.05
            along = px * dx + py * dy
            d = np.abs(px * dy - py * dx)
            spread = np.maximum(along, 0) * 0.22 + 2.0
            cone = np.exp(-(d / spread) ** 2 * 2.5) * (along > 0)
            img += (cone * g * haze)[None] * hsv(self.hue + 0.33 * k, 0.8, 1.0)[:, None, None]
        img *= self.vignette[None]
        return img

    def sparkles(self, planes, an):
        n = int(an.level["high"] * an.loudness * 90)
        if n <= 0:
            return
        ys = self.rng.integers(1, int(self.h * 0.6), n)
        xs = self.rng.integers(1, self.w - 1, n)
        b = self.rng.uniform(0.5, 1.4, n).astype(F32)
        for c in range(3):
            p = planes[c]
            p[ys, xs] += b
            p[ys, xs + 1] += b * 0.25
            p[ys, xs - 1] += b * 0.25
            p[ys + 1, xs] += b * 0.25
            p[ys - 1, xs] += b * 0.25

    # -- crowd

    def _capsule(self, ax, ay, bx, by, rad):
        """Anti-aliased coverage of a thick segment, returned with its bounding box."""
        x0 = max(0, int(min(ax, bx) - rad - 1))
        x1 = min(self.w, int(max(ax, bx) + rad + 2))
        y0 = max(self.crowd_top, int(min(ay, by) - rad - 1))
        y1 = min(self.h, int(max(ay, by) + rad + 2))
        if x1 <= x0 or y1 <= y0:
            return None
        xs = self.ar_x[None, x0:x1]
        ys = self.ar_y[y0:y1, None]
        vx, vy = bx - ax, by - ay
        ll = vx * vx + vy * vy + 1e-6
        tt = np.clip(((xs - ax) * vx + (ys - ay) * vy) / ll, 0, 1)
        dx = xs - ax - tt * vx
        dy = ys - ay - tt * vy
        cov = np.clip(rad + 0.5 - np.sqrt(dx * dx + dy * dy), 0, 1)
        top = self.crowd_top
        return slice(y0 - top, y1 - top), slice(x0, x1), cov

    def _stick_color(self, p):
        s = self.stick_scheme
        if s == 0:
            return p["color"]
        if s == 1:
            return self.unison_color
        if s == 2:
            return self.split_colors[0] if p["x"] < self.w / 2 else self.split_colors[1]
        return hsv(p["x"] / self.w * 0.8 + self.hue, 0.85, 1.0)

    def crowd(self, an, dt):
        top, hc, w = self.crowd_top, self.hc, self.w
        back = np.zeros((hc, w), F32)
        front = np.zeros((hc, w), F32)
        sticks = np.zeros((3, hc, w), F32)
        energy = an.level["bass"] * an.loudness
        dancing = not an.silent
        glow = 1.6 + 1.2 * an.level["mid"] * an.loudness

        for p in self.people:
            layer = back if p["row"] == 0 else front
            r = p["r"]
            ph = an.phase - p["delay"]
            target = 1.0 if dancing and an.rel > p["keen"] else 0.0
            p["act"] += (target - p["act"]) * min(1.0, dt / p["react"])
            act = p["act"]
            y_off = p["amp"] * energy * act * abs(math.sin(math.pi * ph))
            hy = p["y0"] - y_off

            # Body sprite with sub-pixel vertical position.
            iy = math.floor(hy)
            k = int((hy - iy) * 8 + 0.5)
            if k == 8:
                iy, k = iy + 1, 0
            spr = p["sprites"][k]
            ry0 = iy - p["top_off"] - top
            sy0 = max(0, -ry0)
            ry0c = max(0, ry0)
            ry1 = min(hc, ry0 + spr.shape[0])
            x0 = p["x0"]
            sx0 = max(0, -x0)
            x0c = max(0, x0)
            x1 = min(w, x0 + spr.shape[1])
            if ry1 > ry0c and x1 > x0c:
                dst = layer[ry0c:ry1, x0c:x1]
                np.maximum(dst, spr[sy0:sy0 + ry1 - ry0c, sx0:sx0 + x1 - x0c], out=dst)

            n = p["sticks"]
            if not n:
                if p["pump"] and act > 0.05:
                    # Fist pumping: the arm shoots up on every beat.
                    up = abs(math.cos(math.pi * ph)) ** 3 * (0.4 + 0.6 * energy)
                    up = up * act - (1 - act) * 0.6        # arm drops when they stop
                    side = 1 if p["right"] else -1
                    shx, shy = p["x"] + side * r * 1.3, hy + r * 2.2
                    reach = r * (1.2 + 1.8 * up)
                    beta = side * (0.35 - 0.2 * up)
                    hx2 = shx + reach * math.sin(beta)
                    hy2 = shy - reach * math.cos(beta)
                    for seg in (self._capsule(shx, shy, hx2, hy2, r * 0.4),
                                self._capsule(hx2, hy2, hx2, hy2 - r * 0.2, r * 0.55)):
                        if seg:
                            ys, xs, cov = seg
                            dst = layer[ys, xs]
                            np.maximum(dst, cov, out=dst)
                continue
            # Standing still: penlight held lower, in front of the chest, not waving.
            sway = p["sway"] * math.cos(math.pi * ph) * act
            lift = 0.45 + 0.55 * act
            color = self._stick_color(p) * glow
            sides = (-1, 1) if n == 2 else ((1,) if p["right"] else (-1,))
            for side in sides:
                shx, shy = p["x"] + side * r * 1.3, hy + r * 2.2
                beta = side * (0.25 if n == 2 else 0.1) + sway * 0.75
                hx2 = shx + r * 2.6 * lift * math.sin(beta)
                hy2 = shy - r * 2.6 * lift * math.cos(beta)
                arm = self._capsule(shx, shy, hx2, hy2, r * 0.4)
                if arm:
                    ys, xs, cov = arm
                    dst = layer[ys, xs]
                    np.maximum(dst, cov, out=dst)
                gamma = beta * 0.5 + sway * 0.5
                ex = hx2 + r * 2.7 * math.sin(gamma)
                ey = hy2 - r * 2.7 * math.cos(gamma)
                st = self._capsule(hx2, hy2, ex, ey, r * 0.27)
                if st:
                    ys, xs, cov = st
                    sticks[:, ys, xs] += cov[None] * color[:, None, None]
        return back, front, sticks

    # -- frame

    def render(self, an, t, dt):
        self.haze_off += dt * (4 + 25 * an.level["bass"] * an.loudness)
        self.kick *= math.exp(-dt * 7)
        self.flash *= math.exp(-dt * 12)

        small = self.soft_light(an, t)
        if self.flash > 0.01:
            small += self.flash
        back, front, sticks = self.crowd(an, dt)
        stick_glow = self.Uyc @ (self.Gyc @ down4(sticks) @ self.Gxc_t) @ self.Ux_t
        lasers = self.lasers(an, t)
        self.sparkles(lasers, an)
        self.centre(lasers, an, dt)

        # Soft light and the glow around lasers are both low resolution: blur, then one upsample.
        small += (self.Gy @ down4(lasers) @ self.Gx_t) * 1.8
        img = self.Uy @ small @ self.Ux_t
        img += lasers
        region = img[:, self.crowd_top:]
        mask = np.maximum(back, front)
        region *= 1.0 - mask
        region += (back * (1.0 - front))[None] * hsv(self.hue, 0.5, 0.05)[:, None, None]
        edge = np.clip(mask - np.roll(mask, 2, axis=0), 0, 1)
        edge[:2] = 0
        rim = hsv(self.hue + 0.5, 0.6, 1.0) * (0.15 + 0.5 * an.level["bass"] * an.loudness + self.flash)
        region += edge[None] * rim[:, None, None]
        region += sticks
        stick_glow *= 2.5
        region += stick_glow

        img = 1.0 - np.exp(-1.25 * img)        # soft tone mapping, keeps colors saturated
        img *= 255.0
        return img.transpose(1, 2, 0).astype(np.uint8, order="C")


# ---------------------------------------------------------------- main loop

def active_class():
    try:
        r = subprocess.run(["hyprctl", "activewindow", "-j"], capture_output=True, text=True, timeout=2)
        return json.loads(r.stdout or "{}").get("class")
    except Exception:
        return SCREENSAVER_CLASS


def focus_watcher(stop):
    """Exit when another window takes focus. Listens to Hyprland events instead of polling."""
    start = time.monotonic()
    sock_path = os.path.join(os.environ.get("XDG_RUNTIME_DIR", ""), "hypr",
                             os.environ.get("HYPRLAND_INSTANCE_SIGNATURE", ""), ".socket2.sock")
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.connect(sock_path)
        sock.settimeout(0.5)
    except OSError:
        sock = None

    checked = False
    buf = b""
    while running and not stop["lost_focus"]:
        # The launcher moves focus around while it starts; judge only after it settles.
        if not checked and time.monotonic() - start > 1.5:
            checked = True
            if active_class() != SCREENSAVER_CLASS:
                stop["lost_focus"] = True
        if sock is None:
            time.sleep(1.0)
            if checked and active_class() != SCREENSAVER_CLASS:
                stop["lost_focus"] = True
            continue
        try:
            data = sock.recv(4096)
        except socket.timeout:
            continue
        except OSError:
            sock = None
            continue
        if not data:
            sock = None
            continue
        buf += data
        *lines, buf = buf.split(b"\n")
        for line in lines:
            if line.startswith(b"activewindow>>") and time.monotonic() - start > 1.5:
                cls = line[len(b"activewindow>>"):].split(b",", 1)[0].decode(errors="replace")
                if cls != SCREENSAVER_CLASS:
                    stop["lost_focus"] = True


class IdleHold:
    """Keeps the system from locking while music plays: switches Omarchy idle off (stay awake)
    and back on once the music has been silent for a while. Leaves it alone if the user
    already had stay awake on."""
    MARK = os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "rave-idle-held")
    QUIET_AFTER = 10.0

    def __init__(self):
        self.held = False
        self.music_since = None
        self.quiet_since = None
        self.next_check = 0.0
        try:
            st = json.loads(subprocess.run(["omarchy-shell", "idle", "status"], capture_output=True,
                                           text=True, timeout=3).stdout)
            self.usable = bool(st.get("enabled"))
        except Exception:
            self.usable = False

    def _call(self, what):
        subprocess.Popen(["omarchy-shell", "-q", "idle", what],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def update(self, an, now):
        if not self.usable or now < self.next_check:
            return
        self.next_check = now + 0.5
        if not an.silent:
            self.quiet_since = None
            if self.music_since is None: self.music_since = now
            if not self.held and now - self.music_since > 2.0:
                self.held = True
                open(self.MARK, "w").close()
                self._call("disable")
        else:
            self.music_since = None
            if self.quiet_since is None: self.quiet_since = now
            if self.held and now - self.quiet_since > self.QUIET_AFTER:
                self.release()

    def release(self):
        if self.held:
            self.held = False
            self._call("enable")
            try:
                os.remove(self.MARK)
            except OSError:
                pass


def main():
    global running
    fd = sys.stdin.fileno()
    old_attrs = None
    try:
        old_attrs = termios.tcgetattr(fd)
        tty.setcbreak(fd)
    except termios.error:
        pass

    out("\x1b[?25l\x1b[2J")
    kitty = KittyOutput()
    audio = Audio()
    audio.start()
    an = Analyzer()
    hold = IdleHold()

    stop = {"lost_focus": False, "signal": False}

    def on_signal(*_):
        stop["signal"] = True

    for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT):
        signal.signal(s, on_signal)
    resized = {"flag": True}
    signal.signal(signal.SIGWINCH, lambda *_: resized.update(flag=True))

    if not NO_EXIT:
        threading.Thread(target=focus_watcher, args=(stop,), daemon=True).start()

    scene = None
    stats = []
    rows = cols = 0
    start = last = deadline = time.monotonic()
    frame_time = 1.0 / FPS
    try:
        while not stop["signal"] and not stop["lost_focus"]:
            if select.select([fd], [], [], 0)[0]:
                os.read(fd, 1024)
                break
            if resized["flag"]:
                resized["flag"] = False
                rows, cols, xpix, ypix = term_size()
                scene = Scene(RENDER_W, max(120, int(RENDER_W * ypix / xpix)))
                out("\x1b[2J")

            now = time.monotonic()
            dt, last = min(now - last, 0.1), now
            t = now - start
            if an.update(audio.samples(), now, dt):
                scene.on_beat(an)
            hold.update(an, now)
            frame = scene.render(an, t, dt)
            r1 = time.monotonic()
            kitty.show(frame, cols, rows)
            if STATS:
                stats.append((dt, r1 - now, time.monotonic() - r1))
                if len(stats) >= 120:
                    a = np.array(stats)
                    with open(STATS, "a") as f:
                        f.write(f"fps={1 / a[:, 0].mean():.1f} dt_max={a[:, 0].max() * 1000:.0f}ms "
                                f"render={a[:, 1].mean() * 1000:.1f}ms max={a[:, 1].max() * 1000:.1f}ms "
                                f"send={a[:, 2].mean() * 1000:.1f}ms bpm={60 / an.period:.0f}\n")
                    stats.clear()

            # Fixed schedule: frames go out at even intervals; if one runs late, catch up without bursts.
            deadline += frame_time
            spare = deadline - time.monotonic()
            if spare > 0:
                time.sleep(spare)
            elif spare < -frame_time:
                deadline = time.monotonic()
    finally:
        running = False
        hold.release()
        audio.stop_proc()
        kitty.cleanup()
        try:
            out("\x1b[?25h")
        except OSError:
            pass
        if old_attrs:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_attrs)


if __name__ == "__main__":
    main()
