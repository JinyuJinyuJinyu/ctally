"""What CTally knows about Claude Code sessions.

CTally's hooks keep one file per session in ~/.claude/ctally.d/<session id>, holding
"<state> <pid> <project name>" (working | done | waiting | limited; anything else means
idle), and a file per running subagent in ~/.claude/ctally.d/.agents/<session id>/. A session
stopped by the plan's usage limit shows as waiting until the limit resets (.limit says when).
A turn I stop by hand (Esc), and agents I kill, get no hook at all, so the transcripts are
what show those. What a waiting session asks the hook keeps in .asks/<session id>, and how
full each session's context is, CTally's status line in .status/<session id>. Each session's name
and directory come from its transcript in ~/.claude/projects/, where it sits in tmux from
its process's environment, and what a workflow is up to from its journal.

The hooks hear of a session only once it does something. Claude Code's own list of its running
sessions, ~/.claude/sessions/, shows the rest: those idle since CTally was set up, or never
sent a prompt. It also says which sessions a terminal has handed to a background job, and
when a session went idle without a word to the hooks.
"""
from __future__ import annotations

import json
import math
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import NamedTuple

from . import system

STATE_DIR = Path(os.environ.get("CTALLY_STATE_DIR") or Path.home() / ".claude" / "ctally.d")
PROJECTS_DIR = Path(os.environ.get("CTALLY_PROJECTS_DIR") or Path.home() / ".claude" / "projects")
REGISTRY_DIR = Path(os.environ.get("CTALLY_SESSIONS_DIR") or Path.home() / ".claude" / "sessions")


class State(Enum):
    WORKING = "working"
    WAITING = "waiting"
    DONE = "done"
    IDLE = "idle"

    @property
    def urgency(self) -> int:
        """How loudly this state asks for me; decides who survives the row cap."""
        return {State.WAITING: 3,   # blocked on me; that session cannot proceed
                State.DONE: 2,      # finished, wants my next instruction
                State.WORKING: 1,   # busy, needs nothing
                State.IDLE: 0}[self]

    @classmethod
    def parse(cls, word: str) -> State:
        try:
            return cls(word.lower())
        except ValueError:
            return cls.IDLE


# Most urgent first: the order counts are listed in.
BY_URGENCY = [State.WAITING, State.WORKING, State.DONE, State.IDLE]


@dataclass(frozen=True)
class Phase:
    """One phase of a workflow, as far as it has got."""
    name: str                   # "Verify"
    started: int                # its agents set off so far
    done: int                   # and of those, finished


@dataclass(frozen=True)
class Member:
    """One subagent at work."""
    what: str                   # its label in a workflow, "verify:auth", or what it was asked to do
    kind: str = ""              # its type, "Explore", unless one of the general ones
    phase: str = ""             # its workflow's phase, if it's in one


@dataclass(frozen=True)
class Agents:
    """A session's subagents while they run, its own and a workflow's."""
    running: int
    started: int = 0            # a workflow's agents set off so far
    done: int = 0               # and of those, finished
    detail: str | None = None   # the workflow's phase, or what a lone agent was asked to do
    phases: tuple[Phase, ...] = ()      # a workflow's phases, in the order they began
    members: tuple[Member, ...] = ()    # the agents at work, the longest at it first

    def lines(self, limit: int = 8) -> list[str]:
        """A closer look, in words: each phase of a workflow, how far along, and its agents
        still at work; or each agent, and what it's doing. No more than `limit` lines."""
        if self.phases:
            out = []
            for phase in self.phases:
                busy = [m.what for m in self.members if m.phase == phase.name]
                out.append(f"{phase.name}  {min(phase.done, phase.started)}/{phase.started}"
                           + (f"  ({', '.join(busy)})" if busy else ""))
        else:
            out = [f"{m.kind} · {m.what}" if m.kind and m.kind != m.what else m.what for m in self.members]
        if len(out) > limit:
            out = out[:limit - 1] + [f"+{len(out) - limit + 1} more"]
        return out

    @property
    def summary(self) -> str:
        """"4 agents · Verify\""""
        count = "1 agent" if self.running == 1 else f"{self.running} agents"
        return f"{count} · {self.detail}" if self.detail else count

    @property
    def progress(self) -> str | None:
        """"12/16": a workflow's progress, as far as it has got. A workflow decides as it
        goes how many agents to set off, so the total grows as each phase starts."""
        return f"{min(self.done, self.started)}/{self.started}" if self.started else None


@dataclass(frozen=True)
class Ask:
    """What a session waiting on me asks, as its PermissionRequest hook heard it: a tool to
    allow, questions to answer, or a plan to approve."""
    kind: str                       # "tool", "question" or "plan"
    summary: str                    # one line: "Allow Bash(npm publish)?", "Which colour do you prefer?"
    detail: str = ""                # more of it, for hovering
    options: tuple[str, ...] = ()   # a question's choices, as Claude put them


@dataclass(frozen=True)
class Session:
    """One session as the indicator needs to see it."""
    id: str
    state: State
    label: str                      # project folder name, from the hook or Claude Code's list
    pid: int = 0                    # the claude process I see it in, from the same: for a
                                    # background job, the terminal showing it
    title: str | None = None        # session name, from the transcript or session index
    path: str | None = None         # directory the session started in, from the transcript (or the list)
    tmux: str | None = None         # where it sits in tmux, "report:0.2", if it runs there
    agents: Agents | None = None    # its subagents, while any run
    limited: bool = False           # waiting on the plan's usage limit, not on me
    ask: Ask | None = None          # what it's waiting on me for, when it's known
    context: Context | None = None  # how full its context is, once Claude Code has said
    source: str = "claude"          # which CLI owns the session
    owner_pid: int = 0              # Codex's server; separate from the terminal showing it


# MARK: Stopping by hand

# What Claude Code writes in a transcript when I press Esc: "[Request interrupted by user]", or
# "…by user for tool use]" when a tool was running. A subagent's transcript gets it too.
INTERRUPTED = "[Request interrupted by user"
# What a command I run in Claude Code leaves, /compact or a "!" shell command, say: nothing
# that starts Claude on a turn (and a command that does, starts it with a hook).
COMMANDS = ("/", "<command-", "<local-command-", "<bash-")


def _records(tail: bytes):
    """A transcript's records, newest first. The first line of a stretch read from the
    middle may be cut short, and simply won't parse."""
    for line in reversed(tail.split(b"\n")):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            yield record


def _texts(record: dict) -> list[str]:
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return [content]
    if isinstance(content, list):
        return [part.get("text") or "" for part in content if isinstance(part, dict) and part.get("type") == "text"]
    return []


def _when(record: dict) -> float | None:
    """A record's time ("2026-10-07T10:28:25.991Z"), in seconds since the epoch."""
    try:
        return datetime.fromisoformat(str(record["timestamp"]).replace("Z", "+00:00")).timestamp()
    except (KeyError, ValueError):
        return None


def stop_in(tail: bytes) -> float | None:
    """When the session's turn was stopped by hand, if the end of its transcript says so and
    nothing has happened since: Esc pressed, its agents killed, or the conversation moved on
    to another session id (which this one will never hear of again). None otherwise."""
    for record in _records(tail):
        if record.get("isSidechain"):
            continue
        kind = record.get("type")
        if kind == "continued-in" or (kind == "system" and record.get("subtype") == "agents_killed"):
            return _when(record)
        if kind == "assistant":
            return None                     # Claude answered after any stop
        if kind == "user" and not record.get("isMeta") and not record.get("isVisibleInTranscriptOnly"):
            texts = _texts(record)
            if any(text.startswith(INTERRUPTED) for text in texts):
                return _when(record)
            if texts and all(text.lstrip().startswith(COMMANDS) for text in texts):
                continue
            return None                     # a prompt, or a tool's result: the turn went on
    return None


def cut_short(tail: bytes) -> bool:
    """Whether a subagent's transcript ends with the agent stopped: interrupted (killed, or
    Esc pressed while it ran), or given up on an API error such as the usage limit."""
    for record in _records(tail):
        kind = record.get("type")
        if kind == "assistant":
            return bool(record.get("isApiErrorMessage"))
        if kind == "user" and not record.get("isMeta"):
            return any(text.startswith(INTERRUPTED) for text in _texts(record))
    return False


# MARK: What a session asks

def _line(text, limit: int = 160, markdown: bool = False) -> str:
    """The first line with anything on it, shortened past a limit; from prose, without
    Markdown's marks."""
    for line in str(text or "").splitlines():
        line = line.strip()
        if markdown:
            line = line.lstrip("#>*-+• ").replace("**", "").replace("`", "").strip()
        if line:
            return line if len(line) <= limit else line[:limit - 1].rstrip() + "…"
    return ""


def _place(path: str, cwd: str) -> str:
    """A file the way Claude Code names it: inside the session's folder, from there."""
    if cwd and path.startswith(cwd.rstrip("/") + "/"):
        return path[len(cwd.rstrip("/")) + 1:]
    home = str(Path.home())
    return "~" + path[len(home):] if path.startswith(home + "/") else path


# The input that says best what each tool is about to do.
ARGUMENT = {"Bash": "command", "Glob": "pattern", "Grep": "pattern", "WebFetch": "url", "WebSearch": "query",
            "Task": "description", "Agent": "description"}
PATHS = ("file_path", "notebook_path", "path")


def ask_from(record: dict) -> Ask | None:
    """What a PermissionRequest is about, in words: the tool and what it's given, as Claude
    Code shows it ("Bash(npm publish)"); the first question; or the plan's first line."""
    tool = record.get("tool_name")
    given = record.get("tool_input")
    if not isinstance(tool, str) or not tool:
        return None
    given = given if isinstance(given, dict) else {}
    cwd = record.get("cwd") if isinstance(record.get("cwd"), str) else ""

    if tool == "AskUserQuestion":
        questions = [q for q in given.get("questions") or [] if isinstance(q, dict) and q.get("question")]
        if not questions:
            return None
        lines = []
        for question in questions:
            labels = [str(o["label"]) for o in question.get("options") or [] if isinstance(o, dict) and o.get("label")]
            lines.append(_line(question["question"], markdown=True) + ("\n    " + " · ".join(labels) if labels else ""))
        first = questions[0]
        more = f" (+{len(questions) - 1} more)" if len(questions) > 1 else ""
        options = tuple(str(o["label"]) for o in first.get("options") or [] if isinstance(o, dict) and o.get("label"))
        return Ask("question", _line(first["question"], markdown=True) + more, "\n".join(lines), options)

    if tool == "ExitPlanMode":
        plan = str(given.get("plan") or "")
        lines = [line for line in (_line(text, 100, markdown=True) for text in plan.splitlines()) if line]
        return Ask("plan", "Approve the plan: " + (lines[0] if lines else "…"), "\n".join(lines[:8]))

    name = tool
    if tool.startswith("mcp__") and tool.count("__") >= 2:
        _, server, name = tool.split("__", 2)
        name = f"{server} · {name}"
    key = ARGUMENT.get(tool)
    value = given.get(key) if key else next((given[k] for k in PATHS if isinstance(given.get(k), str)), None)
    if not isinstance(value, str):
        value = next((v for v in given.values() if isinstance(v, str) and v.strip()), "")
    if key is None and any(isinstance(given.get(k), str) for k in PATHS):
        value = _place(value, cwd)
    argument = _line(value, 120)
    detail = "\n".join(line for line in str(value).splitlines()[:8] if line.strip())
    description = given.get("description") if tool == "Bash" else None
    if isinstance(description, str) and description.strip():
        detail = f"{_line(description)}\n{detail}"
    return Ask("tool", f"Allow {name}({argument})?" if argument else f"Allow {name}?", detail)


class Notes:
    """A folder of notes about sessions, one JSON file each by session id, kept beside the state
    files: what each waiting session asks (.asks, from the hook), what Claude Code last told its
    status line (.status). Cheap to ask every poll: a note is read again only when it changes,
    and made into what's wanted of it by `parse`."""

    def __init__(self, directory: Path, parse):
        self.dir = directory
        self.parse = parse
        self.cache: dict[str, tuple] = {}       # id -> ((modified, size), what parse made of it)

    def get(self, sid: str):
        path = self.dir / sid
        try:
            stat = path.stat()
        except OSError:
            self.cache.pop(sid, None)
            return None
        key = (stat.st_mtime, stat.st_size)
        known = self.cache.get(sid)
        if known and known[0] == key:
            return known[1]
        try:
            record = json.loads(path.read_bytes())
        except (OSError, ValueError):
            record = None
        found = self.parse(record) if isinstance(record, dict) else None
        self.cache[sid] = (key, found)
        return found

    def forget(self, keep: set[str]) -> None:
        self.cache = {k: v for k, v in self.cache.items() if k in keep}


# MARK: How full a session's context is

# As the usage limits: amber getting close, red nearly out.
CONTEXT_WARN, CONTEXT_ALERT = 75, 90


@dataclass(frozen=True)
class Context:
    """How full a session's context window is, as Claude Code last told its status line."""
    percent: float          # used, 0–100
    size: int               # the window, in tokens
    tokens: int             # in it now

    @property
    def level(self) -> int:
        """0 room to spare, 1 getting full, 2 nearly full: Claude Code compacts it soon."""
        return 2 if self.percent >= CONTEXT_ALERT else 1 if self.percent >= CONTEXT_WARN else 0

    @property
    def text(self) -> str:
        """"62%\""""
        return f"{min(max(round(self.percent), 0), 100)}%"

    def describe(self) -> str:
        """"Context 62% full: 124k of 200k tokens\""""
        return f"Context {self.text} full: {_tokens(self.tokens)} of {_tokens(self.size)} tokens"


def _tokens(count: int) -> str:
    """"124k", "1M", "950"."""
    if count >= 1_000_000:
        return f"{count / 1_000_000:.1f}".rstrip("0").rstrip(".") + "M"
    if count >= 1000:
        return f"{round(count / 1000)}k"
    return str(count)


def context_from(record: dict) -> Context | None:
    """From the JSON Claude Code hands its status line: "context_window", with the window's
    size, what's in it now, and the share used. Before the first reply nothing's in it yet.

    Nor is nothing a reading: Claude Code counts from the replies it has had, so a session
    just started on a conversation it resumed says 0% with no tokens, whatever that
    conversation holds, until its next reply."""
    window = record.get("context_window")
    if not isinstance(window, dict):
        return None
    size = window.get("context_window_size")
    if isinstance(size, bool) or not isinstance(size, (int, float)) or size <= 0:
        return None
    current = window.get("current_usage")
    tokens = 0
    if isinstance(current, dict):
        tokens = sum(v for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
                     if isinstance(v := current.get(k), (int, float)) and not isinstance(v, bool))
    percent = window.get("used_percentage")
    if isinstance(percent, bool) or not isinstance(percent, (int, float)):
        if not tokens:
            return None
        percent = 100 * tokens / size
    if not tokens and not percent:
        return None
    return Context(float(percent), int(size), int(tokens))


# MARK: Session names

class Names:
    """Names a session the way Claude Code's own session list does: the title I gave it with
    /rename, else the one Claude generated, plus the directory it started in. Both live in
    the session's transcript, which can run to hundreds of megabytes, so only its ends are
    read: the start once for the directory, the last stretch for the title when it moves."""

    WINDOW = 256 * 1024
    CWD = re.compile(rb'"cwd"\s*:\s*("(?:[^"\\]|\\.)*")')

    @dataclass
    class Entry:
        transcript: Path | None = None
        path: str | None = None
        custom: str | None = None
        generated: str | None = None
        stopped: float | None = None        # when I last stopped its turn, if nothing came after
        modified: float = -1
        last_look: float = 0

    def __init__(self, projects: Path = PROJECTS_DIR):
        self.projects = projects
        self.entries: dict[str, Names.Entry] = {}

    def info(self, sid: str, busy: bool = False) -> tuple[str | None, str | None]:
        """Cheap to call every poll: the transcript is looked at every few seconds at most,
        and read only when it has changed since."""
        entry = self.entries.setdefault(sid, Names.Entry())
        # Claude names a session after its first prompt, so look harder until it has; and
        # while it's busy, so a turn I stop shows as over soon after.
        every = 2 if busy or (entry.custom or entry.generated) is None else 5
        now = time.monotonic()
        if now - entry.last_look >= every:
            entry.last_look = now
            self._refresh(entry, sid)
        return entry.custom or entry.generated, entry.path

    def transcript(self, sid: str) -> Path | None:
        """The session's transcript, once a look for its name has found it."""
        entry = self.entries.get(sid)
        return entry.transcript if entry else None

    def stopped(self, sid: str) -> float | None:
        """When I stopped the session's turn by hand, as its transcript's last look found:
        see stop_in."""
        entry = self.entries.get(sid)
        return entry.stopped if entry else None

    def forget(self, keep: set[str]) -> None:
        self.entries = {k: v for k, v in self.entries.items() if k in keep}

    def _refresh(self, entry: Names.Entry, sid: str) -> None:
        if entry.transcript is None:
            entry.transcript = self._locate(sid)
        if entry.transcript is None:
            return
        try:
            modified = entry.transcript.stat().st_mtime
            if modified == entry.modified:
                return
            entry.modified = modified
            with open(entry.transcript, "rb") as f:
                if entry.path is None:
                    entry.path = self._cwd(f.read(Names.WINDOW), last=False)
                size = f.seek(0, os.SEEK_END)
                f.seek(max(0, size - Names.WINDOW))
                tail = f.read()
        except OSError:
            return
        if entry.path is None:
            entry.path = self._cwd(tail, last=True)
        entry.stopped = stop_in(tail)

        # Newest first; the first line of the window may be cut, and simply won't parse.
        custom = generated = None
        for line in reversed(tail.split(b"\n")):
            if custom is not None and generated is not None:
                break
            if len(line) >= 4096 or b'-title"' not in line:     # title records are tiny
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if record.get("type") == "custom-title" and custom is None:
                custom = record.get("customTitle")
            elif record.get("type") == "ai-title" and generated is None:
                generated = record.get("aiTitle")
        # A window without a title record keeps what an earlier read found.
        if custom:
            entry.custom = custom
        if generated:
            entry.generated = generated

    def _locate(self, sid: str) -> Path | None:
        """Transcripts sit in ~/.claude/projects/<encoded directory>/<session id>.jsonl."""
        try:
            folders = list(self.projects.iterdir())
        except OSError:
            return None
        for folder in folders:
            candidate = folder / f"{sid}.jsonl"
            if candidate.is_file():
                return candidate
        return None

    @staticmethod
    def _cwd(data: bytes, last: bool) -> str | None:
        """The "cwd" field of a transcript record, found by bytes rather than by parsing
        lines that can each be megabytes long."""
        found = list(Names.CWD.finditer(data))
        for match in (reversed(found) if last else found):
            try:
                path = json.loads(match.group(1))
            except ValueError:
                continue
            if path:
                return path
        return None


# MARK: tmux locations

class TmuxLocator:
    """Where each session sits in tmux ("report:0.2"), for its row. Asking tmux means running
    it, so that happens off the main thread, at most every few seconds per session, and the
    answer turns up on a later poll."""

    EVERY = 10      # panes move and get renumbered, rarely

    def __init__(self):
        self.entries: dict[str, list] = {}      # id -> [location, checked, asking]
        self.lock = threading.Lock()
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ctally-tmux")

    def location(self, sid: str, pid: int) -> str | None:
        with self.lock:
            entry = self.entries.setdefault(sid, [None, 0.0, False])
            if not entry[2] and pid > 0 and time.monotonic() - entry[1] >= TmuxLocator.EVERY:
                entry[2] = True
                self.pool.submit(self._look_up, sid, pid)
            return entry[0]

    def forget(self, keep: set[str]) -> None:
        with self.lock:
            self.entries = {k: v for k, v in self.entries.items() if k in keep}

    def _look_up(self, sid: str, pid: int) -> None:
        target = system.tmux_pane(pid)
        found = system.tmux_location(target) if target else None
        with self.lock:
            entry = self.entries.get(sid)
            if entry is not None:               # unless the session has ended meanwhile
                entry[:] = [found, time.monotonic(), False]


# MARK: Subagents

class AgentWatcher:
    """What each session's subagents are up to. The hooks keep a file per running agent in
    ~/.claude/ctally.d/.agents/<session id>/, holding the agent's type: that says how many
    run. Beside the session's transcript, a workflow keeps a journal with a line as each of
    its agents starts (and in which phase) and as each ends, and a plain agent leaves a note
    of what it was asked to do: that says what they're doing.

    An agent I kill, or one cut short by Esc or the usage limit, gets no SubagentStop, so its
    file stays. Its own transcript says it's over (and its note, when I killed it), and it
    counts as gone."""

    EVERY = 2   # a workflow's progress, between agents coming and going
    GENERIC = {"", "general-purpose", "workflow-subagent"}
    MEMBERS = 24    # agents told apart, at most; the rest are only counted

    @dataclass
    class Journal:
        modified: float = -1
        size: int = -1
        phase: str | None = None
        started: int = 0
        done: int = 0
        phases: dict = field(default_factory=dict)      # name -> [started, done], in the order they began
        labels: dict = field(default_factory=dict)      # agent id -> (its label, its phase)

    @dataclass
    class Look:
        folder_modified: float = -1
        last_look: float = 0
        activity: Agents | None = None
        journals: dict = field(default_factory=dict)        # by path
        descriptions: dict = field(default_factory=dict)    # by agent id
        transcripts: dict = field(default_factory=dict)     # by agent id: its path
        over: dict = field(default_factory=dict)            # by agent id: (when read, whether over)
        abandoned: bool = False

    def __init__(self, directory: Path):
        self.dir = directory
        self.looks: dict[str, AgentWatcher.Look] = {}

    def activity(self, sid: str, transcript: Path | None) -> Agents | None:
        """Cheap to call every poll: the agents' folder is one stat, and looked into only
        when an agent has come or gone, or every few seconds while any run."""
        folder = self.dir / sid
        try:
            modified = folder.stat().st_mtime
        except OSError:
            self.looks.pop(sid, None)
            return None
        look = self.looks.setdefault(sid, AgentWatcher.Look())
        now = time.monotonic()
        if modified != look.folder_modified or now - look.last_look >= AgentWatcher.EVERY:
            look.folder_modified = modified
            look.last_look = now
            look.activity = self._examine(folder, transcript, look)
        return look.activity

    def abandoned(self, sid: str) -> bool:
        """Whether the session's turn ended leaving agents to run on, and those have all
        been stopped since: nothing will come back to start Claude again."""
        look = self.looks.get(sid)
        return bool(look and look.abandoned)

    def forget(self, keep: set[str]) -> None:
        self.looks = {k: v for k, v in self.looks.items() if k in keep}

    def _examine(self, folder: Path, transcript: Path | None, look: Look) -> Agents | None:
        look.abandoned = False
        # Dot files are the hook's own notes, not agents.
        try:
            listed = sorted(p for p in os.listdir(folder) if not p.startswith("."))
        except OSError:
            return None
        agents = listed
        if transcript is not None:
            base = transcript.with_suffix("")
            agents = [agent for agent in listed if not self._over(base, agent, look)]
            look.transcripts = {k: v for k, v in look.transcripts.items() if k in listed}
            look.over = {k: v for k, v in look.over.items() if k in listed}
            # The hook's marker: the turn is over, and only these agents kept it going.
            look.abandoned = bool(listed) and not agents and (folder / ".background").exists()
        if not agents:
            return None
        types, since, oldest = {}, {}, float("inf")
        for agent in agents:
            path = folder / agent
            try:
                types[agent] = path.read_text(errors="replace").strip()
                since[agent] = path.stat().st_mtime
                oldest = min(oldest, since[agent])
            except OSError:
                types[agent] = ""
        look.descriptions = {k: v for k, v in look.descriptions.items() if k in types}
        agents = sorted(agents, key=lambda a: (since.get(a, float("inf")), a))      # longest at work first

        running, started, done, detail = len(agents), 0, 0, None
        if transcript is None:
            return Agents(running)
        phases: dict[str, list[int]] = {}
        labels: dict[str, tuple[str, str]] = {}

        if "workflow-subagent" in types.values():
            # The workflows running now: a journal but no final record yet, and written to
            # since the oldest of these agents set off (a run a crash cut short never gets
            # its record).
            runs = base / "subagents" / "workflows"
            live, phase, seen = 0, None, set()
            try:
                names = sorted(n for n in os.listdir(runs) if n.startswith("wf_"))
            except OSError:
                names = []
            for run in names:
                journal = runs / run / "journal.jsonl"
                if (base / "workflows" / f"{run}.json").exists():
                    continue
                try:
                    stat = journal.stat()
                except OSError:
                    continue
                if stat.st_mtime - oldest <= -5:
                    continue
                read = self._read(journal, stat.st_mtime, stat.st_size, look.journals.get(str(journal)))
                look.journals[str(journal)] = read
                seen.add(str(journal))
                live += 1
                started += read.started
                done += read.done
                phase = read.phase or phase
                for name, (begun, ended) in read.phases.items():
                    counts = phases.setdefault(name, [0, 0])
                    counts[0] += begun
                    counts[1] += ended
                labels.update(read.labels)
            look.journals = {k: v for k, v in look.journals.items() if k in seen}
            detail = f"{live} workflows" if live > 1 else phase

        # Each agent at work: its label in a workflow, else what it was asked to do (read once).
        members = []
        for agent in agents[:AgentWatcher.MEMBERS]:
            kind = types.get(agent, "")
            kind = "" if kind in AgentWatcher.GENERIC else kind
            if agent in labels:
                label, in_phase = labels[agent]
                members.append(Member(label or kind or "agent", kind, in_phase))
                continue
            if agent not in look.descriptions:
                description = ""
                try:
                    meta = json.loads((base / "subagents" / f"agent-{agent}.meta.json").read_bytes())
                    description = meta.get("description") or ""
                except (OSError, ValueError, AttributeError):
                    pass
                look.descriptions[agent] = description if isinstance(description, str) else ""
            members.append(Member(look.descriptions[agent] or kind or "agent", kind))
        if len(agents) == 1 and not labels:
            detail = members[0].what if members and members[0].what != "agent" else None
        return Agents(running, started, done, detail,
                      tuple(Phase(name, begun, ended) for name, (begun, ended) in phases.items() if name),
                      tuple(members))

    TAIL = 16 * 1024

    def _over(self, base: Path, agent: str, look: Look) -> bool:
        """Whether an agent the hook still lists has in fact stopped; read again only when
        its transcript or note changes. base is <projects>/<directory>/<session id>/."""
        path = look.transcripts.get(agent)
        if path is None:
            path = base / "subagents" / f"agent-{agent}.jsonl"
            if not path.exists():               # a workflow's agents sit by its run
                path = next(iter((base / "subagents" / "workflows").glob(f"*/agent-{agent}.jsonl")), None)
                if path is None:
                    return False                # nothing written yet
            look.transcripts[agent] = path
        note = path.with_name(f"agent-{agent}.meta.json")
        try:
            stat = path.stat()
            noted = note.stat().st_mtime if note.exists() else 0
        except OSError:
            return False
        key = (stat.st_mtime, stat.st_size, noted)
        known = look.over.get(agent)
        if known and known[0] == key:
            return known[1]
        over = False
        try:
            if noted and json.loads(note.read_bytes()).get("stoppedByUser") is True:
                over = True
            else:
                with open(path, "rb") as f:
                    f.seek(max(0, stat.st_size - AgentWatcher.TAIL))
                    over = cut_short(f.read())
        except (OSError, ValueError, AttributeError):
            pass
        look.over[agent] = (key, over)
        return over

    AGENT_ID = re.compile(rb'"agentId"\s*:\s*"([^"]+)"')

    @staticmethod
    def _read(path: Path, modified: float, size: int, known: Journal | None) -> Journal:
        """A journal's phase (that of the agent started last), how many agents have started
        and ended in all and in each phase, and each one's label, read again only when it has
        grown. Each line is a record whose type comes first; those of agents that ended carry
        their whole result, so only the started ones are parsed, and of the rest only the
        agent's id near the start."""
        if known and known.modified == modified and known.size == size:
            return known
        journal = AgentWatcher.Journal(modified, size)
        try:
            data = path.read_bytes()
        except OSError:
            return journal
        for line in data.split(b"\n"):
            head = line[:32]
            if head.startswith((b'{"type":"result"', b'{"type":"failed"')):
                journal.done += 1
                found = AgentWatcher.AGENT_ID.search(line[:400])
                label = journal.labels.get(found.group(1).decode(errors="replace")) if found else None
                if label and label[1] in journal.phases:
                    journal.phases[label[1]][1] += 1
            elif head.startswith(b'{"type":"started"'):
                journal.started += 1
                try:
                    record = json.loads(line)
                except ValueError:
                    record = {}
                phase = record.get("phase") if isinstance(record.get("phase"), str) else ""
                if phase:
                    journal.phase = phase
                journal.phases.setdefault(phase, [0, 0])[0] += 1
                agent, label = record.get("agentId"), record.get("label")
                if isinstance(agent, str):
                    journal.labels[agent] = (label if isinstance(label, str) else "", phase)
        return journal


# MARK: Claude Code's list of running sessions

class Running(NamedTuple):
    """A session Claude Code lists as running."""
    id: str
    pid: int
    cwd: str
    state: State            # Claude Code's own word for it: busy, waiting on me, or idle
    started: float          # when the process started, Unix time
    updated: float          # when Claude Code last wrote it down: a new state, or a new session id
    changed: float = 0.0    # when its state last changed, if Claude Code says
    job: str | None = None  # a background job's id ("f64ac6b7"), when that's what it is
    parked: str | None = None   # the job a terminal's session went on in, leaving it only to show it
    name: str = ""          # its name in Claude Code's list ("cb5"), which `claude attach` takes too


def _seconds(milliseconds) -> float:
    return milliseconds / 1000 if isinstance(milliseconds, (int, float)) else 0.0


class Registry:
    """Claude Code's list of its running sessions: a file per process, ~/.claude/sessions/
    <pid>.json, with the session's id, folder and status, rewritten as they change (/clear and
    /resume move the process on to a new session id). It lists sessions the hooks haven't heard
    from: idle since CTally was set up, or never sent a prompt.

    Sessions in a terminal count, and background jobs, which Claude Code's daemon runs; not the
    spare processes it starts ahead of need. A terminal's session can go on in a job: the
    session's own id is then done with, and the terminal stays on only to show the job (its
    file names the job as parked there). A file left by a process that has gone, or whose pid
    has passed to another process since, is passed over: Claude Code notes when the process
    started."""

    KINDS = ("interactive", "bg")

    # Its "shell" is idle, with a shell command of its own running.
    STATES = {"busy": State.WORKING, "waiting": State.WAITING}

    def __init__(self, directory: Path | None = None):
        self.dir = directory if directory is not None else REGISTRY_DIR
        self.cache: dict[str, tuple] = {}       # file name -> (modified, size, read)

    def poll(self) -> list[Running]:
        """Cheap to call every poll: only a file that has changed is read again."""
        try:
            names = [n for n in os.listdir(self.dir) if n.endswith(".json")]
        except OSError:
            names = []
        cache, running = {}, []
        for name in names:
            path = self.dir / name
            try:
                stat = path.stat()
            except OSError:
                continue
            known = self.cache.get(name)
            read = known[2] if known and known[:2] == (stat.st_mtime, stat.st_size) else self._read(path)
            cache[name] = (stat.st_mtime, stat.st_size, read)
            if read is not None and Registry._alive(*read):
                running.append(read[0])
        self.cache = cache
        return running

    @staticmethod
    def _read(path: Path) -> tuple[Running, str | None] | None:
        """The session, and when its process started as Claude Code saw it."""
        try:
            record = json.loads(path.read_bytes())
        except (OSError, ValueError):
            return None
        if not isinstance(record, dict) or record.get("kind", "interactive") not in Registry.KINDS or record.get("spare"):
            return None
        sid, pid, cwd = record.get("sessionId"), record.get("pid"), record.get("cwd")
        # The id names files, as the hook's does.
        if not isinstance(sid, str) or not sid or "/" in sid or sid.startswith(".") or not isinstance(pid, int) or pid <= 0:
            return None
        started = _seconds(record.get("startedAt"))
        updated = _seconds(record.get("updatedAt")) or started
        job, parked, name = record.get("jobId"), record.get("parkedJobId"), record.get("name")
        running = Running(sid, pid, cwd if isinstance(cwd, str) else "",
                          Registry.STATES.get(record.get("status"), State.IDLE),
                          started, updated, _seconds(record.get("statusUpdatedAt")) or updated,
                          job if isinstance(job, str) and job else None,
                          parked if isinstance(parked, str) and parked else None,
                          name if isinstance(name, str) else "")
        began = record.get("procStart")
        return running, (str(began) if began is not None else None)

    @staticmethod
    def _alive(running: Running, began: str | None) -> bool:
        if not system.is_alive(running.pid):
            return False
        now = system.started(running.pid)
        return began is None or now is None or now == began


def reconcile(running: list[Running], heard: dict[str, tuple[int, float]]) -> tuple[list[Running], set[str]]:
    """Claude Code's list beside the hooks' files, given each live session's pid and when its
    file was last written. Returns the listed sessions the hooks haven't heard from, and the
    hooks' sessions whose process has since moved on to another (/clear, /resume): a process is
    one session at a time, and of its file and its place in the list, the newer says which.
    One whose session went on in a background job has none of its own any more, whatever it
    still sends the hooks: the job is the session now."""
    listed = {r.pid: r for r in running}
    left = {sid for sid, (pid, modified) in heard.items()
            if pid in listed and listed[pid].id != sid and listed[pid].updated > modified}
    left |= {r.id for r in running if r.parked and r.id in heard and heard[r.id][0] == r.pid}
    pids = {pid for sid, (pid, _) in heard.items() if sid not in left}
    return [r for r in running if r.id not in heard and r.pid not in pids and not r.parked], left


def fronts(running: list[Running], attached: dict[int, str] | None = None) -> dict[str, Running]:
    """Where each background job is on show, by the job's session id: the terminal whose
    session went on in it, or else one running `claude attach` on it (given as pid -> the job
    it names, its id, the start of it, or its name), the way ccsnap brings back a pane that
    showed a job. Its tmux pane and its window are the job's."""
    jobs = {r.job: r.id for r in running if r.job}
    found = {jobs[r.parked]: r for r in running if r.parked in jobs}
    listed = [r for r in running if r.job and r.id not in found]
    for pid, named in sorted((attached or {}).items()):
        job = _named(listed, named.lower())
        if job is not None and job.id not in found:
            found[job.id] = Running("", pid, job.cwd, State.IDLE, 0.0, 0.0)
    return found


def _named(jobs: list[Running], named: str) -> Running | None:
    """The one job an attach names, by id, the start of one, or its name: none if it's unclear."""
    for match in (lambda r: r.job.lower() == named, lambda r: r.job.lower().startswith(named),
                  lambda r: r.name.lower() == named):
        hits = [r for r in jobs if match(r)]
        if hits:
            return hits[0] if len(hits) == 1 else None
    return None


class Viewers:
    """The terminals running `claude attach <job>`. They're found by their command lines, as
    Claude Code's list doesn't name them: off the main thread, at most every few seconds, and
    only while some job has no terminal of its own to show it in."""

    EVERY = 10

    def __init__(self, look=None):
        self.look = look or system.attached
        self.found: dict[int, str] = {}
        self.checked = -math.inf
        self.asking = False
        self.lock = threading.Lock()
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ctally-attach")

    def poll(self) -> dict[int, str]:
        with self.lock:
            if not self.asking and time.monotonic() - self.checked >= Viewers.EVERY:
                self.asking = True
                self.pool.submit(self._look)
            return {pid: job for pid, job in self.found.items() if system.is_alive(pid)}

    def _look(self) -> None:
        try:
            found = self.look()
        except Exception:               # a look gone wrong is no reason to stop looking
            found = {}
        with self.lock:
            self.found, self.checked, self.asking = found, time.monotonic(), False


# MARK: The state directory

class LimitHit(NamedTuple):
    """The usage limit a turn last ran into, as the hook noted it in .limit: what Claude Code
    said, when the limit resets if the status line knew, and on which account, if any was
    signed in."""
    resets_at: float | None
    message: str            # "You've hit your session limit · resets 7:30pm (Australia/Sydney)"
    noted: float            # when it was hit
    account: str | None = None

    @property
    def key(self) -> tuple | None:
        """Which of the usage limits it is, as usage.Limit.key has it, if that's clear."""
        text = self.message.lower()
        return ("session",) if "session limit" in text else ("week",) if "weekly limit" in text else None

    def holds(self, now: float) -> bool:
        """Until it resets; not knowing when, until the hook sees a turn get through."""
        return self.resets_at is None or now < self.resets_at


def stopped_by_hand(names: Names, watcher: AgentWatcher, sid: str, modified: float) -> bool:
    """Whether a session the hooks last left working, or waiting on me, is in fact sitting
    idle because I stopped it: Esc pressed, or its agents killed, after the hooks last wrote
    (modified, give or take the moment between a hook and the transcript), or left only
    stopped agents to wait for. Claude Code runs no hook for either. Look at the session's
    name first, which reads its transcript."""
    if watcher.activity(sid, names.transcript(sid)) is not None:
        return False                    # agents still at work, so the session is too
    return watcher.abandoned(sid) or put_aside(names, sid, modified)


def put_aside(names: Names, sid: str, modified: float) -> bool:
    """Whether I pressed Esc after the hooks last wrote (modified, give or take the moment
    between a hook and the transcript): on a turn, or on what a session asked me. One that
    asked and still has agents at work isn't waiting on me any more, and isn't done either."""
    stopped = names.stopped(sid)
    return stopped is not None and stopped >= modified - 2


def gone_idle(names: Names, watcher: AgentWatcher, sid: str, modified: float, listed: Running | None) -> bool:
    """Whether a session the hooks last left working has gone idle since (modified), as
    Claude Code's list has it: a turn over without a word to the hooks, as a background job's
    can be when it takes a prompt and never answers it. Agents still at work keep it working,
    whatever the list says."""
    if listed is None or listed.state is not State.IDLE or listed.changed <= modified:
        return False
    return watcher.activity(sid, names.transcript(sid)) is None


def read_limit(directory: Path = STATE_DIR) -> LimitHit | None:
    """".limit": "<Unix time it resets, or 0> <what Claude Code said>", then, from a hook that
    knew, a line "account <its id>"."""
    path = directory / ".limit"
    try:
        noted = path.stat().st_mtime
        first, *rest = path.read_text(errors="replace").strip().splitlines() or [""]
    except OSError:
        return None
    resets, _, message = first.partition(" ")
    seconds = int(resets) if resets.isdigit() else 0
    whose = next((line.split()[1] for line in rest if line.startswith("account ") and len(line.split()) == 2), None)
    return LimitHit(float(seconds) if seconds else None, message, noted, whose)


class StateReader:
    """Watches one state file per session, and the folder of running agents beside it; and
    Claude Code's list of running sessions, for those the hooks haven't heard from."""

    STALE_AFTER = 24 * 60 * 60
    # What a hook or status line stopped halfway leaves: the file it was writing, named
    # ".<what it's for>.<its pid>" until renamed into place.
    HALF_MADE = re.compile(r"\..+\.\d+")

    @dataclass(frozen=True)
    class Entry:
        state: State
        pid: int
        label: str
        modified: float
        size: int
        limited: bool = False

        @property
        def alive(self) -> bool:
            return system.is_alive(self.pid, since=self.modified)

    def __init__(self, directory: Path = STATE_DIR, projects: Path = PROJECTS_DIR, registry: Path | None = None,
                 viewers: Viewers | None = None):
        from .codex import CodexReader

        self.dir = directory
        self.codex = CodexReader()
        self.names = Names(projects)
        self.locator = TmuxLocator()
        self.viewers = viewers or Viewers()
        self.watcher = AgentWatcher(directory / ".agents")
        self.asks = Notes(directory / ".asks", ask_from)
        self.contexts = Notes(directory / ".status", context_from)
        self.registry = Registry(registry)
        self.cache: dict[str, StateReader.Entry] = {}
        self.unheard: dict[str, Running] = {}   # sessions only Claude Code's list knows of
        self.listed: dict[tuple[str, int], Running] = {}    # all it lists, by session id and pid
        self.fronts: dict[str, Running] = {}    # background jobs' terminals, by job session id
        self.first_seen: dict[str, float] = {}
        self.last_prune = 0.0
        self.limit: LimitHit | None = None

    def poll(self) -> list[Session]:
        running = self.registry.poll()
        self.listed = {(r.id, r.pid): r for r in running}
        self.fronts = fronts(running)
        if any(r.job and r.id not in self.fronts for r in running):
            self.fronts = fronts(running, self.viewers.poll())
        # A job goes by its terminal's start, so its row stays where that terminal's was.
        started = {r.id: r.started for r in running if r.started}
        started.update((sid, r.started) for sid, r in self.fronts.items() if r.started)
        try:
            names = {n for n in os.listdir(self.dir) if not n.startswith(".")}
        except OSError:
            names = set()
        # One timestamp for the whole sweep: sessions found together tie, and the tie-break
        # on name keeps their order stable instead of set-iteration order. A session Claude
        # Code lists goes by when it started instead, so rows come up oldest first.
        sweep = time.time()
        for name in names:
            path = self.dir / name
            try:
                stat = path.stat()
            except OSError:
                continue
            known = self.cache.get(name)
            # Stat first: only re-read a file that actually moved.
            if known and known.modified == stat.st_mtime and known.size == stat.st_size:
                continue
            entry = self._read(path, stat.st_mtime, stat.st_size)
            if entry is None:
                self.cache.pop(name, None)
            else:
                self.cache[name] = entry
            self.first_seen.setdefault(name, started.get(name, sweep))
        self.cache = {k: v for k, v in self.cache.items() if k in names}

        heard = {n: (e.pid, e.modified) for n, e in self.cache.items() if e.alive}
        unheard, left = reconcile(running, heard)
        self.unheard = {r.id: r for r in unheard}
        for r in unheard:
            self.first_seen.setdefault(r.id, started.get(r.id, sweep))
        self.first_seen = {k: v for k, v in self.first_seen.items() if k in names or k in self.unheard}

        self._prune()
        self.limit = read_limit(self.dir)
        keep = set(self.cache) | set(self.unheard)
        self.names.forget(keep)
        self.locator.forget(keep)
        self.watcher.forget(keep)
        self.asks.forget(keep)
        self.contexts.forget(keep)

        # Oldest session first, so rows never shuffle under me.
        def age(name: str) -> tuple:
            return self.first_seen.get(name, 0), name
        live = [n for n in self.cache if self.cache[n].alive and n not in left] + list(self.unheard)
        codex = self.codex.poll()
        if live or codex:
            return [self._snapshot(n) for n in sorted(live, key=age)] + codex
        # Nothing is running. A finished turn still deserves to be on screen when I come
        # back; a dead session's "working" means only that it was killed.
        return [self._snapshot(n, gone=True) for n in sorted(self.cache, key=age)
                if self.cache[n].state is State.DONE]

    def _snapshot(self, name: str, gone: bool = False) -> Session:
        """`gone`: its process is, so the number in its note leads nowhere, or after a restart
        to whatever process has it now."""
        # Listed but not heard from: the hooks have no note on it, or only one from a process
        # gone since, before the session was resumed in another (after a restart, say).
        if name in self.unheard:
            return self._listed(self.unheard[name])
        entry = self.cache[name]
        state, limited = entry.state, entry.limited
        busy = state in (State.WORKING, State.WAITING) and not limited
        title, path = self.names.info(name, busy=busy)
        if limited and not (self.limit and self.limit.holds(time.time())):
            state, limited = State.DONE, False      # the limit is over; the session just sits
        if busy and stopped_by_hand(self.names, self.watcher, name, entry.modified):
            state = State.DONE
        elif state is State.WORKING and not limited and \
                gone_idle(self.names, self.watcher, name, entry.modified, self.listed.get((name, entry.pid))):
            state = State.DONE
        elif state is State.WAITING and not limited and put_aside(self.names, name, entry.modified):
            state = State.WORKING       # what it asked is dismissed, and its agents work on
        # What it asked counts only while it's still waiting on me for it.
        ask = self.asks.get(name) if state is State.WAITING and not limited else None
        if gone:
            pid, tmux = 0, None
        else:
            # A background job is wherever its terminal is.
            pid = self.fronts[name].pid if name in self.fronts else entry.pid
            tmux = self.locator.location(name, pid)
        return Session(id=name, state=state, label=entry.label, pid=pid,
                       title=title, path=path, tmux=tmux,
                       agents=self.watcher.activity(name, self.names.transcript(name)),
                       limited=limited, ask=ask, context=self.contexts.get(name))

    def _listed(self, running: Running) -> Session:
        """A session only Claude Code's list knows of, in the state it gives, named after the
        folder it started in, or else the one it's in."""
        title, path = self.names.info(running.id, busy=running.state is State.WORKING)
        path = path or running.cwd or None
        pid = self.fronts[running.id].pid if running.id in self.fronts else running.pid
        return Session(id=running.id, state=running.state, label=os.path.basename((path or "").rstrip("/")),
                       pid=pid, title=title, path=path,
                       tmux=self.locator.location(running.id, pid),
                       agents=self.watcher.activity(running.id, self.names.transcript(running.id)),
                       context=self.contexts.get(running.id))

    @staticmethod
    def _read(path: Path, modified: float, size: int) -> StateReader.Entry | None:
        try:
            fields = path.read_text(errors="replace").split()
        except OSError:
            return None
        if not fields:
            return None
        # "<word> <pid> <project name>": the name may itself contain spaces.
        pid = int(fields[1]) if len(fields) > 1 and fields[1].isdigit() else 0
        limited = fields[0] == "limited"
        state = State.WAITING if limited else State.parse(fields[0])
        return StateReader.Entry(state, pid, " ".join(fields[2:]), modified, size, limited)

    def _prune(self) -> None:
        """Sessions killed without a SessionEnd hook leave their file behind, and any
        agents' folder or notes: what they asked, what their status line said; a hook or a
        status line stopped halfway, the file it was writing. A session
        still running keeps its notes however long it sits: the status line tells what's
        news by what each session said last."""
        now = time.time()
        if now - self.last_prune < 60:
            return
        self.last_prune = now
        for name, entry in list(self.cache.items()):
            if not entry.alive and now - entry.modified > StateReader.STALE_AFTER:
                try:
                    (self.dir / name).unlink()
                except OSError:
                    pass
                self.cache.pop(name, None)
                self.first_seen.pop(name, None)
        from . import history                   # it reads this module
        history.prune(self.dir / ".history", now)
        for folder in (self.dir, self.dir / ".usage"):
            try:
                names = [n for n in os.listdir(folder) if StateReader.HALF_MADE.fullmatch(n)]
            except OSError:
                continue
            for name in names:
                path = folder / name
                try:
                    if path.is_file() and now - path.stat().st_mtime > StateReader.STALE_AFTER:
                        path.unlink()
                except OSError:
                    pass
        for kind in (".agents", ".asks", ".status"):
            folder = self.dir / kind
            try:
                names = os.listdir(folder)
            except OSError:
                continue
            for name in names:
                if name in self.cache or name in self.unheard:
                    continue
                path = folder / name
                try:
                    if now - path.stat().st_mtime > StateReader.STALE_AFTER:
                        if path.is_dir():
                            for item in path.iterdir():
                                item.unlink()
                            path.rmdir()
                        else:
                            path.unlink()
                except OSError:
                    pass
