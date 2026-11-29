# Hardware-free checks

Run the repository checks from its root with:

```powershell
python -m unittest discover -s tests -v
```

The suite uses only Python's standard library and covers Python syntax, controller
profile JSON and active-profile references, the connector's MCP stdio handshake
and tool listing, MIDI file serialization, and the studio macros' default
read-only dry-run behavior. It does not require FL Studio, a MIDI controller,
Arturia's separately licensed scripts, NumPy, or ffmpeg.

These checks do **not** validate FL Studio's runtime API behavior or execute
`install.ps1`; installation renames existing FL script directories to backups
and writes to the user's Documents folder, so it is intentionally never run as
a test. PowerShell parsing and an install dry-run require a supported Windows
runner and are not covered by this suite. Run the Python tests before using the
installer on a real Windows/FL Studio setup.
