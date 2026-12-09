#!/usr/bin/env python3
"""AppPilot — make any software agent-native, one small harness at a time.

AppPilot wraps real software (today: ffmpeg and SQLite) in a stateful
command-line harness that both humans and AI agents can drive:

* every command can answer in JSON (``--json``) — a machine-readable contract
* ``schema`` prints the full command catalogue as JSON, so an agent can
  discover how to drive the app without guessing
* sessions persist between invocations, and mutating commands can be
  rolled back with ``undo``
* one-shot mode for scripts, interactive REPL mode for humans

Pure Python standard library. The only external tools are the ones being
wrapped (ffmpeg/ffprobe for the ``media`` harness; SQLite is built in).
"""

import copy
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time

VERSION = "1.0.0"


class PilotError(Exception):
    """An error that should be shown to the user/agent, not a traceback."""


# --------------------------------------------------------------------------
# Argument specs
#
# Each command declares its arguments so the engine can parse, validate,
# coerce types, build usage strings, and publish a JSON schema.
#   name     argument name (options are written --name)
#   kind     "str" | "int" | "float" | "flag" | "rest"
#   pos      True = positional, False = --option
#   required missing required arguments are an error
#   default  value used when the argument is not supplied
#   help     one-line description used by `help` and `schema`
# --------------------------------------------------------------------------

def arg(name, kind="str", pos=True, required=False, default=None, help=""):
    return {"name": name, "kind": kind, "pos": pos, "required": required,
            "default": default, "help": help}


def command(summary, args=(), mutates=False):
    """Decorator: register a harness method as an AppPilot command."""
    def deco(fn):
        fn._cmd = {"name": fn.__name__.replace("_", "-"), "summary": summary,
                   "args": list(args), "mutates": mutates}
        return fn
    return deco


def usage_of(cmd):
    parts = []
    for a in cmd["args"]:
        if a["pos"]:
            parts.append(f"<{a['name']}>" if a["required"] else f"[{a['name']}]")
        elif a["kind"] == "flag":
            parts.append(f"[--{a['name']}]")
        else:
            parts.append(f"[--{a['name']} VALUE]")
    return " ".join(parts)


def parse_args(cmd, tokens):
    specs = cmd["args"]
    positionals = [a for a in specs if a["pos"]]
    options = {a["name"]: a for a in specs if not a["pos"]}
    values = {}
    pos_idx = 0
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        # A "rest" positional swallows everything that remains, verbatim.
        if pos_idx < len(positionals) and positionals[pos_idx]["kind"] == "rest":
            values[positionals[pos_idx]["name"]] = " ".join(tokens[i:])
            pos_idx += 1
            i = len(tokens)
            break
        if tok.startswith("--"):
            body = tok[2:]
            if "=" in body:
                name, val = body.split("=", 1)
            else:
                name, val = body, None
            spec = options.get(name)
            if spec is None:
                raise PilotError(f"unknown option --{name}. "
                                 f"Usage: {cmd['name']} {usage_of(cmd)}")
            if spec["kind"] == "flag":
                values[name] = True
            else:
                if val is None:
                    i += 1
                    if i >= len(tokens):
                        raise PilotError(f"option --{name} needs a value")
                    val = tokens[i]
                values[name] = coerce(spec, val)
            i += 1
            continue
        if pos_idx >= len(positionals):
            raise PilotError(f"unexpected argument '{tok}'. "
                             f"Usage: {cmd['name']} {usage_of(cmd)}")
        spec = positionals[pos_idx]
        if spec["kind"] == "rest":
            values[spec["name"]] = " ".join(tokens[i:])
            pos_idx += 1
            i = len(tokens)
            break
        values[spec["name"]] = coerce(spec, tok)
        pos_idx += 1
        i += 1
    for spec in specs:
        if spec["name"] not in values:
            if spec["required"]:
                raise PilotError(
                    f"missing required argument <{spec['name']}>. "
                    f"Usage: {cmd['name']} {usage_of(cmd)}")
            values[spec["name"]] = spec["default"]
    return values


def coerce(spec, raw):
    kind = spec["kind"]
    if kind == "int":
        try:
            return int(raw)
        except ValueError:
            raise PilotError(f"argument {spec['name']} expects a whole "
                             f"number, got '{raw}'")
    if kind == "float":
        try:
            return float(raw)
        except ValueError:
            raise PilotError(f"argument {spec['name']} expects a number, "
                             f"got '{raw}'")
    return raw


# --------------------------------------------------------------------------
# Harnesses
# --------------------------------------------------------------------------

class Harness:
    name = "base"
    title = "Base"
    description = ""

    def __init__(self, session_dir):
        self.session_dir = session_dir
        self.commands = {}
        for attr_name in type(self).__dict__:
            fn = getattr(self, attr_name)
            meta = getattr(fn, "_cmd", None)
            if meta:
                self.commands[meta["name"]] = (meta, fn)

    def default_state(self):
        return {}

    # Undo support ------------------------------------------------------
    def make_token(self, state):
        """Capture whatever is needed to undo one mutating command."""
        return {}

    def on_restore(self, restored_state, token, current_state):
        """Roll back side effects after the engine restores state."""

    def cleanup_token(self, token):
        """Delete token resources (called when an undo entry expires)."""


class Session:
    """Persisted per-harness state plus its undo stack."""

    def __init__(self, harness, session_dir):
        self.harness = harness
        self.dir = session_dir
        os.makedirs(session_dir, exist_ok=True)
        self.file = os.path.join(session_dir, harness.name + ".json")
        self.state = harness.default_state()
        self.undo_stack = []
        if os.path.exists(self.file):
            try:
                with open(self.file) as fh:
                    data = json.load(fh)
                self.state.update(data.get("state", {}))
                self.undo_stack = data.get("undo", [])
            except (ValueError, OSError):
                pass  # corrupt state file: start fresh rather than crash

    def save(self):
        tmp = self.file + ".tmp"
        with open(tmp, "w") as fh:
            json.dump({"state": self.state, "undo": self.undo_stack}, fh,
                      indent=2)
        os.replace(tmp, self.file)


# --------------------------------------------------------------------------
# Engine
# --------------------------------------------------------------------------

BUILTINS = [
    {"name": "help", "summary": "List commands, or describe one command",
     "args": [arg("command", required=False, help="Command to describe")],
     "mutates": False, "builtin": True},
    {"name": "schema", "summary": "Print the full command catalogue "
     "(best with --json) — how agents discover this harness",
     "args": [], "mutates": False, "builtin": True},
    {"name": "state", "summary": "Show the current session state",
     "args": [], "mutates": False, "builtin": True},
    {"name": "undo", "summary": "Roll back the last mutating command",
     "args": [], "mutates": False, "builtin": True},
]


class Engine:
    def __init__(self, harness, session):
        self.harness = harness
        self.session = session

    def catalogue(self):
        items = []
        for meta, _fn in self.harness.commands.values():
            items.append({**meta, "builtin": False})
        items.extend(BUILTINS)
        return items

    def run(self, cmd_name, tokens):
        if cmd_name in ("help", "schema", "state", "undo"):
            return self.run_builtin(cmd_name, tokens)
        entry = self.harness.commands.get(cmd_name)
        if entry is None:
            raise PilotError(
                f"unknown command '{cmd_name}' for harness "
                f"'{self.harness.name}'. Try: {self.harness.name} help")
        meta, fn = entry
        values = parse_args(meta, tokens)
        if not meta["mutates"]:
            return fn(self.session.state, values)
        token = self.harness.make_token(self.session.state)
        self.session.undo_stack.append(
            {"label": cmd_name, "state": copy.deepcopy(self.session.state),
             "token": token})
        if len(self.session.undo_stack) > 25:
            old = self.session.undo_stack.pop(0)
            self.harness.cleanup_token(old.get("token", {}))
        try:
            result = fn(self.session.state, values)
        except Exception:
            self.session.undo_stack.pop()
            self.harness.cleanup_token(token)
            raise
        self.session.save()
        return result

    def run_builtin(self, name, tokens):
        if name == "help":
            target = tokens[0] if tokens else None
            if target:
                for item in self.catalogue():
                    if item["name"] == target:
                        return {"command": item["name"],
                                "summary": item["summary"],
                                "usage": f"{target} {usage_of(item)}".strip(),
                                "mutates": item["mutates"],
                                "args": item["args"]}
                raise PilotError(f"no such command '{target}'")
            return {"harness": self.harness.name,
                    "title": self.harness.title,
                    "commands": [
                        {"name": i["name"], "summary": i["summary"],
                         "usage": f"{i['name']} {usage_of(i)}".strip()}
                        for i in self.catalogue()]}
        if name == "schema":
            return {"harness": self.harness.name,
                    "title": self.harness.title,
                    "description": self.harness.description,
                    "version": VERSION,
                    "commands": self.catalogue()}
        if name == "state":
            return {"harness": self.harness.name, "state": self.session.state,
                    "undo_depth": len(self.session.undo_stack)}
        if name == "undo":
            if not self.session.undo_stack:
                raise PilotError("nothing to undo")
            entry = self.session.undo_stack.pop()
            current = self.session.state
            self.harness.on_restore(entry["state"], entry.get("token", {}),
                                    current)
            self.session.state = entry["state"]
            self.session.save()
            self.harness.cleanup_token(entry.get("token", {}))
            return {"undid": entry["label"],
                    "state": self.session.state}
        raise PilotError(f"unknown builtin '{name}'")


# --------------------------------------------------------------------------
# Output rendering
# --------------------------------------------------------------------------

def _scalar(v):
    if v is None:
        return "—"
    if isinstance(v, bool):
        return "yes" if v else "no"
    if isinstance(v, float):
        return f"{v:.3f}".rstrip("0").rstrip(".")
    return str(v)


def render_human(obj, indent=0):
    pad = "  " * indent
    lines = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, (dict, list)) and v:
                lines.append(f"{pad}{k}:")
                lines.append(render_human(v, indent + 1))
            else:
                lines.append(f"{pad}{k}: {_scalar(v)}")
    elif isinstance(obj, list):
        for item in obj:
            if isinstance(item, (dict, list)) and item:
                lines.append(render_human(item, indent))
            else:
                lines.append(f"{pad}- {_scalar(item)}")
    else:
        lines.append(f"{pad}{_scalar(obj)}")
    return "\n".join(lines)


def emit(result, json_mode):
    if json_mode:
        print(json.dumps({"ok": True, **result}, indent=2))
    else:
        print(render_human(result))


def emit_error(msg, json_mode):
    if json_mode:
        print(json.dumps({"ok": False, "error": msg}, indent=2))
    else:
        print(f"Error: {msg}", file=sys.stderr)


# --------------------------------------------------------------------------
# media harness — drives ffmpeg / ffprobe
# --------------------------------------------------------------------------

def _need_tool(name):
    path = shutil.which(name)
    if not path:
        raise PilotError(f"{name} not found on PATH — install ffmpeg first")
    return path


def _run(cmd, capture=True):
    proc = subprocess.run(cmd, capture_output=capture, text=True)
    if proc.returncode != 0:
        tail = (proc.stderr or "").strip().splitlines()
        detail = tail[-1] if tail else f"exit code {proc.returncode}"
        raise PilotError(f"command failed ({os.path.basename(cmd[0])}): "
                         f"{detail}")
    return proc


def probe_file(path):
    ffprobe = _need_tool("ffprobe")
    proc = _run([ffprobe, "-v", "error", "-show_format", "-show_streams",
                 "-of", "json", path])
    raw = json.loads(proc.stdout)
    fmt = raw.get("format", {})
    summary = {"file": os.path.abspath(path),
               "format": fmt.get("format_name"),
               "duration_seconds": round(float(fmt.get("duration", 0)), 3),
               "size_bytes": int(fmt.get("size", 0)),
               "bit_rate": int(fmt.get("bit_rate", 0))}
    streams = []
    for s in raw.get("streams", []):
        item = {"type": s.get("codec_type"), "codec": s.get("codec_name")}
        if s.get("codec_type") == "video":
            item["width"] = s.get("width")
            item["height"] = s.get("height")
            num, _, den = (s.get("avg_frame_rate") or "0/1").partition("/")
            try:
                item["fps"] = round(int(num) / max(int(den), 1), 2)
            except ValueError:
                item["fps"] = None
        if s.get("codec_type") == "audio":
            item["channels"] = s.get("channels")
            item["sample_rate"] = int(s.get("sample_rate", 0))
        streams.append(item)
    summary["streams"] = streams
    return summary


class MediaHarness(Harness):
    name = "media"
    title = "Media (ffmpeg)"
    description = ("Drive ffmpeg like an app: open a video, probe it, trim, "
                   "thumbnail, gif and rescale — with JSON answers an agent "
                   "can rely on.")

    def default_state(self):
        return {"input": None, "probe": None, "outputs": [],
                "last_output": None}

    def make_token(self, state):
        return {"outputs": list(state.get("outputs", []))}

    def on_restore(self, restored_state, token, current_state):
        keep = set(token.get("outputs", []))
        for path in current_state.get("outputs", []):
            if path not in keep and os.path.exists(path):
                try:
                    os.remove(path)
                except OSError:
                    pass

    # -- helpers ---------------------------------------------------------
    def _input(self, state, values):
        path = values.get("file") or state.get("input")
        if not path:
            raise PilotError("no input file yet — run: media open <file>")
        if not os.path.exists(path):
            raise PilotError(f"file not found: {path}")
        return path

    def _produced(self, state, out, extra):
        state.setdefault("outputs", []).append(out)
        state["last_output"] = out
        return {"output": out, **extra}

    # -- commands --------------------------------------------------------
    @command("Open a media file and remember it as the current input",
             args=[arg("file", required=True, help="Path to the media file")],
             mutates=True)
    def open(self, state, v):
        if not os.path.exists(v["file"]):
            raise PilotError(f"file not found: {v['file']}")
        info = probe_file(v["file"])
        state["input"] = info["file"]
        state["probe"] = info
        state["outputs"] = []
        state["last_output"] = None
        return {"opened": info["file"], "probe": info}

    @command("Probe a file (or the current input) and report its facts",
             args=[arg("file", required=False,
                       help="File to probe; defaults to the current input")])
    def probe(self, state, v):
        return probe_file(self._input(state, v))

    @command("Show the current media session")
    def info(self, state, v):
        return {"input": state.get("input"), "probe": state.get("probe"),
                "outputs": state.get("outputs", []),
                "last_output": state.get("last_output")}

    @command("Cut a clip from the current input",
             args=[arg("start", "float", required=True,
                       help="Start time in seconds"),
                   arg("duration", "float", required=True,
                       help="Clip length in seconds"),
                   arg("out", pos=False, help="Output file "
                       "(default: <name>_trim.mp4)"),
                   arg("copy", "flag", pos=False,
                       help="Fast stream copy instead of re-encoding "
                            "(less precise cuts)")],
             mutates=True)
    def trim(self, state, v):
        ffmpeg = _need_tool("ffmpeg")
        src = self._input(state, v)
        stem = os.path.splitext(os.path.basename(src))[0]
        out = v.get("out") or f"{stem}_trim.mp4"
        cmd = [ffmpeg, "-y", "-ss", str(v["start"]), "-i", src,
               "-t", str(v["duration"])]
        cmd += (["-c", "copy"] if v.get("copy")
                else ["-c:v", "libx264", "-preset", "veryfast",
                      "-c:a", "aac"])
        cmd.append(out)
        _run(cmd)
        info = probe_file(out)
        return self._produced(state, os.path.abspath(out),
                              {"duration_seconds": info["duration_seconds"],
                               "size_bytes": info["size_bytes"]})

    @command("Grab one frame as an image",
             args=[arg("time", "float", required=False, default=1.0,
                       help="Timestamp in seconds"),
                   arg("out", pos=False,
                       help="Output image (default: <name>_thumb.jpg)")],
             mutates=True)
    def thumbnail(self, state, v):
        ffmpeg = _need_tool("ffmpeg")
        src = self._input(state, v)
        stem = os.path.splitext(os.path.basename(src))[0]
        out = v.get("out") or f"{stem}_thumb.jpg"
        _run([ffmpeg, "-y", "-ss", str(v["time"]), "-i", src,
              "-frames:v", "1", "-q:v", "3", out])
        return self._produced(state, os.path.abspath(out),
                              {"size_bytes": os.path.getsize(out)})

    @command("Make an animated GIF from a slice of the current input",
             args=[arg("start", "float", required=True,
                       help="Start time in seconds"),
                   arg("duration", "float", required=True,
                       help="GIF length in seconds"),
                   arg("width", "int", pos=False, default=480,
                       help="GIF width in pixels"),
                   arg("fps", "int", pos=False, default=12,
                       help="GIF frames per second"),
                   arg("out", pos=False,
                       help="Output file (default: <name>.gif)")],
             mutates=True)
    def gif(self, state, v):
        ffmpeg = _need_tool("ffmpeg")
        src = self._input(state, v)
        stem = os.path.splitext(os.path.basename(src))[0]
        out = v.get("out") or f"{stem}.gif"
        filt = (f"fps={v['fps']},scale={v['width']}:-1:flags=lanczos")
        _run([ffmpeg, "-y", "-ss", str(v["start"]), "-i", src,
              "-t", str(v["duration"]), "-vf", filt, out])
        return self._produced(state, os.path.abspath(out),
                              {"size_bytes": os.path.getsize(out)})

    @command("Re-encode the current input at a new width",
             args=[arg("width", "int", required=True, help="Target width"),
                   arg("out", pos=False,
                       help="Output file (default: <name>_<width>w.mp4)")],
             mutates=True)
    def scale(self, state, v):
        ffmpeg = _need_tool("ffmpeg")
        src = self._input(state, v)
        stem = os.path.splitext(os.path.basename(src))[0]
        out = v.get("out") or f"{stem}_{v['width']}w.mp4"
        _run([ffmpeg, "-y", "-i", src, "-vf",
              f"scale={v['width']}:-2", "-c:v", "libx264", "-preset",
              "veryfast", "-c:a", "aac", out])
        info = probe_file(out)
        return self._produced(state, os.path.abspath(out),
                              {"probe": info})

    @command("Measure integrated loudness (EBU R128 / loudnorm analysis)",
             args=[arg("file", required=False,
                       help="File to measure; defaults to the current "
                            "input")])
    def loudness(self, state, v):
        ffmpeg = _need_tool("ffmpeg")
        src = self._input(state, v)
        proc = subprocess.run(
            [ffmpeg, "-i", src, "-af", "loudnorm=print_format=json",
             "-f", "null", "-"], capture_output=True, text=True)
        blocks = re.findall(r"\{[^{}]*\}", proc.stderr or "")
        for block in blocks:
            try:
                data = json.loads(block)
            except ValueError:
                continue
            if "input_i" in data:
                out = {}
                for k, val in data.items():
                    try:
                        out[k] = float(val)
                    except (TypeError, ValueError):
                        out[k] = val
                return {"file": os.path.abspath(src), "loudness": out}
        raise PilotError("no loudness data found (does the file have "
                         "audio?)")


# --------------------------------------------------------------------------
# db harness — drives SQLite
# --------------------------------------------------------------------------

class DbHarness(Harness):
    name = "db"
    title = "Database (SQLite)"
    description = ("Open any SQLite database and work it like an app: "
                   "tables, schemas, read queries and guarded writes — "
                   "answers as data, not terminal noise.")

    def default_state(self):
        return {"path": None}

    def make_token(self, state):
        path = state.get("path")
        if path and os.path.exists(path):
            backups = os.path.join(self.session_dir, "backups")
            os.makedirs(backups, exist_ok=True)
            dest = os.path.join(
                backups, f"db-{int(time.time() * 1000)}.bak")
            shutil.copyfile(path, dest)
            return {"backup": dest}
        return {"backup": None}

    def on_restore(self, restored_state, token, current_state):
        backup = token.get("backup")
        target = restored_state.get("path")
        if backup and target and os.path.exists(backup):
            shutil.copyfile(backup, target)

    def cleanup_token(self, token):
        backup = (token or {}).get("backup")
        if backup and os.path.exists(backup):
            try:
                os.remove(backup)
            except OSError:
                pass

    # -- helpers ---------------------------------------------------------
    def _connect(self, state):
        path = state.get("path")
        if not path:
            raise PilotError("no database open yet — run: db open <file>")
        try:
            conn = sqlite3.connect(path)
        except sqlite3.Error as e:
            raise PilotError(f"cannot open database: {e}")
        return conn

    # -- commands --------------------------------------------------------
    @command("Open (creating if needed) a SQLite database file",
             args=[arg("file", required=True, help="Path to the .db file")],
             mutates=True)
    def open(self, state, v):
        path = os.path.abspath(v["file"])
        try:
            conn = sqlite3.connect(path)
            conn.execute("SELECT name FROM sqlite_master LIMIT 1")
            conn.close()
        except sqlite3.Error as e:
            raise PilotError(f"not a SQLite database: {e}")
        state["path"] = path
        return {"opened": path}

    @command("List tables with their row counts")
    def tables(self, state, v):
        conn = self._connect(state)
        try:
            names = [r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name")]
            out = []
            for name in names:
                count = conn.execute(
                    f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
                out.append({"table": name, "rows": count})
            return {"database": state["path"], "tables": out}
        finally:
            conn.close()

    @command("Show a table's columns",
             args=[arg("table", required=True, help="Table name")])
    def columns(self, state, v):
        conn = self._connect(state)
        try:
            rows = conn.execute(
                f'PRAGMA table_info("{v["table"]}")').fetchall()
            if not rows:
                raise PilotError(f"no such table: {v['table']}")
            cols = [{"name": r[1], "type": r[2], "not_null": bool(r[3]),
                     "primary_key": bool(r[5]),
                     "default": r[4]} for r in rows]
            return {"table": v["table"], "columns": cols}
        finally:
            conn.close()

    @command("Run a read-only query (SELECT / WITH / PRAGMA) — max 100 "
             "rows returned",
             args=[arg("sql", "rest", required=True, help="The SQL query")])
    def query(self, state, v):
        sql = v["sql"].strip().rstrip(";")
        head = re.split(r"\s+", sql, maxsplit=1)[0].lower() if sql else ""
        if head not in ("select", "with", "pragma"):
            raise PilotError("query is read-only — use `exec` for writes")
        conn = self._connect(state)
        try:
            cur = conn.execute(sql)
            cols = [d[0] for d in cur.description or []]
            rows = cur.fetchmany(101)
            truncated = len(rows) > 100
            data = [dict(zip(cols, r)) for r in rows[:100]]
            return {"columns": cols, "rows": data, "row_count": len(data),
                    "truncated": truncated}
        except sqlite3.Error as e:
            raise PilotError(f"SQL error: {e}")
        finally:
            conn.close()

    @command("Run one write statement (INSERT / UPDATE / DELETE / CREATE "
             "...) — undoable via a file backup",
             args=[arg("sql", "rest", required=True,
                       help="The SQL statement")],
             mutates=True)
    def exec(self, state, v):
        sql = v["sql"].strip()
        if not sql:
            raise PilotError("empty statement")
        conn = self._connect(state)
        try:
            cur = conn.execute(sql)
            conn.commit()
            return {"statement": sql, "rows_affected": max(cur.rowcount, 0),
                    "last_row_id": cur.lastrowid}
        except sqlite3.Error as e:
            raise PilotError(f"SQL error: {e}")
        finally:
            conn.close()


HARNESSES = {"media": MediaHarness, "db": DbHarness}


# --------------------------------------------------------------------------
# Entry points
# --------------------------------------------------------------------------

def session_dir():
    return os.environ.get("APPPILOT_HOME") or os.path.join(
        os.getcwd(), ".apppilot")


def make_engine(harness_name):
    cls = HARNESSES.get(harness_name)
    if cls is None:
        raise PilotError(f"unknown harness '{harness_name}'. "
                         f"Available: {', '.join(sorted(HARNESSES))}")
    sdir = session_dir()
    harness = cls(sdir)
    return Engine(harness, Session(harness, sdir))


def list_harnesses(json_mode):
    items = [{"name": cls.name, "title": cls.title,
              "description": cls.description}
             for cls in HARNESSES.values()]
    if json_mode:
        print(json.dumps({"ok": True, "harnesses": items}, indent=2))
    else:
        print("AppPilot harnesses:")
        for i in items:
            print(f"  {i['name']:<8} {i['title']} — {i['description']}")
        print("\nRun: apppilot.py <harness> help")


def repl(engine, json_mode):
    h = engine.harness
    print(f"{h.title} — {h.description}")
    print("Commands: help · schema · state · undo · back")
    while True:
        try:
            line = input(f"{h.name}> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        if not line:
            continue
        if line in ("back", "exit", "quit"):
            return
        try:
            tokens = shlex.split(line)
            result = engine.run(tokens[0], tokens[1:])
            emit(result, json_mode)
        except PilotError as e:
            emit_error(str(e), json_mode)
        except Exception as e:  # keep the REPL alive on surprises
            emit_error(f"unexpected error: {e}", json_mode)


USAGE = """AppPilot — make any software agent-native.

Usage:
  apppilot.py --list                     List available harnesses
  apppilot.py <harness> <command> [args] Run one command
  apppilot.py <harness>                  Interactive mode (REPL)
  apppilot.py --version                  Print the version

Add --json anywhere for machine-readable output (the agent contract).
Sessions live in $APPPILOT_HOME or ./.apppilot — delete that folder to
start a harness completely fresh.
"""


def main(argv):
    json_mode = os.environ.get("APPPILOT_JSON") == "1"
    args = []
    for a in argv:
        if a == "--json":
            json_mode = True
        else:
            args.append(a)
    if not args:
        print(USAGE)
        return 0
    if args[0] in ("--list", "list"):
        list_harnesses(json_mode)
        return 0
    if args[0] == "--version":
        print(VERSION)
        return 0
    if args[0] in ("-h", "--help"):
        print(USAGE)
        return 0
    try:
        engine = make_engine(args[0])
        if len(args) == 1:
            repl(engine, json_mode)
            return 0
        result = engine.run(args[1], args[2:])
        emit(result, json_mode)
        return 0
    except PilotError as e:
        emit_error(str(e), json_mode)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
