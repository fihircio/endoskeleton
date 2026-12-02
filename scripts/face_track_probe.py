#!/usr/bin/env python3
"""Feasibility probe: how fast can this Pi do face tracking from the eye cameras?

Measures, without touching the servo link:
  1. OpenCV capture rate from a camera at a few resolutions
  2. YuNet face-detection time per frame (the detector the robot already ships)
  3. end-to-end track-loop rate (capture + detect) at the best setting
  4. CPU temperature and load so we know the headroom

Run:  python3 face_track_probe.py [device] [seconds]
"""
import os
import sys
import time

import cv2
import numpy as np

CAM = sys.argv[1] if len(sys.argv) > 1 else "/dev/video2"
SECONDS = float(sys.argv[2]) if len(sys.argv) > 2 else 6.0
MODEL = os.path.expanduser("~/brain/models/yunet_2023mar.onnx")
RESOLUTIONS = [(320, 240), (640, 480), (1280, 720)]


def open_cam(width, height):
    cap = cv2.VideoCapture(CAM, cv2.CAP_V4L2)
    cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, width)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, height)
    cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)   # always take the newest frame
    return cap


def measure_capture(width, height, seconds):
    cap = open_cam(width, height)
    if not cap.isOpened():
        return None
    # warm up: auto-exposure needs a few frames
    for _ in range(8):
        cap.read()
    frames = 0
    started = time.time()
    while time.time() - started < seconds:
        ok, frame = cap.read()
        if ok:
            frames += 1
    elapsed = time.time() - started
    actual = (int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)),
              int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)))
    cap.release()
    return frames / elapsed, actual


def measure_detect(width, height, seconds):
    detector = cv2.FaceDetectorYN.create(MODEL, "", (width, height),
                                         score_threshold=0.6)
    cap = open_cam(width, height)
    if not cap.isOpened():
        return None
    for _ in range(8):
        cap.read()
    loop_times, detect_times, faces_seen = [], [], []
    started = time.time()
    while time.time() - started < seconds:
        t0 = time.time()
        ok, frame = cap.read()
        if not ok:
            continue
        if frame.shape[1] != width or frame.shape[0] != height:
            frame = cv2.resize(frame, (width, height))
        t1 = time.time()
        _, faces = detector.detect(frame)
        t2 = time.time()
        loop_times.append(t2 - t0)
        detect_times.append(t2 - t1)
        faces_seen.append(0 if faces is None else len(faces))
    cap.release()
    if not loop_times:
        return None
    loop_ms = 1000 * sum(loop_times) / len(loop_times)
    detect_ms = 1000 * sum(detect_times) / len(detect_times)
    return {"loop_ms": loop_ms, "detect_ms": detect_ms,
            "fps": 1000.0 / loop_ms, "max_faces": max(faces_seen),
            "frames": len(loop_times)}


def cpu_report():
    temp = "?"
    try:
        out = os.popen("vcgencmd measure_temp").read().strip()
        temp = out.replace("temp=", "")
    except Exception:
        pass
    load = os.getloadavg() if hasattr(os, "getloadavg") else (0, 0, 0)
    return temp, load


def main():
    print(f"camera={CAM}  model={os.path.basename(MODEL)}")
    if not os.path.exists(MODEL):
        print(f"MISSING detector model: {MODEL}")
        return 2
    temp, load = cpu_report()
    print(f"before: temp={temp} load={load[0]:.2f}")

    print("\n-- capture only --")
    best = None
    for w, h in RESOLUTIONS:
        result = measure_capture(w, h, min(SECONDS, 4))
        if not result:
            print(f"  {w}x{h}: cannot open")
            continue
        fps, actual = result
        print(f"  {w}x{h} -> actual {actual[0]}x{actual[1]}: {fps:.1f} fps")
        if best is None or fps > best[0]:
            best = (fps, w, h)

    print("\n-- capture + YuNet detect --")
    for w, h in RESOLUTIONS:
        stats = measure_detect(w, h, SECONDS)
        if not stats:
            print(f"  {w}x{h}: cannot open")
            continue
        print(f"  {w}x{h}: detect {stats['detect_ms']:.1f} ms/frame, "
              f"loop {stats['loop_ms']:.1f} ms = {stats['fps']:.1f} fps, "
              f"faces(max)={stats['max_faces']} over {stats['frames']} frames")

    temp, load = cpu_report()
    print(f"\nafter: temp={temp} load={load[0]:.2f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
