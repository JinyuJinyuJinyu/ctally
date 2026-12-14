"""`ctally status`, `list` and `jump`."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time

import pytest

from conftest import TMUX, dead_pid, sleeper, wait_for

import ctally.cli
from ctally import cli, system

# Notes here are dated as a test needs, older than the processes they name.
pytestmark = pytest.mark.usefixtures("long_lived")


@pytest.fixture
def state(tmp_path, monkeypatch):
    folder = tmp_path / "ctally.d"
    folder.mkdir()
    monkeypatch.setattr(ctally.cli, "STATE_DIR", folder)
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("TMUX_PANE", raising=False)
    return folder


@pytest.fixture
def outside_tmux():
    """Live processes that aren't in tmux, to stand in for claude."""
    env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
    children = []

    def make() -> int:
        child = sleeper(env)
        children.append(child)
        return child.pid

    yield make
    for child in children:
        child.kill()


def write(folder, name: str, text: str, mtime: float | None = None) -> None:
    (folder / name).write_text(text)
    if mtime is not None:
        os.utime(folder / name, (mtime, mtime))


def test_status_counts_most_urgent_first(state, capsys):
    pid = os.getpid()
    for name, word in [("a", "done"), ("b", "working"), ("c", "waiting"), ("d", "done"), ("e", "odd")]:
        write(state, name, f"{word} {pid} p\n")
    write(state, "f", f"working {dead_pid()} p\n")                    # its claude is gone: skipped
    assert cli.main(["status"]) == 0
    assert capsys.readouterr().out == "!1 ▶1 ✓2 ·1\n"
    cli.main(["status", "--tmux"])
    assert capsys.readouterr().out == "#[fg=#ffb329]!1 #[fg=#4accf2]▶1 #[fg=#45e087]✓2 #[fg=#99a6bd]·1#[default]\n"


def test_sessions_the_hooks_have_not_heard_from_count_too(state, own_usage_and_prefs, outside_tmux, capsys):
    registry = own_usage_and_prefs / "sessions"         # what Claude Code lists as running
    registry.mkdir()
    for sid, status in (("x", "idle"), ("y", "busy")):
        pid = outside_tmux()
        (registry / f"{pid}.json").write_text(json.dumps({
            "pid": pid, "sessionId": sid, "cwd": "/work/api", "kind": "interactive", "status": status,
            "procStart": system.started(pid), "startedAt": 1000, "updatedAt": 1000}))
    write(state, "a", f"waiting {os.getpid()} p\n")
    assert cli.main(["status"]) == 0
    assert capsys.readouterr().out == "!1 ▶1 ·1\n"
    cli.main(["list"])
    lines = [line.split() for line in capsys.readouterr().out.splitlines()]
    assert [(line[0], line[-2], line[-1]) for line in lines] == [("waiting", "p", "a"), ("working", "api", "y"),
                                                                 ("idle", "api", "x")]


def test_a_note_from_before_its_pid_passed_on_is_set_aside(state, own_usage_and_prefs, outside_tmux, long_lived,
                                                          monkeypatch):
    """From before a restart, naming a process whose number another has now: the session is
    where Claude Code's list has it."""
    monkeypatch.setattr(system, "started_after", long_lived)        # the real check
    registry = own_usage_and_prefs / "sessions"
    registry.mkdir()
    resumed = outside_tmux()
    (registry / f"{resumed}.json").write_text(json.dumps({
        "pid": resumed, "sessionId": "s", "cwd": "/work/api", "kind": "interactive", "status": "idle",
        "procStart": system.started(resumed), "startedAt": 1000, "updatedAt": 1000}))
    write(state, "s", f"done {os.getpid()} p\n", mtime=system.boot_time() - 3600)
    assert [(s.id, s.state, s.pid) for s in cli.live_sessions()] == [("s", "idle", resumed)]


def test_a_session_gone_on_in_a_background_job_counts_once(state, own_usage_and_prefs, outside_tmux, capsys):
    """Its terminal still sends the hooks a word under the old id; the job, idle since its last
    prompt with no hook to say so, is what counts, and in the terminal's place."""
    registry = own_usage_and_prefs / "sessions"
    registry.mkdir()
    terminal, worker, now = outside_tmux(), outside_tmux(), time.time()
    for pid, record in ((terminal, {"sessionId": "old", "kind": "interactive", "parkedJobId": "j1"}),
                        (worker, {"sessionId": "new", "kind": "bg", "jobId": "j1", "statusUpdatedAt": (now - 5) * 1000})):
        (registry / f"{pid}.json").write_text(json.dumps({
            "pid": pid, "cwd": "/work/api", "status": "idle", "procStart": system.started(pid),
            "startedAt": 1000, "updatedAt": 1000, **record}))
    write(state, "old", f"waiting {terminal} p\n")
    write(state, "new", f"working {worker} p\n", mtime=now - 10)
    assert cli.main(["status"]) == 0
    assert capsys.readouterr().out == "✓1\n"
    assert [(s.id, s.state, s.pid) for s in cli.live_sessions()] == [("new", "done", terminal)]


def test_a_turn_stopped_with_esc_counts_as_done(state, capsys, monkeypatch, tmp_path):
    projects = tmp_path / "projects"
    monkeypatch.setattr(cli, "PROJECTS_DIR", projects)
    now = time.time()
    stopped = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(now - 20))
    (projects / "-w").mkdir(parents=True)
    (projects / "-w" / "a.jsonl").write_text(json.dumps({"type": "user", "timestamp": stopped, "message": {
        "content": [{"type": "text", "text": "[Request interrupted by user]"}]}}) + "\n")
    write(state, "a", f"working {os.getpid()} p\n", mtime=now - 25)
    write(state, "b", f"working {os.getpid()} p\n")
    assert cli.main(["status"]) == 0
    assert capsys.readouterr().out == "▶1 ✓1\n"


def test_limited_sessions_count_as_waiting_but_jump_skips_them(state, capsys, monkeypatch):
    pid = os.getpid()
    write(state, "a", f"limited {pid} a\n")
    write(state, "b", f"waiting {pid} b\n")
    write(state, ".limit", f"{int(time.time()) + 3600} You've hit your session limit\n")
    cli.main(["status"])
    assert capsys.readouterr().out == "!2\n"
    assert [(s.id, s.state) for s in cli.live_sessions()] == [("b", "waiting"), ("a", "limited")]
    monkeypatch.setattr(cli.system, "tmux_pane", lambda pid: system.TmuxPane("tmux", "/sock", "%1"))
    assert cli.jump("%9", None, None) == 1
    assert "next up is b (waiting)" in capsys.readouterr().err
    write(state, ".limit", f"{int(time.time()) - 1} You've hit your session limit\n")    # it has reset
    cli.main(["status"])
    assert capsys.readouterr().out == "!1 ✓1\n"


def test_status_with_nothing(state, capsys):
    cli.main(["status"])
    cli.main(["status", "--tmux"])
    assert capsys.readouterr().out == "\n\n"


def test_list_columns(state, capsys, outside_tmux):
    one, three, none = outside_tmux(), outside_tmux(), outside_tmux()
    write(state, "s-one", f"working {one} api\n", mtime=1000)
    write(state, "s-three", f"working {three} my project\n", mtime=2000)
    write(state, "s-none", f"waiting {none} docs\n")
    for sid, count in (("s-one", 1), ("s-three", 3)):
        folder = state / ".agents" / sid
        folder.mkdir(parents=True)
        for i in range(count):
            (folder / f"a{i}").write_text("Explore")
        (folder / ".background").write_text("")
    (state / ".status").mkdir()
    (state / ".status" / "s-one").write_text(json.dumps({"session_id": "s-one", "context_window": {
        "context_window_size": 200000, "used_percentage": 62,
        "current_usage": {"input_tokens": 4, "cache_creation_input_tokens": 1000, "cache_read_input_tokens": 123000}}}))
    cli.main(["list"])
    lines = capsys.readouterr().out.splitlines()
    assert lines == [
        f"{'waiting':<8} {'-':<16} {'-':<9} {'-':<4} {'docs':<24} s-none",
        f"{'working':<8} {'-':<16} {'1 agent':<9} {'62%':<4} {'api':<24} s-one",
        f"{'working':<8} {'-':<16} {'3 agents':<9} {'-':<4} {'my project':<24} s-three",
    ]


def test_jump_with_nothing_to_do(state, capsys):
    assert cli.main(["jump"]) == 0
    assert capsys.readouterr().out == "CTally: nothing needs you\n"


def test_jump_outside_tmux_names_the_next_one(state, capsys, monkeypatch):
    write(state, "a", f"waiting {os.getpid()} api\n")
    monkeypatch.setattr(cli.system, "tmux_pane", lambda pid: system.TmuxPane("tmux", "/tmp/sock", "%1"))
    assert cli.main(["jump"]) == 1
    assert "next up is api (waiting)" in capsys.readouterr().err


def test_jump_order_and_cycle(state, monkeypatch, capsys, outside_tmux):
    """Waiting first, then done, longest-waiting first; each press moves to the next one
    after the pane I'm on, and wraps."""
    panes = {}
    now = time.time()
    for name, word, age in [("misc", "working", 0), ("done-new", "done", 10), ("wait", "waiting", 5),
                            ("done-old", "done", 50)]:
        pid = outside_tmux()
        panes[pid] = f"%{name}"
        write(state, name, f"{word} {pid} {name}\n", mtime=now - age)
    monkeypatch.setattr(cli.system, "tmux_pane", lambda pid: system.TmuxPane("tmux", "/sock", panes[pid]))
    switched = []

    def run(args, timeout=5):
        if "switch-client" in args:
            switched.append(args[args.index("-t") + 1])
        return ""

    monkeypatch.setattr(cli.system, "run", run)
    current = "%misc"
    for _ in range(4):
        assert cli.jump(current, None, "/sock") == 0
        current = switched[-1]
    assert switched == ["%wait", "%done-old", "%done-new", "%wait"]
    assert "CTally: wait · waiting" in capsys.readouterr().out


def test_jump_refuses_another_server(state, monkeypatch, capsys):
    write(state, "a", f"waiting {os.getpid()} api\n")
    monkeypatch.setattr(cli.system, "tmux_pane", lambda pid: system.TmuxPane("tmux", "/other", "%1"))
    assert cli.jump("%9", None, "/mine") == 1
    assert "on another tmux server" in capsys.readouterr().out


def test_jump_cycles_past_codex_tasks_sharing_a_pane(state, monkeypatch, capsys):
    sessions = [cli.Live(0, 1, "waiting", 10, "codex:one", "first", "codex"),
                cli.Live(0, 2, "waiting", 11, "codex:two", "second", "codex"),
                cli.Live(1, 3, "done", 20, "claude", "third")]
    monkeypatch.setattr(cli, "live_sessions", lambda: sessions)
    monkeypatch.setattr(system, "tmux_pane", lambda pid: system.TmuxPane(
        "tmux", "/sock", "%1" if pid in (10, 11) else "%2"))
    switched = []

    def run(args):
        if "switch-client" in args:
            switched.append(args[args.index("-t") + 1])
        return ""

    monkeypatch.setattr(system, "run", run)
    current = "%9"
    for _ in range(3):
        assert cli.jump(current, None, "/sock") == 0
        current = switched[-1]
    assert switched == ["%1", "%2", "%1"]
    assert capsys.readouterr().out.splitlines() == [
        "CTally: first · waiting", "CTally: third · done", "CTally: first · waiting"]


def test_jump_distinguishes_the_same_pane_id_on_different_servers(state, monkeypatch, capsys):
    sessions = [cli.Live(0, 1, "waiting", 10, "codex:one", "other", "codex"),
                cli.Live(0, 2, "waiting", 11, "codex:two", "current", "codex"),
                cli.Live(1, 3, "done", 20, "claude", "next")]
    targets = {10: system.TmuxPane("tmux", "/other", "%1"),
               11: system.TmuxPane("tmux", "/here", "%1"),
               20: system.TmuxPane("tmux", "/here", "%2")}
    monkeypatch.setattr(cli, "live_sessions", lambda: sessions)
    monkeypatch.setattr(system, "tmux_pane", targets.get)
    calls = []
    monkeypatch.setattr(system, "run", lambda args: calls.append(args) or "")
    assert cli.jump("%1", None, "/here") == 0
    assert calls[0] == [system.tmux_binary() or "tmux", "-S", "/here", "switch-client", "-t", "%2"]
    assert capsys.readouterr().out == "CTally: next · done\n"
    # Wrap to the first local pane even when another server leads the queue.
    assert cli.jump("%2", None, "/here") == 0
    assert calls[-1][-2:] == ["-t", "%1"]
    assert capsys.readouterr().out == "CTally: current · waiting\n"


def attach_client(server, session: str):
    """A real client attached to the private server, in a pseudo-terminal of its own."""
    command = [TMUX, "-L", server.name, "attach-session", "-t", session]
    if sys.platform == "darwin":
        script = ["script", "-q", "/dev/null", *command]
    else:
        script = ["script", "-q", "-c", " ".join(command), "/dev/null"]
    # Its stdin is a pipe we keep open: at end of input `script` would end the client.
    client = subprocess.Popen(script, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, env=server.env)
    server.processes.append(client)
    name = wait_for(lambda: server("list-clients", "-F", "#{client_name}", check=False), timeout=5)
    if not name:
        pytest.skip("couldn't attach a tmux client here")
    return name.splitlines()[0]


@pytest.mark.skipif(not shutil.which("script"), reason="needs script(1) for a client terminal")
def test_jump_switches_a_real_client(state, private_tmux, capsys):
    now = time.time()
    private_tmux.new_session("misc")
    for name in ("api", "web"):
        private_tmux.new_session(name)
    private_tmux.split("api:0")
    targets = {"misc": "misc:0.0", "wait": "api:0.0", "done-old": "api:0.1", "done-new": "web:0.0"}
    words = {"misc": "working", "wait": "waiting", "done-old": "done", "done-new": "done"}
    ages = {"misc": 0, "wait": 1, "done-old": 30, "done-new": 10}
    pane_ids = {}
    for name, target in targets.items():
        write(state, name, f"{words[name]} {private_tmux.pid_in(target)} {name}\n", mtime=now - ages[name])
        pane_ids[private_tmux.pane(target, "#{pane_id}")] = name

    client = attach_client(private_tmux, "misc")
    socket = private_tmux.socket

    def client_pane():
        # Older tmux versions don't support display-message -p with -c.
        clients = private_tmux("list-clients", "-F", "#{client_name} #{pane_id}")
        return dict(line.rsplit(" ", 1) for line in clients.splitlines())[client]

    visited = []
    for _ in range(4):
        current = client_pane()
        assert cli.jump(current, client, socket) == 0
        landed = wait_for(lambda: (pane := client_pane()) != current and pane)
        visited.append(pane_ids.get(landed, landed))
    assert visited == ["wait", "done-old", "done-new", "wait"]
    messages = private_tmux("show-messages", "-t", client)
    assert "CTally: done-old · done" in messages


# MARK: Usage limits

def usage_files(home, five=71, week=49, fable=None):
    """~/.claude.json with the session and the week, and a Fable week if given."""
    import json
    limits = [{"kind": "session", "group": "session", "percent": five, "resets_at": "2099-01-01T08:30:00Z"},
              {"kind": "weekly_all", "group": "weekly", "percent": week, "resets_at": "2099-01-03T22:00:00Z"}]
    if fable is not None:
        limits.append({"kind": "weekly_scoped", "group": "weekly", "percent": fable,
                       "resets_at": "2099-01-03T22:00:00Z", "scope": {"model": {"display_name": "Fable"}}})
    (home / ".claude.json").write_text(json.dumps({"cachedUsageUtilization": {
        "fetchedAtMs": time.time() * 1000 - 120_000, "utilization": {"limits": limits}}}))


def test_status_for_tmux_adds_the_session_and_week(state, capsys, own_usage_and_prefs):
    write(state, "a", f"working {os.getpid()} p\n")
    usage_files(own_usage_and_prefs, five=80, week=49, fable=3)
    cli.main(["status", "--tmux"])
    assert capsys.readouterr().out == ("#[fg=#4accf2]▶1 #[fg=#ffb329]5h 80% #[fg=#99a6bd]7d 49%#[default]\n")
    cli.main(["status"])
    assert capsys.readouterr().out == "▶1\n"                   # the plain counts stay just counts


def test_status_for_tmux_with_usage_switched_off(state, capsys, own_usage_and_prefs):
    from ctally.prefs import Prefs
    usage_files(own_usage_and_prefs, five=95)
    cli.main(["status", "--tmux"])
    assert capsys.readouterr().out == "#[fg=#ff6661]5h 95% #[fg=#99a6bd]7d 49%#[default]\n"
    Prefs()["usage"] = False
    cli.main(["status", "--tmux"])
    assert capsys.readouterr().out == "\n"


def test_usage_lists_every_limit(state, capsys, own_usage_and_prefs):
    usage_files(own_usage_and_prefs, five=71, week=49, fable=0)
    assert cli.main(["usage"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert [line.split("  ")[0] for line in lines[:3]] == [
        "Current session", "Current week (all models)", "Current week (Fable)"]
    assert "███████░░░  71%  resets " in lines[0] and "░░░░░░░░░░   0%" in lines[2]
    assert lines[3] == "Updated 2 min ago"


def test_usage_as_json(state, capsys, own_usage_and_prefs):
    import json
    usage_files(own_usage_and_prefs, five=92)
    assert cli.main(["usage", "--json"]) == 0
    found = json.loads(capsys.readouterr().out)
    assert found["stale"] is False
    assert [(l["title"], l["percent"], l["level"]) for l in found["limits"]] == [
        ("Current session", 92, "critical"), ("Current week (all models)", 49, "ok")]
    assert found["limits"][0]["resets_at"] == 4070939400


def test_usage_with_nothing_known(state, capsys):
    assert cli.main(["usage"]) == 1
    assert "no usage limits known yet" in capsys.readouterr().err
