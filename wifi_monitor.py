"""
Wifi Health Monitor
====================
Logs router + internet latency/packet loss continuously, runs periodic
speed tests, alerts on degraded connection, and can analyze historical
logs to show *when* your connection tends to get bad.

Usage:
    python wifi_monitor.py monitor            # run continuously, logs to wifi_log.csv
    python wifi_monitor.py analyze             # print pattern report from wifi_log.csv
    python wifi_monitor.py monitor --router 192.168.0.1 --interval 10

Designed for Windows (uses the built-in `ping` command, no admin rights
needed). Works on Mac/Linux too, since it just shells out to `ping`.
"""

import argparse
import csv
import os
import platform
import re
import subprocess
import sys
import time
from collections import defaultdict
from datetime import datetime

LOG_FILE = "wifi_log.csv"
SPEEDTEST_LOG_FILE = "speedtest_log.csv"

# ---------------------------------------------------------------------------
# Low-level ping
# ---------------------------------------------------------------------------

def ping_host(host: str, count: int = 4, timeout_ms: int = 1000):
    """
    Ping `host` and return (avg_latency_ms or None, packet_loss_percent).
    Uses the OS ping command so it works without admin rights on Windows.
    """
    is_windows = platform.system().lower() == "windows"
    if is_windows:
        cmd = ["ping", "-n", str(count), "-w", str(timeout_ms), host]
    else:
        cmd = ["ping", "-c", str(count), "-W", str(max(1, timeout_ms // 1000)), host]

    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout_ms / 1000 * count + 5
        )
        output = result.stdout
    except Exception:
        return None, 100.0

    # Packet loss
    loss_match = re.search(r"(\d+)%\s*(?:packet)?\s*loss", output, re.IGNORECASE)
    packet_loss = float(loss_match.group(1)) if loss_match else 100.0

    # Average latency (Windows: "Average = 23ms" / Linux: "rtt min/avg/max/... = a/b/c/d ms")
    avg_latency = None
    win_match = re.search(r"Average\s*=\s*(\d+)ms", output)
    nix_match = re.search(r"=\s*[\d.]+/([\d.]+)/[\d.]+", output)
    if win_match:
        avg_latency = float(win_match.group(1))
    elif nix_match:
        avg_latency = float(nix_match.group(1))

    return avg_latency, packet_loss


# ---------------------------------------------------------------------------
# Alerting
# ---------------------------------------------------------------------------

def notify(title: str, message: str):
    """Best-effort desktop notification; falls back to printing."""
    try:
        if platform.system().lower() == "windows":
            from win10toast import ToastNotifier  # pip install win10toast
            ToastNotifier().show_toast(title, message, duration=8, threaded=True)
            return
    except Exception:
        pass
    print(f"[ALERT] {title}: {message}")


# ---------------------------------------------------------------------------
# Monitor loop
# ---------------------------------------------------------------------------

def run_monitor(router_ip: str, external_host: str, interval: int,
                 latency_threshold: int, loss_threshold: int,
                 speedtest_every: int):
    new_file = not os.path.exists(LOG_FILE)
    f = open(LOG_FILE, "a", newline="")
    writer = csv.writer(f)
    if new_file:
        writer.writerow([
            "timestamp", "router_latency_ms", "router_loss_pct",
            "internet_latency_ms", "internet_loss_pct", "status"
        ])
        f.flush()

    print(f"Monitoring router={router_ip}, internet={external_host}, "
          f"every {interval}s. Logging to {LOG_FILE}. Ctrl+C to stop.")

    last_speedtest = 0
    consecutive_bad = 0

    try:
        while True:
            ts = datetime.now().isoformat(timespec="seconds")
            r_lat, r_loss = ping_host(router_ip)
            i_lat, i_loss = ping_host(external_host)

            if r_loss >= 50 and i_loss >= 50:
                status = "OUTAGE"
            elif i_loss >= 50:
                status = "ISP_DOWN"  # router fine, internet not reachable -> likely ISP
            elif (i_lat or 0) > latency_threshold or i_loss > loss_threshold:
                status = "DEGRADED"
            else:
                status = "OK"

            writer.writerow([ts, r_lat, r_loss, i_lat, i_loss, status])
            f.flush()
            print(f"{ts}  router={r_lat}ms/{r_loss}%  "
                  f"internet={i_lat}ms/{i_loss}%  -> {status}")

            if status in ("OUTAGE", "ISP_DOWN", "DEGRADED"):
                consecutive_bad += 1
                if consecutive_bad == 3:  # ~3 intervals of trouble before alerting
                    notify("Wifi problem detected",
                           f"Status: {status} (latency={i_lat}ms, loss={i_loss}%)")
            else:
                consecutive_bad = 0

            # Periodic speed test
            if speedtest_every > 0 and time.time() - last_speedtest > speedtest_every:
                run_speedtest_safe()
                last_speedtest = time.time()

            time.sleep(interval)
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        f.close()


def run_speedtest_safe():
    """Runs a speed test if speedtest-cli is installed; logs result."""
    try:
        import speedtest  # pip install speedtest-cli
    except ImportError:
        print("(skipping speed test — run: pip install speedtest-cli)")
        return
    try:
        st = speedtest.Speedtest()
        st.get_best_server()
        down = st.download() / 1_000_000  # Mbps
        up = st.upload() / 1_000_000
        ping = st.results.ping
        new_file = not os.path.exists(SPEEDTEST_LOG_FILE)
        with open(SPEEDTEST_LOG_FILE, "a", newline="") as f:
            writer = csv.writer(f)
            if new_file:
                writer.writerow(["timestamp", "download_mbps", "upload_mbps", "ping_ms"])
            writer.writerow([datetime.now().isoformat(timespec="seconds"),
                              round(down, 2), round(up, 2), round(ping, 1)])
        print(f"  speedtest: {down:.1f} Mbps down / {up:.1f} Mbps up / {ping:.0f}ms")
    except Exception as e:
        print(f"  speedtest failed: {e}")


# ---------------------------------------------------------------------------
# Analysis
# ---------------------------------------------------------------------------

def run_analysis():
    if not os.path.exists(LOG_FILE):
        print(f"No log file found at {LOG_FILE} yet — run 'monitor' first.")
        return

    hourly_bad = defaultdict(int)
    hourly_total = defaultdict(int)
    weekday_bad = defaultdict(int)
    weekday_total = defaultdict(int)
    bad_events = []

    with open(LOG_FILE, newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            try:
                dt = datetime.fromisoformat(row["timestamp"])
            except ValueError:
                continue
            hour = dt.hour
            weekday = dt.strftime("%A")
            is_bad = row["status"] != "OK"

            hourly_total[hour] += 1
            weekday_total[weekday] += 1
            if is_bad:
                hourly_bad[hour] += 1
                weekday_bad[weekday] += 1
                bad_events.append((row["timestamp"], row["status"]))

    if not hourly_total:
        print("Log file is empty.")
        return

    print(f"\nTotal samples: {sum(hourly_total.values())}")
    print(f"Bad samples:   {len(bad_events)} "
          f"({100 * len(bad_events) / sum(hourly_total.values()):.1f}%)\n")

    print("Problem rate by hour of day:")
    for hour in range(24):
        total = hourly_total.get(hour, 0)
        if total == 0:
            continue
        bad = hourly_bad.get(hour, 0)
        pct = 100 * bad / total
        bar = "#" * int(pct / 2)
        print(f"  {hour:02d}:00  {pct:5.1f}%  {bar}")

    print("\nProblem rate by day of week:")
    order = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
    for day in order:
        total = weekday_total.get(day, 0)
        if total == 0:
            continue
        pct = 100 * weekday_bad.get(day, 0) / total
        print(f"  {day:10s} {pct:5.1f}%")

    if bad_events:
        print(f"\nMost recent 5 problem events:")
        for ts, status in bad_events[-5:]:
            print(f"  {ts}  {status}")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Wifi health monitor & analyzer")
    sub = parser.add_subparsers(dest="command", required=True)

    m = sub.add_parser("monitor", help="Run continuous monitoring")
    m.add_argument("--router", default="192.168.0.1", help="Router/gateway IP")
    m.add_argument("--external", default="8.8.8.8", help="External host to test internet reachability")
    m.add_argument("--interval", type=int, default=10, help="Seconds between checks")
    m.add_argument("--latency-threshold", type=int, default=150, help="ms considered degraded")
    m.add_argument("--loss-threshold", type=int, default=10, help="%% packet loss considered degraded")
    m.add_argument("--speedtest-every", type=int, default=1800, help="Seconds between speed tests (0 to disable)")

    sub.add_parser("analyze", help="Analyze wifi_log.csv for patterns")

    args = parser.parse_args()

    if args.command == "monitor":
        run_monitor(args.router, args.external, args.interval,
                    args.latency_threshold, args.loss_threshold,
                    args.speedtest_every)
    elif args.command == "analyze":
        run_analysis()


if __name__ == "__main__":
    main()
