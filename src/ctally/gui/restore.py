"""The Restore Sessions window: what a snapshot has, to choose what of it comes back.

Each snapshot can be looked at, the one a restore would bring back first: its tmux sessions,
and in each the Claude Code sessions in its panes, by name, with their folders and when each
was last used, and anything that would keep one from starting (its folder gone, say). A tick on
a tmux session brings it back, its windows and panes as they were; a tick on a Claude Code
session in it starts that session in its pane, and without one its pane is a plain shell in its
folder. A tmux session running now is left as it is, so it can't be ticked. See snapshots.py.
"""
from __future__ import annotations

import time
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (QAbstractItemView, QComboBox, QHBoxLayout, QHeaderView, QLabel, QPushButton,
                               QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget)

from .. import snapshots
from ..snapshots import Places, Snapshots, Tmux
from .settings import app_icon, secondary

ADDRESS = Qt.UserRole           # on a pane's row: "0.1"
NAME = Qt.UserRole              # on a tmux session's row: its name


def tilde(folder: str) -> str:
    home = str(Path.home())
    return "~" + folder[len(home):] if folder == home or folder.startswith(home + "/") else folder


class RestoreWindow(QWidget):
    """Pick a snapshot, tick what of it to bring back, Restore."""

    restore_requested = Signal(object, object)      # the snapshot's path, and a snapshots.Choice
    closed = Signal()

    def __init__(self, store: Snapshots, tmux: Tmux, places: Places = Places()):
        super().__init__(None, Qt.Window | Qt.WindowTitleHint | Qt.WindowCloseButtonHint)
        self.store, self.tmux, self.places = store, tmux, places
        self.setWindowTitle("Restore Sessions")
        self.setWindowIcon(app_icon(64))
        self.paths: list[Path] = []
        self.running: set[str] = set()     # the tmux sessions running now
        self.live: set[str] = set()        # and the Claude Code sessions
        self._settling = False          # while ticks are set from here, not by a click

        which = QLabel("Snapshot")
        self.picker = QComboBox()
        self.picker.setAccessibleName("Snapshot")
        self.picker.currentIndexChanged.connect(self._show)
        top = QHBoxLayout()
        top.setSpacing(8)
        top.addWidget(which)
        top.addWidget(self.picker, 1)

        self.tree = QTreeWidget()
        self.tree.setColumnCount(3)
        self.tree.setHeaderLabels(["Session", "Folder", "Last used"])
        self.tree.setSelectionMode(QAbstractItemView.SingleSelection)     # Space ticks the row it's on
        self.tree.setRootIsDecorated(False)
        self.tree.setItemsExpandable(False)
        self.tree.setUniformRowHeights(True)
        header = self.tree.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.tree.itemChanged.connect(self._ticked)

        hint = QLabel("A ticked tmux session comes back with its windows and panes as they were. "
                      "A Claude Code session left unticked leaves its pane a plain shell, in its folder. "
                      "A tmux session running now is left as it is.")
        hint.setWordWrap(True)
        secondary(hint)
        self.summary = QLabel("")
        secondary(self.summary)

        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.setAutoDefault(False)
        self.cancel_button.clicked.connect(self.close)
        self.restore_button = QPushButton("Restore")
        self.restore_button.setAutoDefault(False)
        self.restore_button.setDefault(True)
        self.restore_button.clicked.connect(self._restore)
        buttons = QHBoxLayout()
        buttons.setSpacing(12)
        buttons.addWidget(self.summary, 1)
        buttons.addWidget(self.cancel_button)
        buttons.addWidget(self.restore_button)

        stack = QVBoxLayout(self)
        stack.setContentsMargins(20, 20, 20, 20)
        stack.setSpacing(12)
        stack.addLayout(top)
        stack.addWidget(self.tree, 1)
        stack.addWidget(hint)
        stack.addLayout(buttons)

        for keys in (QKeySequence(Qt.Key_Escape), QKeySequence("Ctrl+W")):
            QShortcut(keys, self, activated=self.close)
        self.resize(760, 520)

    # MARK: What's shown

    def refresh(self) -> None:
        """The snapshots as they are now, and what of each is running: the one a restore
        would bring back is shown first."""
        self.running = self.tmux.sessions(timeout=3)
        self.live = snapshots.running_now(self.places)
        entries = self.store.entries()
        self.paths = [path for path, _ in entries]
        picked = self.store.pick(self.running)
        now = time.time()
        self.picker.blockSignals(True)
        self.picker.clear()
        for path, data in entries:
            names = [s["name"] for s in data["sessions"]]
            _, claude = snapshots.counts(data["sessions"])
            missing = sum(1 for name in names if name not in self.running)
            text = (f"{snapshots.saved_when(data['saved_at'], now)}  ·  {len(names)} tmux session"
                    f"{'s' * (len(names) != 1)}, {claude} Claude Code")
            if not missing:
                text += "  ·  all running"
            self.picker.addItem(text)
        self.picker.setCurrentIndex(self.paths.index(picked) if picked in self.paths else 0)
        self.picker.blockSignals(False)
        self._show(self.picker.currentIndex())

    def _show(self, index: int) -> None:
        self._settling = True
        self.tree.clear()
        data = self.store.load(self.paths[index]) if 0 <= index < len(self.paths) else None
        for s in (data or {}).get("sessions", []):
            running = s["name"] in self.running
            top = QTreeWidgetItem([s["name"], "", "running now" if running else ""])
            top.setData(0, NAME, s["name"])
            font = top.font(0)
            font.setBold(True)
            top.setFont(0, font)
            if running:
                top.setFlags(top.flags() & ~Qt.ItemIsUserCheckable & ~Qt.ItemIsEnabled)
                top.setToolTip(0, "A tmux session of this name is running: a restore leaves it as it is")
            else:
                top.setFlags(top.flags() | Qt.ItemIsUserCheckable)
                top.setCheckState(0, Qt.Checked)
            self.tree.addTopLevelItem(top)
            for pane in snapshots.outline(s, self.places, self.live):
                when = snapshots.saved_when(pane.last, time.time()) if pane.claude and pane.last else ""
                title = pane.title or ("(no name)" if pane.claude else "shell")
                row = QTreeWidgetItem([title, tilde(pane.folder), pane.brief or when])
                row.setData(0, ADDRESS, pane.address)
                row.setToolTip(0, f"{s['name']}:{pane.address}  {pane.command or 'a plain shell'}")
                row.setToolTip(1, pane.folder)
                if pane.note:
                    row.setToolTip(2, pane.note)
                if pane.claude and not running:
                    row.setFlags(row.flags() | Qt.ItemIsUserCheckable)
                    row.setCheckState(0, Qt.Checked)
                else:
                    row.setFlags(row.flags() & ~Qt.ItemIsUserCheckable & ~Qt.ItemIsEnabled)
                top.addChild(row)
        self.tree.expandAll()
        self._settling = False
        self._count()

    # MARK: Ticks

    def _ticked(self, item: QTreeWidgetItem, column: int) -> None:
        """A tick on a tmux session goes to its Claude Code sessions, and one on a Claude Code
        session brings its tmux session with it."""
        if self._settling or column != 0:
            return
        self._settling = True
        try:
            parent = item.parent()
            if parent is None:
                for i in range(item.childCount()):
                    child = item.child(i)
                    if child.flags() & Qt.ItemIsUserCheckable:
                        child.setCheckState(0, item.checkState(0))
            elif item.checkState(0) == Qt.Checked and parent.checkState(0) != Qt.Checked:
                parent.setCheckState(0, Qt.Checked)
        finally:
            self._settling = False
        self._count()

    def choice(self) -> snapshots.Choice:
        """What's ticked: each tmux session, with the panes whose Claude Code sessions start."""
        found = {}
        for i in range(self.tree.topLevelItemCount()):
            top = self.tree.topLevelItem(i)
            if top.flags() & Qt.ItemIsUserCheckable and top.checkState(0) == Qt.Checked:
                found[top.data(0, NAME)] = {top.child(j).data(0, ADDRESS) for j in range(top.childCount())
                                            if top.child(j).flags() & Qt.ItemIsUserCheckable
                                            and top.child(j).checkState(0) == Qt.Checked}
        return found

    def _count(self) -> None:
        choice = self.choice()
        sessions, claude = len(choice), sum(len(panes) for panes in choice.values())
        self.restore_button.setEnabled(bool(choice))
        if not self.paths:
            self.summary.setText("No snapshots yet")
        elif not choice:
            self.summary.setText("Nothing ticked")
        else:
            self.summary.setText(f"{sessions} tmux session{'s' * (sessions != 1)}, "
                                 f"{claude} Claude Code session{'s' * (claude != 1)}")

    def busy(self) -> None:
        """Said when a restore is already under way, and this one can't start yet."""
        self.summary.setText("A restore is under way: try again once it's done")

    def _restore(self) -> None:
        index = self.picker.currentIndex()
        choice = self.choice()
        if 0 <= index < len(self.paths) and choice:
            self.restore_requested.emit(self.paths[index], choice)

    def closeEvent(self, event) -> None:
        super().closeEvent(event)
        self.closed.emit()
