"""
Wake Bot launcher for bl32ID.

One click makes sure the Slack bot (beamline_agent.slack_bridge) is running
and connected. Slack is reachable only from the bridge host (txmthree) while
EPICS is reachable only from here, so slackbot/start_slack_bot.sh sets up a
Slack-only proxy on the bridge host, an ssh forward to it, and the bot itself.
It is idempotent: if everything is already up it just says so.
"""

import os
import subprocess
import sys
import threading

from PyQt5 import QtCore, QtWidgets

SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                      "slackbot", "start_slack_bot.sh")


class _Result(QtCore.QObject):
    done = QtCore.pyqtSignal(bool, str)


class WakeBotDialog(QtWidgets.QDialog):
    """Launcher: wakes the Slack bot in the background, then reports."""

    BUTTON_TEXT = "Wake Bot"
    GROUP       = "Tools"
    HANDLER_TYPE = 'launcher'

    TIMEOUT_S = 120

    def __init__(self, parent=None, logger=None):
        super().__init__(parent)
        self.logger = logger
        self._wake()
        self.reject()

    def _log(self, msg, level="info"):
        if self.logger:
            getattr(self.logger, level)(msg)

    def _wake(self):
        if not os.path.exists(SCRIPT):
            QtWidgets.QMessageBox.critical(
                self.parent(), "Wake Bot", f"Script not found:\n{SCRIPT}")
            return
        # Lives on the main window so it survives this dialog being closed.
        res = _Result()
        owner = self.parent() or QtWidgets.QApplication.instance()
        owner._wakebot_result = res
        res.done.connect(self._finished)
        self._log("Wake Bot: starting Slack bot…")
        threading.Thread(target=self._run, args=(res,), daemon=True).start()

    def _run(self, res):
        env = dict(os.environ, PYTHON=sys.executable)
        try:
            p = subprocess.run(["bash", SCRIPT], env=env, text=True,
                               capture_output=True, timeout=self.TIMEOUT_S)
            out = (p.stdout + p.stderr).strip()
            res.done.emit(p.returncode == 0, out)
        except subprocess.TimeoutExpired:
            res.done.emit(False, f"Timed out after {self.TIMEOUT_S} s.")
        except Exception as ex:
            res.done.emit(False, f"{type(ex).__name__}: {ex}")

    def _finished(self, ok, out):
        self._log(f"Wake Bot: {'ok' if ok else 'FAILED'}\n{out}",
                  "info" if ok else "error")
        box = QtWidgets.QMessageBox.information if ok else QtWidgets.QMessageBox.warning
        box(None, "Wake Bot",
            ("Slack bot is up.\n\n" if ok else "Could not wake the Slack bot.\n\n")
            + out[-1500:])
