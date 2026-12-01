#!/usr/bin/env python3
"""Camera diagnostic for Elberr's two OV9726 USB eyes.

Run this on the Pi:

  python3 ~/cam_check.py            # list both eyes, capture from each
  python3 ~/cam_check.py --no-capture
  python3 ~/cam_check.py --both     # also capture both at the same time

It identifies the cameras by USB port path (not by /dev/videoN, which can
change when a camera is replugged), picks the capture node of each, and
reports exposure/size/timing so a dark or half-open lens is obvious.
"""
import argparse
import glob
import os
import re
import subprocess
import sys
import time

# USB hub ports as seen in the sysfs device path (usb1/1-1/1-1.N).
# Keep these in sync with voice_loop.py.
PORT_A = os.environ.get("ELBERR_CAM_A", "1-1.3")
PORT_B = os.environ.get("ELBERR_CAM_B", "1-1.4")

WARMUP_FRAMES = 30  # ~1 s at 30 fps; the OV9726 auto-exposure needs it


def _usb_port(sysfs_video):
    """Return the hub port ('1-1.3') for a /sys/class/video4linux entry."""
    real = os.path.realpath(os.path.join(sysfs_video, "device"))
    # .../usb1/1-1/1-1.3/1-1.3:1.0 -> the port segment right before ":"
    ports = re.findall(r"/(\d+-\d+(?:\.\d+)?):", real)
    return ports[-1] if ports else None


def list_cameras():
    """[{node, port, index, name}] for every UVC capture node."""
    cams = []
    for sysfs in sorted(glob.glob("/sys/class/video4linux/video*")):
        node = "/dev/" + os.path.basename(sysfs)
        try:
            name = open(os.path.join(sysfs, "name")).read().strip()
            index = int(open(os.path.join(sysfs, "index")).read().strip())
        except OSError:
            continue
        cams.append({"node": node, "port": _usb_port(sysfs),
                     "index": index, "name": name})
    return cams


def capture_nodes():
    """Capture node (index 0) per USB port, ignoring codec/ISP nodes."""
    mapping = {}
    for cam in list_cameras():
        if cam["name"].lower().startswith("hd camera") and cam["index"] == 0:
            mapping[cam["port"]] = cam["node"]
    return mapping


def capture(node, path, warmup=WARMUP_FRAMES):
    started = time.time()
    proc = subprocess.run(
        ["fswebcam", "-q", "-d", node, "-r", "1280x720", "--no-banner",
         "--jpeg", "85", "-F", str(warmup), path],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=60)
    elapsed = time.time() - started
    return proc.returncode, elapsed


def stats(path):
    """Brightness/sharpness sanity check, so a black frame is obvious."""
    try:
        import cv2
        import numpy as np
    except ImportError:
        return None
    img = cv2.imread(path)
    if img is None:
        return None
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    return {
        "mean": float(gray.mean()),
        "std": float(gray.std()),
        "dark_pct": float((gray < 20).mean() * 100),
        "sharpness": float(cv2.Laplacian(gray, cv2.CV_64F).var()),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-capture", action="store_true")
    ap.add_argument("--both", action="store_true",
                    help="also capture both cameras at the same time")
    ap.add_argument("--outdir", default="/tmp/camcheck")
    args = ap.parse_args()

    cams = list_cameras()
    print("Video nodes:")
    for cam in cams:
        kind = "capture" if cam["index"] == 0 else "metadata"
        print(f"  {cam['node']:12s} index={cam['index']} port={cam['port']} "
              f"name={cam['name']} ({kind})")

    mapping = capture_nodes()
    print("\nCapture nodes by USB port:")
    for port, node in sorted(mapping.items()):
        label = {"1-1.3": "A", "1-1.4": "B"}.get(port, "?")
        print(f"  port {port} (cam {label}) -> {node}")
    if len(mapping) < 2:
        print("  WARNING: expected 2 UVC capture cameras, found "
              f"{len(mapping)}")

    if args.no_capture:
        return 0

    os.makedirs(args.outdir, exist_ok=True)
    paths = {}
    for port, node in sorted(mapping.items()):
        path = os.path.join(args.outdir, f"cam_{port}.jpg")
        rc, elapsed = capture(node, path)
        if rc != 0:
            print(f"\n{node} (port {port}): fswebcam failed rc={rc}")
            continue
        size = os.path.getsize(path)
        info = stats(path) or {}
        print(f"\n{node} (port {port}): {size} bytes in {elapsed:.1f}s "
              f"-> {path}")
        if info:
            print(f"  mean={info['mean']:.0f} std={info['std']:.0f} "
                  f"dark={info['dark_pct']:.0f}% "
                  f"sharpness={info['sharpness']:.0f}")
            if info["mean"] < 15:
                print("  WARNING: frame is almost black - check the lens")
        paths[port] = path

    if args.both and len(mapping) >= 2:
        print("\nSimultaneous capture:")
        pairs = sorted(mapping.items())
        procs = []
        for port, node in pairs:
            path = os.path.join(args.outdir, f"both_{port}.jpg")
            procs.append((port, path, subprocess.Popen(
                ["fswebcam", "-q", "-d", node, "-r", "1280x720",
                 "--no-banner", "--jpeg", "85", "-F", str(WARMUP_FRAMES),
                 path],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)))
        started = time.time()
        for port, path, proc in procs:
            rc = proc.wait(timeout=90)
            print(f"  port {port}: rc={rc} {os.path.getsize(path) if rc == 0 else 0} bytes")
        print(f"  wall time {time.time() - started:.1f}s")

    print("\nFiles:", ", ".join(paths.values()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
