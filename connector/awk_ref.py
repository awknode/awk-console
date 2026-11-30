"""Reference-track matching: how your export compares to songs you want it to sound like.

Put reference tracks (WAV/MP3/FLAC/M4A/AIFF) in the references folder (default: next to the
beats folder on the NAS); subfolders are genres ("drill", "boom bap", ...). Each one is
analysed once (awk_master) and cached in Exports\\references.json, keyed by size + mtime.

Matching works on a loudness-normalised 1/3-octave curve (25 Hz - 16 kHz) with the
midrange anchored, so it compares tonal *balance*, not volume. Against several refs a
band only counts as off when it is outside what the refs themselves vary by. Loudness,
dynamics (PLR, LRA, density) and stereo width per band are compared separately.

Connector macros:
  ref.list {genre?}                      the library: genres, tracks, what's still being analysed
  ref.compare {path?, ref?, genre?, n?}  your export (default: latest) vs a reference (name match),
                                         a genre's average, or the closest refs; writes a page
  ref.scan {max?:5}                      analyse new references now (the watcher does it slowly)
"""
import json
import math
import os
import time

from awk_paths import DOCUMENTS

DEFAULT_DIR = r"\\Beast-NAS\HDD\X Drive\Shared\references"
EXTS = (".wav", ".wave", ".mp3", ".flac", ".m4a", ".aif", ".aiff", ".ogg")
CACHE_NAME = "references.json"
ANCHOR = (100, 10000)        # the curve offset is taken from this range (median)
REGIONS = [(20, 60, "sub"), (60, 150, "low end / kick + 808 body"), (150, 400, "low mids (mud)"),
           (400, 1000, "boxiness / body"), (1000, 3000, "mids / vocal + snare presence"),
           (3000, 6000, "presence / bite"), (6000, 10000, "brightness / harshness"), (10000, 20001, "air")]


class RefError(Exception):
    pass


def region_name(f):
    for lo, hi, name in REGIONS:
        if lo <= f < hi:
            return name
    return "top"


def _reports_dir():
    try:
        import awk_watch
        return awk_watch.load_config()["reports"]
    except Exception:
        return os.path.join(DOCUMENTS, "Awknode", "Exports")


# ---------------------------------------------------------------- library

def compact(rep, rel, root):
    """The few numbers matching needs, from a full awk_master report."""
    lo = rep.get("loudness") or {}
    st = rep.get("stereo") or {}
    m = rep.get("match") or {}
    parts = rel.replace("\\", "/").split("/")
    return {
        "rel": rel, "title": os.path.splitext(parts[-1])[0],
        "genre": parts[0] if len(parts) > 1 else "",
        "integrated": lo.get("integrated"), "lra": lo.get("lra"), "short_term_max": lo.get("short_term_max"),
        "true_peak": rep.get("true_peak_dbtp"), "plr": rep.get("plr_db"), "crest": rep.get("crest_db"),
        "correlation": st.get("correlation"), "low_end_correlation": st.get("low_end_correlation"),
        "width": st.get("width_side_to_mid_db"), "tilt": (rep.get("tonal") or {}).get("tilt_db_per_oct"),
        "curve_db": m.get("curve_db") or {}, "width_db": m.get("width_db") or {},
        "duration": rep.get("duration_s"),
    }


class Library(object):
    def __init__(self, root=None, cache_path=None, analyze=None, log=None):
        self.root = root or DEFAULT_DIR
        self.cache_path = cache_path or os.path.join(_reports_dir(), CACHE_NAME)
        self._analyze = analyze
        self.log = log or (lambda m: None)
        self.files = None       # rel -> (size, mtime) from the last scan; None = not scanned / offline
        self.cache = self._load()

    def _load(self):
        try:
            with open(self.cache_path, encoding="utf-8") as f:
                d = json.load(f)
            return d.get("tracks", {}) if d.get("root") in (None, self.root) else {}
        except (OSError, ValueError):
            return {}

    def save(self):
        os.makedirs(os.path.dirname(self.cache_path), exist_ok=True)
        tmp = self.cache_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"root": self.root, "tracks": self.cache}, f)
        os.replace(tmp, self.cache_path)

    def analyze(self, path):
        if self._analyze is None:
            import awk_master
            self._analyze = awk_master.analyze_file
        return self._analyze(path)

    def scan(self):
        out = {}
        try:
            stack = [self.root]
            while stack:
                d = stack.pop()
                with os.scandir(d) as it:
                    for e in it:
                        if e.is_dir(follow_symlinks=False):
                            if not e.name.startswith((".", "_")):
                                stack.append(e.path)
                        elif e.name.lower().endswith(EXTS) and not e.name.startswith(("~", ".")):
                            st = e.stat()
                            out[os.path.relpath(e.path, self.root)] = [st.st_size, int(st.st_mtime)]
        except OSError:
            self.files = None
            return None
        self.files = out
        return out

    def pending(self):
        if self.files is None:
            return []
        return sorted(r for r, sig in self.files.items()
                      if (self.cache.get(r) or {}).get("sig") != sig)

    def analyze_next(self):
        """Analyse one new/changed reference. Returns its rel path, or None if none pending."""
        todo = self.pending()
        if not todo:
            return None
        rel = todo[0]
        sig = self.files[rel]
        try:
            prof = compact(self.analyze(os.path.join(self.root, rel)), rel, self.root)
            if not prof["curve_db"]:
                raise RefError("no tonal curve (silent or too short?)")
            self.cache[rel] = {"sig": sig, "profile": prof}
            self.log("reference analysed: %s" % rel)
        except Exception as exc:  # a bad file must not block the rest
            self.cache[rel] = {"sig": sig, "error": "%s: %s" % (exc.__class__.__name__, exc)}
            self.log("reference FAILED %s: %s" % (rel, exc))
        self.save()
        return rel

    def profiles(self, genre=None):
        live = self.files
        out = []
        for rel, ent in sorted(self.cache.items()):
            p = ent.get("profile")
            if not p or (live is not None and rel not in live):
                continue
            if genre is not None and p["genre"].lower() != genre.lower():
                continue
            out.append(p)
        return out

    def genres(self):
        g = {}
        for p in self.profiles():
            g.setdefault(p["genre"], []).append(p)
        return g


# ---------------------------------------------------------------- comparison

def _curve(p):
    return {int(k): float(v) for k, v in (p.get("curve_db") or {}).items() if v is not None}


def _median(v):
    v = sorted(v)
    n = len(v)
    return None if not n else (v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2.0)


def _mean(v):
    v = [x for x in v if isinstance(x, (int, float))]
    return sum(v) / len(v) if v else None


def _std(v):
    m = _mean(v)
    v = [x for x in v if isinstance(x, (int, float))]
    return (sum((x - m) ** 2 for x in v) / len(v)) ** 0.5 if len(v) > 1 else 0.0


def diff_curve(mix, ref):
    """mix - ref per 1/3 octave, shifted so the midrange (median 100 Hz-10 kHz) is 0."""
    common = sorted(set(mix) & set(ref))
    d = {f: mix[f] - ref[f] for f in common}
    anchor = _median([d[f] for f in common if ANCHOR[0] <= f <= ANCHOR[1]])
    return {f: v - (anchor or 0.0) for f, v in d.items()}


def distance(mix_p, ref_p):
    d = diff_curve(_curve(mix_p), _curve(ref_p))
    v = [x for f, x in d.items() if 30 <= f <= 16000]
    return round((sum(x * x for x in v) / len(v)) ** 0.5, 2) if v else None


def aggregate(refs):
    curves = [_curve(r) for r in refs]
    fcs = sorted(set.intersection(*[set(c) for c in curves])) if curves else []
    mean = {f: _mean([c[f] for c in curves]) for f in fcs}
    std = {f: _std([c[f] for c in curves]) for f in fcs}
    keys = ("integrated", "lra", "short_term_max", "true_peak", "plr", "crest", "correlation",
            "low_end_correlation", "width", "tilt")
    agg = {k: _mean([r.get(k) for r in refs]) for k in keys}
    agg["spread"] = {k: _std([r.get(k) for r in refs]) for k in keys}
    bands = sorted(set().union(*[set(r.get("width_db") or {}) for r in refs])) if refs else []
    agg["width_db"] = {b: _mean([(r.get("width_db") or {}).get(b) for r in refs]) for b in bands}
    agg.update({"curve": mean, "curve_std": std, "count": len(refs)})
    return agg


def _smooth(d):
    fs = sorted(d)
    out = {}
    for i, f in enumerate(fs):
        w = [d[fs[j]] for j in (i - 1, i, i + 1) if 0 <= j < len(fs)]
        out[f] = sum(w) / len(w)
    return out


def _tolerance(f, std, n):
    t = max(1.5, 1.2 * std) if n >= 3 else 2.0
    if f < 40 or f > 12000:
        t += 1.0   # the extremes vary more between songs and matter less
    return t


def tonal_moves(d, tol):
    """Contiguous runs of bands outside the tolerance -> suggested EQ moves (opposite sign)."""
    fs = sorted(d)
    moves, run = [], []

    def flush():
        if len(run) >= 2 or (run and abs(d[run[0]]) - tol[run[0]] > 1.5):
            ex = [d[f] for f in run]
            sign = 1 if ex[0] > 0 else -1
            peak_f = max(run, key=lambda f: abs(d[f]))
            weight = [abs(d[f]) for f in run]
            centre = 2 ** (sum(w * math.log2(f) for w, f in zip(weight, run)) / sum(weight))
            lo, hi = run[0] / 2 ** (1 / 6.0), run[-1] * 2 ** (1 / 6.0)
            q = max(0.4, min(4.0, centre / (hi - lo)))
            amount = sum(ex) / len(ex)
            moves.append({"from_hz": round(lo), "to_hz": round(hi), "centre_hz": int(round(centre)),
                          "peak_hz": peak_f, "diff_db": round(amount, 1), "peak_diff_db": round(d[peak_f], 1),
                          "eq_db": round(max(-6.0, min(6.0, -amount)), 1), "q": round(q, 2),
                          "where": region_name(centre), "sign": sign})
        del run[:]

    for f in fs:
        out = abs(d[f]) > tol[f]
        if out and run and (d[f] > 0) != (d[run[-1]] > 0):
            flush()
        if out:
            run.append(f)
        else:
            flush()
    flush()
    moves.sort(key=lambda m: -abs(m["diff_db"]) * (m["to_hz"] / float(m["from_hz"])))
    return moves


def _fmt_hz(f):
    return ("%.1f kHz" % (f / 1000.0)).replace(".0 kHz", " kHz") if f >= 1000 else "%d Hz" % f


def compare(mix_p, refs, label="references"):
    """mix profile vs one or more reference profiles -> matching report."""
    if not refs:
        raise RefError("no analysed references to compare with")
    agg = aggregate(refs)
    n = agg["count"]
    raw = diff_curve(_curve(mix_p), agg["curve"])
    d = _smooth(raw)
    tol = {f: _tolerance(f, agg["curve_std"].get(f, 0.0), n) for f in d}
    moves = tonal_moves(d, tol)
    notes = []
    for m in moves[:5]:
        more = "more" if m["sign"] > 0 else "less"
        notes.append("%s (%s-%s): %.1f dB %s than %s - try %s %.1f dB around %s (Q %.1f)" % (
            m["where"].capitalize(), _fmt_hz(m["from_hz"]), _fmt_hz(m["to_hz"]), abs(m["diff_db"]), more, label,
            "a cut of" if m["eq_db"] < 0 else "a boost of", abs(m["eq_db"]), _fmt_hz(m["centre_hz"]), m["q"]))

    def dd(k):
        a, b = mix_p.get(k), agg.get(k)
        return round(a - b, 1) if isinstance(a, (int, float)) and isinstance(b, (int, float)) else None

    dyn = {"integrated_lu": dd("integrated"), "plr_db": dd("plr"), "lra_lu": dd("lra"), "true_peak_db": dd("true_peak"),
           "crest_db": dd("crest")}
    if isinstance(mix_p.get("short_term_max"), (int, float)) and isinstance(agg.get("short_term_max"), (int, float)):
        dyn["density_lu"] = round((mix_p["short_term_max"] - mix_p["integrated"]) -
                                  (agg["short_term_max"] - agg["integrated"]), 1)
    if dyn["integrated_lu"] is not None and abs(dyn["integrated_lu"]) >= 1.0:
        notes.append("Loudness: %.1f LU %s than %s (%.1f vs %.1f LUFS)" % (
            abs(dyn["integrated_lu"]), "louder" if dyn["integrated_lu"] > 0 else "quieter", label,
            mix_p["integrated"], agg["integrated"]))
    if dyn["plr_db"] is not None:
        if dyn["plr_db"] <= -2.0:
            notes.append("Dynamics: %.1f dB less peak-to-loudness room than %s - limited harder; transients "
                         "(kick, snare) may sound smaller" % (-dyn["plr_db"], label))
        elif dyn["plr_db"] >= 2.0:
            notes.append("Dynamics: %.1f dB more peak room than %s - to get their loudness, push the limiter "
                         "or clip the peaks about %.0f dB" % (dyn["plr_db"], label, dyn["plr_db"]))
    if dyn["lra_lu"] is not None and abs(dyn["lra_lu"]) >= 3.0:
        notes.append("Loudness range: %.1f LU %s than %s (sections %s)" % (
            abs(dyn["lra_lu"]), "wider" if dyn["lra_lu"] > 0 else "narrower", label,
            "jump more between quiet and loud" if dyn["lra_lu"] > 0 else "stay at one level more"))
    width = {}
    for b, v in (mix_p.get("width_db") or {}).items():
        r = agg["width_db"].get(b)
        if isinstance(v, (int, float)) and isinstance(r, (int, float)):
            width[b] = round(v - r, 1)
    for b, v in width.items():
        if abs(v) >= 3.0 and b != "sub":
            notes.append("Stereo %s: %.1f dB %s than %s" % (b.replace("_", " "), abs(v), "wider" if v > 0 else "narrower", label))
    lec_m, lec_r = mix_p.get("low_end_correlation"), agg.get("low_end_correlation")
    if isinstance(lec_m, (int, float)) and isinstance(lec_r, (int, float)) and lec_m < lec_r - 0.2:
        notes.append("Low end is less mono than %s (correlation %.2f vs %.2f): check stereo bass/808 layers"
                     % (label, lec_m, lec_r))
    v = [x for f, x in d.items() if 30 <= f <= 16000]
    rms = (sum(x * x for x in v) / len(v)) ** 0.5 if v else None
    return {
        "against": label, "count": n, "refs": [r["title"] for r in refs][:12],
        "tonal_distance_db": round(rms, 2) if rms is not None else None,
        "curve_diff_db": {str(f): round(x, 2) for f, x in d.items()},
        "tolerance_db": {str(f): round(t, 2) for f, t in tol.items()},
        "moves": moves, "dynamics": dyn, "width_diff_db": width, "notes": notes,
        "ref_numbers": {k: (round(agg[k], 1) if isinstance(agg.get(k), float) else agg.get(k))
                        for k in ("integrated", "plr", "lra", "true_peak", "crest", "width", "low_end_correlation")},
    }


def closest(mix_p, profiles, n=3):
    scored = [(distance(mix_p, p), p) for p in profiles]
    scored = [(s, p) for s, p in scored if s is not None]
    scored.sort(key=lambda sp: sp[0])
    return scored[:n]


def pick_genre(mix_p, lib, song_path=None, watch_roots=()):
    """A beat in beats\\<genre>\\ uses that genre; otherwise the genre whose average is closest."""
    genres = {g: ps for g, ps in lib.genres().items() if g}
    if not genres:
        return None, "no genre subfolders"
    if song_path:
        for root in watch_roots:
            try:
                rel = os.path.relpath(song_path, root)
            except ValueError:
                continue
            first = rel.replace("\\", "/").split("/")[0]
            if not rel.startswith("..") and "/" in rel.replace("\\", "/"):
                for g in genres:
                    if g.lower() == first.lower():
                        return g, "beat is in the '%s' folder" % first
    best = None
    for g, ps in genres.items():
        avg = {"curve_db": {str(k): v for k, v in aggregate(ps)["curve"].items()}}
        s = distance(mix_p, avg)
        if s is not None and (best is None or s < best[0]):
            best = (s, g)
    return (best[1], "closest-sounding genre") if best else (None, "")


def auto_compare(analysis, lib, song_path=None, watch_roots=(), n=3):
    """What the export watcher adds to every report."""
    mix_p = compact(analysis, os.path.basename(song_path or "mix"), "")
    every = lib.profiles()
    if not every or not mix_p["curve_db"]:
        return None
    out = {"library": {"folder": lib.root, "tracks": len(every), "pending": len(lib.pending())}}
    near = closest(mix_p, every, n)
    out["closest"] = [{"title": p["title"], "genre": p["genre"], "distance_db": s} for s, p in near]
    genre, why = pick_genre(mix_p, lib, song_path, watch_roots)
    if genre:
        out["genre"] = {"name": genre, "why": why}
        out["vs_genre"] = compare(mix_p, lib.profiles(genre), "the %s refs" % genre)
    out["vs_closest"] = compare(mix_p, [p for _, p in near], "the closest refs" if len(near) > 1 else near[0][1]["title"])
    return out


# ---------------------------------------------------------------- HTML

def _svg_curve(cmp_):
    """Inline SVG: difference curve (yours - refs) with the tolerance band."""
    d = {int(k): v for k, v in cmp_["curve_diff_db"].items()}
    t = {int(k): v for k, v in cmp_["tolerance_db"].items()}
    if not d:
        return ""
    W, H, P = 860, 240, 34
    lo, hi = math.log10(20), math.log10(20000)
    span = max(6.0, min(18.0, math.ceil(max(abs(v) for v in d.values()) / 3.0) * 3.0))
    x = lambda f: P + (math.log10(f) - lo) / (hi - lo) * (W - 2 * P)  # noqa: E731
    y = lambda v: H / 2.0 - v / span * (H / 2.0 - 14)                 # noqa: E731
    fs = sorted(d)
    band = " ".join("%.1f,%.1f" % (x(f), y(t[f])) for f in fs) + " " + \
        " ".join("%.1f,%.1f" % (x(f), y(-t[f])) for f in reversed(fs))
    line = " ".join("%.1f,%.1f" % (x(f), y(d[f])) for f in fs)
    grid = []
    for f in (30, 60, 100, 250, 500, 1000, 2500, 5000, 10000):
        grid.append("<line x1='%.1f' x2='%.1f' y1='8' y2='%d' class='g'/><text x='%.1f' y='%d' class='t' "
                    "text-anchor='middle'>%s</text>" % (x(f), x(f), H - 18, x(f), H - 4,
                                                        ("%dk" % (f // 1000)) if f >= 1000 else f))
    for v in (span, span / 2, 0, -span / 2, -span):
        grid.append("<line x1='%d' x2='%d' y1='%.1f' y2='%.1f' class='%s'/><text x='%d' y='%.1f' class='t' "
                    "text-anchor='end'>%+g</text>" % (P, W - P, y(v), y(v), "z" if v == 0 else "g", P - 4, y(v) + 4, v))
    dots = "".join("<circle cx='%.1f' cy='%.1f' r='%s' class='%s'/>" % ((x(f), y(d[f])) + (("4.5", "o") if abs(d[f]) > t[f] else ("2", "i")))
                   for f in fs)
    return ("<svg viewBox='0 0 %d %d' role='img' aria-label='tonal difference' style='width:100%%;height:auto'>"
            "<style>.g{stroke:var(--line);stroke-width:1}.z{stroke:var(--mut);stroke-width:1}.t{fill:var(--mut);"
            "font-size:11px}.band{fill:var(--ok);opacity:.14}.ln{fill:none;stroke:var(--fg);stroke-width:2;opacity:.8}"
            ".o{fill:var(--warn);stroke:var(--card);stroke-width:1.5}.i{fill:var(--mut)}</style>%s<polygon class='band' points='%s'/>"
            "<polyline class='ln' points='%s'/>%s</svg>") % (W, H, "".join(grid), band, line, dots)


def render_section(ref):
    """The 'vs references' block for an export report (or a ref.compare page)."""
    import html
    e = html.escape
    if not ref:
        return ""
    out = ["<h2>Versus references</h2>"]
    lib = ref.get("library") or {}
    main = ref.get("vs_genre") or ref.get("vs_closest") or ref.get("vs") or {}
    sub = []
    if ref.get("genre"):
        sub.append("genre <b>%s</b> (%s, %d tracks)" % (e(ref["genre"]["name"]), e(ref["genre"]["why"]),
                                                        (ref.get("vs_genre") or {}).get("count", 0)))
    if ref.get("closest"):
        sub.append("closest: " + ", ".join("%s <span class='sub'>(%.1f dB)</span>" % (e(c["title"]), c["distance_db"])
                                           for c in ref["closest"]))
    if lib:
        sub.append("<span class='sub'>%d references%s</span>" % (lib.get("tracks", 0),
                   (", %d still being analysed" % lib["pending"]) if lib.get("pending") else ""))
    out.append("<div class='sub' style='word-break:normal'>%s</div>" % " &middot; ".join(sub))
    for title, c in (("vs %s" % (main.get("against") or "references"), main),
                     ("vs %s" % (ref.get("vs_closest") or {}).get("against", ""),
                      ref.get("vs_closest") if ref.get("vs_genre") else None)):
        if not c:
            continue
        out.append("<h2>Tonal balance %s</h2>" % e(title))
        out.append("<div class='k' style='padding:8px'>%s<div class='sub' style='word-break:normal'>Line above 0 = more energy there than the "
                   "references (level-matched, midrange lined up). Green band = how much the references themselves "
                   "vary; big orange dots are outside it. Distance %s dB RMS.</div></div>"
                   % (_svg_curve(c), c.get("tonal_distance_db")))
        out.append("<ul class='w'>")
        out += ["<li>%s</li>" % e(n) for n in c["notes"]] or ["<li class='okmsg'>Within the references' range everywhere.</li>"]
        out.append("</ul>")
    if main.get("dynamics"):
        dn, rn = main["dynamics"], main.get("ref_numbers") or {}
        f = lambda v, u="": "&ndash;" if v is None else ("%+.1f%s" % (v, u))  # noqa: E731
        g = lambda v: "&ndash;" if v is None else "%.1f" % v                    # noqa: E731
        out.append("<h2>Loudness, dynamics, width vs %s</h2><table><tr><th></th><th>refs</th><th>yours vs refs</th></tr>"
                   % e(main.get("against", "")))
        for label, rk, dk, u in (("integrated loudness", "integrated", "integrated_lu", " LU"),
                                 ("peak-to-loudness (PLR)", "plr", "plr_db", " dB"),
                                 ("loudness range", "lra", "lra_lu", " LU"),
                                 ("true peak", "true_peak", "true_peak_db", " dB"),
                                 ("crest factor", "crest", "crest_db", " dB")):
            out.append("<tr><td>%s</td><td>%s</td><td>%s</td></tr>" % (label, g(rn.get(rk)), f(dn.get(dk), u)))
        for b, v in (main.get("width_diff_db") or {}).items():
            out.append("<tr><td>stereo width, %s</td><td></td><td>%s</td></tr>" % (e(b.replace("_", " ")), f(v, " dB")))
        out.append("</table>")
    return "".join(out)


# ---------------------------------------------------------------- macros

def _library(scan=True):
    try:
        import awk_watch
        cfg = awk_watch.load_config()
        root = cfg.get("references") or DEFAULT_DIR
    except Exception:
        root = DEFAULT_DIR
    lib = Library(root)
    if scan and lib.scan() is None:
        raise RefError("references folder not reachable: %s (from the desktop session only, the NAS share "
                       "isn't visible over ssh)" % root)
    return lib


def ref_list(a):
    lib = _library()
    g = lib.genres()
    errs = {r: e["error"] for r, e in lib.cache.items() if e.get("error") and r in (lib.files or {})}
    want = a.get("genre")
    return {"folder": lib.root, "pending": lib.pending(), "errors": errs,
            "genres": {k or "(top level)": [p["title"] for p in v] for k, v in g.items()
                       if want is None or k.lower() == str(want).lower()}}


def ref_scan(a):
    lib = _library()
    done = []
    for _ in range(int(a.get("max", 5))):
        r = lib.analyze_next()
        if r is None:
            break
        done.append(r)
    return {"analysed": done, "still_pending": len(lib.pending())}


def ref_compare(a):
    import awk_master
    lib = _library()
    path = a.get("path")
    if not path:
        try:
            import awk_watch
            cfg = awk_watch.load_config()
            with open(os.path.join(cfg["reports"], "latest.json"), encoding="utf-8") as f:
                path = json.load(f)["files"]["master"]
        except (OSError, ValueError, KeyError):
            raise RefError("path: which export (no latest export report found)")
    if not os.path.isfile(path):
        raise RefError("not found: %s" % path)
    mix_rep = awk_master.analyze_file(path)
    mix_p = compact(mix_rep, os.path.basename(path), "")
    every = lib.profiles()
    if not every:
        raise RefError("no analysed references yet in %s (%d pending; ref.scan analyses them now)"
                       % (lib.root, len(lib.pending())))
    out = {"file": path, "library": {"folder": lib.root, "tracks": len(every), "pending": len(lib.pending())}}
    if a.get("ref"):
        want = str(a["ref"]).lower()
        hits = [p for p in every if want in p["title"].lower()]
        if not hits:
            raise RefError("no reference matching %r; have: %s" % (a["ref"], ", ".join(p["title"] for p in every[:30])))
        out["vs"] = compare(mix_p, hits[:1], hits[0]["title"])
    elif a.get("genre"):
        ps = lib.profiles(a["genre"])
        if not ps:
            raise RefError("no references in genre %r; genres: %s" % (a["genre"], ", ".join(sorted(lib.genres()))))
        out["vs_genre"] = compare(mix_p, ps, "the %s refs" % a["genre"])
        out["genre"] = {"name": a["genre"], "why": "you asked"}
    near = closest(mix_p, every, int(a.get("n", 3)))
    out["closest"] = [{"title": p["title"], "genre": p["genre"], "distance_db": s} for s, p in near]
    if "vs" not in out:
        out["vs_closest"] = compare(mix_p, [p for _, p in near], "the closest refs")
    out["report"] = _write_page(out, os.path.splitext(os.path.basename(path))[0])
    return out


def _write_page(out, song):
    import html
    try:
        import awk_watch
        css = awk_watch.CSS
    except ImportError:
        css = ""
    d = os.path.join(_reports_dir(), "refs")
    os.makedirs(d, exist_ok=True)
    stamp = time.strftime("%Y-%m-%d %H%M%S")
    p = os.path.join(d, "%s %s.html" % (stamp, "".join(c if c.isalnum() or c in " ._-" else "_" for c in song)[:60]))
    page = ("<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,"
            "initial-scale=1'><title>%s vs references</title><style>%s</style></head><body><main><h1>%s</h1>"
            "<div class='sub'>%s</div>%s</main></body></html>") % (
        html.escape(song), css, html.escape(song), html.escape(out["file"]), render_section(out))
    with open(p, "w", encoding="utf-8") as f:
        f.write(page)
    return p


MACROS = {"ref.list": ref_list, "ref.compare": ref_compare, "ref.scan": ref_scan}
