# Hardware-free checks

Run the repository checks from its root with:

```powershell
python -m unittest discover -s tests -v
```

The tests use Python's standard library; optional audio-analysis tests also use
NumPy. Without NumPy those tests are skipped; CI installs NumPy so they run. The
suite covers source syntax, controller/profile wiring, connector and MIDI
behavior, audio analysis, mocked FL API behavior, and read-only/dry-run safety.
It does not require FL Studio, a MIDI controller, Arturia's separately licensed
scripts, or ffmpeg. Tests that need Arturia's unbundled KeyLab modules are
skipped unless `AWK_ARTURIA_DIR` points to them.

GitHub Actions runs the suite on Ubuntu with Python 3.10 and 3.14, and parses
`install.ps1` on a standard Windows runner. The PowerShell job uses the parser
only: it does **not** execute the installer, which renames existing FL script
directories to backups and writes to the user's Documents folder. These checks
do not validate FL Studio's runtime API, a physical MIDI controller, Arturia's
proprietary modules, or installer effects; verify those on a supported Windows
system with FL Studio before relying on a real installation.
