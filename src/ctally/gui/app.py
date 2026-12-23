"""The indicator app: one floating window that never takes focus, a tray icon (the menu bar on
macOS, the top bar on Ubuntu), a settings window, and timers that keep them in step with the
state files CTally's hooks write.

Switch it off and on from the tray icon, the settings window, or the indicator's right-click
menu. Off is remembered, and while off the app sits dormant: only the tray icon stays, and no
timers run but the snapshots'. The tray icon's menu also lists your plan's usage limits,
whenever they're known. While they're looked at, they're asked of Anthropic every few
minutes, unless that's switched off: see fetch.py.

Snapshots of tmux and its Claude Code sessions, every half hour or as set, are switched on and
off from the same menus and the settings window, which also sets how often they're taken and
how many days they're kept. The menus' Restore Sessions… opens a window that shows what each
snapshot has, to choose what of it to bring back: see restore.py and snapshots.py.

A session waiting on me can be answered from a menu of the choices its tmux pane shows: see
answer.py.
"""
from __future__ import annotations

import os
import signal
import sys
import time

from PySide6.QtCore import QPoint, QPointF, QRect, Qt, QTimer
from PySide6.QtGui import QAction, QColor, QCursor, QGuiApplication, QIcon, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtNetwork import QLocalServer
from PySide6.QtWidgets import QApplication, QMenu, QMessageBox, QSystemTrayIcon

from .. import answer, fetch, focus, prefs, snapshots, system
from ..sessions import State, StateReader
from ..usage import UsageReader, describe
from . import mac
from .restore import RestoreWindow
from .settings import OPACITY_RANGE, SettingsWindow, app_icon, hexagon
from .view import TallyView

INSET = 24          # the default corner's distance from the screen's edges
SNAPSHOTS = "Snapshot Sessions"     # the switch, in the menus
POLL_MS = 500       # the hooks' files, twice a second
FRAME_MS = 1000 // 12   # the marks bob slowly: 12 frames a second keeps them smooth, at half the CPU


def run() -> int:
    """`ctally run`: start the indicator, or, if it's already running, open its settings."""
    _prefer_xwayland()
    if prefs.tell_running("show"):
        return 0

    app = QApplication(sys.argv[:1])
    app.setApplicationName("CTally")
    app.setQuitOnLastWindowClosed(False)    # closing the settings window isn't quitting
    if system.MAC:
        mac.become_accessory()
    else:
        app.setWindowIcon(QIcon(app_icon(128)))
        _draw_launcher_icon()

    path = prefs.socket_path()
    server = QLocalServer()
    QLocalServer.removeServer(path)         # one left behind by a crash
    if not server.listen(path):
        print(f"ctally: can't listen on {path} ({server.errorString()})", file=sys.stderr)

    controller = Controller(app, server)
    # Python handles signals only when it gets control back, so give it some regularly. The
    # quit is queued: one asked for before the event loop starts would otherwise be lost.
    for number in (signal.SIGINT, signal.SIGTERM):
        signal.signal(number, lambda *_: QTimer.singleShot(0, app.quit))
    ticker = QTimer()
    ticker.timeout.connect(lambda: None)
    ticker.start(500)
    controller.start(by_hand=bool(sys.stdin and sys.stdin.isatty()))
    return app.exec()


def _draw_launcher_icon() -> None:
    """The icon that CTally's entry among the applications names (install.install_launcher):
    drawn here, where there's Qt to draw it with, once the entry is there and the icon isn't."""
    from ..install import ICON, LAUNCHER
    try:
        if LAUNCHER.exists() and not ICON.exists():
            ICON.parent.mkdir(parents=True, exist_ok=True)
            app_icon(128).save(str(ICON))       # 256 pixels across
    except OSError:
        pass


def _prefer_xwayland() -> None:
    """Native Wayland lets no window keep itself on top or choose where it sits; XWayland
    still does, and Ubuntu runs it alongside every Wayland session."""
    if not system.LINUX or os.environ.get("QT_QPA_PLATFORM"):
        return
    wayland = os.environ.get("XDG_SESSION_TYPE") == "wayland" or os.environ.get("WAYLAND_DISPLAY")
    if wayland and os.environ.get("DISPLAY"):
        os.environ["QT_QPA_PLATFORM"] = "xcb"


def tray_icon(dimmed: bool) -> QIcon:
    """The hexagon and play mark. On macOS a mask, so the menu bar tints it for light and dark;
    on Linux drawn light, for Ubuntu's dark top bar. Dimmed while CTally is off, so it is
    always one click from coming back."""
    size, ratio = 18, 2.0
    pixmap = QPixmap(round(size * ratio), round(size * ratio))
    pixmap.setDevicePixelRatio(ratio)
    pixmap.fill(Qt.transparent)
    p = QPainter(pixmap)
    p.setRenderHint(QPainter.Antialiasing)
    alpha = 0.35 if dimmed else (1.0 if system.MAC else 0.9)
    colour = QColor.fromRgbF(0, 0, 0, alpha) if system.MAC else QColor.fromRgbF(1, 1, 1, alpha)
    c = QPointF(size / 2, size / 2)

    outline = QPainterPath()
    outline.addPolygon(hexagon(c, 7.5))
    outline.closeSubpath()
    pen = QPen(colour, 1.5)
    pen.setJoinStyle(Qt.RoundJoin)
    p.strokePath(outline, pen)

    play = QPainterPath()
    play.moveTo(c.x() - 2, c.y() - 3.25)
    play.lineTo(c.x() + 3.5, c.y())
    play.lineTo(c.x() - 2, c.y() + 3.25)
    play.closeSubpath()
    p.fillPath(play, colour)
    p.end()

    icon = QIcon(pixmap)
    if system.MAC:
        icon.setIsMask(True)
    return icon


class Controller:
    """Owns the indicator window and keeps it, the tray icon and the settings window in step
    with the one setting that matters: on or off."""

    def __init__(self, app: QApplication, server: QLocalServer):
        self.app = app
        self.server = server
        self.prefs = prefs.Prefs()
        self.reader = StateReader()
        # Asked for while they're being looked at: the indicator's polls, or the tray menu.
        self.fetcher = fetch.Fetcher()
        self.usage = UsageReader()
        self._ask_for_usage()
        self.sessions: list = []
        self.settings: SettingsWindow | None = None
        self.restore_window: RestoreWindow | None = None

        self.view = TallyView()
        flags = Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.WindowDoesNotAcceptFocus
        self.view.setWindowFlags(flags)
        self.view.setAttribute(Qt.WA_TranslucentBackground)
        self.view.setAttribute(Qt.WA_ShowWithoutActivating)
        if system.MAC:
            # Otherwise a tool window vanishes whenever the app isn't the active one, which
            # for CTally is always.
            self.view.setAttribute(Qt.WA_MacAlwaysShowToolWindow)
        self.view.setWindowTitle("CTally")
        self.view.folded = bool(self.prefs["folded"])
        self.view.setWindowOpacity(self.opacity)
        self.view.fold_requested.connect(self.set_folded)
        self.view.selected.connect(self.open_session)
        self.view.open_failed.connect(lambda message: QMessageBox.warning(self.view, "Could Not Open Task", message))
        self.view.answer_requested.connect(self.show_answers)
        self.view.drag_finished.connect(self.settle_after_drag)
        self.view.layout_changed.connect(self.fit)
        self.view.menu_requested.connect(self.show_menu)
        self.view.search_started.connect(self._search_started)
        self.view.search_ended.connect(self._search_ended)
        self._forward_for_search = False        # CTally came forward for its search box (macOS)

        self.poll_timer = QTimer()
        self.poll_timer.setInterval(POLL_MS)
        self.poll_timer.timeout.connect(self.poll)
        self.frame_timer = QTimer()
        self.frame_timer.setInterval(FRAME_MS)
        self.frame_timer.timeout.connect(self.frame)
        # Snapshots go on whether the indicator shows or not: they're for after a restart.
        self.keeper = snapshots.Keeper(snapshots.Snapshots(keep_for=self.snapshot_days * 86400))
        self.snapshot_timer = QTimer()
        self.snapshot_timer.setInterval(self.snapshot_minutes * 60_000)
        self.snapshot_timer.timeout.connect(self.keeper.save_soon)

        self.tray = self._make_tray()

        # Monitors come and go, and the Dock or a panel can change size: the indicator
        # follows, without forgetting the corner I put it in.
        for screen in app.screens():
            screen.availableGeometryChanged.connect(self.fit)
        app.screenAdded.connect(self._screen_added)
        app.screenRemoved.connect(lambda *_: QTimer.singleShot(0, self.fit))
        app.primaryScreenChanged.connect(lambda *_: QTimer.singleShot(0, self.fit))

        server.newConnection.connect(self._accept)
        app.aboutToQuit.connect(self._shut_down)

    def start(self, by_hand: bool) -> None:
        self.refresh_controls()
        if self.keep_snapshots:
            self.snapshot_timer.start()
            self.keeper.save_soon()
        if self.enabled:
            self.show_tally()
        elif by_hand or self.tray is None:
            # Started while off: show the way back on rather than nothing at all.
            self.show_settings()

    # MARK: Settings

    @property
    def enabled(self) -> bool:
        """Off is remembered, so once switched off it stays off through restarts and logins."""
        return bool(self.prefs["enabled"])

    @property
    def opacity(self) -> float:
        """See-through by default, so the list doesn't blot out what's behind it."""
        try:
            value = float(self.prefs["opacity"])
        except (TypeError, ValueError):
            value = prefs.Prefs.DEFAULTS["opacity"]
        return min(max(value, OPACITY_RANGE[0]), OPACITY_RANGE[1])

    def set_enabled(self, enabled: bool) -> None:
        self.prefs["enabled"] = bool(enabled)
        if enabled:
            self.show_tally()
        else:
            self.hide_tally()
        self.refresh_controls()

    @property
    def show_usage(self) -> bool:
        return bool(self.prefs["usage"])

    def set_show_usage(self, shown: bool) -> None:
        self.prefs["usage"] = bool(shown)
        self._ask_for_usage()
        if self.settings is not None:
            self.settings.update_usage(self.show_usage)
        if self.enabled:
            self.poll()

    @property
    def exact_usage(self) -> bool:
        return bool(self.prefs["exact_usage"])

    def set_exact_usage(self, on: bool) -> None:
        """On asks Anthropic for the numbers every few minutes, as /usage does; off goes by
        what Claude Code saves, where a model's week is only as new as the last /usage."""
        self.prefs["exact_usage"] = bool(on)
        self._ask_for_usage()
        if self.settings is not None:
            self.settings.update_exact_usage(self.exact_usage)

    def _ask_for_usage(self) -> None:
        """Only with both switches on: limits hidden aren't worth a request."""
        self.usage.fetcher = self.fetcher if self.exact_usage and self.show_usage else None

    @property
    def keep_snapshots(self) -> bool:
        return bool(self.prefs["snapshots"])

    def set_keep_snapshots(self, on: bool) -> None:
        """On takes one at once, then one every half hour (or as set), and switches off ccsnap's
        own timer, which would only do the same."""
        self.prefs["snapshots"] = bool(on)
        if on:
            self.keeper.take_over()
            self.keeper.save_soon()
            self.snapshot_timer.start()
        else:
            self.snapshot_timer.stop()
        self.refresh_controls()

    @property
    def snapshot_minutes(self) -> int:
        return snapshots.minutes(self.prefs["snapshot_minutes"])

    @property
    def snapshot_days(self) -> int:
        return snapshots.days(self.prefs["snapshot_days"])

    def set_snapshot_minutes(self, value: int) -> None:
        """Takes effect at once: the next snapshot is that long from now."""
        self.prefs["snapshot_minutes"] = snapshots.minutes(value)
        self.snapshot_timer.setInterval(self.snapshot_minutes * 60_000)
        self.refresh_controls()

    def set_snapshot_days(self, value: int) -> None:
        """Older snapshots go when the next one is saved, as they always do."""
        self.prefs["snapshot_days"] = snapshots.days(value)
        self.keeper.store.keep_for = self.snapshot_days * 86400
        self.refresh_controls()

    def restore_sessions(self) -> None:
        """Shows what the snapshots have, to choose what to bring back: the tmux sessions, and
        the Claude Code sessions in them. Their rows turn up as each starts."""
        if self.restore_window is None:
            window = RestoreWindow(self.keeper.store, self.keeper.tmux, self.keeper.places)
            window.restore_requested.connect(self._restore_chosen)
            window.closed.connect(lambda: self._window_closed(self.restore_window))
            window.winId()
            if system.MAC:
                mac.follow_active_space(window)
            self.restore_window = window
        window = self.restore_window
        if not window.isVisible():          # open already, it's as I left it, ticks and all
            window.refresh()
            area = self._screen_under_pointer().availableGeometry()
            window.move(area.center() - window.rect().center())
        if system.MAC:
            mac.activate()
        window.show()
        window.raise_()
        window.activateWindow()

    def _restore_chosen(self, path, choice) -> None:
        if not self.keeper.restore_soon(path, choice):
            self.restore_window.busy()      # one at a time
            return
        self.restore_window.close()

    def set_opacity(self, value: float) -> None:
        self.prefs["opacity"] = round(min(max(float(value), OPACITY_RANGE[0]), OPACITY_RANGE[1]), 2)
        self.view.setWindowOpacity(self.opacity)

    def set_folded(self, folded: bool) -> None:
        """Remembered, so the list comes back the way I left it."""
        self.prefs["folded"] = bool(folded)
        self.view.folded = bool(folded)
        self.fit()

    def refresh_controls(self) -> None:
        """The tray icon, its menu and the settings window all mirror the one setting."""
        enabled = self.enabled
        if self.tray is not None:
            self.show_action.setChecked(enabled)
            self.snapshot_action.setChecked(self.keep_snapshots)
            self.tray.setIcon(tray_icon(dimmed=not enabled))
        if self.settings is not None:
            self.settings.update_state(enabled, self.sessions)
            self.settings.update_snapshots(self.keep_snapshots)
            self.settings.update_snapshot_times(self.snapshot_minutes, self.snapshot_days)

    # MARK: Showing and hiding

    def show_tally(self) -> None:
        self.poll()
        self.view.show()
        if system.MAC:
            mac.float_everywhere(self.view)
        if not self.poll_timer.isActive():
            self.poll_timer.start()
            self.frame_timer.start()

    def hide_tally(self) -> None:
        """Off means dormant: nothing on screen and no timers waking the CPU."""
        self.poll_timer.stop()
        self.frame_timer.stop()
        self.view.hide()

    def _search_started(self, box) -> None:
        """The search box is about to take the keyboard. On macOS it floats with the
        indicator, a panel that takes the keyboard without bringing CTally forward; should
        that be refused, CTally comes forward for it, and goes back once it's done."""
        if not system.MAC:
            return
        mac.float_everywhere(box)

        def check() -> None:
            if box.isVisible() and mac.has_keyboard(box) is False:
                self._forward_for_search = True
                mac.activate()
                box.activateWindow()
        QTimer.singleShot(250, check)

    def _search_ended(self) -> None:
        if self._forward_for_search:
            self._forward_for_search = False
            mac.hide_app()          # the keyboard back to whatever I was in

    def poll(self) -> None:
        self.sessions = self.reader.poll()
        self.view.apply(self.sessions)
        self.view.apply_usage(self.usage.poll() if self.show_usage else None)
        self.fit()
        if self.settings is not None and self.settings.isVisible():
            self.settings.update_state(self.enabled, self.sessions)
        # Only a poll sets anything moving: a session that changes state replays its entry.
        if self.view.is_animating and not self.frame_timer.isActive():
            self.frame_timer.start()

    def frame(self) -> None:
        """Redraws what moves; once nothing does, draws it at rest and stops, so a still
        indicator costs no frames at all."""
        self.view.invalidate_motion()
        if not self.view.is_animating:
            self.frame_timer.stop()

    def show_settings(self) -> None:
        if self.settings is None:
            window = SettingsWindow()
            window.toggled.connect(self.set_enabled)
            window.opacity_changed.connect(self.set_opacity)
            window.usage_toggled.connect(self.set_show_usage)
            window.exact_usage_toggled.connect(self.set_exact_usage)
            window.snapshots_toggled.connect(self.set_keep_snapshots)
            window.snapshot_minutes_changed.connect(self.set_snapshot_minutes)
            window.snapshot_days_changed.connect(self.set_snapshot_days)
            window.quit_requested.connect(self.app.quit)
            window.closed.connect(lambda: self._window_closed(self.settings))
            window.winId()                  # a native window to set the Space behaviour on
            if system.MAC:
                mac.follow_active_space(window)
            area = self._screen_under_pointer().availableGeometry()
            window.move(area.center() - window.rect().center())
            self.settings = window
        self.settings.update_state(self.enabled, self.sessions)
        self.settings.update_opacity(self.opacity)
        self.settings.update_usage(self.show_usage)
        self.settings.update_exact_usage(self.exact_usage)
        self.settings.update_snapshots(self.keep_snapshots)
        self.settings.update_snapshot_times(self.snapshot_minutes, self.snapshot_days)
        if system.MAC:
            mac.activate()
        self.settings.show()
        self.settings.raise_()
        self.settings.activateWindow()

    def _window_closed(self, closing) -> None:
        """The keyboard back to whatever I was in, once none of CTally's windows is open. The
        one closing is still shown as it says so."""
        others = (window for window in (self.settings, self.restore_window) if window is not closing)
        if system.MAC and not any(window is not None and window.isVisible() for window in others):
            mac.hide_app()

    # MARK: Menus

    def _make_tray(self) -> QSystemTrayIcon | None:
        """The icon stays put while the indicator is off, dimmed, so it is always one click
        from coming back."""
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return None
        tray = QSystemTrayIcon(tray_icon(dimmed=not self.enabled))
        tray.setToolTip("CTally")
        self.tray_menu = QMenu()
        self.usage_actions: list[QAction] = []
        self.tray_menu.aboutToShow.connect(self._list_usage)
        self.tray_menu.aboutToShow.connect(lambda: self._offer_restore(self.restore_action))
        self.show_action = self.tray_menu.addAction("Show CTally")
        self.show_action.setCheckable(True)
        self.show_action.triggered.connect(lambda: self.set_enabled(not self.enabled))
        self.snapshot_action = self.tray_menu.addAction(SNAPSHOTS)
        self.snapshot_action.setCheckable(True)
        self.snapshot_action.triggered.connect(lambda: self.set_keep_snapshots(not self.keep_snapshots))
        self.restore_action = self.tray_menu.addAction("Restore Sessions…")
        self.restore_action.triggered.connect(self.restore_sessions)
        self._offer_restore(self.restore_action)
        self.tray_menu.addAction("Settings…").triggered.connect(self.show_settings)
        self.tray_menu.addSeparator()
        self.tray_menu.addAction("Quit CTally").triggered.connect(self.app.quit)
        tray.setContextMenu(self.tray_menu)
        tray.activated.connect(self._tray_activated)
        tray.show()
        return tray

    def _list_usage(self) -> None:
        """At the top of the tray menu, each usage limit in words, fresh each time it opens."""
        for action in self.usage_actions:
            self.tray_menu.removeAction(action)
            action.deleteLater()
        self.usage_actions = []
        usage = self.usage.poll()
        if usage is None:
            return
        first = self.tray_menu.actions()[0]
        for line in describe(usage, time.time()):
            action = QAction(line, self.tray_menu)
            action.setEnabled(False)
            self.usage_actions.append(action)
        rule = QAction(self.tray_menu)
        rule.setSeparator(True)
        self.usage_actions.append(rule)
        self.tray_menu.insertActions(first, self.usage_actions)

    def _offer_restore(self, action: QAction) -> None:
        """Shown while there are snapshots, and greyed while one is being brought back."""
        if self.keeper.restoring:
            action.setText("Restoring Sessions…")
            action.setEnabled(False)
            action.setVisible(True)
            return
        try:
            found = bool(self.keeper.store.entries())
        except Exception:
            found = False
        action.setVisible(found)
        action.setEnabled(found)
        action.setText("Restore Sessions…")
        action.setToolTip("Shows what the snapshots have, to choose which tmux sessions, and which Claude Code "
                          "sessions in them, to bring back")

    def _tray_activated(self, reason) -> None:
        # macOS opens the menu on a click by itself. On Linux a click the tray passes on brings up
        # settings: Ubuntu's own tray opens the menu on a single click and passes on a double one.
        if system.MAC or reason != QSystemTrayIcon.Trigger:
            return
        if self.settings is not None and self.settings.isVisible():
            self.settings.close()
        else:
            self.show_settings()

    def show_menu(self, at: QPoint, session=None) -> None:
        """The indicator's right-click menu. Folding only means something while the list shows.
        On a session waiting on me, it starts with the answers."""
        menu = _Menu()
        if session is not None and session.state is State.WAITING and not session.limited:
            self._add_answers(menu, session)
            menu.addSeparator()
        elif session is not None and session.source == "codex":
            menu.addAction("Open Codex Task").triggered.connect(lambda: self.open_session(session, menu.when))
            menu.addSeparator()
        hide = menu.addAction("Hide CTally")
        hide.setToolTip("Bring it back from the hexagon icon in the " + ("menu bar." if system.MAC else "top bar."))
        hide.triggered.connect(lambda: self.set_enabled(False))
        if self.view.is_list:
            fold = menu.addAction("Unfold List" if self.view.folded else "Fold List")
            fold.triggered.connect(lambda: self.set_folded(not self.view.folded))
        limits = menu.addAction("Hide Usage Limits" if self.show_usage else "Show Usage Limits")
        limits.triggered.connect(lambda: self.set_show_usage(not self.show_usage))
        keep = menu.addAction(SNAPSHOTS)
        keep.setCheckable(True)
        keep.setChecked(self.keep_snapshots)
        keep.triggered.connect(lambda: self.set_keep_snapshots(not self.keep_snapshots))
        restore = menu.addAction("Restore Sessions…")
        restore.triggered.connect(self.restore_sessions)
        self._offer_restore(restore)
        menu.addAction("Settings…").triggered.connect(self.show_settings)
        menu.addSeparator()
        menu.addAction("Quit CTally").triggered.connect(self.app.quit)
        menu.exec(at)

    # MARK: Answering

    def open_session(self, session, when=0) -> None:
        if session.source == "codex":
            focus.open_session(session, when, self.view.open_failed.emit)
        else:
            focus.focus(session.pid, when)

    def show_answers(self, session, at: QPoint) -> None:
        """What a session asks was clicked: its choices, and the way to its terminal."""
        menu = _Menu()
        if self._add_answers(menu, session):
            menu.addSeparator()
            menu.addAction("Go to Terminal").triggered.connect(lambda: focus.focus(session.pid, menu.when))
        menu.exec(at)

    def _add_answers(self, menu: _Menu, session) -> bool:
        """What a session waiting on me asks, then the choices its tmux pane shows, which answer
        it there. Outside tmux, or with no choices to be read on its screen, what's known of it,
        and the way to its terminal instead. Says whether it found the choices."""
        target = system.tmux_pane(session.pid) if session.source == "claude" and session.pid > 0 else None
        asked = answer.read(target) if target else None
        ask = session.ask
        # The tool or plan as asked says more than "Do you want to proceed?"; for questions, the
        # screen says which one is up now, or that the answers are ready to send.
        title = (ask.summary if ask and ask.kind != "question" else None) or (asked and asked.question) \
            or (ask.summary if ask else "Waiting on you")
        menu.addAction(_menu_text(title)).setEnabled(False)
        if asked is not None:
            for choice in asked.choices:
                item = menu.addAction(_menu_text(f"{choice.number}. {choice.label}"))
                item.triggered.connect(lambda _=False, c=choice: answer.answer(session.pid, target, asked, c, menu.when))
            return True
        for option in ask.options if ask else ():
            menu.addAction(_menu_text("· " + option)).setEnabled(False)
        label = "Open Codex Task" if session.source == "codex" else "Answer in Its Terminal"
        menu.addAction(label).triggered.connect(lambda: self.open_session(session, menu.when))
        return False

    # MARK: Placement

    def fit(self, *_) -> None:
        """Size to what the view wants, keeping the pinned corner planted: the bottom-right,
        or high on the screen the top-right. Also does the initial placement, so it compares
        the position and not just the size."""
        # While I'm dragging it, the pointer places it; it settles once I let go.
        if self.view.is_dragging:
            return
        right, edge, top = self.anchor()
        self.view.grows_down = top
        corner = QPoint(right - 1, edge if top else edge - 1)
        screen = QGuiApplication.screenAt(corner) or QGuiApplication.primaryScreen()
        if screen is not None:
            # Rows that would run taller than the screen scroll instead.
            self.view.max_height = screen.availableGeometry().height() - 2 * INSET
        size = self.view.preferred_size()
        y = edge if top else edge - size.height()
        target = QRect(right - size.width(), y, size.width(), size.height())
        # A tall list slides back rather than run off the screen's far edge, and a wide one
        # right rather than off the left edge; the saved corner stays where I put it, for
        # when the list shrinks again.
        if screen is not None:
            target.moveTo(*_clamped(target, screen.availableGeometry()))
        if self.view.geometry() != target:
            self.view.setGeometry(target)

    def anchor(self) -> tuple[int, int, bool]:
        """What's remembered is the right edge, and the top edge or the bottom one: so it
        grows leftward, and downward when it sits high on the screen or upward otherwise. As
        (right, that edge's y, whether it's the top). Saved before CTally could grow downward,
        it's just [right, bottom]. A corner saved on a monitor that is no longer attached must
        not come back off-screen; a drop is settled inside the screen, so just inside the
        corner is enough."""
        saved = self.prefs["anchor"]
        if isinstance(saved, (list, tuple)) and len(saved) in (2, 3):
            try:
                right, edge = round(float(saved[0])), round(float(saved[1]))
            except (TypeError, ValueError):
                right = edge = None
            top = len(saved) == 3 and saved[2] == "top"
            areas = [s.availableGeometry() for s in QGuiApplication.screens()]
            area = next((a for a in areas if right is not None and a.contains(QPoint(right - 1, edge if top else edge - 1))),
                        None)
            if area is not None:
                height = self.view.preferred_size().height()
                if len(saved) == 2 and edge - height / 2 < area.center().y():
                    # Left high on the screen before it could grow downward: pin its top
                    # edge where it is now, and from here on it opens downward.
                    edge, top = edge - height, True
                    self.prefs["anchor"] = [right, edge, "top"]
                return right, edge, top
        screen = QGuiApplication.primaryScreen()
        if screen is None:
            return 120 + INSET, 120 + INSET, False
        area = screen.availableGeometry()
        return area.x() + area.width() - INSET, area.y() + area.height() - INSET, False

    def settle_after_drag(self) -> None:
        """Dropped partly off-screen or over the Dock, it is pulled back inside, and where it
        lands is the corner it grows from from now on: the top-right one in the top half of
        the screen, so the list opens downward there, else the bottom-right."""
        frame = self.view.geometry()
        screen = (QGuiApplication.screenAt(frame.center()) or self.view.screen()
                  or QGuiApplication.primaryScreen())
        top = False
        if screen is not None:
            area = screen.availableGeometry()
            x, y = _clamped(frame, area)
            if (x, y) != (frame.x(), frame.y()):
                self.view.move(x, y)
                frame.moveTo(x, y)
            top = frame.center().y() < area.center().y()
        right = frame.x() + frame.width()
        self.prefs["anchor"] = [right, frame.y(), "top"] if top else [right, frame.y() + frame.height(), "bottom"]
        self.fit()

    def _screen_added(self, screen) -> None:
        screen.availableGeometryChanged.connect(self.fit)
        QTimer.singleShot(0, self.fit)

    def _screen_under_pointer(self):
        return QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()

    # MARK: Another ctally asking

    def _accept(self) -> None:
        while self.server.hasPendingConnections():
            connection = self.server.nextPendingConnection()
            connection.readyRead.connect(lambda c=connection: self._answer(c))
            connection.disconnected.connect(connection.deleteLater)

    def _answer(self, connection) -> None:
        """`ctally run` while running opens the settings; `ctally setup` and `uninstall` ask
        the old instance to quit, and `setup` checks the new one answers. The reply says it's
        done."""
        if not connection.canReadLine():
            return
        word = bytes(connection.readLine()).decode(errors="replace").strip()
        if word == "show":
            self.show_settings()
        connection.write(b"ok\n")
        connection.flush()
        if word == "quit":
            connection.waitForBytesWritten(500)
            QTimer.singleShot(0, self.app.quit)

    def _shut_down(self) -> None:
        self.poll_timer.stop()
        self.frame_timer.stop()
        self.server.close()             # takes the socket file with it
        if self.tray is not None:
            self.tray.hide()


class _Menu(QMenu):
    """A menu that keeps the time an item was picked, by the window system's clock: on X11 an
    item that brings a terminal forward needs it, as a click on a row does (focus.focus)."""
    when = 0

    def mouseReleaseEvent(self, event) -> None:
        self.when = event.timestamp()
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event) -> None:
        self.when = event.timestamp()
        super().keyPressEvent(event)


def _menu_text(text: str, limit: int = 72) -> str:
    """Words as a menu item shows them as they are: one line, not too long, an & not taken for
    a shortcut key."""
    text = " ".join(str(text).split())
    if len(text) > limit:
        text = text[:limit - 1].rstrip() + "…"
    return text.replace("&", "&&")


def _clamped(frame: QRect, area: QRect) -> tuple[int, int]:
    """Where a frame's top-left goes so that the whole frame sits inside an area."""
    x = max(min(frame.x(), area.x() + area.width() - frame.width()), area.x())
    y = max(min(frame.y(), area.y() + area.height() - frame.height()), area.y())
    return x, y
