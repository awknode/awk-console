"""Awk export watcher: every WAV/MP3 you export into the beats folder gets a master report.

Runs in your Windows session (scheduled task "Awknode Export Watcher", at logon), polls
the watch folder(s), waits until FL has finished writing, then analyses the export with
awk_master and writes a report to Documents\\Awknode\\Exports (JSON + a readable HTML
page + index.html). A WAV and an MP3 of the same song become one report, with an
"encode" section saying what the MP3 encode did to the peaks. A Windows notification
pops up with the headline numbers; clicking it opens the report.

Files that were already there when the watcher first ran are not analysed (no NAS
backfill); use --backfill N to do the newest N on purpose.

    pyw awk_watch.py              run (what the scheduled task does)
    py awk_watch.py --once FILE   analyse one file now and write its report
    py awk_watch.py --backfill 3  analyse the newest 3 existing exports, then exit
    py awk_watch.py --status      config, last reports, whether a watcher is running
Settings: Documents\\Awknode\\Exports\\watch.json (created on first run).
"""
import html
import json
import os
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from awk_paths import DOCUMENTS  # noqa: E402

DEFAULTS = {
    "watch": [r"\\Beast-NAS\HDD\X Drive\Shared\beats"],
    "reports": os.path.join(DOCUMENTS, "Awknode", "Exports"),
    "extensions": [".wav", ".mp3"],
    "recursive": True,
    "poll_seconds": 3.0,
    "settle_seconds": 6.0,      # no size/mtime change for this long = FL is done writing
    "merge_minutes": 15.0,      # a later MP3/WAV of the same song joins the same report
    "notify": True,
    "thresholds": {},           # override awk_master.THRESHOLDS
    "platforms": {},            # override/add awk_master.PLATFORMS
    "references": r"\\Beast-NAS\HDD\X Drive\Shared\references",   # reference tracks (subfolders = genres)
    "reference_match": True,    # add a "versus references" section to every report
    "reference_seconds": 20.0,  # analyse at most one new reference this often (gentle on the NAS)
    "reference_rescan_minutes": 10.0,
}
LOCK_PORT = 47391
NOT_REPORTS = {"latest.json", "state.json", "watch.json", "references.json"}


def load_config(path=None):
    path = path or os.path.join(DEFAULTS["reports"], "watch.json")
    cfg = dict(DEFAULTS)
    try:
        with open(path, encoding="utf-8-sig") as f:
            cfg.update(json.load(f))
    except FileNotFoundError:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(DEFAULTS, f, indent=1)
    except ValueError as exc:
        raise SystemExit("bad %s: %s" % (path, exc))
    return cfg


def song_key(path):
    return os.path.splitext(os.path.normcase(os.path.abspath(path)))[0]


class Log(object):
    def __init__(self, path, echo=False):
        self.path, self.echo = path, echo

    def __call__(self, msg):
        line = "%s %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
        if self.echo:
            print(line)
        try:
            if os.path.exists(self.path) and os.path.getsize(self.path) > 1 << 20:
                os.replace(self.path, self.path + ".1")
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass


class Watcher(object):
    """Poll -> settle -> group by song -> analyse -> report. Clock/analyser injectable for tests."""

    def __init__(self, cfg, analyze=None, encode_check=None, notify=None, log=None, clock=time.time):
        self.cfg = cfg
        self.dir = cfg["reports"]
        os.makedirs(self.dir, exist_ok=True)
        self.state_path = os.path.join(self.dir, "state.json")
        self.clock = clock
        self.log = log or Log(os.path.join(self.dir, "watch.log"))
        self.notify = notify if notify is not None else (toast if cfg.get("notify") else (lambda *a: None))
        self._custom_analyze = analyze is not None
        if analyze is None:
            import awk_master
            awk_master.PLATFORMS.update(cfg.get("platforms") or {})
            analyze = lambda p: awk_master.analyze_file(p, cfg.get("thresholds"))  # noqa: E731
            encode_check = awk_master.encode_check
        self.analyze, self.encode_check = analyze, encode_check
        self.pending = {}   # song key -> {"files": {path: (size, mtime)}, "changed": t}
        self.seen = None
        self._offline = {}
        self._load_state()
        self.refs = None
        self._ref_scan_t = -1e9
        self._ref_t = -1e9
        if cfg.get("reference_match") and cfg.get("references"):
            try:
                import awk_ref
                self.refs = awk_ref.Library(cfg["references"], os.path.join(self.dir, awk_ref.CACHE_NAME),
                                            analyze=analyze if self._custom_analyze else None, log=self.log)
            except ImportError:
                self.refs = None

    _custom_analyze = False

    def ref_tick(self):
        """When nothing is pending: rescan the references now and then, analyse one new one."""
        if self.refs is None or self.pending:
            return None
        now = self.clock()
        if now - self._ref_scan_t >= self.cfg.get("reference_rescan_minutes", 10.0) * 60:
            self._ref_scan_t = now
            if self.refs.scan() is None:
                try:
                    os.makedirs(self.refs.root)   # first run: make the folder to drop references into
                    self.log("created references folder %s" % self.refs.root)
                    self.refs.scan()
                except OSError:
                    return None
        if now - self._ref_t < self.cfg.get("reference_seconds", 20.0):
            return None
        self._ref_t = now
        return self.refs.analyze_next()

    # ---- state
    def _load_state(self):
        try:
            with open(self.state_path, encoding="utf-8") as f:
                self.seen = {k: tuple(v) for k, v in json.load(f).get("seen", {}).items()}
        except (OSError, ValueError):
            self.seen = None  # first run: baseline on the first scan

    def _save_state(self):
        tmp = self.state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"seen": self.seen}, f)
        os.replace(tmp, self.state_path)

    # ---- scanning
    def scan(self):
        out = {}
        exts = tuple(e.lower() for e in self.cfg["extensions"])
        for root in self.cfg["watch"]:
            try:
                stack = [root]
                while stack:
                    d = stack.pop()
                    with os.scandir(d) as it:
                        for e in it:
                            if e.is_dir(follow_symlinks=False):
                                if self.cfg.get("recursive") and not e.name.startswith((".", "_")):
                                    stack.append(e.path)
                            elif e.name.lower().endswith(exts) and not e.name.startswith("~"):
                                st = e.stat()
                                out[e.path] = (st.st_size, int(st.st_mtime))
                if self._offline.pop(root, None):
                    self.log("watch folder back: %s" % root)
            except OSError as exc:
                now = self.clock()
                if now - self._offline.get(root, -1e9) > 600:
                    self.log("watch folder unavailable (%s): %s" % (exc.__class__.__name__, root))
                    self._offline[root] = now
                return None  # don't treat an offline share as "everything was deleted"
        return out

    def step(self):
        """One poll. Returns the list of reports written."""
        snap = self.scan()
        if snap is None:
            return []
        now = self.clock()
        if self.seen is None:
            self.seen = dict(snap)
            self._save_state()
            self.log("baseline: %d existing file(s) left alone" % len(snap))
            return []
        for path, sig in snap.items():
            if self.seen.get(path) == sig:
                continue
            p = self.pending.setdefault(song_key(path), {"files": {}, "changed": now})
            if p["files"].get(path) != sig:
                p["files"][path] = sig
                p["changed"] = now
        done = []
        for key in list(self.pending):
            p = self.pending[key]
            p["files"] = {f: s for f, s in p["files"].items() if f in snap}
            if not p["files"]:
                del self.pending[key]
                continue
            if now - p["changed"] < self.cfg["settle_seconds"] or not all(_readable(f) for f in p["files"]):
                continue
            del self.pending[key]
            for f, s in p["files"].items():
                self.seen[f] = s
            self._save_state()
            rep = self.process(key, sorted(p["files"]))
            if rep:
                done.append(rep)
        return done

    # ---- analysis + reports
    def process(self, key, files):
        name = os.path.basename(key)
        wav = [f for f in files if f.lower().endswith((".wav", ".wave"))]
        lossy = [f for f in files if f not in wav]
        prior = self._recent_report(key)
        t0 = self.clock()
        keep_id = None
        try:
            if prior and wav and not prior.get("files", {}).get("master", "").lower().endswith((".wav", ".wave")):
                # a WAV arrived after an MP3-only report: the WAV becomes the master, the MP3 the encode check
                keep_id = prior.get("id")
                if prior["files"]["master"] not in lossy:
                    lossy.append(prior["files"]["master"])
                prior = None
            if prior and not wav:
                rep = prior
                master_rep = prior.get("analysis") or {}
            else:
                master_path = (wav or lossy)[0]
                rep = {"song": name, "files": {"master": master_path}}
                if keep_id:
                    rep["id"] = keep_id
                rep["analysis"] = master_rep = self.analyze(master_path)
                rep["exported"] = time.strftime("%Y-%m-%d %H:%M", time.localtime(os.path.getmtime(master_path)))
            for f in lossy:
                if f == rep["files"]["master"]:
                    continue
                enc = self.encode_check(master_rep, self.analyze(f))
                rep.setdefault("encode", {})[os.path.splitext(f)[1].lower().lstrip(".")] = enc
                rep["files"]["lossy"] = f
            rep.pop("error", None)
            if self.refs is not None and master_rep:
                try:
                    import awk_ref
                    if self.refs.files is None:
                        self.refs.scan()
                    r = awk_ref.auto_compare(master_rep, self.refs, rep["files"]["master"], self.cfg["watch"])
                    if r:
                        rep["reference"] = r
                except Exception as exc:   # matching is extra: never lose the report over it
                    self.log("reference match failed %s: %s" % (exc.__class__.__name__, exc))
        except Exception as exc:  # a broken file must not stop the watcher
            self.log("FAILED %s: %s: %s" % (name, exc.__class__.__name__, exc))
            rep = {"song": name, "files": {"master": files[0]}, "error": "%s: %s" % (exc.__class__.__name__, exc),
                   "exported": time.strftime("%Y-%m-%d %H:%M")}
        rep["key"] = key
        rep["seconds"] = round(self.clock() - t0, 1)
        a = rep.get("analysis") or {}
        enc_w = [("%s encode clips: true peak %.1f dBTP" % (fmt.upper(), e["lossy_true_peak_dbtp"]))
                 for fmt, e in (rep.get("encode") or {}).items() if e.get("lossy_true_peak_dbtp", -99) > 0.0]
        rep["warnings"] = (a.get("warnings") or []) + enc_w + ([rep["error"]] if rep.get("error") else [])
        self.write_report(rep)
        self.log("report %s: %s" % (name, headline(rep)))
        self.notify(name, headline(rep), rep["html"])
        return rep

    def _recent_report(self, key):
        best = None
        for r in self.reports(50):
            if r.get("key") == key and self.clock() - r.get("written", 0) < self.cfg["merge_minutes"] * 60:
                best = r
                break
        return best

    def write_report(self, rep):
        if "id" not in rep:
            rep["id"] = time.strftime("%Y-%m-%d %H%M%S", time.localtime(self.clock())) + " " + _safe(rep["song"])
        rep["written"] = self.clock()
        base = os.path.join(self.dir, rep["id"])
        rep["html"] = base + ".html"
        _atomic(base + ".json", json.dumps(rep, indent=1))
        _atomic(base + ".html", render_html(rep))
        _atomic(os.path.join(self.dir, "latest.json"), json.dumps(rep, indent=1))
        _atomic(os.path.join(self.dir, "index.html"), render_index(self.reports(300)))

    def reports(self, n=20):
        try:
            names = sorted((f for f in os.listdir(self.dir) if f.endswith(".json") and f not in NOT_REPORTS),
                           reverse=True)
        except OSError:
            return []
        out = []
        for f in names[:n]:
            try:
                with open(os.path.join(self.dir, f), encoding="utf-8") as fh:
                    out.append(json.load(fh))
            except (OSError, ValueError):
                continue
        return out

    def run(self):
        self.log("watching %s (reports -> %s)" % (", ".join(self.cfg["watch"]), self.dir))
        while True:
            try:
                self.step()
                self.ref_tick()
            except Exception as exc:
                self.log("loop error %s: %s" % (exc.__class__.__name__, exc))
            time.sleep(self.cfg["poll_seconds"])


def _readable(path):
    try:
        with open(path, "rb") as f:
            f.read(1)
        return True
    except OSError:
        return False


def _safe(name):
    keep = "".join(c if c.isalnum() or c in " -_.()[]" else "_" for c in name).strip()
    return keep[:80] or "export"


def _atomic(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def headline(rep):
    a = rep.get("analysis") or {}
    if rep.get("error") and not a:
        return "analysis failed: " + rep["error"]
    lo = a.get("loudness") or {}
    parts = []
    if lo.get("integrated") is not None:
        parts.append("%.1f LUFS" % lo["integrated"])
    if a.get("true_peak_dbtp") is not None:
        parts.append("%.1f dBTP" % a["true_peak_dbtp"])
    if lo.get("lra") is not None:
        parts.append("LRA %.1f" % lo["lra"])
    n = len(rep.get("warnings") or [])
    parts.append("%d warning%s" % (n, "" if n == 1 else "s") if n else "no warnings")
    return " | ".join(parts)


# ---------------------------------------------------------------- HTML

CSS = """
:root{--bg:#f6f5f2;--fg:#1d1d1f;--mut:#6b6b70;--card:#fff;--line:#e3e1dc;--warn:#b4530a;--ok:#2f7a3b;--acc:#c2410c}
@media (prefers-color-scheme:dark){:root{--bg:#141416;--fg:#ececee;--mut:#9a9aa2;--card:#1d1d21;--line:#2c2c31;--warn:#f59e0b;--ok:#4ade80;--acc:#fb923c}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,Segoe UI,sans-serif}
main{max-width:980px;margin:0 auto;padding:24px 16px 48px}h1{font-size:24px;margin:0 0 2px}h2{font-size:15px;text-transform:uppercase;letter-spacing:.06em;color:var(--mut);margin:28px 0 10px}
.sub{color:var(--mut);font-size:13px;word-break:break-all}.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:10px}
.k{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px}.k b{display:block;font-size:22px;font-variant-numeric:tabular-nums}.k span{color:var(--mut);font-size:12px}
ul.w{list-style:none;padding:0;margin:0}ul.w li{background:var(--card);border:1px solid var(--line);border-left:4px solid var(--warn);border-radius:8px;padding:9px 12px;margin:6px 0}
.okmsg{border-left:4px solid var(--ok)!important}table{width:100%;border-collapse:collapse;background:var(--card);border:1px solid var(--line);border-radius:10px;overflow:hidden}
td,th{padding:8px 12px;border-bottom:1px solid var(--line);text-align:left;font-variant-numeric:tabular-nums}th{color:var(--mut);font-weight:500;font-size:13px}
.bar{height:8px;background:var(--line);border-radius:4px;position:relative}.bar i{position:absolute;left:0;top:0;bottom:0;background:var(--acc);border-radius:4px}
a{color:var(--acc)}
"""


def _kv(label, val, unit=""):
    v = "&ndash;" if val is None else html.escape(("%.1f" % val) if isinstance(val, float) else str(val))
    return '<div class="k"><b>%s<small> %s</small></b><span>%s</span></div>' % (v, unit, html.escape(label))


def render_html(rep):
    e = html.escape
    a = rep.get("analysis") or {}
    lo = a.get("loudness") or {}
    st = a.get("stereo") or {}
    out = ["<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>",
           "<title>%s - master report</title><style>%s</style></head><body><main>" % (e(rep["song"]), CSS),
           "<h1>%s</h1><div class='sub'>%s &middot; exported %s &middot; <a href='index.html'>all reports</a></div>"
           % (e(rep["song"]), e(rep["files"].get("master", "")), e(rep.get("exported", "")))]
    w = rep.get("warnings") or []
    out.append("<h2>Checks</h2><ul class='w'>")
    out += ["<li>%s</li>" % e(x) for x in w] or ["<li class='okmsg'>No problems found.</li>"]
    out.append("</ul>")
    if a:
        out.append("<h2>Loudness &amp; peaks</h2><div class='grid'>")
        out += [_kv("integrated", lo.get("integrated"), "LUFS"), _kv("short-term max", lo.get("short_term_max"), "LUFS"),
                _kv("momentary max", lo.get("momentary_max"), "LUFS"), _kv("loudness range", lo.get("lra"), "LU"),
                _kv("true peak", a.get("true_peak_dbtp"), "dBTP"), _kv("sample peak", a.get("sample_peak_dbfs"), "dBFS"),
                _kv("PLR", a.get("plr_db"), "dB"), _kv("crest", a.get("crest_db"), "dB"),
                _kv("loudest 3 s at", lo.get("loudest_at"), "s"), _kv("duration", a.get("duration_s"), "s")]
        out.append("</div>")
        if st:
            out.append("<h2>Stereo &amp; mono</h2><div class='grid'>")
            out += [_kv("L/R correlation", st.get("correlation")), _kv("low end (<120 Hz) correlation", st.get("low_end_correlation")),
                    _kv("width side/mid", st.get("width_side_to_mid_db"), "dB"), _kv("lost in mono", st.get("mono_loss_lu"), "LU")]
            out.append("</div>")
        bands = (a.get("tonal") or {}).get("bands_db") or {}
        if bands:
            out.append("<h2>Tonal balance</h2><table><tr><th>band</th><th>share of energy</th><th></th></tr>")
            for k, v in bands.items():
                pct = 0 if v is None else max(0.0, min(100.0, 100 * 10 ** (v / 10.0)))
                out.append("<tr><td>%s</td><td>%s dB</td><td style='width:45%%'><div class='bar'><i style='width:%.0f%%'></i></div></td></tr>"
                           % (e(k.replace("_", " ")), "&ndash;" if v is None else "%.1f" % v, pct))
            out.append("<tr><td>tilt</td><td colspan=2>%s dB/octave (1/3-octave levels, 100 Hz&ndash;10 kHz)</td></tr></table>"
                       % (a["tonal"].get("tilt_db_per_oct")))
        sm = a.get("streaming") or {}
        if sm:
            out.append("<h2>On streaming</h2><table><tr><th>platform</th><th>target</th><th>change</th><th></th></tr>")
            for k, v in sm.items():
                out.append("<tr><td>%s</td><td>%s</td><td>%+.1f dB</td><td>%s</td></tr>"
                           % (e(k), "&ndash;" if v["target"] is None else "%.0f LUFS" % v["target"], v["change_db"], e(v["note"])))
            out.append("</table><div class='sub'>Targets as of the analyzer's defaults; platforms change them.</div>")
    for fmt, enc in (rep.get("encode") or {}).items():
        out.append("<h2>%s encode</h2><div class='grid'>" % e(fmt.upper()))
        out += [_kv("true peak after encode", enc.get("lossy_true_peak_dbtp"), "dBTP"),
                _kv("peak rise from encode", enc.get("true_peak_rise_db"), "dB"),
                _kv("clipped runs", enc.get("lossy_clip_runs")), _kv("loudness change", enc.get("loudness_diff_lu"), "LU")]
        out.append("</div>")
    if rep.get("reference"):
        try:
            import awk_ref
            out.append(awk_ref.render_section(rep["reference"]))
        except Exception:
            pass
    if rep.get("error"):
        out.append("<h2>Error</h2><ul class='w'><li>%s</li></ul>" % e(rep["error"]))
    out.append("</main></body></html>")
    return "".join(out)


def render_index(reports):
    e = html.escape
    rows = []
    for r in reports:
        a = r.get("analysis") or {}
        lo = a.get("loudness") or {}
        rows.append("<tr><td><a href='%s.html'>%s</a></td><td>%s</td><td>%s</td><td>%s</td><td>%d</td></tr>" % (
            e(r.get("id", "")), e(r.get("song", "")), e(r.get("exported", "")),
            "&ndash;" if lo.get("integrated") is None else "%.1f" % lo["integrated"],
            "&ndash;" if a.get("true_peak_dbtp") is None else "%.1f" % a["true_peak_dbtp"],
            len(r.get("warnings") or [])))
    return ("<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>Export reports</title><style>%s</style></head><body><main><h1>Export reports</h1>"
            "<div class='sub'>newest first</div><h2>Exports</h2><table><tr><th>song</th><th>exported</th><th>LUFS</th>"
            "<th>dBTP</th><th>warnings</th></tr>%s</table></main></body></html>") % (CSS, "".join(rows))


# ---------------------------------------------------------------- notification

def toast(title, text, link=None, prefix="Export: "):
    """Windows toast via PowerShell (no extra installs). Click opens the report."""
    if os.name != "nt":
        return
    x = lambda s: (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")  # noqa
    launch = (' activationType="protocol" launch="%s"' % x("file:///" + link.replace("\\", "/"))) if link else ""
    xml = ('<toast%s><visual><binding template="ToastGeneric"><text>%s</text><text>%s</text></binding></visual></toast>'
           % (launch, x(prefix + title), x(text)))
    ps = ("[Windows.UI.Notifications.ToastNotificationManager,Windows.UI.Notifications,ContentType=WindowsRuntime]>$null;"
          "[Windows.Data.Xml.Dom.XmlDocument,Windows.Data.Xml.Dom.XmlDocument,ContentType=WindowsRuntime]>$null;"
          "$d=New-Object Windows.Data.Xml.Dom.XmlDocument;$d.LoadXml($env:AWK_TOAST);"
          "$t=[Windows.UI.Notifications.ToastNotification]::new($d);"
          "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("
          "'{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe').Show($t)")
    try:
        subprocess.Popen(["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
                         env=dict(os.environ, AWK_TOAST=xml), creationflags=0x08000000)
    except OSError:
        pass


# ---------------------------------------------------------------- connector macros

def exports_latest(a):
    """{n?:5} -> the newest export reports (headline + warnings + key numbers)."""
    cfg = load_config()
    w = Watcher.__new__(Watcher)
    w.dir = cfg["reports"]
    out = []
    for r in w.reports(int(a.get("n", 5))):
        an = r.get("analysis") or {}
        out.append({"song": r.get("song"), "exported": r.get("exported"), "headline": headline(r),
                    "warnings": r.get("warnings"), "loudness": an.get("loudness"),
                    "true_peak_dbtp": an.get("true_peak_dbtp"), "stereo": an.get("stereo"),
                    "tonal": {"bands_db": (an.get("tonal") or {}).get("bands_db"),
                              "tilt_db_per_oct": (an.get("tonal") or {}).get("tilt_db_per_oct")},
                    "encode": r.get("encode"), "report": r.get("html")})
    return {"reports": out, "folder": cfg["reports"]}


MACROS = {"exports.latest": exports_latest}


# ---------------------------------------------------------------- main

def _single_instance():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", LOCK_PORT))
        s.listen(1)
        return s
    except OSError:
        return None


def main(argv):
    cfg = load_config()
    if "--status" in argv:
        s = _single_instance()
        running = s is None
        if s:
            s.close()
        w = Watcher(cfg, analyze=lambda p: {}, notify=lambda *a: None, log=Log(os.devnull))
        print(json.dumps({"running": running, "config": cfg, "pending": len(w.pending),
                          "latest": [headline(r) + "  <- " + r.get("song", "") for r in w.reports(5)]}, indent=1))
        return 0
    if "--once" in argv:
        f = argv[argv.index("--once") + 1]
        w = Watcher(cfg, log=Log(os.path.join(cfg["reports"], "watch.log"), echo=True))
        rep = w.process(song_key(f), [f])
        print(rep.get("html"))
        return 0 if not rep.get("error") else 1
    if "--backfill" in argv:
        n = int(argv[argv.index("--backfill") + 1])
        w = Watcher(cfg, log=Log(os.path.join(cfg["reports"], "watch.log"), echo=True))
        snap = w.scan() or {}
        groups = {}
        for p, sig in snap.items():
            groups.setdefault(song_key(p), []).append((sig[1], p))
        newest = sorted(groups.values(), key=lambda g: -max(m for m, _ in g))[:n]
        for g in newest:
            w.process(song_key(g[0][1]), sorted(p for _, p in g))
            time.sleep(2)  # gentle on the NAS
        return 0
    lock = _single_instance()
    if lock is None:
        return 0  # already running
    Watcher(cfg).run()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
