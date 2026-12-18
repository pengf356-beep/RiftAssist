"""Paired offline timing of the three lane detectors, using four generated scenes."""
import argparse
import importlib.util
from pathlib import Path
import statistics
import sys
import time

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import vision


def frames(width, height):
    rng = np.random.default_rng(156)
    terrain = cv2.resize(rng.integers(45, 153, (36, 64, 3), dtype=np.uint8), (width, height))
    scale = width / 1280

    def bar(frame, x, y, w, h, color):
        frame[int(y*scale):int((y+h)*scale), int(x*scale):int((x+w)*scale)] = color

    for case in range(4):
        frame = terrain.copy()
        if case > 0:
            for i in range(6):
                bar(frame, 300+68*i, 270+25*i, 45, 6, (220, 180, 20))
                bar(frame, 680+50*i, 200+30*i, 40, 6, (20, 30, 220))
            bar(frame, 730, 152, 90, 8, (20, 30, 220))
        if case >= 2:
            bar(frame, 380, 112, 170, 14, (12, 12, 12))
            bar(frame, 380, 112, 76 if case == 2 else 170, 14, (20, 30, 200))
        yield frame


def current(frame):
    view = vision.analyze_lane_frame(frame)
    return view.ally_count, view.tower_visible, view.combat_targets(frame.shape[1], frame.shape[0])


def load_original(path):
    spec = importlib.util.spec_from_file_location("baseline_vision", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)

    def original(frame):
        return (module.count_ally_minions(frame), module.detect_enemy_tower_visible(frame),
                module.detect_combat_skill_targets(frame))
    return original


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, help="Optional original vision.py from a trusted copy")
    parser.add_argument("--repeats", type=int, default=100)
    args = parser.parse_args()
    if args.repeats <= 0:
        parser.error("repeats must be positive")
    cv2.setNumThreads(1)
    methods = [current]
    if args.baseline:
        methods.insert(0, load_original(args.baseline))
    print(f"OpenCV {cv2.__version__}, NumPy {np.__version__}, one OpenCV thread")
    for w, h in ((1280, 720), (1920, 1080)):
        scenes = list(frames(w, h))
        values = {m: [] for m in methods}
        for i in range(args.repeats + 12):
            scene = scenes[i % len(scenes)]
            order = methods if (i // 4) % 2 == 0 else reversed(methods)
            for method in order:
                start = time.perf_counter_ns()
                method(scene)
                elapsed = (time.perf_counter_ns() - start) / 1e6
                if i >= 12:
                    values[method].append(elapsed)
        for method, timings in values.items():
            median, p95 = np.percentile(timings, (50, 95))
            print(f"{w}x{h} {method.__name__} n={len(timings)} median={median:.3f}ms P95={p95:.3f}ms")
        if args.baseline:
            ratio = statistics.median(values[current]) / statistics.median(values[methods[0]])
            print(f"Median time reduction: {100*(1-ratio):.1f}%")


if __name__ == "__main__":
    main()
