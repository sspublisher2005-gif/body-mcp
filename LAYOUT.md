# Where everything lives

```
body-mcp/
├─ src/body_mcp/       the implementation: 88 MCP tools (20 in the default view)
├─ tests/              390 tests + HTML fixtures - the executable specification
├─ docs/               design decisions, safety, install, BACKLOG, optional software
├─ scripts/            acceptance runs, doctor wrapper, release + benchmark helpers
├─ extension/          MV3 extension + native-messaging bridge (not yet loaded in a real browser)
├─ examples/           usage examples
├─ skills/             the body-mcp-loop skill for coding agents
└─ .github/workflows/  ci.yml (tests on Windows/Linux/macOS x Python 3.11-3.14), publish.yml
```

`dist/`, `runtime/`, `backups/` and `config/` are local working folders and are not
tracked in git. The live config directory is `%USERPROFILE%\.config\body_mcp`
(`permissions.json`, `consent.json`, `memory.db`, `notes/`, `audit.log`,
`bridge.json`).

## Commands (from the repo root, with the venv installed)

```powershell
.\.venv\Scripts\python.exe -m pytest -q          # 390 tests
.\.venv\Scripts\python.exe -m ruff check .       # lint
.\.venv\Scripts\python.exe -m body_mcp.doctor    # what is real here + the next commands
.\.venv\Scripts\python.exe scripts\acceptance_desktop_control.py   # real Notepad, 7 checks
.\.venv\Scripts\python.exe scripts\measure.py    # startup, latency, schema sizes
```

Repository: <https://github.com/sspublisher2005-gif/body-mcp> (MIT). Not yet on
PyPI.
