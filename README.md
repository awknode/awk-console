# Awk Console for FL Studio

Control FL Studio from an **Arturia KeyLab Essential 61 (mk1)**, with knobs and faders that follow whatever plugin you're working on. It can also be driven by **AI agents** (Claude, Codex or anything that speaks MCP).

> **Credit:** With thanks to Nacho (@zorroukk) for ideas from
> [Z's MIDI Console](https://github.com/zorroukk/z-midi-console).

## What you need
- Windows with **FL Studio 2026** (the scripts use FL's Python MIDI scripting).
- An Arturia KeyLab Essential 61 (mk1). Other controllers can use the `generic` profile and *learn* mode.
- *Optional, for AI agents:* Python 3.10 or newer.

## Install
1. Unzip this folder anywhere.
2. Double-click **Install.bat**.
   - It copies two FL scripts into `Documents\Image-Line\FL Studio\Settings\Hardware`. Any older copies are kept as `.backup-<date>`.
   - It finds Arturia's *KeyLab Essential V2* script in your FL Studio install and copies the parts it needs (they're Arturia's, so they aren't shipped here).
   - It puts the agent connector in `Documents\Awknode\Console`.
3. If it says Arturia's script wasn't found, Plugin mode still works. For DAW mode, download the KeyLab Essential FL Studio script from Arturia's KeyLab Essential downloads, unzip it, and run:
   `powershell -ExecutionPolicy Bypass -File install.ps1 -ArturiaDir "C:\path\to\that\folder"`
4. If your FL user-data folder isn't under Documents, add `-FLHardware "X:\...\FL Studio\Settings\Hardware"`.

## Set up FL Studio
**Options → MIDI settings → Input:**

| Port | Controller type | Port number |
|---|---|---|
| Arturia KeyLab Essential 61 (main port) | **Awknode Console** | 10 |
| MIDIIN2 (KeyLab Essential 61) | **Awknode KeyLab Essential** | 11 |

Don't put *Awknode KeyLab Essential* on the main port: the keys stop playing notes.

## Using it
| On the KeyLab | Knobs 1–8 | Faders 1–8 |
|---|---|---|
| **Analog Lab / User 1** (Plugin mode) | controls 1–8 of the plugin you last clicked | controls 9–16 |
| **DAW → Mixer** | mixer pans | mixer volumes |
| **DAW → Channel** | channel-rack pans | channel-rack volumes |

- Knob 9 and fader 9 control the selected mixer track's pan and volume.
- Mode switches automatically depending on which buttons and knobs you use.
- DAW mode also gives you transport (Play acts on release), the main knob, the display, and pads that play FPC.

## AI agents (optional)
The connector is `Documents\Awknode\Console\awk_console.py` (standard-library Python, nothing to install).
- One command: `python awk_console.py call hw.status`
- As an MCP server, add this to your agent's MCP config:
  ```json
  {"mcpServers": {"awk-console": {"command": "python",
    "args": ["C:\\Users\\YOU\\Documents\\Awknode\\Console\\awk_console.py", "mcp"]}}}
  ```
  Tools: `fl_status`, `fl_help`, `fl_call`, `hw_learn`, `hw_map`, `hw_events`, plus `fl_mix_review` and the studio macros.
- The installer records where it put things in `Documents\Awknode\Console\awk_paths.json`, so OneDrive-redirected Documents and `-FLHardware` just work. To point the connector at a different `io` folder anyway, set `AWK_CONSOLE_IO`.

## Troubleshooting
- **Script not in FL's list:** restart FL Studio, then check the folders landed in `...\Settings\Hardware`.
- **Knobs do nothing:** make sure the main port uses *Awknode Console*, then click a plugin window so it's "focused".
- **After editing a script:** use FL's *Reload script* in MIDI settings.

## Export reports (watcher)

Every WAV/MP3 you export into the beats folder (`\\Beast-NAS\HDD\X Drive\Shared\beats` by default) gets a master report in `Documents\Awknode\Exports`, with a Windows pop-up when it's ready (click it to open the report). `index.html` there lists every export.

- Loudness per ITU-R BS.1770-4 / EBU R128 (integrated, short-term and momentary max, LRA), true peak (4x oversampled), PLR, crest, clipping, DC offset, head/tail silence.
- Stereo: correlation, low-end (<120 Hz) correlation, width, loudness lost in mono.
- Tonal balance per band and spectral tilt; how much Spotify / Apple Music / YouTube / Tidal / Amazon would turn it down.
- A WAV and an MP3 of the same song make one report, with what the MP3 encode did to the peaks.
- Runs as the scheduled task *Awknode Export Watcher* (at logon, as you, no admin). Settings: `Documents\Awknode\Exports\watch.json` (folders, thresholds, platform targets). Files already there when it first runs are left alone; `py awk_watch.py --backfill 3` analyses the newest 3 on purpose, `--once FILE` one file, `--status` shows what it's doing.
- Agents: `audio.master {path, ref_path?}` and `exports.latest {n?}` via `fl_call`.

## Reference tracks

Drop songs you want your mixes to sound like into the `references` folder next to the beats folder (`\\Beast-NAS\HDD\X Drive\Shared\references`, created by the watcher; change it with `references` in `Exports\watch.json`). Subfolders are genres (`drill`, `boom bap`, ...). The watcher analyses each one once, slowly (one every 20 s when it is idle), and caches the result in `Exports\references.json`.

Every export report then gets a **Versus references** section: the genre (the beat's own subfolder in beats, else the closest-sounding genre), the closest references, a level-matched 1/3-octave difference curve against what the references themselves vary by, suggested EQ moves (where, how much, Q), and loudness, PLR, loudness range and stereo width per band next to theirs. Ask for a specific comparison any time with `ref.compare {ref:"song name"}` or `{genre:"drill"}`; `ref.list` shows the library and `ref.scan` analyses new references right away.

## Mix snapshots, A/B and gain staging

- **Snapshots:** `snap.save {name}` stores the mix (mixer volume/pan/mute, channel volumes/mutes/targets, routing, and the parameters of awk studios + FL stock plugins; `plugins:"all"` for everything up to 512 parameters) in `Documents\Awknode\Snapshots\<project>`. `snap.diff {a, b?}` shows what changed, `snap.recall {name, apply:true}` goes back as one undo group (tap the safety pad to undo it), `snap.flip {a, b}` swaps between two mixes. Routing is only recalled with `parts:["routes"]`.
- **Mix A/B (KeyLab pad 7):** two whole mixes to flip between, like the A B buttons in the awk plugins. Tap: the mix you're on stays in its slot and the other comes back (the first tap copies this mix to B, so change things and tap to compare). Hold: copy this mix to the other side. Covers mixer volume/pan/mute, channel volume/mute and the settings of awk + FL stock effects; the hint bar says which side you're on, and the safety pad puts a flip back. Kept per project in `io\mix_ab`.
- **A/B (KeyLab pad 8):** flips the focused plugin's own *Bypass* parameter. Plugins with Auto Gain on (Ember, Kiln, Patina, Vise, Throw FX) are already level-matched; for others run `ab.match {track, plugin}` while the loudest part loops, and the track fader is moved by the measured difference while bypassed (and put back after).
- **Gain staging:** `mix.gainstage` (while playing) lists each track's pre-fader peak against a target (-10 dBFS tracks, -6 dBFS buses) and proposes trims that raise or lower the source channel and move the fader the other way, so the balance stays put and only the drive into the plugins changes. `apply:true` does the channel-fed ones as one undo group; buses get a suggestion (their Input/Drive) instead. Each run writes a page to `Documents\Awknode\Reports` (newest is `gainstage latest.html`) and a notification opens it.

## Development

- Edit `fl/AwknodeConsole/device_AwknodeConsole.py`, then run `sh tools/build_keylab.sh` to regenerate the KeyLab copy (never edit `AwknodeConsoleCore.py` by hand).
- Tests (stdlib `unittest`, fake FL API): `python tests/test_console.py`, `test_studio.py`, `test_fixes.py`. The audio tests need numpy and are skipped without it.
- `tests/test_keylab.py` needs Arturia's KeyLab Essential V2 modules, which are not shipped here: set `AWK_ARTURIA_DIR` to a folder that has them.
- `tests/test_fixes.py` also checks that the FL script's `BUILD` matches the connector `VERSION` and that the KeyLab copy is current.

See NOTICE.txt for credits.
