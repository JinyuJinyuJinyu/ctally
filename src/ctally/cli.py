"""ctally: CTally from the shell and from tmux.

  ctally run                    start the indicator (setup arranges this at login)
  ctally setup [--tmux]         install the Claude Code hooks and status line, start CTally at
                                login, and start it now; --tmux also binds prefix + J and puts
                                the counts in tmux's status line
  ctally setup --codex          install Codex hooks instead; review them in Codex's /hooks
  ctally uninstall              undo all of that (then: pipx uninstall ctally)

  ctally status [--tmux]        counts of live sessions by state, most urgent first: "!1 ▶2 ✓5 ·1"
                                (waiting, working, done, idle); --tmux adds status-line colours
                                and your plan's session and weekly usage: "5h 71% 7d 49%"
  ctally list                   one line per live session: state, tmux pane, subagents running,
                                how full its context is, project, id
  ctally usage [--json]         your plan's usage limits, as Claude Code's /usage shows them:
                                the session, the week, each model's week, and when each resets;
                                asked of Anthropic first if they're a few minutes old
  ctally stats [--days N] [--json]
                                the last week (or N days), day by day: how long Claude worked and
                                waited on you, prompts, turns finished, sessions, limits hit
  ctally snapshot save|list|show|restore [N] [--only NAME[:W.P],...] [--dry-run]
                                snapshots of tmux and its Claude Code sessions, to bring back after
                                a restart (the app takes one every half hour, or as set, while
                                they're on): take one now, list them, show what's in the one marked
                                * (or number N), or restore it; --only restores just those tmux
                                sessions, and with :W.P just those of their Claude Code sessions
  ctally jump [pane client socket]
                                switch a tmux client to the session that needs you: waiting first,
                                then finished, longest-waiting first. Run it again to move on to
                                the next one. A key binding passes '#{pane_id}' '#{client_name}'
                                '#{socket_path}'.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import NamedTuple

from . import __version__, system
from . import usage as limits
from .codex import CodexReader
from .sessions import (PROJECTS_DIR, STATE_DIR, AgentWatcher, Context, Names, Notes, Registry, context_from, fronts,
                       gone_idle, put_aside, read_limit, reconcile, stopped_by_hand)

GLYPH = {"waiting": "!", "working": "▶", "done": "✓", "idle": "·"}
COLOUR = {"waiting": "#ffb329", "working": "#4accf2", "done": "#45e087", "idle": "#99a6bd"}
# Stopped by the usage limit: shown as waiting, but nothing there for me to do.
RANK = {"waiting": 0, "done": 1, "working": 2, "limited": 2, "idle": 3}
LEVEL_COLOUR = ("#99a6bd", "#ffb329", "#ff6661")    # usage: fine, getting close, nearly out


class Live(NamedTuple):
    rank: int
    modified: float
    state: str
    pid: int
    id: str
    project: str
    source: str = "claude"
    context: Context | None = None


def live_sessions() -> list[Live]:
    """Each live session, most urgent first and, within a state, longest-waiting first.
    Sessions whose claude process is gone are skipped; those the hooks haven't heard from
    come from Claude Code's list of running sessions."""
    found = []
    running = Registry().poll()
    listed = {(r.id, r.pid): r for r in running}
    front = fronts(running)
    if any(r.job and r.id not in front for r in running):
        front = fronts(running, system.attached())
    try:
        names = [n for n in os.listdir(STATE_DIR) if not n.startswith(".")]
    except OSError:
        names = []
    limit = read_limit(STATE_DIR)
    transcripts, watcher = Names(PROJECTS_DIR), AgentWatcher(STATE_DIR / ".agents")
    for name in names:
        path = STATE_DIR / name
        try:
            fields = path.read_text(errors="replace").split()
            modified = path.stat().st_mtime
        except OSError:
            continue
        if len(fields) < 2 or not fields[1].isdigit():
            continue
        pid = int(fields[1])
        if not system.is_alive(pid, since=modified):
            continue
        state = fields[0] if fields[0] in RANK else "idle"
        if state == "limited" and not (limit and limit.holds(time.time())):
            state = "done"                  # the limit is over; the session just sits
        if state in ("working", "waiting"):
            transcripts.info(name)
            if stopped_by_hand(transcripts, watcher, name, modified) or \
                    (state == "working" and gone_idle(transcripts, watcher, name, modified, listed.get((name, pid)))):
                state = "done"
            elif state == "waiting" and put_aside(transcripts, name, modified):
                state = "working"           # what it asked is dismissed, and its agents work on
        found.append(Live(RANK[state], modified, state, pid, name, " ".join(fields[2:]) or "?"))
    unheard, left = reconcile(running, {s.id: (s.pid, s.modified) for s in found})
    found = [s for s in found if s.id not in left]
    for r in unheard:
        found.append(Live(RANK[r.state.value], r.updated, r.state.value, r.pid, r.id,
                          os.path.basename(r.cwd.rstrip("/")) or "?"))
    codex = CodexReader(for_display=False)
    for session in codex.poll():
        found.append(Live(RANK[session.state.value], codex.updated[session.id], session.state.value,
                          session.pid, session.id, f"[codex] {session.label}", "codex", session.context))
    # A background job is wherever its terminal is.
    return sorted(s._replace(pid=front[s.id].pid) if s.id in front else s for s in found)


def agents_running(sid: str) -> int:
    """Not counting those stopped without a word to the hooks."""
    transcripts = Names(PROJECTS_DIR)
    transcripts.info(sid)
    activity = AgentWatcher(STATE_DIR / ".agents").activity(sid, transcripts.transcript(sid))
    return activity.running if activity else 0


def status(tmux: bool) -> None:
    counts: dict[str, int] = {}
    for session in live_sessions():
        state = "waiting" if session.state == "limited" else session.state
        counts[state] = counts.get(state, 0) + 1
    items = []
    for state in ("waiting", "working", "done", "idle"):
        if counts.get(state):
            item = f"{GLYPH[state]}{counts[state]}"
            items.append(f"#[fg={COLOUR[state]}]{item}" if tmux else item)
    if tmux:
        items += usage_items()
    out = " ".join(items)
    print(out + "#[default]" if tmux and out else out)


def usage_items() -> list[str]:
    """The session and the week for the status line, coloured as they fill up; none if
    they're switched off in the settings or not known."""
    from .prefs import Prefs
    found = limits.read() if Prefs()["usage"] else None
    if found is None:
        return []
    return [f"#[fg={LEVEL_COLOUR[limit.level]}]{limit.tag or limit.short} {limits.percent_text(limit)}"
            for limit in found.at(time.time()).compact]


def usage(as_json: bool) -> int:
    from .prefs import Prefs
    problem = limits.refresh() if Prefs()["exact_usage"] else None
    if problem:
        print(f"ctally: couldn't ask Anthropic for the latest ({problem}), so these are as last seen",
              file=sys.stderr)
    found = limits.read()
    if found is None:
        print("ctally: no usage limits known yet. Claude Code saves them once a session on a Pro, Max or "
              "Team plan has run.", file=sys.stderr)
        return 1
    now = time.time()
    current = found.at(now)
    if as_json:
        print(json.dumps({"updated": found.fetched_at, "stale": found.is_stale(now), "limits": [
            {"title": limit.title, "percent": limit.percent, "resets_at": limit.resets_at,
             "level": ("ok", "warning", "critical")[limit.level], "as_of": limit.seen,
             **({"before_reset": True} if current.before_reset(limit) else {}),
             **({"detail": limit.detail} if limit.detail else {})}
            for limit in current.limits]}, indent=1))
        return 0
    width = max(len(limit.title) for limit in current.limits)
    for limit in current.limits:
        filled = min(10, max(0, round(limit.percent / 10)))
        bar = "█" * filled + "░" * (10 - filled)
        after = " · ".join(part for part in (limit.detail or limits.resets(limit.resets_at, now),
                                             limits.how_old(current, limit, now) if current.behind(limit) else "") if part)
        print(f"{limit.title:<{width}}  {bar} {limits.percent_text(limit):>4}  {after}".rstrip())
    described = limits.describe(found, now)
    print("\n".join(described[len(current.limits):]))
    return 0


def stats(days: int, as_json: bool) -> int:
    from . import history
    if not 1 <= days <= history.KEEP_DAYS:
        print(f"ctally stats: --days goes from 1 to {history.KEEP_DAYS}", file=sys.stderr)
        return 2
    history.prune()
    if history.oldest() is None:
        print("ctally: no history yet. CTally's hook keeps it from version 0.3.3 on: run `ctally setup` "
              "again, and restart your Claude Code sessions.", file=sys.stderr)
        return 1
    now = time.time()
    found = history.stats(days, now)
    if as_json:
        print(json.dumps(history.as_json(found), indent=1))
    else:
        print("\n".join(history.report(found, now)))
    return 0


def list_sessions() -> None:
    contexts = Notes(STATE_DIR / ".status", context_from)
    for session in live_sessions():
        target = system.tmux_pane(session.pid) if session.pid else None
        location = (system.tmux_location(target) if target else None) or "-"
        n = agents_running(session.id) if session.source == "claude" else 0
        agents = "-" if n == 0 else "1 agent" if n == 1 else f"{n} agents"
        context = contexts.get(session.id) if session.source == "claude" else session.context
        full = context.text if context else "-"
        print(f"{session.state:<8} {location:<16} {agents:<9} {full:<4} {session.project:<24} {session.id}")


def jump(current: str | None, client: str | None, here: str | None) -> int:
    current = current or os.environ.get("TMUX_PANE", "")
    here = here or os.environ.get("TMUX", "").split(",", 1)[0]
    binary = system.tmux_binary() or "tmux"

    def say(message: str) -> None:
        if client and here:
            if system.run([binary, "-S", here, "display-message", "-c", client, message]) is None:
                # tmux 3.2 advertises -c in its usage but doesn't accept it.
                clients = system.run([binary, "-S", here, "list-clients", "-F", "#{client_name} #{pane_id}"]) or ""
                pane = next((line.rsplit(" ", 1)[1] for line in clients.splitlines()
                             if line.rsplit(" ", 1)[0] == client), None)
                if pane:
                    system.run([binary, "-S", here, "display-message", "-t", pane, message])
        else:
            print(message)

    # Sessions that need me, in tmux, in order; one stop per pane.
    queue = []
    seen = set()
    for session in live_sessions():
        if session.rank > 1:
            continue
        target = system.tmux_pane(session.pid) if session.pid else None
        if target and (target.socket, target.pane) not in seen:
            queue.append((target, session))
            seen.add((target.socket, target.pane))
    if not queue:
        say("CTally: nothing needs you")
        return 0

    # A pane on another server cannot be selected by this client. Only report
    # it when there are no local targets, or it can block every subsequent jump.
    if here:
        local = [(target, session) for target, session in queue if target.socket == here]
        if not local:
            say(f"CTally: {queue[0][1].project} is on another tmux server")
            return 1
        queue = local

    # The one after the pane I'm on, so pressing again moves along the queue.
    at = next((i for i, (target, _) in enumerate(queue)
               if target.socket == here and target.pane == current), None)
    target, session = queue[at + 1] if at is not None and at + 1 < len(queue) else queue[0]

    if not here:
        print(f"ctally jump: run it inside tmux (or bind it to a key); next up is "
              f"{session.project} ({session.state})", file=sys.stderr)
        return 1
    switch = [binary, "-S", target.socket, "switch-client"] + (["-c", client] if client else []) + ["-t", target.pane]
    if system.run(switch) is None:
        say(f"CTally: couldn't switch to {session.project}")
        return 1
    say(f"CTally: {session.project} · {session.state}")
    return 0


def _home_short(folder: str) -> str:
    home = os.path.expanduser("~")
    return "~" + folder[len(home):] if folder == home or folder.startswith(home + "/") else folder


def show_snapshot(data: dict, running: set[str], live: set[str], now: float) -> None:
    """`ctally snapshot show`: each tmux session in a snapshot, and what's in its panes."""
    from . import snapshots
    print(f"saved {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(data['saved_at']))}")
    for s in data["sessions"]:
        panes = snapshots.outline(s, live=live)
        claude = sum(1 for p in panes if p.claude)
        there = "  (running now: a restore leaves it as it is)" if s["name"] in running else ""
        print(f"\n  {s['name']}  {len(panes)} pane{'s' * (len(panes) != 1)}, "
              f"{claude} Claude Code{there}")
        for p in panes:
            what = p.title or ("(no name)" if p.claude else "shell")
            used = f"used {snapshots.saved_when(p.last, now)}" if p.claude and p.last else ""
            line = f"    {s['name'] + ':' + p.address:<16} {what:<28} {_home_short(p.folder):<44} {used}"
            print("  ".join(part for part in (line.rstrip(), p.note) if part))


def snapshot_choice(only: list[str], sessions: list[dict]) -> dict | str:
    """What `--only` asks for, as restore() takes it, or what's wrong with it. A tmux session
    by name brings back all of it, and with :W.P (as `ctally snapshot show` lists them), just
    those of its Claude Code sessions."""
    by_name = {s["name"]: s for s in sessions}
    choice: dict = {}
    items = []
    for given in only:
        # Commas part names, but a tmux session's name can have one in it too.
        name = given.strip().partition(":")[0]
        items += [given.strip()] if "," in name and name in by_name else given.split(",")
    for item in (item.strip() for item in items):
        if not item:
            continue
        name, _, pane = item.partition(":")
        if name not in by_name:
            return f"no tmux session {name!r} in that snapshot: `ctally snapshot show` lists them"
        if not pane:
            choice[name] = None
            continue
        claude = {f"{w['index']}.{p['index']}" for w in by_name[name]["windows"] for p in w["panes"]
                  if "claude" in p}
        if pane not in claude:
            return f"no Claude Code session in {item}: `ctally snapshot show` lists them"
        if name not in choice or choice[name] is not None:
            choice.setdefault(name, set()).add(pane)
    return choice


def snapshot(action: str, number: int | None, dry_run: bool, only: list[str] | None = None) -> int:
    from . import snapshots
    from .prefs import Prefs
    # Kept as long as the settings say, for the one this may save.
    store = snapshots.Snapshots(keep_for=snapshots.days(Prefs()["snapshot_days"]) * 86400)
    tmux = snapshots.Tmux()
    if action == "save":
        found = snapshots.capture(tmux)
        if found is None:
            print("ctally: no tmux server running, so nothing to save", file=sys.stderr)
            return 1
        path = store.save(found)
        store.prune()
        panes, claude = snapshots.counts(found)
        print(f"saved {path}" if path else "nothing has changed since the last one: not saved again")
        print(f"  {len(found)} tmux sessions, {panes} panes, {claude} Claude Code sessions")
        return 0
    entries = store.entries()
    if not entries:
        print("ctally: no snapshots yet: switch them on in CTally's menu, or `ctally snapshot save`", file=sys.stderr)
        return 1
    if action == "list":
        picked = store.pick(tmux.sessions())
        boot = system.boot_time()
        print("    #  saved                Claude  tmux sessions (panes)")
        for index, (path, data) in enumerate(entries[:20], 1):
            if index > 1 and data["saved_at"] < boot <= entries[index - 2][1]["saved_at"]:
                print(f"       ---- started {time.strftime('%Y-%m-%d %H:%M', time.localtime(boot))} ----")
            _, claude = snapshots.counts(data["sessions"])
            names = " ".join(f"{s['name']}({sum(len(w['panes']) for w in s['windows'])})" for s in data["sessions"])
            saved = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(data["saved_at"]))
            print(f"  {'*' if path == picked else ' '}{index:>3}  {saved}  {claude:>6}  {names}")
        print("\n  * is what `ctally snapshot restore` brings back: of those from before the computer started, "
              "until one has been restored since, the newest with a tmux session not running now")
        return 0
    path = None
    if number is not None:
        if not 1 <= number <= len(entries):
            print(f"ctally: no snapshot {number}: `ctally snapshot list` numbers them", file=sys.stderr)
            return 1
        path = entries[number - 1][0]
    if action == "show":
        running = tmux.sessions()
        path = path or store.pick(running)
        data = store.load(path) if path else None
        if data is None:
            print("ctally: that snapshot can't be read", file=sys.stderr)
            return 1
        show_snapshot(data, running, snapshots.running_now(), time.time())
        return 0
    choice = None
    if only:
        path = path or store.pick(tmux.sessions())
        data = store.load(path) if path else None
        if data is None:
            print("ctally: that snapshot can't be read", file=sys.stderr)
            return 1
        choice = snapshot_choice(only, data["sessions"])
        if isinstance(choice, str):
            print(f"ctally: {choice}", file=sys.stderr)
            return 1
    done = snapshots.restore(store, tmux, path, say=print, dry_run=dry_run, only=choice)
    for why in done.skipped:
        print(f"  left out {why}")
    if not dry_run and done.made:
        print(f"made {len(done.made)} tmux session(s), started {len(done.started)} Claude Code session(s)")
    return 0 if done.made or not done.skipped else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ctally", description=__doc__.split("\n")[0],
                                     formatter_class=argparse.RawDescriptionHelpFormatter,
                                     epilog="\n".join(__doc__.split("\n")[2:]))
    parser.add_argument("--version", action="version", version=f"ctally {__version__}")
    commands = parser.add_subparsers(dest="command", metavar="command")
    commands.add_parser("run", help="start the indicator")
    setup = commands.add_parser("setup", help="install hooks, start at login, start now")
    setup.add_argument("--tmux", action="store_true", help="also bind prefix + J and add tmux status-line counts")
    setup.add_argument("--codex", action="store_true", help="install Codex hooks instead of Claude Code hooks")
    setup.add_argument("--no-hooks", action="store_true", help="leave the selected CLI's hooks alone")
    setup.add_argument("--no-statusline", action="store_true",
                       help="no status line: usage limits then refresh only when Claude Code fetches them")
    setup.add_argument("--no-autostart", action="store_true", help="don't start CTally at login")
    setup.add_argument("--no-launch", action="store_true", help="don't start CTally now")
    commands.add_parser("uninstall", help="remove hooks, tmux setup, autostart and state")
    status_ = commands.add_parser("status", help="counts by state")
    status_.add_argument("--tmux", action="store_true", help="with tmux status-line colours")
    commands.add_parser("list", help="one line per live session")
    usage_ = commands.add_parser("usage", help="your plan's usage limits")
    usage_.add_argument("--json", action="store_true", help="as JSON, with reset times in Unix time")
    stats_ = commands.add_parser("stats", help="how long Claude worked, and waited on you, day by day")
    stats_.add_argument("--days", type=int, default=7, help="how many days back, today included (7)")
    stats_.add_argument("--json", action="store_true", help="as JSON, times in seconds")
    snapshot_ = commands.add_parser("snapshot", help="snapshots of tmux and its Claude Code sessions")
    snapshot_.add_argument("action", choices=["save", "list", "show", "restore"])
    snapshot_.add_argument("number", nargs="?", type=int,
                           help="show, restore: which, as `ctally snapshot list` numbers them")
    snapshot_.add_argument("--only", action="append", metavar="NAME[:W.P]",
                           help="restore: just these tmux sessions (comma-separated, or --only again), and with "
                                ":W.P just those of their Claude Code sessions, as `ctally snapshot show` lists them")
    snapshot_.add_argument("--dry-run", action="store_true", help="restore: say what it would do, and do nothing")
    jump_ = commands.add_parser("jump", help="switch tmux to the session that needs you")
    jump_.add_argument("pane", nargs="?")
    jump_.add_argument("client", nargs="?")
    jump_.add_argument("socket", nargs="?")
    args = parser.parse_args(argv)

    if args.command == "run":
        from .gui.app import run          # Qt loads only for the indicator
        return run()
    if args.command == "setup":
        from . import install
        return install.setup(tmux=args.tmux, hooks=not args.no_hooks, statusline=not args.no_statusline,
                             autostart=not args.no_autostart, launch=not args.no_launch, codex=args.codex)
    if args.command == "uninstall":
        from . import install
        return install.uninstall()
    if args.command == "status":
        status(args.tmux)
        return 0
    if args.command == "list":
        list_sessions()
        return 0
    if args.command == "usage":
        return usage(args.json)
    if args.command == "stats":
        return stats(args.days, args.json)
    if args.command == "snapshot":
        if args.only and args.action != "restore":
            parser.error("--only is for `ctally snapshot restore`")
        return snapshot(args.action, args.number, args.dry_run, args.only)
    if args.command == "jump":
        return jump(args.pane, args.client, args.socket)
    parser.print_help()
    return 2
