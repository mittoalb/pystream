"""
PRMin — phase-ring alignment by minimising the image mean (bl32ID)

The inverse of QGMax. Without a sample, all light is undiffracted and
passes the objective's back focal plane as the condenser's annulus. The
phase ring absorbs part of it, so the image is darkest when the ring
overlaps the annulus best.

For each pass (X, Y, X, … alternating) one ring motor is scanned across
its current position, the (ring-current-normalised) image mean is
recorded, and the motor is moved to the CENTRE of the dip — the midpoint
of its two half-depth edges, not just the darkest point, so a
flat-bottomed dip (ring wider than the annulus) still lands in the middle.
If the darkest point is at the edge of the scan, the scan is re-centred
there and repeated (walks toward the dip, like QGMax's hill climbing).
"""

import logging
import os
import subprocess
import threading
import time
from typing import Callable, Optional

import numpy as np
import pyqtgraph as pg
from PyQt5 import QtCore, QtWidgets

from .plugin_settings import load_settings, save_settings


# Re-centre and rescan at most this many times per pass when the darkest
# point is at the scan edge.
MAX_WALKS = 3


# ── analysis ────────────────────────────────────────────────────────────

def dip_centre(pos, val, min_depth_frac=0.02):
    """Find the centre of an intensity dip.

    pos, val: sequences (pos increasing). Returns a dict with
      status  'ok' | 'edge' | 'shallow' | 'few'
      centre  dip centre (ok), or the darkest position (edge)
      depth   fractional depth (base - min) / base
      left, right  half-depth crossing positions (ok)
    """
    pos = np.asarray(pos, float)
    val = np.asarray(val, float)
    n = len(pos)
    if n < 3:
        return {"status": "few"}
    # 3-point smoothing to locate the minimum robustly against noise.
    sm = val.copy()
    sm[1:-1] = (val[:-2] + val[1:-1] + val[2:]) / 3.0
    i = int(np.argmin(sm))
    if i == 0 or i == n - 1:
        return {"status": "edge", "centre": float(pos[i])}
    vmin = float(sm[i])
    # Base = the brightest part of the profile (mean of the top 3 points,
    # for noise); the dip must rise past half depth on BOTH sides inside
    # the scan, otherwise it is not fully covered → 'edge' (re-centre).
    base = float(np.sort(val)[-3:].mean())
    depth = (base - vmin) / base if base > 0 else 0.0
    if depth < min_depth_frac:
        return {"status": "shallow", "depth": depth}
    half = vmin + 0.5 * (base - vmin)
    if val[:i + 1].max() < half or val[i:].max() < half:
        return {"status": "edge", "centre": float(pos[i]), "depth": depth}

    def cross(j_from, step):
        j = j_from
        while 0 <= j + step < n and val[j + step] < half:
            j += step
        k = j + step                    # first point at/above half
        if not 0 <= k < n:
            return float(pos[j])
        v0, v1 = val[j], val[k]
        t = 0.5 if v1 == v0 else (half - v0) / (v1 - v0)
        return float(pos[j] + t * (pos[k] - pos[j]))

    left = cross(i, -1)
    right = cross(i, +1)
    return {"status": "ok", "centre": 0.5 * (left + right),
            "depth": depth, "left": left, "right": right}


# ── EPICS via the CA command-line tools (same idiom as QGMax) ──────────

def _caget(pv: str) -> Optional[float]:
    try:
        r = subprocess.run(["caget", "-t", pv], capture_output=True,
                           text=True, timeout=5)
        if r.returncode == 0:
            return float(r.stdout.strip())
    except Exception:
        pass
    return None


def _caput_wait(pv: str, value: float, timeout_s: float = 60.0) -> bool:
    """caput with completion callback; returns when the motor is done."""
    try:
        r = subprocess.run(
            ["caput", "-c", "-w", str(timeout_s), pv, repr(float(value))],
            capture_output=True, text=True, timeout=timeout_s + 5)
        return r.returncode == 0
    except Exception:
        return False


def _caput_nowait(pv: str, value: str) -> None:
    try:
        subprocess.run(["caput", pv, value], capture_output=True,
                       text=True, timeout=2)
    except Exception:
        pass


# ── worker ─────────────────────────────────────────────────────────────

class PRMinWorker(QtCore.QThread):
    log = QtCore.pyqtSignal(str)
    pass_started = QtCore.pyqtSignal(int, str)          # pass index, label
    point = QtCore.pyqtSignal(float, float)             # position, value
    pass_result = QtCore.pyqtSignal(dict)               # dip_centre() + extras
    done = QtCore.pyqtSignal(bool, str, dict)           # ok, message, result

    def __init__(self, params: dict, get_image: Callable, parent=None):
        super().__init__(parent)
        self.p = params
        self.get_image = get_image
        self._stop = threading.Event()

    def stop(self):
        self._stop.set()

    # -- helpers --
    def _sleep(self, s):
        return self._stop.wait(max(0.0, s))   # True → stop requested

    @staticmethod
    def _signature(img):
        if img is None:
            return None
        flat = np.asarray(img).ravel()
        return (id(img), float(flat[:: max(1, flat.size // 997)].sum()))

    def _measure(self):
        """Mean of `frames` distinct frames, normalised to ring current."""
        n = max(1, int(self.p["frames"]))
        timeout = max(3.0, 4 * float(self.p["settle_s"]))
        means = []
        sig = self._signature(self.get_image())
        t_end = time.time() + timeout * n
        while len(means) < n and time.time() < t_end:
            if self._stop.is_set():
                return None
            img = self.get_image()
            s = self._signature(img)
            if img is not None and s != sig:
                means.append(float(np.mean(img)))
                sig = s
            else:
                self._sleep(0.05)
        if not means:                     # no new frame — use what is shown
            img = self.get_image()
            if img is None:
                return None
            means.append(float(np.mean(img)))
            self.log.emit("  (no new frame arrived — used the current one)")
        v = float(np.mean(means))
        ring_pv = self.p["ring_pv"].strip()
        if ring_pv:
            cur = _caget(ring_pv)
            if cur and cur > 1.0:
                v = v / cur * 100.0       # counts per 100 mA
        return v

    def _move(self, pv, pos, approach):
        """Move, approaching from below by `approach` (backlash)."""
        if approach > 0 and not _caput_wait(pv, pos - approach):
            return False
        return _caput_wait(pv, pos)

    # -- main --
    def run(self):
        p = self.p
        motors = {"X": (p["x_pv"], p["x_step"], p["x_range"]),
                  "Y": (p["y_pv"], p["y_step"], p["y_range"])}
        start = {k: _caget(m[0]) for k, m in motors.items()}
        for k, v in start.items():
            if v is None:
                self.done.emit(False, f"Cannot read {k} motor {motors[k][0]}", {})
                return
        self.log.emit(f"Start: X={start['X']:.5f}  Y={start['Y']:.5f}")
        result = {"start": dict(start)}
        order = [("X", "Y")[i % 2] for i in range(int(p["passes"]))]

        try:
            for ip, axis in enumerate(order):
                pv, step, rng = motors[axis]
                nhalf = max(1, int(round(rng / step)))
                walks = 0
                while True:
                    centre0 = _caget(pv)
                    if centre0 is None:
                        raise RuntimeError(f"Cannot read {axis} motor {pv}")
                    positions = centre0 + step * np.arange(-nhalf, nhalf + 1)
                    label = (f"Pass {ip + 1}/{len(order)}: {axis} "
                             f"{positions[0]:.5f} → {positions[-1]:.5f}"
                             + (f" (re-centred {walks}×)" if walks else ""))
                    self.log.emit(label)
                    self.pass_started.emit(ip, label)
                    vals = []
                    for j, x in enumerate(positions):
                        ok = (self._move(pv, x, step) if j == 0
                              else _caput_wait(pv, x))
                        if not ok:
                            raise RuntimeError(f"{axis} move to {x:.5f} failed")
                        if self._sleep(float(p["settle_s"])):
                            raise InterruptedError
                        v = self._measure()
                        if v is None:
                            if self._stop.is_set():
                                raise InterruptedError
                            raise RuntimeError("No image available")
                        vals.append(v)
                        self.point.emit(float(x), v)
                    r = dip_centre(positions, vals, p["min_depth_pct"] / 100.0)
                    r.update(axis=axis, positions=list(map(float, positions)),
                             values=vals)
                    self.pass_result.emit(r)
                    if r["status"] == "edge" and walks < MAX_WALKS:
                        walks += 1
                        self.log.emit(f"  darkest point at the scan edge "
                                      f"({r['centre']:.5f}) — re-centring there")
                        if not self._move(pv, r["centre"], step):
                            raise RuntimeError(f"{axis} move failed")
                        continue
                    break

                if r["status"] != "ok":
                    why = {"edge": "the dip is still at the scan edge — "
                                   "widen the range",
                           "shallow": f"no dip deeper than "
                                      f"{p['min_depth_pct']:.1f}% "
                                      f"(found {100 * r.get('depth', 0):.2f}%)",
                           "few": "too few points"}[r["status"]]
                    raise RuntimeError(f"{axis}: {why}")
                self.log.emit(
                    f"  {axis} dip {100 * r['depth']:.1f}% deep, edges "
                    f"{r['left']:.5f} / {r['right']:.5f} → centre "
                    f"{r['centre']:.5f}")
                if not self._move(pv, r["centre"], step):
                    raise RuntimeError(f"{axis} move to centre failed")
                result[axis] = r["centre"]
                result[f"{axis}_depth_pct"] = 100 * r["depth"]

            if self._sleep(float(p["settle_s"])):
                raise InterruptedError
            final = self._measure()
            result["final_value"] = final
            self.done.emit(True, "Done: X={}  Y={}".format(
                f"{result.get('X', start['X']):.5f}",
                f"{result.get('Y', start['Y']):.5f}"), result)

        except InterruptedError:
            self._restore(motors, start)
            self.done.emit(False, "Stopped — motors returned to start", result)
        except Exception as ex:
            self._restore(motors, start)
            self.done.emit(False, f"{ex} — motors returned to start", result)

    def _restore(self, motors, start):
        for k, (pv, step, _) in motors.items():
            if start.get(k) is not None:
                self.log.emit(f"Restoring {k} → {start[k]:.5f}")
                self._move(pv, start[k], step)


# ── dialog ─────────────────────────────────────────────────────────────

class PRMinDialog(QtWidgets.QDialog):
    """Align the phase ring by minimising the image mean."""

    BUTTON_TEXT = "PRMin"
    GROUP = "Test"          # → "Alignment" once validated on the beamline
    HANDLER_TYPE = 'singleton'

    def __init__(self, parent=None, logger: Optional[logging.Logger] = None):
        super().__init__(parent)
        self.logger = logger
        self.setWindowTitle("PRMin — Phase Ring")
        self.resize(640, 760)
        self.worker: Optional[PRMinWorker] = None
        self._xs, self._ys = [], []
        self._build_ui()
        self._restore_settings()

    # -- UI --
    def _build_ui(self):
        lay = QtWidgets.QVBoxLayout(self)
        title = QtWidgets.QLabel("PRMin - Phase Ring Alignment")
        title.setStyleSheet("font-size: 16pt; font-weight: bold;")
        lay.addWidget(title)
        desc = QtWidgets.QLabel(
            "Scans the two phase-ring motors and moves each to the centre of "
            "the intensity dip (ring over the condenser annulus). "
            "Take the sample out of the field of view first.")
        desc.setWordWrap(True)
        lay.addWidget(desc)

        self.tabs = QtWidgets.QTabWidget()
        lay.addWidget(self.tabs)

        # Control tab
        ctl = QtWidgets.QWidget()
        cl = QtWidgets.QVBoxLayout(ctl)
        row = QtWidgets.QHBoxLayout()
        self.run_btn = QtWidgets.QPushButton("Run")
        self.run_btn.setStyleSheet("QPushButton { font-size: 12pt; padding: 10px; }")
        self.run_btn.clicked.connect(self.start_run)
        self.stop_btn = QtWidgets.QPushButton("Stop")
        self.stop_btn.setStyleSheet("QPushButton { font-size: 12pt; padding: 10px; }")
        self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(self.stop_run)
        row.addWidget(self.run_btn)
        row.addWidget(self.stop_btn)
        cl.addLayout(row)

        self.status_label = QtWidgets.QLabel("Status: Idle")
        self.status_label.setStyleSheet("padding: 5px; font-weight: bold;")
        cl.addWidget(self.status_label)
        self.pos_label = QtWidgets.QLabel("Ring: --")
        self.pos_label.setStyleSheet("padding: 5px;")
        cl.addWidget(self.pos_label)

        self.plot = pg.PlotWidget()
        self.plot.setLabel("bottom", "position (mm)")
        self.plot.setLabel("left", "mean (per 100 mA)")
        self.plot.showGrid(x=True, y=True, alpha=0.3)
        self.plot.setMinimumHeight(220)
        self.curve = self.plot.plot([], [], pen=pg.mkPen("#3498db", width=2),
                                    symbol="o", symbolSize=5,
                                    symbolBrush="#3498db")
        self.centre_line = pg.InfiniteLine(angle=90, pen=pg.mkPen("#e74c3c", width=2))
        self.edge_lines = [pg.InfiniteLine(angle=90, pen=pg.mkPen(
            "#e67e22", width=1, style=QtCore.Qt.DashLine)) for _ in range(2)]
        for ln in [self.centre_line] + self.edge_lines:
            ln.hide()
            self.plot.addItem(ln)
        cl.addWidget(self.plot, 1)

        self.log_text = QtWidgets.QTextEdit()
        self.log_text.setReadOnly(True)
        self.log_text.setMaximumHeight(180)
        cl.addWidget(self.log_text)
        self.tabs.addTab(ctl, "Control")

        # Settings tab
        st = QtWidgets.QWidget()
        sl = QtWidgets.QVBoxLayout(st)

        def mm_spin(val, lo=0.00001, hi=10.0):
            s = QtWidgets.QDoubleSpinBox()
            s.setDecimals(5)
            s.setRange(lo, hi)
            s.setSingleStep(0.001)
            s.setValue(val)
            s.setSuffix(" mm")
            return s

        for axis, pv in (("X", "32idbTXM:mcs2:c3:m1"), ("Y", "32idbTXM:mcs2:c3:m2")):
            g = QtWidgets.QGroupBox(f"Phase ring {axis}")
            f = QtWidgets.QFormLayout(g)
            e = QtWidgets.QLineEdit(pv)
            stp = mm_spin(0.002)
            rng = mm_spin(0.02)
            f.addRow("Motor PV:", e)
            f.addRow("Step:", stp)
            f.addRow("Scan range ±:", rng)
            setattr(self, f"{axis.lower()}_pv", e)
            setattr(self, f"{axis.lower()}_step", stp)
            setattr(self, f"{axis.lower()}_range", rng)
            sl.addWidget(g)

        g = QtWidgets.QGroupBox("Measurement")
        f = QtWidgets.QFormLayout(g)
        self.passes = QtWidgets.QSpinBox()
        self.passes.setRange(1, 8)
        self.passes.setValue(3)
        self.passes.setToolTip("Alternating X, Y, X, … — the axes interact "
                               "slightly, so a second X pass refines it.")
        f.addRow("Passes (X, Y, X…):", self.passes)
        self.settle = QtWidgets.QDoubleSpinBox()
        self.settle.setRange(0.0, 30.0)
        self.settle.setDecimals(2)
        self.settle.setValue(0.5)
        self.settle.setSuffix(" s")
        self.settle.setToolTip("Wait after each move before reading frames.")
        f.addRow("Settle time:", self.settle)
        self.frames = QtWidgets.QSpinBox()
        self.frames.setRange(1, 50)
        self.frames.setValue(3)
        self.frames.setToolTip("Distinct frames averaged per point.")
        f.addRow("Frames per point:", self.frames)
        self.ring_pv = QtWidgets.QLineEdit("S:SRcurrentAI")
        self.ring_pv.setToolTip("Ring current PV to normalise by "
                                "(leave empty to disable).")
        f.addRow("Ring current PV:", self.ring_pv)
        self.min_depth = QtWidgets.QDoubleSpinBox()
        self.min_depth.setRange(0.1, 50.0)
        self.min_depth.setDecimals(1)
        self.min_depth.setValue(2.0)
        self.min_depth.setSuffix(" %")
        self.min_depth.setToolTip("A pass fails (motors restored) if the dip "
                                  "is shallower than this.")
        f.addRow("Minimum dip depth:", self.min_depth)
        self.status_pv = QtWidgets.QLineEdit("")
        self.status_pv.setPlaceholderText("optional, e.g. 32id:pystream:prmin")
        self.status_pv.setToolTip("Optional string PV set to Busy / Done.")
        f.addRow("Status PV:", self.status_pv)
        sl.addWidget(g)
        sl.addStretch()
        self.tabs.addTab(st, "Settings")

        bl = QtWidgets.QHBoxLayout()
        bl.addStretch()
        close = QtWidgets.QPushButton("Close")
        close.clicked.connect(self.close)
        bl.addWidget(close)
        lay.addLayout(bl)

    # -- helpers --
    def _log(self, msg: str):
        self.log_text.append(f"[{time.strftime('%H:%M:%S')}] {msg}")
        if self.logger:
            self.logger.info(f"PRMin: {msg}")

    def _get_image(self):
        viewer = self.parent()
        iv = getattr(viewer, "image_view", None) if viewer else None
        if iv is None:
            return None
        item = iv.getImageItem()
        return None if item is None else item.image

    def _params(self) -> dict:
        return {
            "x_pv": self.x_pv.text().strip(), "x_step": self.x_step.value(),
            "x_range": self.x_range.value(),
            "y_pv": self.y_pv.text().strip(), "y_step": self.y_step.value(),
            "y_range": self.y_range.value(),
            "passes": self.passes.value(), "settle_s": self.settle.value(),
            "frames": self.frames.value(), "ring_pv": self.ring_pv.text(),
            "min_depth_pct": self.min_depth.value(),
        }

    def _set_status_pv(self, value: str):
        pv = self.status_pv.text().strip()
        if pv:
            _caput_nowait(pv, value)

    @property
    def running(self) -> bool:
        return self.worker is not None and self.worker.isRunning()

    # -- run control --
    def start_run(self):
        if self.running:
            self._log("Already running — ignored")
            return
        if self._get_image() is None:
            self._log("ERROR: no image in the viewer — start the camera stream")
            return
        self._persist_settings()
        self._set_status_pv("Busy")
        self._log("=== PRMin run ===")
        self.status_label.setText("Status: Running")
        self.run_btn.setEnabled(False)
        self.stop_btn.setEnabled(True)
        self.worker = PRMinWorker(self._params(), self._get_image, self)
        self.worker.log.connect(self._log)
        self.worker.pass_started.connect(self._on_pass_started)
        self.worker.point.connect(self._on_point)
        self.worker.pass_result.connect(self._on_pass_result)
        self.worker.done.connect(self._on_done)
        self.worker.start()

    def stop_run(self):
        if self.running:
            self._log("Stop requested")
            self.worker.stop()

    def _on_pass_started(self, _ip, label):
        self.status_label.setText(f"Status: {label}")
        self._xs, self._ys = [], []
        self.curve.setData([], [])
        for ln in [self.centre_line] + self.edge_lines:
            ln.hide()

    def _on_point(self, x, v):
        self._xs.append(x)
        self._ys.append(v)
        self.curve.setData(self._xs, self._ys)

    def _on_pass_result(self, r):
        if r.get("status") == "ok":
            self.centre_line.setValue(r["centre"])
            self.centre_line.show()
            for ln, k in zip(self.edge_lines, ("left", "right")):
                ln.setValue(r[k])
                ln.show()

    def _on_done(self, ok, msg, result):
        self._log(msg)
        self.status_label.setText(f"Status: {'Done' if ok else 'Failed'} — {msg}")
        self.run_btn.setEnabled(True)
        self.stop_btn.setEnabled(False)
        if "X" in result or "Y" in result or ok:
            x = result.get("X", result.get("start", {}).get("X"))
            y = result.get("Y", result.get("start", {}).get("Y"))
            if x is not None and y is not None:
                self.pos_label.setText(f"Ring: X={x:.5f}  Y={y:.5f}")
        self._set_status_pv("Done")

    # -- persistence --
    def closeEvent(self, event):
        # Singleton: hide only; a running scan keeps going.
        self._persist_settings()
        event.accept()

    def _restore_settings(self):
        s = load_settings("PRMinDialog") or {}
        for a in ("x", "y"):
            getattr(self, f"{a}_pv").setText(s.get(f"{a}_pv", getattr(self, f"{a}_pv").text()))
            getattr(self, f"{a}_step").setValue(s.get(f"{a}_step", getattr(self, f"{a}_step").value()))
            getattr(self, f"{a}_range").setValue(s.get(f"{a}_range", getattr(self, f"{a}_range").value()))
        self.passes.setValue(int(s.get("passes", self.passes.value())))
        self.settle.setValue(s.get("settle_s", self.settle.value()))
        self.frames.setValue(int(s.get("frames", self.frames.value())))
        self.ring_pv.setText(s.get("ring_pv", self.ring_pv.text()))
        self.min_depth.setValue(s.get("min_depth_pct", self.min_depth.value()))
        self.status_pv.setText(s.get("status_pv", self.status_pv.text()))

    def _persist_settings(self):
        d = self._params()
        d["status_pv"] = self.status_pv.text().strip()
        save_settings("PRMinDialog", d)
