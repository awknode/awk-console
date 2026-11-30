"""Mix snapshots, level-matched A/B and gain staging (connector side; FL does the I/O).

Snapshots - the whole mix as a named file you can compare and go back to:
  snap.save {name, plugins?:"awk"|"all"|"none"}   mixer (volume/pan/mute), channel volumes/mutes/
                                                  targets, routing, and plugin parameters
                                                  ("awk" = awk studios + FL stock plugins)
  snap.list {}                                    snapshots of this project
  snap.diff {a, b?:"current"}                     what changed between two snapshots (or now)
  snap.recall {name, apply?:false, parts?:[...]}  dry run = the plan; apply = one undo group
                                                  (the safety pad / undo.agent puts it all back)
  snap.flip {a, b, apply?:true}                   recall whichever of a/b isn't the last recalled

A/B - FL's slot bypass can't be read back from a script, so A/B flips the plugin's own
"Bypass" parameter (every awk studios plugin has one). Plugins with Auto Gain on are already
level-matched; for the rest, ab.match measures the level difference and the FL side moves the
track fader while bypassed so you compare sound, not loudness:
  ab.toggle {track?, slot?}                       focused plugin when no track given (KeyLab A/B too)
  ab.match {track, slot|plugin, ms?:3000, store?:true}   needs playback (loop the loudest part)
  ab.clear {track, slot}

Gain staging - how hard each track's plugins are being hit:
  mix.gainstage {ms?:4000, track_peak_db?:-10, bus_peak_db?:-6, tolerance_db?:2, apply?:false}
  Pre-fader peak = measured track peak - fader. Proposals trim the source channel and move
  the fader back the other way, so the balance stays the same and only the drive into the
  plugins changes. apply:true does that as one undo group.
"""
import json
import os
import re
import time

from awk_paths import DOCUMENTS

call = None


class MixError(Exception):
    pass


def bind(call_fn, error_cls):
    global call, MixError
    call = call_fn
    MixError = error_cls


SNAP_DIR = os.path.join(DOCUMENTS, "Awknode", "Snapshots")
AWK_PLUGINS = ("alleyverb", "chopshop", "dbcomp", "dbvox", "ember", "hoist", "kicknull", "kiln", "patina",
               "salve", "throwback", "throw fx", "vise", "wavetag")
MAX_PARAMS = 400        # skip plugins with more named parameters (Kontakt & co.); keeps a reply < 60 KB
REPORT_DIR = os.path.join(DOCUMENTS, "Awknode", "Reports")
DEFAULT_INSERT = re.compile(r"^insert \d+$", re.I)


# ---------------------------------------------------------------- helpers

def _batch(cmds, size=32):
    out = []
    for i in range(0, len(cmds), size):
        out += call("batch", {"cmds": cmds[i:i + size]})
    return out


def _project():
    info = call("info") or {}
    name = info.get("project_title") or ""
    if not name:
        w = info.get("window_title") or ""
        m = re.search(r"([^\\/]+?)\.flp", w)
        name = m.group(1) if m else ""
    name = re.sub(r"[^\w .()\[\]-]+", "_", name).strip() or "untitled"
    return name[:80]


def _dir(project=None):
    d = os.path.join(SNAP_DIR, project or _project())
    os.makedirs(d, exist_ok=True)
    return d


def _want_plugin(name, mode):
    n = (name or "").strip().lower()
    if mode == "none":
        return False
    if mode == "all":
        return True
    return n.startswith(AWK_PLUGINS) or n.startswith("fruity")


def _safe(name):
    s = re.sub(r"[^\w .()\[\]-]+", "_", str(name)).strip()
    if not s:
        raise MixError("name: a snapshot name")
    return s[:60]


# ---------------------------------------------------------------- capture

def capture(mode="awk"):
    tracks = call("mixer.list")
    chans = call("channels.list")
    targets = {c.get("target") for c in chans if c.get("target") is not None}
    lists = _batch([{"cmd": "plugins.list", "track": t["index"]} for t in tracks], 64)
    plug = {}
    for t, r in zip(tracks, lists):
        if r.get("ok") and r["result"]:
            plug[t["index"]] = r["result"]
    used = [t["index"] for t in tracks
            if t["index"] == 0 or not DEFAULT_INSERT.match(t["name"].strip()) or t["index"] in targets
            or t["index"] in plug]
    routes = {}
    for t, r in zip(used, _batch([{"cmd": "mixer.routes", "track": i} for i in used], 32)):
        if r.get("ok"):
            routes[str(t)] = sorted(d["index"] for d in r["result"]["sends_to"])
    want = [(i, p) for i in used for p in plug.get(i, []) if _want_plugin(p["name"], mode)]
    snaps, skipped = [], []
    for i, p in want:   # one plugin per round trip: FL replies are capped at ~60 KB
        try:
            r = call("plugins.params", {"index": i, "slot": p["slot"], "named": True, "limit": MAX_PARAMS})
        except MixError as exc:
            skipped.append({"track": i, "slot": p["slot"], "name": p["name"], "why": str(exc)})
            continue
        named = r.get("named_count", r["count"])
        if named > MAX_PARAMS:
            skipped.append({"track": i, "slot": p["slot"], "name": p["name"],
                            "why": "%d parameters (over %d)" % (named, MAX_PARAMS)})
            continue
        snaps.append({"track": i, "slot": p["slot"], "name": p["name"],
                      "params": [{"param": q["param"], "name": q["name"], "value": q["value"],
                                  "value_str": q.get("value_str")} for q in r["params"] if str(q["name"]).strip()]})
    keep = set(used)
    return {
        "mixer": [{k: t.get(k) for k in ("index", "name", "vol_norm", "vol_db", "pan", "muted")}
                  for t in tracks if t["index"] in keep],
        "channels": [{k: c.get(k) for k in ("index", "name", "vol_norm", "vol_db", "muted", "target")} for c in chans],
        "routes": routes,
        "plugins": snaps,
        "skipped": skipped,
        "plugin_mode": mode,
    }


def snap_save(a):
    name = _safe(a.get("name") or time.strftime("snap %H%M%S"))
    proj = _project()
    snap = capture(a.get("plugins", "awk"))
    snap.update({"name": name, "project": proj, "saved": time.strftime("%Y-%m-%d %H:%M:%S"), "note": a.get("note")})
    path = os.path.join(_dir(proj), name + ".json")
    if os.path.exists(path) and not a.get("overwrite"):
        raise MixError("snapshot %r exists (overwrite:true to replace)" % name)
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(snap, f, indent=1)
    os.replace(path + ".tmp", path)
    return {"saved": name, "project": proj, "file": path, "tracks": len(snap["mixer"]),
            "plugins": len(snap["plugins"]), "skipped": snap["skipped"]}


def _load(name, project=None):
    if name == "current":
        return capture()
    path = os.path.join(_dir(project), _safe(name) + ".json")
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        raise MixError("no snapshot %r in %s" % (name, os.path.dirname(path)))


def snap_list(a):
    d = _dir(a.get("project"))
    out = []
    for f in sorted(os.listdir(d)):
        if f.endswith(".json") and not f.startswith("_"):
            try:
                with open(os.path.join(d, f), encoding="utf-8") as fh:
                    s = json.load(fh)
                out.append({"name": s.get("name"), "saved": s.get("saved"), "note": s.get("note"),
                            "plugins": len(s.get("plugins", []))})
            except (OSError, ValueError):
                continue
    return {"project": os.path.basename(d), "snapshots": out, "last_recalled": _state(d).get("last")}


# ---------------------------------------------------------------- diff + recall

def _close(x, y, eps=1e-6):
    if isinstance(x, (int, float)) and isinstance(y, (int, float)) and not isinstance(x, bool):
        return abs(float(x) - float(y)) <= eps
    return x == y


def diff(a, b):
    """Changes needed to go from snapshot a to snapshot b."""
    out = []
    am = {t["index"]: t for t in a["mixer"]}
    for t in b["mixer"]:
        o = am.get(t["index"])
        if o is None:
            continue
        for k, label in (("vol_norm", "volume"), ("pan", "pan"), ("muted", "mute")):
            if not _close(o.get(k), t.get(k)):
                out.append({"kind": "mixer", "what": label, "track": t["index"], "name": t["name"],
                            "from": o.get("vol_db") if k == "vol_norm" else o.get(k),
                            "to": t.get("vol_db") if k == "vol_norm" else t.get(k), "value": t.get(k), "field": k})
    ac = {c["index"]: c for c in a["channels"]}
    for c in b["channels"]:
        o = ac.get(c["index"])
        if o is None or o.get("name") != c.get("name"):
            continue
        for k, label in (("vol_norm", "volume"), ("muted", "mute"), ("target", "mixer target")):
            if not _close(o.get(k), c.get(k)):
                out.append({"kind": "channel", "what": label, "channel": c["index"], "name": c["name"],
                            "from": o.get("vol_db") if k == "vol_norm" else o.get(k),
                            "to": c.get("vol_db") if k == "vol_norm" else c.get(k), "value": c.get(k), "field": k})
    ap = {(p["track"], p["slot"]): p for p in a["plugins"]}
    for p in b["plugins"]:
        o = ap.get((p["track"], p["slot"]))
        if o is None:
            out.append({"kind": "plugin", "what": "missing now", "track": p["track"], "slot": p["slot"],
                        "name": p["name"]})
            continue
        if o["name"] != p["name"]:
            out.append({"kind": "plugin", "what": "different plugin in slot (%s now)" % o["name"],
                        "track": p["track"], "slot": p["slot"], "name": p["name"]})
            continue
        oq = {q["param"]: q for q in o["params"]}
        for q in p["params"]:
            cur = oq.get(q["param"])
            if cur is not None and not _close(cur["value"], q["value"]):
                out.append({"kind": "param", "track": p["track"], "slot": p["slot"], "plugin": p["name"],
                            "param": q["param"], "what": q["name"], "from": cur.get("value_str"),
                            "to": q.get("value_str"), "value": q["value"]})
    ar = a.get("routes") or {}
    for src, dsts in (b.get("routes") or {}).items():
        if src not in ar:
            continue
        for d in sorted(set(dsts) ^ set(ar[src])):
            out.append({"kind": "route", "what": "send", "src": int(src), "dst": d, "value": 1 if d in dsts else 0,
                        "from": d in ar[src], "to": d in dsts})
    return out


def snap_diff(a):
    if not a.get("a"):
        raise MixError("a: snapshot name (b defaults to the current mix)")
    x, y = _load(a["a"]), _load(a.get("b", "current"))
    ch = diff(x, y)
    return {"from": a["a"], "to": a.get("b", "current"), "changes": len(ch), "list": ch[:300]}


def _cmds_for(changes, parts):
    cmds, notes = [], []
    for c in changes:
        k = c["kind"]
        if k == "mixer" and "mixer" in parts:
            if c["field"] == "vol_norm":
                cmds.append({"cmd": "mixer.set_volume", "track": c["track"], "value": c["value"], "unit": "norm"})
            elif c["field"] == "pan":
                cmds.append({"cmd": "mixer.set_pan", "track": c["track"], "value": c["value"]})
            else:
                cmds.append({"cmd": "mixer.mute", "track": c["track"], "value": 1 if c["value"] else 0})
        elif k == "channel" and "channels" in parts:
            if c["field"] == "vol_norm":
                cmds.append({"cmd": "channels.set_volume", "channel": c["channel"], "value": c["value"]})
            elif c["field"] == "muted":
                cmds.append({"cmd": "channels.mute", "channel": c["channel"], "value": 1 if c["value"] else 0})
            elif c["field"] == "target" and "routes" in parts:
                cmds.append({"cmd": "channels.set_target", "channel": c["channel"], "track": c["value"]})
        elif k == "param" and "plugins" in parts:
            cmds.append({"cmd": "plugins.set_param", "index": c["track"], "slot": c["slot"], "param": c["param"],
                         "value": c["value"]})
        elif k == "route" and "routes" in parts:
            cmds.append({"cmd": "mixer.set_route", "src": c["src"], "dst": c["dst"], "value": c["value"]})
        elif k == "plugin":
            notes.append("%s on track %d slot %d: %s (its settings are not recalled)"
                         % (c["name"], c["track"], c["slot"], c["what"]))
    return cmds, notes


def _state(d):
    try:
        with open(os.path.join(d, "_state.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def snap_recall(a):
    name = a.get("name")
    if not name:
        raise MixError("name: the snapshot to go back to")
    parts = set(a.get("parts") or ("mixer", "channels", "plugins"))
    target = _load(name)
    now = capture(target.get("plugin_mode", "awk"))
    ch = diff(now, target)
    cmds, notes = _cmds_for(ch, parts)
    out = {"snapshot": name, "parts": sorted(parts), "changes": len(cmds), "notes": notes,
           "plan": [{k: v for k, v in c.items() if k in ("kind", "what", "track", "channel", "name", "plugin",
                                                         "from", "to", "src", "dst")} for c in ch][:200]}
    if not a.get("apply"):
        out["dry_run"] = True
        return out
    errors = []
    if cmds:
        call("undo.point", {"name": "recall snapshot %s" % name})
        for r, c in zip(_batch(cmds, 32), cmds):
            if not r.get("ok"):
                errors.append({"cmd": c["cmd"], "error": r.get("error")})
    d = _dir()
    with open(os.path.join(d, "_state.json"), "w", encoding="utf-8") as f:
        json.dump({"last": name, "ts": time.time()}, f)
    out.update({"applied": len(cmds) - len(errors), "errors": errors,
                "undo": "tap the safety pad, or fl_call undo.agent"})
    return out


def snap_flip(a):
    x, y = a.get("a"), a.get("b")
    if not x or not y:
        raise MixError("a, b: the two snapshots to flip between")
    last = _state(_dir()).get("last")
    go = y if last == x else x
    return snap_recall({"name": go, "apply": a.get("apply", True), "parts": a.get("parts")})


# ---------------------------------------------------------------- A/B

def _plugin_slot(track, a):
    if "slot" in a:
        return int(a["slot"])
    want = str(a.get("plugin", "")).strip().lower()
    if not want:
        raise MixError("slot or plugin: which effect on the track")
    hits = [p for p in call("plugins.list", {"track": track}) if want in p["name"].strip().lower()]
    if len(hits) != 1:
        raise MixError("plugin %r matched %d slots on track %d" % (a.get("plugin"), len(hits), track))
    return hits[0]["slot"]


def _track(a):
    t = a.get("track")
    if isinstance(t, int) or str(t).isdigit():
        return int(t)
    want = str(t or "").strip().lower()
    hits = [x["index"] for x in call("mixer.list") if x["name"].strip().lower() == want]
    if len(hits) != 1:
        raise MixError("track %r matched %d mixer tracks" % (t, len(hits)))
    return hits[0]


def _sample(track, ms):
    r = call("meters.sample", {"tracks": [track], "ms": ms}, timeout=ms / 1000.0 + 10)
    t = r["tracks"][0]
    avg = t.get("avg_db")
    return (avg if isinstance(avg, (int, float)) else -200.0), t.get("max_db"), r.get("playing")


def ab_match(a):
    track = _track(a)
    slot = _plugin_slot(track, a)
    ms = int(a.get("ms", 3000))
    if not call("transport.status").get("playing"):
        raise MixError("press play first (loop the loudest part), then run ab.match")
    st = call("ab.state", {"index": track, "slot": slot})
    p = st.get("bypass_param", -1)
    if p is None or p < 0:
        raise MixError("%s has no Bypass parameter" % st.get("plugin"))
    was_bypassed = st.get("bypassed")
    auto = call("plugins.find_param", {"index": track, "slot": slot, "query": "auto gain"})
    auto_on = any(str(x.get("value_str", "")).strip().lower() in ("on", "1", "true") or x.get("value", 0) >= 0.5
                  for x in (auto.get("matches", []) if isinstance(auto, dict) else auto))
    try:
        call("plugins.set_param", {"index": track, "slot": slot, "param": p, "value": 0.0})
        on_avg, on_max, _ = _sample(track, ms)
        call("plugins.set_param", {"index": track, "slot": slot, "param": p, "value": 1.0})
        off_avg, off_max, _ = _sample(track, ms)
    finally:
        call("plugins.set_param", {"index": track, "slot": slot, "param": p, "value": 1.0 if was_bypassed else 0.0})
    offset = round(on_avg - off_avg, 2)
    out = {"track": track, "slot": slot, "plugin": st.get("plugin"), "auto_gain_on": auto_on,
           "on_avg_db": on_avg, "bypassed_avg_db": off_avg, "offset_db": offset,
           "note": "levels are the average of FL's peak meter over %d ms each" % ms}
    if abs(offset) < 0.3:
        out["result"] = "already level-matched (within 0.3 dB): no offset stored"
        call("ab.set_offset", {"index": track, "slot": slot, "db": None})
    elif a.get("store", True):
        call("ab.set_offset", {"index": track, "slot": slot, "db": offset})
        out["result"] = "stored: while bypassed the track is raised %+.1f dB so A and B match" % offset
    return out


def ab_toggle(a):
    if a.get("track") is None:
        return call("ab.toggle")
    track = _track(a)
    return call("ab.toggle", {"index": track, "slot": _plugin_slot(track, a)})


def ab_clear(a):
    track = _track(a)
    return call("ab.set_offset", {"index": track, "slot": _plugin_slot(track, a), "db": None})


# ---------------------------------------------------------------- gain staging

def gainstage(a):
    ms = int(a.get("ms", 4000))
    track_t = float(a.get("track_peak_db", -10.0))
    bus_t = float(a.get("bus_peak_db", -6.0))
    tol = float(a.get("tolerance_db", 2.0))
    if not call("transport.status").get("playing"):
        raise MixError("press play on the loudest part of the song, then run mix.gainstage")
    tracks = call("mixer.list")
    chans = call("channels.list")
    feeds = {}
    for c in chans:
        if c.get("target") is not None:
            feeds.setdefault(c["target"], []).append(c)
    used = [t for t in tracks if t["index"] != 0 and (t["index"] in feeds or not DEFAULT_INSERT.match(t["name"].strip()))]
    routes = {}
    for t, r in zip(used, _batch([{"cmd": "mixer.routes", "track": t["index"]} for t in used], 32)):
        if r.get("ok"):
            for d in r["result"]["sends_to"]:
                routes.setdefault(d["index"], []).append(t["index"])
    plug = {}
    for t, r in zip(used, _batch([{"cmd": "plugins.list", "track": t["index"]} for t in used], 64)):
        if r.get("ok"):
            plug[t["index"]] = [p["name"] for p in r["result"]]
    ids = [t["index"] for t in used] + [0]
    res = call("meters.sample", {"tracks": ids, "ms": ms}, timeout=ms / 1000.0 + 10)
    meter = {m["index"]: m for m in res["tracks"]}
    rows, cmds = [], []
    for t in used + [x for x in tracks if x["index"] == 0]:
        i = t["index"]
        m = meter.get(i) or {}
        peak = m.get("max_db")
        fader = t.get("vol_db")
        row = {"index": i, "name": t["name"], "plugins": plug.get(i, []), "peak_db": peak, "fader_db": fader}
        if not isinstance(peak, (int, float)) or peak < -60:
            row["note"] = "silent while sampling"
            rows.append(row)
            continue
        pre = round(peak - (fader if isinstance(fader, (int, float)) else 0.0), 1)
        row["pre_fader_peak_db"] = pre
        if i == 0:
            row["role"] = "master"
            if peak > -0.3:
                row["note"] = "master peaks at %.1f dBFS: leave the limiter some room (aim for -1)" % peak
            rows.append(row)
            continue
        bus = i in routes
        row["role"] = "bus" if bus else "track"
        target = bus_t if bus else track_t
        row["target_db"] = target
        trim = round(target - pre, 1)
        if abs(trim) <= tol:
            row["note"] = "in range"
        elif not plug.get(i):
            row["note"] = "%+.1f dB from target, but no plugins on it: level only matters at the fader" % trim
        else:
            trim = max(-12.0, min(12.0, trim))
            src = feeds.get(i, [])
            row["trim_db"] = trim
            if len(src) == 1 and not bus:
                row["how"] = "channel '%s' %+.1f dB, fader %+.1f dB (balance unchanged)" % (src[0]["name"], trim, -trim)
                cmds += [{"cmd": "channels.set_volume", "channel": src[0]["index"], "delta_db": trim},
                         {"cmd": "mixer.set_volume", "track": i, "delta_db": -trim}]
            else:
                first = plug[i][0]
                row["how"] = ("%+.1f dB into '%s' (its Input/Drive, or a gain plugin first in the chain), "
                              "fader %+.1f dB" % (trim, first, -trim))
            row["note"] = "plugins are hit %s than the target" % ("harder" if trim < 0 else "softer")
        rows.append(row)
    try:
        project = _project()
    except Exception:
        project = ""
    out = {"project": project, "ms": ms, "targets": {"track_peak_db": track_t, "bus_peak_db": bus_t, "tolerance_db": tol},
           "tracks": rows, "proposals": sum(1 for r in rows if "trim_db" in r),
           "auto_applicable": len(cmds) // 2,
           "note": "peaks from FL's meter while playing; pre-fader = peak - fader. Starting points, not rules."}
    if a.get("report", True):
        try:
            out["report"] = gainstage_report(out)
        except OSError as exc:
            out["report_error"] = str(exc)
    if a.get("apply") and cmds:
        call("undo.point", {"name": "gain staging"})
        res = _batch(cmds, 32)
        out["applied"] = sum(1 for r in res if r.get("ok")) // 2
        out["errors"] = [r.get("error") for r in res if not r.get("ok")]
        out["undo"] = "tap the safety pad, or fl_call undo.agent"
    else:
        out["dry_run"] = True
    return out


def _verdict(r):
    if "trim_db" in r:
        return ("hot", "too hot") if r["trim_db"] < 0 else ("cold", "too quiet")
    n = r.get("note") or ""
    if n == "in range":
        return "ok", "good"
    if r.get("role") == "master" and "room" in n:
        return "hot", "close to 0"
    return "info", ""


def gainstage_report(out):
    """HTML page in Documents/Awknode/Reports + a notification that opens it."""
    import html
    try:
        import awk_watch
        css, toast = awk_watch.CSS, awk_watch.toast
    except ImportError:
        css, toast = "", None
    e = html.escape
    f = lambda v: "&ndash;" if not isinstance(v, (int, float)) else "%.1f" % v  # noqa: E731
    proj = out.get("project") or ""
    stamp = time.strftime("%Y-%m-%d %H%M%S")
    rows = []
    order = {"hot": 0, "cold": 1, "ok": 2, "info": 3}
    for r in sorted(out["tracks"], key=lambda r: (r.get("role") == "master", order[_verdict(r)[0]], r["index"])):
        cls, word = _verdict(r)
        rows.append("<tr class='%s'><td>%d</td><td><b>%s</b><div class='sub'>%s</div></td><td>%s</td><td>%s</td>"
                    "<td>%s</td><td><b>%s</b></td><td>%s</td><td><span class='tag'>%s</span> %s</td></tr>" % (
                        cls, r["index"], e(r["name"]), e(", ".join(r.get("plugins") or []) or "no plugins"),
                        e(r.get("role", "")), f(r.get("peak_db")), f(r.get("fader_db")), f(r.get("pre_fader_peak_db")),
                        f(r.get("target_db")), e(word), e(r.get("how") or r.get("note") or "")))
    hot = sum(1 for r in out["tracks"] if _verdict(r)[0] == "hot" and r.get("role") != "master")
    cold = sum(1 for r in out["tracks"] if _verdict(r)[0] == "cold")
    extra = (".tag{font-size:12px;padding:1px 7px;border-radius:9px;background:var(--line)}"
             "tr.hot .tag{background:#b91c1c;color:#fff}tr.cold .tag{background:#1d4ed8;color:#fff}"
             "tr.ok .tag{background:var(--ok);color:#fff}tr.info .tag{display:none}")
    t = out["targets"]
    page = ("<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>Gain staging</title><style>%s%s</style></head><body><main><h1>Gain staging%s</h1>"
            "<div class='sub'>%s &middot; sampled %.1f s while playing &middot; targets: tracks %.0f dBFS, buses %.0f dBFS "
            "peak going into the plugins (&plusmn;%.0f dB)</div>"
            "<h2>Summary</h2><div class='grid'><div class='k'><b>%d</b><span>too hot</span></div>"
            "<div class='k'><b>%d</b><span>too quiet</span></div><div class='k'><b>%d</b><span>fixable automatically</span></div></div>"
            "<h2>Tracks</h2><div style='overflow-x:auto'><table><tr><th>#</th><th>track</th><th>role</th><th>peak</th><th>fader</th>"
            "<th>into plugins</th><th>target</th><th>verdict</th></tr>%s</table></div>"
            "<h2>What to do</h2><ul class='w'><li class='okmsg'>&ldquo;into plugins&rdquo; = the meter peak minus the fader: how hard "
            "the first plugin on the track is hit. Saturators and compressors (Ember, Kiln, Vise, dBcomp) react to that level.</li>"
            "<li class='okmsg'>Ask the agent to <b>apply gain staging</b> to fix the channel-fed tracks in one undo step "
            "(channel one way, fader the other, so the balance doesn't move). Buses: turn the first plugin's Input/Drive by "
            "the amount shown.</li><li class='okmsg'>These are starting points. If a track sounds right hot, leave it.</li></ul>"
            "</main></body></html>") % (
        css, extra, (" &middot; " + e(proj)) if proj else "", e(stamp), out["ms"] / 1000.0, t["track_peak_db"],
        t["bus_peak_db"], t["tolerance_db"], hot, cold, out["auto_applicable"], "".join(rows))
    os.makedirs(REPORT_DIR, exist_ok=True)
    path = os.path.join(REPORT_DIR, "gainstage %s.html" % stamp)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(page)
    with open(os.path.join(REPORT_DIR, "gainstage latest.html"), "w", encoding="utf-8") as fh:
        fh.write(page)
    if toast:
        toast("%d hot, %d quiet" % (hot, cold), "Click for the track list" + ((" - " + proj) if proj else ""),
              link=path, prefix="Gain staging: ")
    return path


MACROS = {
    "snap.save": snap_save, "snap.list": snap_list, "snap.diff": snap_diff, "snap.recall": snap_recall,
    "snap.flip": snap_flip, "ab.match": ab_match, "ab.toggle": ab_toggle, "ab.clear": ab_clear,
    "mix.gainstage": gainstage,
}
