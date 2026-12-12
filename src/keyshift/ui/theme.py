"""KEYSHIFT desktop palette and Qt widget styling."""

STYLE = """
QWidget { color: #eef1f7; font-family: "Segoe UI"; font-size: 14px; }
QWidget#window { background: #0e1015; }
QFrame#card { background: #181b22; border: 1px solid #2a2f39; border-radius: 18px; }
QFrame#keybox { background: #12151c; border: 1px solid #272d38; border-radius: 13px; }
QFrame#line { background: #2b303b; border: none; }
QLabel { background: transparent; }
QLabel#brand { font-size: 21px; font-weight: 800; letter-spacing: 1.6px; }
QLabel#heading { font-size: 18px; font-weight: 600; }
QLabel#keymain { font-size: 16px; font-weight: 700; color: #f3f5fa; }
QLabel#small { color: #a3aabb; font-size: 13px; }
QLabel#eyebrow { font-size: 11px; font-weight: 700; letter-spacing: 1.5px; color: #939bad; }
QLabel#title { font-weight: 600; font-size: 14px; }
QLabel#metric { font-size: 22px; font-weight: 600; }
QLabel#kbd { border-radius: 4px; border: 1px solid #454b57; color: #bac1ce; font-size: 11px; }
QPushButton { background: #242933; border: 1px solid #343a46; border-radius: 9px;
              padding: 6px 12px; font-weight: 600; color: #dae0eb; }
QPushButton:hover { background: #303743; }
QPushButton:pressed { background: #394353; }
QPushButton:focus, QComboBox:focus, QSpinBox:focus { border: 1px solid #63ebc1; }
QPushButton:disabled, QComboBox:disabled, QSpinBox:disabled { color: #777f91; }
QPushButton#round { border-radius: 23px; padding: 0; background: #292f3b; }
QPushButton#round:hover { background: #394353; }
QPushButton#start { color: #0c2821; background: #63ebc1; border: none; border-radius: 11px; font-size: 15px; }
QPushButton#start:hover { background: #88f4d4; }
QPushButton#start[active="true"] { background: #ff9096; }
QPushButton#start:disabled { background: #3e5552; color: #a7beb8; }
QPushButton#subtle { color: #bac2d0; background: transparent; border: none; padding: 4px 0px; font-size: 13px; }
QPushButton#subtle:hover { color: #63ebc1; }
QComboBox, QSpinBox { background: #101319; border: 1px solid #343a46; border-radius: 9px;
                       padding: 0 12px; font-size: 14px; }
QComboBox:hover { border-color: #515b6b; }
QComboBox::drop-down { width: 32px; border: none; }
QComboBox::down-arrow { image: none; }
QComboBox QAbstractItemView { background: #222732; padding: 5px; border: 1px solid #454f60;
    selection-background-color: #305449; selection-color: white; outline: none; }
QSlider::groove:horizontal { height: 5px; background: #3b4352; border-radius: 2px; }
QSlider::handle:horizontal { background: #63ebc1; width: 17px; margin: -6px 0;
                            border-radius: 8px; }
QSlider::handle:horizontal:hover, QSlider::handle:horizontal:focus { background: #9efadd; }
QFrame#hint { background: #172b2b; border: 1px solid #26443f; border-radius: 11px; }
QFrame#hint QLabel { color: #b1d2ca; font-size: 13px; }
QFrame#hint QLabel#title { color: #7de4c3; font-size: 13px; }
QToolTip { background: #282e39; color: #f1f4f8; padding: 6px; border: 1px solid #41495a; }
"""
