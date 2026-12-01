"""Master/export analysis for a finished bounce (WAV or MP3): the numbers that decide
how it will sound once it leaves FL.

- Loudness per ITU-R BS.1770-4 / EBU R128: integrated (gated), momentary max (400 ms),
  short-term max (3 s), loudness range (LRA, EBU Tech 3342).
- True peak (4x oversampled, dBTP) and sample peak, PLR (true peak - integrated).
- Clipping runs, DC offset, leading/trailing silence.
- Stereo: L/R correlation, correlation below 120 Hz (is the low end mono?), side/mid
  width, loudness lost when folded to mono.
- Tonal balance: energy per band and the spectral tilt (dB/octave, 1/3-octave bands).
- Streaming preview: how much each platform would turn it down (or could turn it up).

numpy only (ffmpeg decodes MP3/other formats). Everything is computed in chunks so a
long 32-bit float WAV doesn't need gigabytes of RAM.

    audio.master {path}            full report for one file
    audio.master {path, ref_path}  same, plus the difference against a reference track
"""
import json
import os
import struct
import subprocess

VERSION = "1.1"

# Streaming loudness targets (LUFS). Platforms change these: check their docs before relying
# on them. "up": whether the platform may raise a quiet master (Spotify only as far as the
# true peak allows -1 dBTP). Override in watch.json -> "platforms".
PLATFORMS = {
    "Spotify": {"target": -14.0, "up": True},
    "Apple Music": {"target": -16.0, "up": True},
    "YouTube": {"target": -14.0, "up": False},
    "Tidal": {"target": -14.0, "up": False},
    "Amazon Music": {"target": -14.0, "up": False},
    "SoundCloud": {"target": None, "up": False},
}

BANDS = [("sub", 20, 60), ("bass", 60, 250), ("low_mid", 250, 500), ("mid", 500, 2000),
         ("high_mid", 2000, 6000), ("air", 6000, 20000)]

# Warning thresholds (override in watch.json -> "thresholds")
THRESHOLDS = {
    "true_peak_max": -1.0,      # dBTP: above this, lossy encodes (MP3/AAC/Opus) can clip
    "low_end_corr_min": 0.6,    # correlation below 120 Hz: lower = wide/phasey low end
    "mono_loss_max": 3.0,       # LU lost folding to mono
    "dc_max_db": -50.0,         # DC offset level (dBFS)
    "plr_min": 6.0,             # PLR below this = very squashed (info, not an error)
    "head_silence_max": 0.5,    # s of silence before the music starts
}


class MasterError(Exception):
    pass


def _np():
    try:
        import numpy as np
    except ImportError:
        raise MasterError("numpy is not installed: py -m pip install numpy")
    return np


# ---------------------------------------------------------------- reading audio

_GUID_TAIL = b"\x00\x00\x00\x00\x10\x00\x80\x00\x00\xaa\x00\x38\x9b\x71"


def _wav_info(f):
    """Parse RIFF/WAVE headers; return (fmt_code, channels, rate, bits, data_offset, data_len)."""
    head = f.read(12)
    if len(head) < 12 or head[:4] not in (b"RIFF", b"RF64") or head[8:12] != b"WAVE":
        raise MasterError("not a WAV file")
    fmt = None
    big = None
    while True:
        ch = f.read(8)
        if len(ch) < 8:
            raise MasterError("WAV has no data chunk")
        cid, size = ch[:4], struct.unpack("<I", ch[4:])[0]
        if cid == b"ds64":
            body = f.read(size)
            big = struct.unpack("<Q", body[8:16])[0]
            continue
        if cid == b"fmt ":
            body = f.read(size + (size & 1))
            code, chans, rate, _, _, bits = struct.unpack("<HHIIHH", body[:16])
            if code == 0xFFFE and len(body) >= 40:
                code = struct.unpack("<H", body[24:26])[0]
            fmt = (code, chans, rate, bits)
            continue
        if cid == b"data":
            if fmt is None:
                raise MasterError("WAV data before fmt chunk")
            if size == 0xFFFFFFFF:
                size = big if big is not None else -1  # streamed (ffmpeg pipe) / RF64
            return fmt + (f.tell(), size)
        f.seek(size + (size & 1), 1)


def _decode(np, raw, code, bits):
    if code == 3 and bits == 32:
        return np.frombuffer(raw, "<f4").astype(np.float64)
    if code == 3 and bits == 64:
        return np.frombuffer(raw, "<f8").copy()
    if code != 1:
        raise MasterError("unsupported WAV format code %d" % code)
    if bits == 16:
        return np.frombuffer(raw, "<i2") / 32768.0
    if bits == 24:
        b = np.frombuffer(raw, np.uint8).reshape(-1, 3).astype(np.int32)
        v = b[:, 0] | (b[:, 1] << 8) | (b[:, 2] << 16)
        v = np.where(v >= 1 << 23, v - (1 << 24), v)
        return v / 8388608.0
    if bits == 32:
        return np.frombuffer(raw, "<i4") / 2147483648.0
    if bits == 8:
        return (np.frombuffer(raw, np.uint8).astype(np.float64) - 128.0) / 128.0
    raise MasterError("unsupported WAV bit depth %d" % bits)


def _read_wav_stream(np, f):
    code, chans, rate, bits, off, size = _wav_info(f)
    raw = f.read() if size < 0 else f.read(size)
    width = bits // 8
    raw = raw[:len(raw) - len(raw) % (width * chans)]
    x = _decode(np, raw, code, bits).reshape(-1, chans)
    fmt = ("float" if code == 3 else "pcm") + str(bits)
    return x, rate, fmt


def _ffmpeg():
    for c in ("ffmpeg", r"C:\ffmpeg\bin\ffmpeg.exe"):
        try:
            subprocess.run([c, "-version"], capture_output=True, check=True)
            return c
        except (OSError, subprocess.CalledProcessError):
            continue
    raise MasterError("ffmpeg not found (needed for non-WAV files)")


def read_audio(path):
    """-> (samples float64 [n, channels], sample_rate, format_label)"""
    np = _np()
    if path.lower().endswith((".wav", ".wave")):
        try:
            with open(path, "rb") as f:
                return _read_wav_stream(np, f)
        except MasterError as exc:
            if "unsupported" not in str(exc):
                raise
    p = subprocess.run([_ffmpeg(), "-v", "error", "-i", path, "-vn", "-f", "wav", "-c:a", "pcm_f32le", "-"],
                       capture_output=True)
    if p.returncode != 0 or len(p.stdout) < 64:
        raise MasterError("ffmpeg could not decode %s: %s" % (os.path.basename(path),
                                                               p.stderr.decode("utf-8", "replace")[-300:]))
    import io
    x, rate, _ = _read_wav_stream(np, io.BytesIO(p.stdout))
    return x, rate, os.path.splitext(path)[1].lstrip(".").lower() or "audio"


# ---------------------------------------------------------------- filters (chunked FIR)

def _fir(np, x, h, block=1 << 17):
    """Linear convolution of x with h, same length as x (overlap-add, low memory)."""
    m = len(h)
    n = 1
    while n < block + m - 1:
        n <<= 1
    H = np.fft.rfft(h, n)
    out = np.zeros(len(x) + m - 1)
    for i in range(0, len(x), block):
        seg = x[i:i + block]
        y = np.fft.irfft(np.fft.rfft(seg, n) * H, n)[:len(seg) + m - 1]
        out[i:i + len(y)] += y
    return out[:len(x)]


def k_weight_coeffs(rate):
    """The two BS.1770 K-weighting biquads for any sample rate: [(b, a), (b, a)]."""
    import math
    f0, G, Q = 1681.974450955533, 3.999843853973347, 0.7071752369554196
    K = math.tan(math.pi * f0 / rate)
    Vh = 10 ** (G / 20.0)
    Vb = Vh ** 0.4996667741545416
    a0 = 1.0 + K / Q + K * K
    shelf = ([(Vh + Vb * K / Q + K * K) / a0, 2.0 * (K * K - Vh) / a0, (Vh - Vb * K / Q + K * K) / a0],
             [1.0, 2.0 * (K * K - 1.0) / a0, (1.0 - K / Q + K * K) / a0])
    f0, Q = 38.13547087602444, 0.5003270373238773
    K = math.tan(math.pi * f0 / rate)
    a0 = 1.0 + K / Q + K * K
    hp = ([1.0, -2.0, 1.0], [1.0, 2.0 * (K * K - 1.0) / a0, (1.0 - K / Q + K * K) / a0])
    return [shelf, hp]


def _impulse(np, stages, n):
    """Impulse response of cascaded biquads, n samples (they decay far below 1e-12 by then)."""
    x = np.zeros(n)
    x[0] = 1.0
    for b, a in stages:
        y = [0.0] * n
        x1 = x2 = y1 = y2 = 0.0
        xs = x.tolist()
        b0, b1, b2 = b
        a1, a2 = a[1], a[2]
        for i in range(n):
            xi = xs[i]
            yi = b0 * xi + b1 * x1 + b2 * x2 - a1 * y1 - a2 * y2
            x2, x1, y2, y1 = x1, xi, y1, yi
            y[i] = yi
        x = np.array(y)
    return x


def _lowpass_fir(np, rate, fc, taps=8191):
    t = np.arange(taps) - (taps - 1) / 2.0
    h = 2 * fc / rate * np.sinc(2 * fc / rate * t) * np.blackman(taps)
    return h / h.sum()


def _oversample_peak(np, x, factor=4, half_taps=48):
    """Max |x| after factor-x band-limited interpolation (true peak)."""
    n = 2 * half_taps * factor
    t = (np.arange(n) - (n - 1) / 2.0) / factor
    h = np.sinc(t) * np.kaiser(n, 9.0)
    best = float(np.max(np.abs(x))) if len(x) else 0.0
    for p in range(factor):
        hp = h[p::factor]
        hp = hp / hp.sum()
        y = _fir(np, x, hp)
        best = max(best, float(np.max(np.abs(y))))
    return best


# ---------------------------------------------------------------- measurements

def _db(np, v, floor=-200.0):
    return float(max(floor, 20 * np.log10(v))) if v > 0 else floor


def _lu(np, e):
    return -0.691 + 10 * np.log10(np.maximum(e, 1e-20))


def loudness(np, x, rate):
    """BS.1770-4 integrated / momentary-max / short-term-max loudness and EBU LRA.
    Returns dict, plus per-100 ms segment energies (for the loudest-section time)."""
    stages = k_weight_coeffs(rate)
    h = _impulse(np, stages, int(rate * 0.75))
    seg = int(round(rate * 0.1))
    nseg = x.shape[0] // seg
    if nseg < 4:
        return {"integrated": None, "momentary_max": None, "short_term_max": None, "lra": None}, None
    e = np.zeros(nseg)
    for c in range(x.shape[1]):
        y = _fir(np, x[:, c], h)[:nseg * seg]
        e += (y.reshape(nseg, seg) ** 2).mean(axis=1)
    cs = np.concatenate([[0.0], np.cumsum(e)])

    def blocks(k):
        return (cs[k:] - cs[:-k]) / k if nseg >= k else np.array([])
    m = blocks(4)          # 400 ms, 75 % overlap
    st = blocks(30)        # 3 s, 10 Hz
    lm = _lu(np, m)
    gated = m[lm > -70.0]
    integ = None
    if len(gated):
        rel = _lu(np, gated.mean()) - 10.0
        g2 = m[(lm > -70.0) & (lm > rel)]
        if len(g2):
            integ = float(_lu(np, g2.mean()))
    lra = None
    if len(st):
        ls = _lu(np, st)
        s1 = st[ls > -70.0]
        if len(s1):
            rel = _lu(np, s1.mean()) - 20.0
            s2 = ls[(ls > -70.0) & (ls > rel)]
            if len(s2) >= 2:
                lra = float(np.percentile(s2, 95) - np.percentile(s2, 10))
    out = {
        "integrated": integ,
        "momentary_max": float(lm.max()) if len(lm) else None,
        "short_term_max": float(_lu(np, st).max()) if len(st) else None,
        "lra": lra,
    }
    if len(st):
        k = int(np.argmax(st))
        out["loudest_at"] = round(k * 0.1, 1)  # start of the loudest 3 s, seconds
    return out, e


def _silence(np, mono, rate, thresh_db=-60.0):
    f = max(1, int(rate * 0.01))
    n = len(mono) // f
    if n == 0:
        return 0.0, 0.0
    pk = np.abs(mono[:n * f]).reshape(n, f).max(axis=1)
    loud = np.nonzero(pk > 10 ** (thresh_db / 20.0))[0]
    if len(loud) == 0:
        return round(n * 0.01, 2), 0.0
    return round(loud[0] * 0.01, 2), round((n - 1 - loud[-1]) * 0.01, 2)


def _clip_runs(np, x, level=0.99999, run=3):
    """Number of places where >= run consecutive samples sit at full scale (per channel, summed)."""
    total = 0
    for c in range(x.shape[1]):
        hot = np.abs(x[:, c]) >= level
        if not hot.any():
            continue
        d = np.diff(np.concatenate([[0], hot.astype(np.int8), [0]]))
        starts, ends = np.nonzero(d == 1)[0], np.nonzero(d == -1)[0]
        total += int(np.sum((ends - starts) >= run))
    return total


def _corr(np, a, b):
    da, db = a - a.mean(), b - b.mean()
    den = np.sqrt((da * da).sum() * (db * db).sum())
    return float((da * db).sum() / den) if den > 0 else 1.0


def spectrum(np, mono, rate, n=8192, frames=240):
    """Average power spectrum of up to `frames` evenly spread windows -> (freqs, power)."""
    if len(mono) < n:
        mono = np.concatenate([mono, np.zeros(n - len(mono))])
    starts = np.linspace(0, len(mono) - n, min(frames, max(1, (len(mono) - n) // (n // 2) + 1))).astype(int)
    w = np.hanning(n)
    P = np.zeros(n // 2 + 1)
    for s in starts:
        P += np.abs(np.fft.rfft(mono[s:s + n] * w)) ** 2
    return np.fft.rfftfreq(n, 1.0 / rate), P / len(starts)


def tonal(np, mono, rate):
    f, P = spectrum(np, mono, rate)
    tot = P[(f >= 20) & (f < 20000)].sum()
    bands = {}
    for name, lo, hi in BANDS:
        s = P[(f >= lo) & (f < hi)].sum()
        bands[name] = round(float(10 * np.log10(s / tot)), 1) if s > 0 and tot > 0 else None
    # 1/3-octave band levels 100 Hz..10 kHz -> least-squares slope in dB/octave
    cents = 1000.0 * 2.0 ** (np.arange(-10, 11) / 3.0)
    lv, oc = [], []
    for fc in cents:
        s = P[(f >= fc / 2 ** (1 / 6.0)) & (f < fc * 2 ** (1 / 6.0))].sum()
        if s > 0:
            lv.append(10 * np.log10(s))
            oc.append(np.log2(fc / 1000.0))
    tilt = float(np.polyfit(oc, lv, 1)[0]) if len(lv) >= 3 else None
    third = {str(int(round(fc))): round(float(l), 1) for fc, l in zip(cents, lv)} if len(lv) == len(cents) else {}
    return {"bands_db": bands, "tilt_db_per_oct": round(tilt, 2) if tilt is not None else None,
            "third_octave_db": third}


MATCH_CENTRES = [1000.0 * 2.0 ** (k / 3.0) for k in range(-16, 13)]   # 25 Hz .. 16 kHz


def match_profile(np, mid, side, rate, lufs):
    """For reference matching: 1/3-octave levels relative to integrated loudness (so two
    songs compare by balance, not volume) and side/mid width per band."""
    if lufs is None:
        return {}
    f, P = spectrum(np, mid, rate, n=16384, frames=160)
    curve = {}
    for fc in MATCH_CENTRES:
        if fc * 2 ** (1 / 6.0) >= rate / 2.0:
            break
        s = P[(f >= fc / 2 ** (1 / 6.0)) & (f < fc * 2 ** (1 / 6.0))].sum()
        if s > 0:
            curve[str(int(round(fc)))] = round(float(10 * np.log10(s)) - lufs, 2)
    width = {}
    if side is not None:
        _, S = spectrum(np, side, rate, n=16384, frames=160)
        for name, lo, hi in BANDS:
            m, sd = P[(f >= lo) & (f < hi)].sum(), S[(f >= lo) & (f < hi)].sum()
            width[name] = round(float(10 * np.log10(sd / m)), 1) if m > 0 and sd > 0 else None
    return {"curve_db": curve, "width_db": width}


def analyze_samples(x, rate, fmt="", thresholds=None):
    np = _np()
    th = dict(THRESHOLDS, **(thresholds or {}))
    if x.ndim == 1:
        x = x[:, None]
    chans = x.shape[1]
    stereo = chans >= 2
    L = x[:, 0]
    R = x[:, 1] if stereo else x[:, 0]
    mono = (L + R) / 2.0
    loud, _ = loudness(np, x[:, :2] if stereo else x, rate)
    peak = float(np.max(np.abs(x))) if x.size else 0.0
    tp = max(_oversample_peak(np, x[:, c]) for c in range(min(chans, 2)))
    rms = float(np.sqrt((x[:, :2] ** 2).mean())) if x.size else 0.0
    rep = {
        "duration_s": round(x.shape[0] / float(rate), 2),
        "sample_rate": rate,
        "channels": chans,
        "format": fmt,
        "loudness": {k: (round(v, 1) if isinstance(v, float) else v) for k, v in loud.items()},
        "true_peak_dbtp": round(_db(np, tp), 2),
        "sample_peak_dbfs": round(_db(np, peak), 2),
        "rms_dbfs": round(_db(np, rms), 1),
        "crest_db": round(_db(np, peak) - _db(np, rms), 1) if rms > 0 else None,
        "clip_runs": _clip_runs(np, x),
        "dc_offset_db": round(max(_db(np, abs(float(L.mean()))), _db(np, abs(float(R.mean())))), 1),
    }
    head, tail = _silence(np, mono, rate)
    rep["silence_s"] = {"head": head, "tail": tail}
    li = loud.get("integrated")
    rep["plr_db"] = round(rep["true_peak_dbtp"] - li, 1) if li is not None else None
    if stereo:
        side = (L - R) / 2.0
        lp = _lowpass_fir(np, rate, 120.0)
        lo_corr = _corr(np, _fir(np, L, lp), _fir(np, R, lp))
        mono_loud, _ = loudness(np, np.stack([mono, mono], axis=1), rate)
        mi = mono_loud.get("integrated")
        ms_m, ms_s = float((mono ** 2).mean()), float((side ** 2).mean())
        rep["stereo"] = {
            "correlation": round(_corr(np, L, R), 2),
            "low_end_correlation": round(lo_corr, 2),
            "width_side_to_mid_db": round(float(10 * np.log10(ms_s / ms_m)), 1) if ms_s > 0 and ms_m > 0 else None,
            "mono_loss_lu": round(li - mi, 1) if li is not None and mi is not None else None,
        }
    rep["tonal"] = tonal(np, mono, rate)
    rep["match"] = match_profile(np, mono, (L - R) / 2.0 if stereo else None, rate, li)
    rep["streaming"] = streaming(li, rep["true_peak_dbtp"])
    rep["warnings"] = warnings(rep, th)
    return rep


def streaming(lufs, tp, platforms=None):
    out = {}
    if lufs is None:
        return out
    for name, p in (platforms or PLATFORMS).items():
        t = p.get("target")
        if t is None:
            out[name] = {"target": None, "change_db": 0.0, "note": "no normalization"}
            continue
        d = t - lufs
        if d < 0:
            out[name] = {"target": t, "change_db": round(d, 1), "note": "turned down %.1f dB" % -d}
        elif p.get("up"):
            room = max(0.0, -1.0 - tp)
            up = min(d, room) if name == "Spotify" else d
            out[name] = {"target": t, "change_db": round(up, 1),
                         "note": "may be turned up %.1f dB" % up if up > 0.05 else "stays as is (no peak headroom)"}
        else:
            out[name] = {"target": t, "change_db": 0.0, "note": "quieter than target: plays %.1f dB under" % d}
    return out


def warnings(rep, th):
    w = []
    tp = rep["true_peak_dbtp"]
    if tp > th["true_peak_max"]:
        w.append("true peak %.1f dBTP is above %.1f: lossy encodes can clip (limiter ceiling / true-peak mode)"
                 % (tp, th["true_peak_max"]))
    if rep["clip_runs"]:
        w.append("%d clipped run(s): 3+ samples stuck at full scale" % rep["clip_runs"])
    if rep["dc_offset_db"] > th["dc_max_db"]:
        w.append("DC offset %.0f dBFS: a high-pass at ~10-20 Hz on the master fixes it" % rep["dc_offset_db"])
    st = rep.get("stereo") or {}
    if st.get("low_end_correlation") is not None and st["low_end_correlation"] < th["low_end_corr_min"]:
        w.append("low end (<120 Hz) is not mono (correlation %.2f): check widened bass/808/reverb lows"
                 % st["low_end_correlation"])
    if st.get("mono_loss_lu") is not None and st["mono_loss_lu"] > th["mono_loss_max"]:
        w.append("loses %.1f LU in mono: phase/width problems on phones and club systems" % st["mono_loss_lu"])
    if rep["plr_db"] is not None and rep["plr_db"] < th["plr_min"]:
        w.append("PLR %.1f dB: very squashed (info) - loud, but platforms will turn it down anyway" % rep["plr_db"])
    if rep["silence_s"]["head"] > th["head_silence_max"]:
        w.append("%.1f s of silence before the music starts" % rep["silence_s"]["head"])
    if rep["loudness"].get("integrated") is None:
        w.append("no measurable loudness (silent file?)")
    return w


def compare(rep, ref):
    """Your export vs a reference: positive = yours is higher/louder/wider."""
    def d(a, b):
        return round(a - b, 1) if a is not None and b is not None else None
    out = {
        "integrated_lu": d(rep["loudness"].get("integrated"), ref["loudness"].get("integrated")),
        "short_term_max_lu": d(rep["loudness"].get("short_term_max"), ref["loudness"].get("short_term_max")),
        "lra_lu": d(rep["loudness"].get("lra"), ref["loudness"].get("lra")),
        "true_peak_db": d(rep["true_peak_dbtp"], ref["true_peak_dbtp"]),
        "plr_db": d(rep["plr_db"], ref["plr_db"]),
        "tilt_db_per_oct": d(rep["tonal"]["tilt_db_per_oct"], ref["tonal"]["tilt_db_per_oct"]),
        "bands_db": {k: d(rep["tonal"]["bands_db"].get(k), ref["tonal"]["bands_db"].get(k))
                     for k in rep["tonal"]["bands_db"]},
    }
    if rep.get("stereo") and ref.get("stereo"):
        out["width_db"] = d(rep["stereo"]["width_side_to_mid_db"], ref["stereo"]["width_side_to_mid_db"])
        out["low_end_correlation"] = d(rep["stereo"]["low_end_correlation"], ref["stereo"]["low_end_correlation"])
    return out


def analyze_file(path, thresholds=None):
    x, rate, fmt = read_audio(path)
    rep = analyze_samples(x, rate, fmt, thresholds)
    rep["file"] = path
    rep["analyzer"] = "awk_master " + VERSION
    return rep


def encode_check(master_rep, lossy_rep):
    """What the MP3 encode did to the master."""
    return {
        "true_peak_rise_db": round(lossy_rep["true_peak_dbtp"] - master_rep["true_peak_dbtp"], 2),
        "lossy_true_peak_dbtp": lossy_rep["true_peak_dbtp"],
        "lossy_clip_runs": lossy_rep["clip_runs"],
        "loudness_diff_lu": (round(lossy_rep["loudness"]["integrated"] - master_rep["loudness"]["integrated"], 2)
                             if lossy_rep["loudness"].get("integrated") is not None
                             and master_rep["loudness"].get("integrated") is not None else None),
    }


# ---------------------------------------------------------------- connector macro

def master(a):
    """{path, ref_path?} -> full report (and comparison when ref_path is given)."""
    path = a.get("path")
    if not path or not os.path.isfile(path):
        raise MasterError("path: an existing audio file")
    rep = analyze_file(path)
    if a.get("ref_path"):
        if not os.path.isfile(a["ref_path"]):
            raise MasterError("ref_path: an existing audio file")
        ref = analyze_file(a["ref_path"])
        rep["reference"] = {"file": a["ref_path"], "vs_reference": compare(rep, ref),
                            "loudness": ref["loudness"], "tonal": ref["tonal"]}
    return rep


MACROS = {"audio.master": master}

if __name__ == "__main__":
    import sys
    print(json.dumps(master({"path": sys.argv[1], "ref_path": sys.argv[2] if len(sys.argv) > 2 else None}),
                     indent=1))
