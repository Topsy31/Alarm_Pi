"""
soak_test.py -- Hold one persistent connection to the hub and report how long it survives.

Standalone diagnostic: no Flask, no alarm logic. Opens a single persistent
TinyTuya socket, sends a heartbeat every HEARTBEAT seconds, asks for status
every STATUS seconds, and logs every push event, error and reconnect.

Stop the Pi service (or run this on the Pi with the service stopped) so this
is the only client talking to the hub.

Usage:
    python soak_test.py                 # run until Ctrl+C
    python soak_test.py --minutes 5     # run for a fixed time
"""

import argparse
import json
import logging
import socket
import time

import tinytuya

HEARTBEAT = 10.0
STATUS = 30.0
RECV_TIMEOUT = 1.0

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
log = logging.getLogger("soak")


def raw_probe(ip: str) -> str:
    """Classify the hub's TCP behaviour without any Tuya handshake."""
    try:
        s = socket.create_connection((ip, 6668), timeout=5)
    except Exception as e:
        return f"tcp refused/unreachable ({type(e).__name__})"
    s.settimeout(1.5)
    try:
        data = s.recv(100)
        return "tcp closed by hub immediately (wedged)" if not data else "tcp open, unexpected data"
    except socket.timeout:
        return "tcp ok (accepts and holds connections)"
    except Exception as e:
        return f"tcp reset by hub ({type(e).__name__}) (wedged)"
    finally:
        s.close()


def open_device(hub: dict) -> tinytuya.Device:
    d = tinytuya.Device(hub["device_id"], hub["ip_address"], hub["local_key"],
                        version=float(hub.get("protocol_version", 3.4)), persist=True)
    d.set_socketTimeout(5)
    d.set_socketRetryLimit(1)
    return d


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=0, help="stop after this long (0 = forever)")
    args = ap.parse_args()

    hub = json.load(open("config.json"))["hub"]
    stop_at = time.time() + args.minutes * 60 if args.minutes else None
    started = time.time()
    sessions, errors, pushes = 0, 0, 0
    longest = 0.0

    while stop_at is None or time.time() < stop_at:
        log.info(f"probe: {raw_probe(hub['ip_address'])}")
        d = open_device(hub)
        r = d.status()
        if not isinstance(r, dict) or "dps" not in r:
            errors += 1
            log.warning(f"connect failed: {r}")
            time.sleep(15)
            continue
        sessions += 1
        session_start = time.time()
        log.info(f"session {sessions} up, dps={r['dps']}")
        last_hb = last_status = time.time()
        d.set_socketTimeout(RECV_TIMEOUT)

        try:
            while stop_at is None or time.time() < stop_at:
                now = time.time()
                if now - last_hb >= HEARTBEAT:
                    d.heartbeat(nowait=True)
                    last_hb = now
                if now - last_status >= STATUS:
                    d.set_socketTimeout(5)
                    r = d.status()
                    d.set_socketTimeout(RECV_TIMEOUT)
                    if isinstance(r, dict) and r.get("Err"):
                        raise RuntimeError(f"status error {r}")
                    last_status = now
                    continue
                msg = d.receive()
                if isinstance(msg, dict) and msg.get("Err"):
                    raise RuntimeError(f"receive error {msg}")
                if isinstance(msg, dict) and msg.get("dps"):
                    pushes += 1
                    log.info(f"push: {msg['dps']}")
        except Exception as e:
            errors += 1
            log.warning(f"session {sessions} dropped after {time.time() - session_start:.0f}s: {e}")
        finally:
            longest = max(longest, time.time() - session_start)
            d.close()
        time.sleep(5)

    log.info(f"done: ran {time.time() - started:.0f}s, sessions={sessions}, "
             f"errors={errors}, pushes={pushes}, longest session={longest:.0f}s")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
