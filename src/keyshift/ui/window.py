"""Desktop console. Only the engine threads own live audio streams."""

from collections.abc import Callable
import json
import logging
import os
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, QSize, QUrl
from PySide6.QtGui import QDesktopServices, QPainter, QShortcut, QKeySequence
from PySide6.QtWidgets import (
    QComboBox, QFrame, QHBoxLayout, QLabel, QPushButton, QSizePolicy, QSlider,
    QSpinBox, QVBoxLayout, QWidget,
)

from ..analysis.key import KeyDetector, KeyDisplayStabilizer, KeyEstimate
from ..analysis.keys import (
    Key, all_keys, flip_mode, format_key, relative_key, semitones_for_target, shift_key,
)
from ..engine.devices import Device, enumerate_devices, is_cable_name
from ..engine.live import LiveEngine, Parameters, Stats
from ..engine.routing import (
    VBCABLE_URL, AutoRouter, CableRoute, detect_cable, guard_output_not_cable,
)
from .controls import CENTER, MINT, WHITE, Meter, Toggle, icon
from .media import MediaReader
from .theme import STYLE


def label(text: str, style: str = "") -> QLabel:
    widget = QLabel(text)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setObjectName(style)
    return widget


def glyph(name: str, size: int = 20, color: str = MINT) -> QLabel:
    widget = label("")
    widget.setPixmap(icon(name, color).pixmap(size, size))
    widget.setFixedSize(size, size)
    return widget


def button(text: str, symbol: str, style: str = "subtle") -> QPushButton:
    b = QPushButton(text)
    b.setObjectName(style)
    b.setCursor(Qt.CursorShape.PointingHandCursor)
    if symbol:
        b.setIcon(icon(symbol, WHITE if style == "round" else "#afb9cb"))
        b.setIconSize(QSize(21, 21) if style == "round" else QSize(17, 17))
    b.setFocusPolicy(Qt.FocusPolicy.TabFocus)
    return b


def line(vertical: bool = False) -> QFrame:
    w = QFrame()
    w.setObjectName("line")
    if vertical:
        w.setFixedWidth(1)
    else:
        w.setFixedHeight(1)
    return w


def card(horizontal: bool = False) -> tuple[QFrame, QHBoxLayout | QVBoxLayout]:
    panel = QFrame()
    panel.setObjectName("card")
    layout = QHBoxLayout(panel) if horizontal else QVBoxLayout(panel)
    layout.setContentsMargins(24, 20, 24, 20)
    layout.setSpacing(12)
    return panel, layout


class Selector(QComboBox):
    def __init__(self, name: str, height: int = 43):
        super().__init__()
        self.setAccessibleName(name)
        self.setFixedHeight(height)
        self.setMinimumContentsLength(8)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setPlaceholderText("Select a device")
        self.currentTextChanged.connect(self.setToolTip)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        p = QPainter(self)
        icon("down").paint(p, self.width() - 30, (self.height() - 19) // 2, 19, 19)


class Window(QWidget):
    def __init__(
        self,
        settings_path: Path | None = None,
        router: AutoRouter | None = None,
        enumerator: Callable[[bool], tuple[list[Device], list[Device]]] = enumerate_devices,
        enable_media: bool = True,
    ):
        super().__init__()
        self.settings_path = settings_path or Path(os.getenv("LOCALAPPDATA", Path.home())) / "KEYSHIFT" / "settings.json"
        self.router = router or AutoRouter()
        self.enumerator = enumerator
        self.cable: CableRoute | None = None
        self._all_outputs: list[Device] = []
        self._all_sources: list[Device] = []
        self._updating_route_ui = False
        self._updating_key_ui = False
        self.engine: LiveEngine | None = None
        self.detector: KeyDetector | None = None
        self.stabilizer = KeyDisplayStabilizer(hold_seconds=3.0)
        self._manual_key: Key | None = None
        self._detected_key: Key | None = None
        self._last_estimate = KeyEstimate()
        self._last_nonempty_track: tuple[str, str] = ("", "")
        self.closing = False

        recovered = self.router.recover_on_launch()
        self.router.consume_recovery()

        self.setWindowTitle("KEYSHIFT")
        self.setWindowIcon(icon("brand", MINT))
        self.setObjectName("window")
        self.setStyleSheet(STYLE)
        self.resize(1000, 720)

        self.saved: dict = {}
        settings_error = False
        if self.settings_path.exists():
            try:
                data = json.loads(self.settings_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    self.saved = data
            except (ValueError, OSError):
                settings_error = True

        root = QVBoxLayout(self)
        root.setContentsMargins(26, 21, 26, 23)
        root.setSpacing(17)
        root.addLayout(self.header())

        self.message = label("")
        self.message.setWordWrap(True)
        self.message.setStyleSheet("color:#ffabb2; font-size:13px")
        self.message.hide()
        root.addWidget(self.message)

        body = QHBoxLayout()
        body.setSpacing(16)
        body.addWidget(self.pitch_panel(), 12)
        body.addWidget(self.route_panel(), 10)
        root.addLayout(body, 1)
        root.addWidget(self.telemetry())

        self.shortcut = QShortcut(QKeySequence("B"), self)
        self.shortcut.setAutoRepeat(False)
        self.shortcut.activated.connect(self.bypass.toggle)
        self.set_active(False)
        self.status("Idle")

        if settings_error:
            self.message.setText("Device settings could not be read. Select the devices again.")
            self.message.show()

        self.refresh(False)
        self._refresh_key_ui()
        if recovered.restored:
            self._show_notice(recovered.message)

        self.media = MediaReader() if enable_media else None
        if self.media:
            self.media.start()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.timer.start(60)

    def header(self) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setSpacing(12)
        row.addWidget(glyph("brand", 35))
        row.addWidget(label("KEYSHIFT", "brand"))
        row.addSpacing(12)
        row.addWidget(line(True))
        row.addSpacing(10)
        media = QVBoxLayout()
        media.setSpacing(2)
        media.addWidget(label("NOW PLAYING", "eyebrow"))
        self.track = label("No media detected", "title")
        self.track.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        media.addWidget(self.track)
        row.addLayout(media, 1)
        self.state = label("")
        self.state.setAlignment(CENTER)
        self.state.setFixedHeight(29)
        row.addWidget(self.state)
        self.start = button("Start", "play", "start")
        self.start.setFixedSize(130, 44)
        self.start.clicked.connect(self.toggle_engine)
        row.addWidget(self.start)
        return row

    def pitch_panel(self) -> QFrame:
        panel, box = card()
        box.setSpacing(12)
        top = QHBoxLayout()
        top.addWidget(label("Key & pitch", "heading"))
        top.addStretch()
        self.reset = button(" Reset", "reset")
        self.reset.setToolTip("Reset shift back to the original key (0 semitones)")
        top.addWidget(self.reset)
        box.addLayout(top)

        # Prominent Key Display
        keybox = QFrame()
        keybox.setObjectName("keybox")
        kbox = QVBoxLayout(keybox)
        kbox.setContentsMargins(16, 14, 16, 14)
        kbox.setSpacing(8)
        badge_row = QHBoxLayout()
        self.key_status = label("Start audio to detect key", "eyebrow")
        badge_row.addWidget(self.key_status)
        badge_row.addStretch()
        self.confidence_badge = label("", "small")
        badge_row.addWidget(self.confidence_badge)
        kbox.addLayout(badge_row)

        self.key_readout = label("Original: —   ->   Now: —", "keymain")
        self.key_readout.setWordWrap(True)
        kbox.addWidget(self.key_readout)

        self.semitone_readout = label("0 semitones (original key)", "small")
        kbox.addWidget(self.semitone_readout)
        box.addWidget(keybox)

        # Target-key picker
        target_row = QHBoxLayout()
        target_row.setSpacing(10)
        target_row.addWidget(label("Target key", "title"))
        self.target_combo = Selector("Target key", height=36)
        self.target_combo.setPlaceholderText("Waiting for key…")
        self.target_combo.currentIndexChanged.connect(self.on_target_key_selected)
        target_row.addWidget(self.target_combo, 1)
        box.addLayout(target_row)

        # Semitone slider & step buttons (secondary control)
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setAccessibleName("Pitch in semitones")
        self.slider.setRange(-12, 12)
        self.slider.setPageStep(1)
        self.slider.setCursor(Qt.CursorShape.PointingHandCursor)
        self.slider.setFixedHeight(24)
        self.reset.clicked.connect(lambda: self.slider.setValue(0))

        slider_row = QHBoxLayout()
        slider_row.setSpacing(10)
        minus_btn = button("", "minus", "round")
        minus_btn.setFixedSize(36, 36)
        minus_btn.setAccessibleName("Lower pitch")
        minus_btn.clicked.connect(lambda: self.slider.setValue(self.slider.value() - 1))
        plus_btn = button("", "plus", "round")
        plus_btn.setFixedSize(36, 36)
        plus_btn.setAccessibleName("Raise pitch")
        plus_btn.clicked.connect(lambda: self.slider.setValue(self.slider.value() + 1))
        slider_row.addWidget(minus_btn)
        slider_row.addWidget(self.slider, 1)
        slider_row.addWidget(plus_btn)
        box.addLayout(slider_row)

        self.slider.valueChanged.connect(self.on_slider_changed)

        marks = QHBoxLayout()
        for text in ("−12", "−6", "0", "+6", "+12"):
            if marks.count():
                marks.addStretch()
            item = label(text, "small")
            item.setAlignment(CENTER)
            marks.addWidget(item)
        ruler = QWidget()
        ruler.setFixedHeight(18)
        marks.setContentsMargins(46, 0, 46, 0)
        ruler.setLayout(marks)
        box.addWidget(ruler)

        # "Wrong key?" manual override controls
        wrong_row = QHBoxLayout()
        wrong_row.setSpacing(8)
        wrong_row.addWidget(label("Wrong key?", "small"))
        self.override_combo = Selector("Original key override", height=34)
        self.override_combo.setPlaceholderText("Set original key")
        self.override_combo.currentIndexChanged.connect(self.on_override_selected)
        wrong_row.addWidget(self.override_combo, 1)

        self.flip_mode_btn = QPushButton("Maj ↔ Min")
        self.flip_mode_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.flip_mode_btn.setFixedHeight(34)
        self.flip_mode_btn.clicked.connect(self.on_flip_mode)
        wrong_row.addWidget(self.flip_mode_btn)

        self.auto_key_btn = QPushButton("Auto")
        self.auto_key_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.auto_key_btn.setFixedHeight(34)
        self.auto_key_btn.clicked.connect(self.on_return_auto_key)
        wrong_row.addWidget(self.auto_key_btn)
        box.addLayout(wrong_row)

        box.addStretch(1)
        box.addWidget(line())
        self.voice = Toggle("Voice preservation", True)
        self.bypass = Toggle("Bypass")
        for text, symbol, switch in (("Voice preservation", "wave", self.voice),
                                      ("Bypass", "bypass", self.bypass)):
            row = QHBoxLayout()
            row.setContentsMargins(0, 4, 0, 4)
            row.setSpacing(12)
            row.addWidget(glyph(symbol, 19, "#abb4c6"))
            row.addWidget(label(text, "title"))
            if switch is self.bypass:
                key = label("B", "kbd")
                key.setAlignment(CENTER)
                key.setFixedSize(21, 20)
                row.addWidget(key)
            row.addStretch()
            row.addWidget(switch)
            box.addLayout(row)
            switch.toggled.connect(self.parameters_changed)
        return panel

    def route_panel(self) -> QFrame:
        panel, box = card()
        row = QHBoxLayout()
        row.addWidget(label("Routing", "heading"))
        row.addStretch()
        self.reload = button(" Refresh", "refresh")
        self.reload.clicked.connect(lambda: self.refresh(True))
        row.addWidget(self.reload)
        box.addLayout(row)

        auto_row = QHBoxLayout()
        auto_row.setContentsMargins(0, 2, 0, 2)
        auto_row.setSpacing(10)
        self.auto_route = Toggle("Auto-route", True)
        self.auto_route.toggled.connect(self.on_auto_route_toggled)
        auto_row.addWidget(label("Auto-route", "title"))
        auto_row.addStretch()
        auto_row.addWidget(self.auto_route)
        box.addLayout(auto_row)

        self.cable_status = label("", "small")
        self.cable_status.setWordWrap(True)
        box.addWidget(self.cable_status)

        self.sink = Selector("Output device")
        self.input_meter, self.output_meter = Meter(), Meter()
        out_group = QVBoxLayout()
        out_group.setSpacing(7)
        out_group.addWidget(label("Output · playback", "small"))
        out_group.addWidget(self.sink)
        out_group.addWidget(self.output_meter)
        box.addLayout(out_group)

        self.auto_note = label(
            "All system sound will be shifted and delayed ~0.5 s while running.",
            "small",
        )
        self.auto_note.setWordWrap(True)
        box.addWidget(self.auto_note)

        self.no_cable_card = QFrame()
        self.no_cable_card.setObjectName("hint")
        hint_layout = QVBoxLayout(self.no_cable_card)
        hint_layout.setContentsMargins(13, 12, 13, 12)
        hint_layout.setSpacing(8)
        top = QHBoxLayout()
        top.addWidget(glyph("info", 18), 0, Qt.AlignmentFlag.AlignTop)
        tip = QVBoxLayout()
        tip.setSpacing(4)
        tip.addWidget(label("Install VB-Cable for Auto-route", "title"))
        steps = label(
            "1. Download VB-Cable and extract the ZIP\n"
            "2. Right-click VBCABLE_Setup_x64.exe → Run as administrator\n"
            "3. Restart Windows, then click Re-check"
        )
        steps.setWordWrap(True)
        tip.addWidget(steps)
        top.addLayout(tip, 1)
        hint_layout.addLayout(top)
        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.download_cable = QPushButton("Open VB-Cable download")
        self.download_cable.setCursor(Qt.CursorShape.PointingHandCursor)
        self.download_cable.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(VBCABLE_URL)))
        self.recheck_cable = QPushButton("Re-check")
        self.recheck_cable.setCursor(Qt.CursorShape.PointingHandCursor)
        self.recheck_cable.clicked.connect(lambda: self.refresh(True))
        actions.addWidget(self.download_cable)
        actions.addWidget(self.recheck_cable)
        actions.addStretch()
        hint_layout.addLayout(actions)
        box.addWidget(self.no_cable_card)

        box.addStretch(1)
        box.addWidget(line())

        advanced = QHBoxLayout()
        self.advanced = button(" Advanced", "tune")
        self.advanced.setCheckable(True)
        self.advanced.toggled.connect(self.expand)
        advanced.addWidget(self.advanced)
        advanced.addStretch()
        self.size_label = label("400 ms buffer", "small")
        advanced.addWidget(self.size_label)
        self.buffer = QSpinBox()
        self.buffer.setAccessibleName("Target buffer in milliseconds")
        self.buffer.setRange(100, 1000)
        self.buffer.setSingleStep(50)
        self.buffer.setValue(400)
        self.buffer.setSuffix(" ms")
        self.buffer.setFixedSize(116, 32)
        self.buffer.hide()
        advanced.addWidget(self.buffer)
        box.addLayout(advanced)

        self.manual_panel = QWidget()
        manual_box = QVBoxLayout(self.manual_panel)
        manual_box.setContentsMargins(0, 6, 0, 0)
        manual_box.setSpacing(8)

        flats_row = QHBoxLayout()
        flats_row.addWidget(label("Prefer flats (Db vs C#)", "small"))
        flats_row.addStretch()
        self.flats_toggle = Toggle("Prefer flats", bool(self.saved.get("prefer_flats", False)))
        self.flats_toggle.toggled.connect(self.on_flats_toggled)
        flats_row.addWidget(self.flats_toggle)
        manual_box.addLayout(flats_row)

        self.manual_note = label("Manual routing · Input loopback", "small")
        self.source = Selector("Input loopback")
        manual_box.addWidget(self.manual_note)
        manual_box.addWidget(self.source)
        manual_box.addWidget(self.input_meter)
        self.manual_panel.hide()
        box.addWidget(self.manual_panel)
        return panel

    def expand(self, opened: bool) -> None:
        self.buffer.setVisible(opened)
        self.manual_panel.setVisible(opened)
        self.size_label.setText("Buffer" if opened else f"{self.buffer.value()} ms buffer")

    def telemetry(self) -> QFrame:
        panel, box = card(True)
        box.setContentsMargins(22, 16, 22, 16)
        self.values = []
        for text in ("Latency", "Buffer fill", "Underruns", "Overruns", "DSP CPU"):
            if self.values:
                box.addWidget(line(True))
            group = QVBoxLayout()
            group.setContentsMargins(10, 0, 0, 0)
            group.setSpacing(3)
            group.addWidget(label(text, "small"))
            value = label("—", "metric")
            self.values.append(value)
            group.addWidget(value)
            box.addLayout(group, 1)
        self.values[0].setToolTip("Estimated from measured queue depths and device-reported delays")
        self.values[-1].setToolTip("Processing thread CPU time as a percentage of one core")
        return panel

    @property
    def active_original_key(self) -> Key | None:
        return self._manual_key if self._manual_key is not None else self._detected_key

    def _refresh_key_ui(self) -> None:
        prefer_flats = self.flats_toggle.isChecked()
        semis = self.slider.value()
        orig = self.active_original_key
        est = self._last_estimate

        if semis == 0:
            semi_text = "0 semitones (original key)"
        elif abs(semis) == 1:
            semi_text = f"{semis:+d} semitone"
        else:
            semi_text = f"{semis:+d} semitones"
        self.semitone_readout.setText(semi_text)

        if self._manual_key is not None:
            self.key_status.setText("MANUAL ORIGINAL KEY")
            self.confidence_badge.setStyleSheet("color:#7de4c3; font-size:12px; font-weight:600")
            self.confidence_badge.setText("Override active")
        elif self.engine is not None and not est.ready:
            self.key_status.setText("DETECTING KEY…")
            self.confidence_badge.setStyleSheet("color:#a3aabb; font-size:12px")
            if est.active_seconds <= 0.05:
                self.confidence_badge.setText("Listening for audio…")
            else:
                self.confidence_badge.setText(f"{est.active_seconds:.1f} / {est.required_seconds:.1f} s")
        elif orig is not None:
            self.key_status.setText("DETECTED KEY")
            tier = est.confidence_level
            colors = {"high": "#63ebc1", "medium": "#efba66", "low": "#ff9ea9", "unknown": "#a3aabb"}
            self.confidence_badge.setStyleSheet(f"color:{colors[tier]}; font-size:12px; font-weight:600")
            self.confidence_badge.setText(f"{tier.capitalize()} confidence")
        else:
            self.key_status.setText("KEY DETECTION")
            self.confidence_badge.setStyleSheet("color:#a3aabb; font-size:12px")
            self.confidence_badge.setText("Start audio to detect")

        if orig is not None:
            orig_rel = relative_key(orig)
            now_key = shift_key(orig, semis)
            now_rel = relative_key(now_key)
            self.key_readout.setText(
                f"Original: {format_key(orig, prefer_flats)} ({format_key(orig_rel, prefer_flats)})"
                f"   ->   Now: {format_key(now_key, prefer_flats)} ({format_key(now_rel, prefer_flats)})"
            )
        elif self.engine is not None:
            if est.active_seconds <= 0.05:
                self.key_readout.setText("Detecting...  (waiting for non-silent audio)")
            else:
                pct = min(99, round(100 * est.active_seconds / max(0.1, est.required_seconds)))
                self.key_readout.setText(f"Detecting...  ({pct}% analyzed)")
        else:
            self.key_readout.setText("Original: —   ->   Now: —")

        self._updating_key_ui = True
        try:
            # Update 24-key manual override dropdown
            self.override_combo.clear()
            override_idx = -1
            for i, k in enumerate(all_keys()):
                self.override_combo.addItem(format_key(k, prefer_flats), k)
                if k == orig:
                    override_idx = i
            self.override_combo.setCurrentIndex(override_idx)

            # Update 12-tonic target-key dropdown (same mode as original)
            self.target_combo.clear()
            if orig is not None:
                self.target_combo.setEnabled(True)
                now_key = shift_key(orig, semis)
                target_idx = -1
                for i, k in enumerate(all_keys(orig.mode)):
                    self.target_combo.addItem(format_key(k, prefer_flats), k)
                    if k == now_key:
                        target_idx = i
                self.target_combo.setCurrentIndex(target_idx)
            else:
                self.target_combo.setEnabled(False)
                self.target_combo.setCurrentIndex(-1)
        finally:
            self._updating_key_ui = False

        self.flip_mode_btn.setEnabled(orig is not None)
        self.auto_key_btn.setEnabled(self._manual_key is not None)

    def on_slider_changed(self, _value: int) -> None:
        self.parameters_changed()
        self._refresh_key_ui()

    def on_target_key_selected(self, index: int) -> None:
        if self._updating_key_ui or index < 0:
            return
        orig = self.active_original_key
        target = self.target_combo.itemData(index)
        if orig is None or target is None:
            return
        self.slider.setValue(semitones_for_target(orig, target))

    def on_override_selected(self, index: int) -> None:
        if self._updating_key_ui or index < 0:
            return
        chosen = self.override_combo.itemData(index)
        if chosen is not None:
            self._manual_key = chosen
            self._refresh_key_ui()

    def on_flip_mode(self) -> None:
        orig = self.active_original_key
        if orig is None:
            return
        self._manual_key = flip_mode(orig)
        self._refresh_key_ui()

    def on_return_auto_key(self) -> None:
        self._manual_key = None
        if self.detector is not None:
            self.detector.reset()
        self.stabilizer.reset()
        self._detected_key = None
        self._last_estimate = KeyEstimate()
        self._refresh_key_ui()

    def on_flats_toggled(self, _checked: bool) -> None:
        self._refresh_key_ui()
        try:
            self.save()
        except OSError:
            pass

    def _populate_outputs(self, auto: bool) -> None:
        entries = [d for d in self._all_outputs if not (auto and is_cable_name(d.key))]
        current = self.sink.currentData()
        saved = current.key if current else self.saved.get("output")
        self.sink.clear()
        chosen = -1
        for i, d in enumerate(entries):
            self.sink.addItem(d.name, d)
            if d.key == saved:
                chosen = i
        if chosen < 0 and entries:
            chosen = next((i for i, d in enumerate(entries) if d.default), 0)
            if not auto and self.source.currentData() and entries[chosen].key == self.source.currentData().key:
                alternatives = [i for i, d in enumerate(entries) if d.key != self.source.currentData().key]
                if alternatives:
                    chosen = next((i for i in alternatives if any(w in entries[i].key
                                   for w in ("speaker", "headphone"))), alternatives[0])
        if chosen >= 0:
            self.sink.setCurrentIndex(chosen)

    def _populate_sources(self) -> None:
        entries = self._all_sources
        current = self.source.currentData()
        saved = current.key if current else self.saved.get("input")
        self.source.clear()
        chosen = -1
        for i, d in enumerate(entries):
            self.source.addItem(d.name.removesuffix(" [Loopback]"), d)
            if d.key == saved:
                chosen = i
        if chosen < 0 and entries:
            chosen = next((i for i, d in enumerate(entries) if d.default), 0)
            chosen = next((i for i, d in enumerate(entries) if "cable" in d.key), chosen)
        if chosen >= 0:
            self.source.setCurrentIndex(chosen)

    def _sync_route_mode(self) -> None:
        auto = self.auto_route.isChecked() and self.cable is not None
        self.auto_note.setVisible(auto)
        self.no_cable_card.setVisible(self.cable is None)
        self.source.setEnabled(not auto and self.engine is None)
        self.manual_note.setText(
            "Manual routing (turn off Auto-route above to edit)" if auto
            else "Manual routing · Input loopback"
        )
        if self.cable:
            self.cable_status.setStyleSheet("color:#7de4c3; font-size:13px")
            self.cable_status.setText(f"Cable detected · {self.cable.output.name}")
        else:
            self.cable_status.setStyleSheet("color:#a3aabb; font-size:13px")
            self.cable_status.setText("Virtual cable not detected")
        self._populate_outputs(auto)

    def on_auto_route_toggled(self, checked: bool) -> None:
        if self._updating_route_ui:
            return
        self._sync_route_mode()
        has_route = (self.cable is not None and self.sink.currentData() is not None) if checked else (
            self.source.currentData() is not None and self.sink.currentData() is not None
        )
        self.start.setEnabled(has_route)

    def refresh(self, force: bool) -> None:
        if self.engine:
            return
        try:
            sources, outputs = self.enumerator(force)
            self._all_sources = sources
            self._all_outputs = outputs
            endpoints = self.router.backend.list_render_endpoints()
            self.cable = detect_cable(sources, outputs, endpoints)
            self._populate_sources()

            self._updating_route_ui = True
            try:
                if self.cable is None:
                    self.auto_route.setChecked(False)
                    self.auto_route.setEnabled(False)
                else:
                    self.auto_route.setEnabled(True)
                    preferred = self.saved.get("auto_route")
                    self.auto_route.setChecked(True if preferred is None else bool(preferred))
            finally:
                self._updating_route_ui = False

            self._sync_route_mode()
            auto = self.auto_route.isChecked() and self.cable is not None
            if not sources or not outputs:
                raise RuntimeError("No WASAPI route available. Connect an output device and refresh.")
            if auto and not self.sink.currentData():
                raise RuntimeError("No real speakers or headphones output found.")
            self.start.setEnabled(True)
            self.status("Idle")
        except Exception as exc:
            self.start.setEnabled(False)
            self.status("Error", str(exc))

    def save(self) -> None:
        choices: dict = {
            k: box.currentData().key
            for k, box in (("input", self.source), ("output", self.sink))
            if box.currentData()
        }
        if self.cable is not None:
            choices["auto_route"] = self.auto_route.isChecked()
        choices["prefer_flats"] = self.flats_toggle.isChecked()
        if choices:
            self.settings_path.parent.mkdir(parents=True, exist_ok=True)
            self.settings_path.write_text(json.dumps(choices, indent=2), encoding="utf-8")

    def _show_notice(self, text: str) -> None:
        if not text:
            return
        self.message.setStyleSheet("color:#7de4c3; font-size:13px")
        self.message.setText(text)
        self.message.show()

    def status(self, state: str, detail: str = "") -> None:
        colors = {"Running": ("#1b382f", MINT), "Error": ("#42252e", "#ff9ea9")}
        bg, fg = colors.get(state, ("#242934", "#bbc2cf"))
        self.state.setStyleSheet(
            f"color:{fg};background:{bg};padding:0 12px;border-radius:14px;font-size:13px;font-weight:600"
        )
        self.state.setText("●  " + state)
        self.message.setStyleSheet("color:#ffabb2; font-size:13px")
        self.message.setText(detail)
        self.message.setVisible(bool(detail))

    def parameters(self) -> Parameters:
        return Parameters(self.slider.value(), self.voice.isChecked(), self.bypass.isChecked())

    def parameters_changed(self) -> None:
        if self.engine:
            self.engine.update(self.parameters())

    def set_active(self, active: bool) -> None:
        for w in (self.sink, self.reload, self.buffer, self.recheck_cable):
            w.setEnabled(not active)
        self.auto_route.setEnabled(not active and self.cable is not None)
        self.source.setEnabled(not active and not (self.auto_route.isChecked() and self.cable is not None))
        self.start.setEnabled(True)
        self.start.setProperty("active", active)
        self.start.setText(" Stop" if active else " Start")
        self.start.setIcon(icon("stop" if active else "play", "#10251f"))
        self.start.style().unpolish(self.start)
        self.start.style().polish(self.start)

    def _stop_detector(self) -> None:
        if self.detector is not None:
            self.detector.stop()
            self.detector = None

    def toggle_engine(self) -> None:
        if self.engine:
            self.engine.stop()
            self.start.setEnabled(False)
            self.status("Stopping")
            return
        engaged = False
        try:
            output = self.sink.currentData()
            if output is None:
                raise RuntimeError("Select an output device.")
            if self.auto_route.isChecked():
                if not self.cable:
                    raise RuntimeError("Virtual cable not detected.")
                guard_output_not_cable(output, self.cable)
                self.router.engage(self.cable, output)
                engaged = True
                source = self.cable.loopback
                on_stop = self.router.restore
                device_check = self.router.make_device_watch(output)
            else:
                source = self.source.currentData()
                if source is None:
                    raise RuntimeError("Select an input loopback device.")
                on_stop = None
                device_check = None

            self.stabilizer.reset()
            self._detected_key = None
            self._last_estimate = KeyEstimate()
            self.detector = KeyDetector(source.rate)
            self.detector.start()

            engine = LiveEngine(
                source, output, self.buffer.value(), self.parameters(),
                on_stop=on_stop, device_check=device_check,
                on_input_audio=self.detector.feed,
            )
            self.save()
            engine.start()
            self.engine = engine
            self.set_active(True)
            self.status("Starting")
            self._refresh_key_ui()
        except Exception as exc:
            self._stop_detector()
            if engaged:
                self.router.restore()
            self.status("Error", str(exc))

    def _handle_track_change(self, track: tuple[str, str]) -> None:
        if not any(track) or track == self._last_nonempty_track:
            return
        had_track = any(self._last_nonempty_track)
        self._last_nonempty_track = track
        if had_track:
            self._manual_key = None
            self.stabilizer.reset()
            self._detected_key = None
            self._last_estimate = KeyEstimate()
            if self.detector is not None:
                self.detector.reset()
            self._refresh_key_ui()

    def tick(self) -> None:
        track = self.media.track if self.media else ("", "")
        self._handle_track_change(track)
        title, artist = track
        text = "  ·  ".join(filter(None, (title, artist))) or "No media detected"
        self.track.setText(self.track.fontMetrics().elidedText(text, Qt.TextElideMode.ElideRight,
                                                              self.track.width()))
        self.track.setToolTip(text)

        engine = self.engine
        if engine and not engine.thread.is_alive():
            self.engine = None
            self._stop_detector()
            recovery = self.router.restore()
            if not recovery.restored:
                recovery = self.router.consume_recovery() or recovery
            self.set_active(False)
            if engine.error:
                detail = f"{engine.error}  ·  {recovery.message}" if recovery.restored else engine.error
                self.status("Error", detail)
            else:
                self.status("Idle")
                if recovery.restored:
                    self._show_notice(recovery.message)
            self._refresh_key_ui()
            if self.closing:
                self.close()
                return
        elif engine and engine.ready and not engine.stop_event.is_set():
            name = "Running" if engine.stats.playing else "Buffering"
            if not self.state.text().endswith(name):
                self.status(name)

        if self.detector is not None:
            est = self.detector.estimate
            new_key = self.stabilizer.update(est)
            if est != self._last_estimate or new_key != self._detected_key:
                self._last_estimate = est
                self._detected_key = new_key
                self._refresh_key_ui()

        stats = self.engine.stats if self.engine else Stats()
        self.input_meter.setPeak(stats.input_peak)
        self.output_meter.setPeak(stats.output_peak)
        values = (f"{stats.latency_ms:.0f} ms" if stats.playing else "—",
                  f"{stats.buffer_ms:.0f} ms", str(stats.underruns),
                  str(stats.overruns), f"{stats.cpu:.1f}%")
        for widget, value in zip(self.values, values):
            widget.setText(value)

    def nativeEvent(self, event_type, message):
        if event_type == b"windows_generic_MSG":
            import ctypes
            from ctypes import wintypes
            msg = wintypes.MSG.from_address(int(message))
            if msg.message in (0x0011, 0x0016):  # WM_QUERYENDSESSION, WM_ENDSESSION
                if self.engine:
                    self.engine.stop()
                self.router.restore()
        return super().nativeEvent(event_type, message)

    def closeEvent(self, event) -> None:
        if self.media:
            self.media.done.set()
        if self.engine:
            self.closing = True
            self.engine.stop()
            self.setEnabled(False)
            event.ignore()
            return
        self._stop_detector()
        self.timer.stop()
        self.router.restore()
        try:
            self.save()
        except OSError as exc:
            logging.warning("Could not save device choices: %s", exc)
        event.accept()
