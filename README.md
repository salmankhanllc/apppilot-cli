# AppPilot

**Make any software agent-native — one small harness at a time.**

Today's software is built for humans clicking buttons. Tomorrow's users are
AI agents working from a terminal. AppPilot bridges the gap: it wraps real
software in a **stateful command-line harness** that speaks two languages at
once — friendly text for humans, and strict JSON for agents.

```text
$ apppilot.py media open launch.mp4
opened: /home/you/launch.mp4
probe:
  duration_seconds: 42.5
  ...

$ apppilot.py --json media trim 5 3 --out teaser.mp4
{
  "ok": true,
  "output": "/home/you/teaser.mp4",
  "duration_seconds": 3.04,
  "size_bytes": 812340
}
```

An agent never has to guess: `apppilot.py media schema --json` prints the
complete command catalogue — every command, every argument, every type — as
machine-readable JSON. Sessions persist between calls, and every mutating
command can be rolled back with `undo`.

Pure Python standard library. No pip installs. The only external tool you
need is the software being wrapped (ffmpeg, for the media harness).

## Quick start

Requires **Python 3.10+**. The `media` harness also needs
**ffmpeg + ffprobe** on your PATH (the `db` harness needs nothing —
SQLite is built into Python).

```bash
git clone https://github.com/salmankhanllc/apppilot-cli
cd apppilot-cli

# See the harnesses
python3 apppilot.py --list

# Run the self-contained demo (builds a test video, trims it,
# thumbnails it, measures loudness, and keeps a tiny database)
bash demo.sh
```

Then drive it yourself:

```bash
python3 apppilot.py media open path/to/video.mp4   # remembered in the session
python3 apppilot.py media probe                    # facts about the open file
python3 apppilot.py media trim 2 4                 # 4-second clip from t=2s
python3 apppilot.py media thumbnail 1.5            # frame at 1.5s as .jpg
python3 apppilot.py media gif 0 3 --width 320      # animated GIF
python3 apppilot.py media undo                     # roll back the last change
python3 apppilot.py media                            # ...or just explore in the REPL
```

Outputs land in the current folder. Session state lives in `./.apppilot/`
(or `$APPPILOT_HOME`) — delete that folder to start a harness completely
fresh.

## The agent contract

Every harness guarantees the same four things, so an agent (Claude Code,
Cursor, Codex, a script, anything that can run a command) can drive real
software deterministically:

1. **`--json` on any command** → the answer is one JSON object with
   `"ok": true`, or `"ok": false` plus an `"error"` message and exit
   code 1. No scraping terminal noise.
2. **`schema` command** → the full catalogue: command names, summaries,
   argument names/types/defaults, and which commands mutate state.
3. **Persistent sessions** → `open` once, then refer to "the current
   input" across separate invocations, just like working inside the app.
4. **`undo`** → mutating commands snapshot first. Undo restores the
   session, deletes files the rolled-back media command created, and
   restores a database from a file backup taken before a write.

## Harnesses included

### `media` — ffmpeg as an app

| Command | What it does |
|---|---|
| `open <file>` | Set the current input and probe it |
| `probe [file]` | Duration, size, codecs, resolution, fps, audio |
| `info` | Current session: input, probe, outputs |
| `trim <start> <duration> [--out F] [--copy]` | Cut a clip (re-encode, or fast `--copy`) |
| `thumbnail [time] [--out F]` | Grab one frame as an image |
| `gif <start> <duration> [--width N] [--fps N]` | Animated GIF |
| `scale <width> [--out F]` | Re-encode at a new width |
| `loudness [file]` | Integrated loudness (loudnorm analysis) |

### `db` — SQLite as an app

| Command | What it does |
|---|---|
| `open <file>` | Open (creating if needed) a SQLite database |
| `tables` | Tables with row counts |
| `columns <table>` | Column names, types, keys |
| `query <sql>` | Read-only SELECT / WITH / PRAGMA, up to 100 rows |
| `exec <sql>` | One write statement — backed up first, undoable |

`query` refuses writes and `exec` takes a file backup before running, so
an agent can be trusted with a real database: mistakes roll back.

## How it works

`apppilot.py` is one file with three layers:

* **Engine** — argument specs (so parsing, validation, usage text and the
  JSON schema all come from one declaration), the session store, the undo
  stack, and the human/JSON renderers.
* **Harnesses** — small classes that register commands with a decorator
  and wrap a real backend (`ffmpeg`/`ffprobe` subprocesses, `sqlite3`).
* **REPL + one-shot front ends** — the same commands work interactively
  and from scripts/agents.

Writing a new harness means writing one small class: declare commands,
wrap the tool's real backend, return dicts. The engine handles the rest.

## Roadmap

- More harnesses: image editing, archive tools, a notes/vault harness
- A tiny registry so harnesses can be shared and installed by name
- Per-command dry-run previews for file operations

## Inspiration & attribution

AppPilot is inspired by [**CLI-Anything**](https://github.com/HKUDS/CLI-Anything)
by the HKUDS team — "Making ALL Software Agent-Native" — which showed that
wrapping real software in agent-native CLIs (JSON output, discoverable
commands, stateful sessions) is the bridge between AI agents and the
world's software. All credit for the idea goes to its creators.

**This repository is an original implementation**, written from scratch
in a single dependency-free Python file. It does not contain or copy code
from CLI-Anything; it explores the same idea at a smaller, hackable
scale. Built by [Salman Khan](https://github.com/salmankhanllc) in
Peshawar, Pakistan — a student and self-taught builder making tools that
help people work and earn.

## License

GNU AGPL-3.0 — see [LICENSE](LICENSE). Use it, learn from it, build on
it; if you run a modified version as a service, share your changes back
so the commons stays open.
