"""Helper run in the `tomogui` conda env (it has OpenCV): grab one frame from
the 32-ID-B gauge webcam via CamRead/read_gauge.py and print a PNG crop of the
gauge display as base64 on stdout. Read-only; writes no files."""
import base64
import importlib.util
import sys

import cv2

CAMREAD = "/home/beams/USERTXM/Software/CamRead/read_gauge.py"

spec = importlib.util.spec_from_file_location("read_gauge", CAMREAD)
rg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rg)
frames = rg.grab(1, 0)
im = frames[0] if isinstance(frames, (list, tuple)) else frames
crop = cv2.resize(im[900:1080, 1300:1750], None, fx=2, fy=2,
                  interpolation=cv2.INTER_CUBIC)
ok, png = cv2.imencode(".png", crop)
if not ok:
    sys.exit(1)
print(base64.b64encode(png.tobytes()).decode("ascii"))
