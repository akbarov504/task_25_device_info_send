#!/usr/bin/env python3
"""Entry point: python3 app.py

Collects device health (internet, modem, cameras, G-sensor, voltage, CPU/GPU/NPU,
storage) and sends it every --interval seconds, and immediately when something
important changes (internet lost/restored, camera lost, resource limits, ...).

Options:
  --interval N        heartbeat, seconds between regular sends (default 300)
  --check-interval N  seconds between device checks (default 10)
  --once              check and send a single time, then exit
  --dry-run      collect and print the payload, do not send
  -v / --verbose debug logging
"""
import argparse
import logging
import signal
import sys
import threading

import device_info_send


def parse_args():
    parser = argparse.ArgumentParser(description="Device health sender")
    parser.add_argument("--interval", type=int, default=device_info_send.HEARTBEAT_INTERVAL)
    parser.add_argument("--check-interval", type=int, default=device_info_send.CHECK_INTERVAL)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("-v", "--verbose", action="store_true")
    return parser.parse_args()


def main():
    args = parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    log = logging.getLogger("app")

    stop = threading.Event()

    def handle_signal(signum, _frame):
        log.info("Signal %s received, shutting down", signum)
        stop.set()

    # systemd sends SIGTERM, Ctrl+C sends SIGINT
    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    log.info("Starting (interval=%ss, once=%s, dry_run=%s)",
             args.interval, args.once, args.dry_run)
    device_info_send.run(
        stop_event=stop,
        interval=args.interval,
        check_interval=args.check_interval,
        once=args.once,
        dry_run=args.dry_run,
    )
    log.info("Stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
