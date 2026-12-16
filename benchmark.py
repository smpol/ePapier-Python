#!/usr/bin/env python3
"""
Performance benchmark suite for ePapier-Python on Raspberry Pi 3B+.

Modes:
  python3 benchmark.py --components   # HTTP, CDP renderer, image/diff conversion (service stopped or separate)
  python3 benchmark.py --epd          # Full hardware EPD + overlapped end-to-end test (stop service first!)
  python3 benchmark.py --live         # Live service benchmark (/health, /metrics, /updatescreen, CPU/RAM soak)
"""

import argparse
import hashlib
import io
import os
import statistics
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import psutil
import requests
import urllib3
from PIL import Image

urllib3.disable_warnings()


def fmt_stats(label, samples_s):
    ms = [s * 1000.0 for s in samples_s]
    p90 = sorted(ms)[min(len(ms) - 1, int(len(ms) * 0.9))]
    print(
        f"  {label:42s}: min={min(ms):6.1f}ms  med={statistics.median(ms):6.1f}ms  "
        f"p90={p90:6.1f}ms  max={max(ms):6.1f}ms"
    )


def tree_mem_mb(root_pid):
    try:
        root = psutil.Process(root_pid)
        procs = [root] + root.children(recursive=True)
    except Exception:
        return 0, 0.0, 0.0, 0.0
    pss = rss = swap = 0
    for p in procs:
        try:
            with open(f"/proc/{p.pid}/smaps_rollup") as f:
                for line in f:
                    if line.startswith("Pss:"):
                        pss += int(line.split()[1])
                    elif line.startswith("Rss:"):
                        rss += int(line.split()[1])
                    elif line.startswith("SwapPss:"):
                        swap += int(line.split()[1])
        except Exception:
            pass
    return len(procs), pss / 1024.0, rss / 1024.0, swap / 1024.0


def bench_components(url, iterations=8):
    # Import helpers without instantiating EPD hardware
    from app import DirectCDPRenderer, _POPCOUNT_LUT

    print(f"=== 1. HTTP KEEP-ALIVE + BLAKE2B POLL ({iterations}x) ===")
    sess = requests.Session()
    sess.verify = False
    sess.get(url, timeout=10)  # warm TCP+TLS
    t_poll = []
    html_bytes = b""
    for _ in range(iterations):
        t0 = time.perf_counter()
        r = sess.get(url, timeout=10)
        html_bytes = r.content
        _ = hashlib.blake2b(html_bytes, digest_size=16).digest()
        t_poll.append(time.perf_counter() - t0)
    fmt_stats("keep-alive GET + blake2b hash", t_poll)
    print(f"  HTML size: {len(html_bytes)} bytes")

    print(f"\n=== 2. DIRECT CDP RENDERER ({iterations}x PNG + JPEG95) ===")
    for fmt in ("png", "jpeg"):
        t0 = time.perf_counter()
        r = DirectCDPRenderer(width=800, height=480, capture_format=fmt, jpeg_quality=95)
        r.start()
        launch_ms = (time.perf_counter() - t0) * 1000.0
        # Warmup
        _ = r.capture(url)

        t_cap, t_conv, t_diff = [], [], []
        prev_raw = None
        last_png = b""
        for _ in range(iterations):
            tc0 = time.perf_counter()
            last_png = r.capture(url)
            t_cap.append(time.perf_counter() - tc0)

            tv0 = time.perf_counter()
            with io.BytesIO(last_png) as bio:
                with Image.open(bio) as img:
                    raw = img.convert("L").convert("1").tobytes("raw")
            t_conv.append(time.perf_counter() - tv0)

            td0 = time.perf_counter()
            if prev_raw is not None:
                a = np.frombuffer(prev_raw, dtype=np.uint8)
                b = np.frombuffer(raw, dtype=np.uint8)
                _ = int(_POPCOUNT_LUT[a ^ b].sum())
            prev_raw = raw
            t_diff.append(time.perf_counter() - td0)

        nprocs, pss_mb, rss_mb, swap_mb = tree_mem_mb(r._proc.pid)
        r.close()
        print(
            f"\n  [DirectCDP {fmt.upper()}] launch={launch_ms:.0f}ms  shot={len(last_png)}B  "
            f"procs={nprocs}  PSS={pss_mb:.1f}MB  RSS={rss_mb:.1f}MB  Swap={swap_mb:.1f}MB"
        )
        fmt_stats(f"CDP capture ({fmt})", t_cap)
        fmt_stats("PIL decode -> L -> 1-bit raw", t_conv)
        fmt_stats("NumPy pixel diff (48KB)", t_diff)


def bench_epd(url, iterations=5):
    from lib.waveshare_epd import epd7in5_V2
    from app import DirectCDPRenderer, screenshot_to_raw_1bit

    epd = epd7in5_V2.EPD()
    r = DirectCDPRenderer(width=epd.width, height=epd.height, capture_format="png")
    r.start()
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        # Warmup browser
        shot = r.capture(url)
        raw = screenshot_to_raw_1bit(shot)

        # Verify polarity match against Waveshare getbuffer()
        with io.BytesIO(shot) as bio:
            img = Image.open(bio).convert("L")
            ws_buf = epd.getbuffer(img)
            inv_table = bytes(x ^ 0xFF for x in range(256))
            assert raw.translate(inv_table) == ws_buf, "Polarity mismatch between raw and getbuffer!"
        print("  Polarity check vs Waveshare getbuffer(): PASS (100% bit-exact)")

        print("\n=== EPD HARDWARE TIMINGS (OPTIMIZED DRIVER) ===")
        # Full refresh (anti-ghosting)
        t0 = time.perf_counter()
        epd.init()
        t_init = time.perf_counter() - t0
        t1 = time.perf_counter()
        epd.display_raw(raw)
        t_disp = time.perf_counter() - t1
        t2 = time.perf_counter()
        epd.sleep()
        t_sleep = time.perf_counter() - t2
        print(
            f"  FULL (init+display_raw+sleep)             : total={(t_init+t_disp+t_sleep)*1000:.0f}ms "
            f"(init={t_init*1000:.0f}ms, display={t_disp*1000:.0f}ms, sleep={t_sleep*1000:.0f}ms)"
        )

        # Fast full refresh (/updatescreen)
        t0 = time.perf_counter()
        epd.init_fast()
        t_if = time.perf_counter() - t0
        t1 = time.perf_counter()
        epd.display_raw(raw)
        t_df = time.perf_counter() - t1
        t2 = time.perf_counter()
        epd.sleep()
        t_sf = time.perf_counter() - t2
        print(
            f"  FAST FULL (init_fast+display_raw+sleep)   : total={(t_if+t_df+t_sf)*1000:.0f}ms "
            f"(init_fast={t_if*1000:.0f}ms, display={t_df*1000:.0f}ms, sleep={t_sf*1000:.0f}ms)"
        )

        # Overlapped partial refresh end-to-end (HTML fetch + parallel init_part & CDP + PIL + display_partial_raw + sleep)
        sess = requests.Session()
        sess.verify = False
        sess.get(url, timeout=10)
        t_e2e, t_ren, t_epd_tail = [], [], []
        for _ in range(iterations):
            t0 = time.perf_counter()
            sess.get(url, timeout=10)
            fut = pool.submit(epd.init_part)
            tr0 = time.perf_counter()
            png = r.capture(url)
            buf = screenshot_to_raw_1bit(png)
            t_ren.append(time.perf_counter() - tr0)
            te0 = time.perf_counter()
            fut.result()
            epd.display_partial_raw(buf)
            epd.sleep()
            t_epd_tail.append(time.perf_counter() - te0)
            t_e2e.append(time.perf_counter() - t0)

        print(f"\n=== END-TO-END OVERLAPPED PARTIAL REFRESH ({iterations}x) ===")
        fmt_stats("render + 1-bit convert", t_ren)
        fmt_stats("EPD tail (partial + safe sleep)", t_epd_tail)
        fmt_stats("TOTAL end-to-end changed refresh", t_e2e)
    finally:
        pool.shutdown(wait=False)
        r.close()


def bench_live(soak_seconds=25):
    base = "http://127.0.0.1:5002"
    print("=== LIVE SERVICE BENCHMARK ===")
    r = requests.get(f"{base}/health", timeout=5)
    print("  /health:", r.status_code, r.json())

    # Test non-blocking /updatescreen response time (PHP timeout is 800ms!)
    t_hook = []
    for _ in range(3):
        t0 = time.perf_counter()
        resp = requests.get(f"{base}/updatescreen", timeout=5)
        t_hook.append(time.perf_counter() - t0)
        assert resp.status_code == 200
        time.sleep(0.1)
    fmt_stats("GET /updatescreen (async webhook)", t_hook)

    # Wait for coalesced refresh to finish, then time synchronous /updatescreen?sync=1
    time.sleep(3.0)
    t0 = time.perf_counter()
    resp = requests.get(f"{base}/updatescreen?sync=1", timeout=20)
    sync_ms = (time.perf_counter() - t0) * 1000.0
    print(f"  GET /updatescreen?sync=1 (fast full E2E)  : {sync_ms:.0f}ms (status={resp.status_code})")

    # Find service PID and measure CPU & RAM over soak_seconds
    pid = int(subprocess.check_output("systemctl show -p MainPID --value epapier_inzynierka.service", shell=True, text=True).strip())
    root = psutil.Process(pid)
    # Prime cpu_percent
    procs = [root] + root.children(recursive=True)
    for p in procs:
        try:
            p.cpu_percent(interval=None)
        except Exception:
            pass

    print(f"\n  Measuring live CPU & memory over {soak_seconds}s steady-state soak...")
    m0 = requests.get(f"{base}/metrics", timeout=5).json()
    time.sleep(soak_seconds)
    m1 = requests.get(f"{base}/metrics", timeout=5).json()

    procs = [root] + root.children(recursive=True)
    total_cpu = 0.0
    for p in procs:
        try:
            total_cpu += p.cpu_percent(interval=None)
        except Exception:
            pass
    nprocs, pss_mb, rss_mb, swap_mb = tree_mem_mb(pid)
    vm = psutil.virtual_memory()
    sw = psutil.swap_memory()

    print(f"  Service tree ({nprocs} procs) steady CPU   : {total_cpu:.2f}%")
    print(f"  Service tree memory                       : PSS={pss_mb:.1f}MB  RSS={rss_mb:.1f}MB  Swap={swap_mb:.1f}MB")
    print(f"  System memory                             : avail={vm.available/1024/1024:.0f}MB/{vm.total/1024/1024:.0f}MB  swap_used={sw.used/1024/1024:.0f}MB")
    print(f"  Polls during soak                         : +{m1['polls_total'] - m0['polls_total']} (skipped_html=+{m1['polls_skipped_html'] - m0['polls_skipped_html']}, refreshes=+{m1['refreshes_total'] - m0['refreshes_total']})")
    print(f"  Latest metrics                            : {m1}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="https://localhost/screen?ip=192.168.1.17")
    parser.add_argument("--components", action="store_true")
    parser.add_argument("--epd", action="store_true")
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--soak", type=int, default=25)
    args = parser.parse_args()

    if not (args.components or args.epd or args.live):
        args.components = True
    if args.components:
        bench_components(args.url)
    if args.epd:
        bench_epd(args.url)
    if args.live:
        bench_live(soak_seconds=args.soak)
