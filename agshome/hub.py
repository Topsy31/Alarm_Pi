"""
hub.py — AGSHome alarm hub wrapper using TinyTuya.

Provides a high-level interface to the AGSHome security hub over the
local network (Tuya encrypted protocol). No cloud dependency at runtime.

Connection model (single owner):
    One background worker thread owns the only socket to the hub. It keeps a
    persistent Tuya session open, sends a heartbeat every HEARTBEAT_INTERVAL,
    listens for push events in between, and runs every command (status and
    DPS writes) on that same socket. Nothing else ever opens a connection.

    If the session drops, the worker reconnects with backoff — indefinitely.
    It never gives up; a long outage is reported via the connection listener
    so the caller can alert someone.

    Why: the hub's local server wedges (it resets every TCP connection
    within ~10 ms) when it is hit with many short-lived connections. The old
    design opened several connections a second; this one opens one.

Error 914:
    TinyTuya reports *any* failed v3.4 handshake or timeout as Err 914
    "Check device key or version". It almost never means the key changed —
    the local key only changes when the hub is re-paired in the app. A raw
    TCP probe distinguishes the real causes (see _probe()).

Pi-owned state machine:
    The hub is kept in HOME + MUTE permanently. The Pi owns all alarm logic.
"""

import logging
import queue
import socket
import threading
import time
from collections import deque
from typing import Any, Callable, Optional

import tinytuya

from .dps_map import (
    AlarmMode, VolumeLevel,
    DPS_ALARM_MODE, DPS_ALARM_TRIGGERED, DPS_SIREN,
    DPS_VOLUME, DPS_SENSOR_EVENT, DPS_NOTIFICATION,
    describe_dps, decode_utf16_base64,
)

logger = logging.getLogger(__name__)

TUYA_PORT = 6668

HEARTBEAT_INTERVAL = 10.0   # seconds between keep-alives when idle
LIVENESS_TIMEOUT = 35.0     # no bytes from hub for this long = session dead
RECV_TIMEOUT = 1.0          # socket timeout while idle-listening
COMMAND_TIMEOUT = 5.0       # socket timeout for status/write round trips
BACKOFF_MIN = 2.0
BACKOFF_MAX = 60.0
OUTAGE_ALERT_AFTER = 300.0  # report an outage after this long disconnected
DISCOVERY_INTERVAL = 600.0  # at most one UDP discovery scan per 10 min


class HubError(Exception):
    """The session failed; the worker will reconnect."""


class _Command:
    """A unit of work run on the worker thread against the live device."""

    def __init__(self, fn: Callable[[tinytuya.Device], Any], name: str):
        self.fn = fn
        self.name = name
        self.done = threading.Event()
        self.result: Any = None
        self.error: Optional[str] = None


class AGSHomeHub:
    """
    Interface to an AGSHome alarm hub via TinyTuya local protocol.

    Usage:
        hub = AGSHomeHub(device_id="...", ip_address="...", local_key="...")
        hub.add_connection_listener(lambda event, detail: ...)
        hub.start()                  # worker connects and stays connected
        hub.wait_connected(30)
        hub.ensure_home_muted()
        hub.siren_on()
        hub.disconnect()             # stops the worker
    """

    def __init__(
        self,
        device_id: str,
        ip_address: str,
        local_key: str,
        version: float = 3.4,
    ):
        self.device_id = device_id
        self.ip_address = ip_address
        self.local_key = local_key
        self.version = float(version)

        self._device: Optional[tinytuya.Device] = None   # worker-thread only
        self._last_status: dict = {}
        self._status_lock = threading.Lock()

        self._commands: "queue.Queue[_Command]" = queue.Queue()
        self._events: deque = deque(maxlen=200)          # push events awaiting the monitor
        self._events_lock = threading.Lock()

        self._connected = threading.Event()
        self._stop = threading.Event()
        self._force_reconnect = threading.Event()
        self._worker: Optional[threading.Thread] = None
        self._connection_listeners: list[Callable[[str, str], None]] = []

        # Diagnostics (read by the service page)
        self.connected_since: Optional[float] = None
        self.disconnected_since: Optional[float] = time.time()
        self.last_error: str = ""
        self.reconnect_count = 0
        self._outage_reported = False
        self._last_discovery = 0.0

        # Monitor state
        self._monitor_active = False
        self._monitor_mode = ""           # "night", "silent_night", "dog_door", "away"
        self._monitor_listeners: list[Callable] = []

    # ------------------------------------------------------------------ #
    # Lifecycle
    # ------------------------------------------------------------------ #

    def start(self):
        """Start the connection worker (idempotent). Returns immediately."""
        if self._worker and self._worker.is_alive():
            return
        self._stop.clear()
        self._worker = threading.Thread(target=self._run, name="hub-worker", daemon=True)
        self._worker.start()

    def connect(self, timeout: float = 20.0) -> bool:
        """Start the worker if needed and wait up to timeout for a session."""
        self.start()
        return self.wait_connected(timeout)

    def wait_connected(self, timeout: float) -> bool:
        return self._connected.wait(timeout)

    def disconnect(self):
        """Stop the worker and close the socket."""
        self._stop.set()
        if self._worker and self._worker.is_alive() and threading.current_thread() is not self._worker:
            self._worker.join(timeout=COMMAND_TIMEOUT + 2)
        self._worker = None
        logger.info("Hub disconnected.")

    def reconnect(self):
        """Drop the current session; the worker opens a fresh one."""
        self._force_reconnect.set()

    def is_connected(self) -> bool:
        return self._connected.is_set()

    def add_connection_listener(self, callback: Callable[[str, str], None]):
        """
        callback(event, detail), called on its own thread.

        Events: "connected", "disconnected", "outage" (down for
        OUTAGE_ALERT_AFTER seconds — detail says what the probe found).
        """
        self._connection_listeners.append(callback)

    def _emit_connection(self, event: str, detail: str = ""):
        for cb in self._connection_listeners:
            threading.Thread(target=self._safe_call, args=(cb, event, detail), daemon=True).start()

    @staticmethod
    def _safe_call(cb, *args):
        try:
            cb(*args)
        except Exception as e:
            logger.error(f"Connection listener error: {e}")

    # ------------------------------------------------------------------ #
    # Worker
    # ------------------------------------------------------------------ #

    def _run(self):
        backoff = BACKOFF_MIN
        while not self._stop.is_set():
            device = self._open_session()
            if device is None:
                self._check_outage()
                self._stop.wait(backoff)
                backoff = min(backoff * 2, BACKOFF_MAX)
                continue

            backoff = BACKOFF_MIN
            was_outage = self._outage_reported
            self._device = device
            self.connected_since = time.time()
            self.disconnected_since = None
            self._outage_reported = False
            self.last_error = ""
            self._connected.set()
            logger.info(f"Hub connected at {self.ip_address} (v{self.version}, persistent session)")
            self._emit_connection("connected", "recovered after outage" if was_outage else "")

            reason = "stopped"
            try:
                self._session(device)
            except HubError as e:
                reason = str(e)
            except Exception as e:
                reason = f"unexpected {type(e).__name__}: {e}"
            finally:
                self._connected.clear()
                self._device = None
                try:
                    device.close()
                except Exception:
                    pass
                self._fail_pending("hub disconnected")

            if self._stop.is_set():
                break
            uptime = time.time() - (self.connected_since or time.time())
            self.disconnected_since = time.time()
            self.last_error = reason
            self.reconnect_count += 1
            logger.warning(f"Hub session ended after {uptime:.0f}s: {reason} — reconnecting")
            self._emit_connection("disconnected", reason)
            self._stop.wait(BACKOFF_MIN)

        self._connected.clear()
        self._fail_pending("hub stopped")

    def _open_session(self) -> Optional[tinytuya.Device]:
        """Open one persistent session. Returns the device, or None on failure."""
        device = tinytuya.Device(
            dev_id=self.device_id,
            address=self.ip_address,
            local_key=self.local_key,
            version=self.version,
            persist=True,
        )
        device.set_socketTimeout(COMMAND_TIMEOUT)
        device.set_socketRetryLimit(1)   # we own retries; don't hide failures
        device.set_socketRetryDelay(1)
        try:
            result = device.status()
        except Exception as e:
            result = {"Error": str(e)}

        if isinstance(result, dict) and "dps" in result:
            with self._status_lock:
                self._last_status.update(result["dps"])
            logger.info(f"Initial DPS: {result['dps']}")
            return device

        try:
            device.close()
        except Exception:
            pass
        probe = self._probe(self.ip_address)
        self.last_error = f"{result.get('Error') if isinstance(result, dict) else result} — {probe}"
        logger.warning(f"Hub connect to {self.ip_address} failed: {self.last_error}")

        # Only an unreachable address suggests the IP changed. A reset means
        # the hub is there but wedged; a handshake failure with a clean TCP
        # connection is the one case where the key really may be wrong.
        if probe.startswith("unreachable") and time.time() - self._last_discovery > DISCOVERY_INTERVAL:
            self._last_discovery = time.time()
            new_ip = self._discover_ip()
            if new_ip and new_ip != self.ip_address:
                logger.info(f"Hub moved: {self.ip_address} → {new_ip}")
                self.ip_address = new_ip
        return None

    def _session(self, device: tinytuya.Device):
        """Run one live session until it fails or we are asked to stop."""
        last_tx = time.time()
        last_rx = time.time()
        while not self._stop.is_set():
            if self._force_reconnect.is_set():
                self._force_reconnect.clear()
                raise HubError("reconnect requested")

            try:
                cmd = self._commands.get_nowait()
            except queue.Empty:
                cmd = None

            if cmd is not None:
                device.set_socketTimeout(COMMAND_TIMEOUT)
                try:
                    result = cmd.fn(device)
                except Exception as e:
                    result = {"Error": f"{type(e).__name__}: {e}", "Err": "exception"}
                device.set_socketTimeout(RECV_TIMEOUT)
                last_tx = time.time()
                if isinstance(result, dict) and result.get("Err"):
                    cmd.error = f"{result.get('Error')} (Err {result.get('Err')})"
                    cmd.done.set()
                    raise HubError(f"{cmd.name} failed: {cmd.error}")
                if isinstance(result, dict) and isinstance(result.get("dps"), dict):
                    with self._status_lock:
                        self._last_status.update(result["dps"])
                last_rx = time.time()
                cmd.result = result
                cmd.done.set()
                continue

            now = time.time()
            if now - last_tx >= HEARTBEAT_INTERVAL:
                result = device.heartbeat(nowait=True)
                if isinstance(result, dict) and result.get("Err"):
                    raise HubError(f"heartbeat failed: {result.get('Error')}")
                last_tx = now

            device.set_socketTimeout(RECV_TIMEOUT)
            msg = device.receive()
            if device.raw_recv:
                last_rx = time.time()   # any frame, including heartbeat acks
            if isinstance(msg, dict) and msg.get("Err"):
                raise HubError(f"receive failed: {msg.get('Error')} (Err {msg.get('Err')})")
            if isinstance(msg, dict):
                self._handle_push(msg)

            if time.time() - last_rx > LIVENESS_TIMEOUT:
                raise HubError(f"no data from hub for {LIVENESS_TIMEOUT:.0f}s")

    def _fail_pending(self, reason: str):
        while True:
            try:
                cmd = self._commands.get_nowait()
            except queue.Empty:
                return
            cmd.error = reason
            cmd.done.set()

    def _check_outage(self):
        if self._outage_reported or self.disconnected_since is None:
            return
        if time.time() - self.disconnected_since >= OUTAGE_ALERT_AFTER:
            self._outage_reported = True
            mins = int((time.time() - self.disconnected_since) / 60)
            self._emit_connection("outage", f"Hub unreachable for {mins} min — {self.last_error}")

    # ------------------------------------------------------------------ #
    # Diagnostics
    # ------------------------------------------------------------------ #

    @staticmethod
    def _probe(ip: str) -> str:
        """Classify the hub's TCP behaviour without a Tuya handshake."""
        try:
            s = socket.create_connection((ip, TUYA_PORT), timeout=5)
        except Exception as e:
            return f"unreachable ({type(e).__name__})"
        s.settimeout(1.5)
        try:
            data = s.recv(64)
            if not data:
                return "hub closes connections immediately (wedged — power-cycle the hub)"
            return "hub sent unexpected data"
        except socket.timeout:
            return "TCP accepted normally (check local key / protocol version)"
        except Exception:
            return "hub resets connections immediately (wedged — power-cycle the hub)"
        finally:
            s.close()

    def _discover_ip(self) -> Optional[str]:
        """UDP broadcast scan for the hub's current IP (handles DHCP changes)."""
        try:
            logger.info("Running TinyTuya UDP discovery...")
            devices = tinytuya.deviceScan(verbose=False, maxretry=15)
            for ip, info in devices.items():
                if info.get("gwId") == self.device_id:
                    logger.info(f"Found hub: {ip} (version {info.get('version', '?')})")
                    return ip
            logger.warning(f"Device {self.device_id} not found on network")
        except Exception as e:
            logger.error(f"Discovery failed: {e}")
        return None

    # ------------------------------------------------------------------ #
    # Commands (run on the worker's socket)
    # ------------------------------------------------------------------ #

    def _call(self, fn: Callable[[tinytuya.Device], Any], name: str,
              wait_for_connection: float = 0.0) -> _Command:
        cmd = _Command(fn, name)
        if threading.current_thread() is self._worker:
            cmd.error = "called from hub worker thread"
            return cmd
        if not self._connected.is_set() and not self._connected.wait(wait_for_connection):
            cmd.error = "Not connected"
            return cmd
        self._commands.put(cmd)
        if not cmd.done.wait(COMMAND_TIMEOUT * 3):
            cmd.error = "timed out waiting for hub worker"
        return cmd

    def status(self) -> dict:
        """
        Query the hub's current DPS state.

        Returns a flat {dps_index: value} dict, or {"error": message} on failure.
        """
        cmd = self._call(lambda d: d.status(), "status")
        if cmd.error:
            return {"error": cmd.error}
        with self._status_lock:
            return dict(self._last_status)

    def status_pretty(self) -> list[str]:
        """Return human-readable status lines."""
        dps = self.status()
        if "error" in dps:
            return [f"Error: {dps['error']}"]
        return [describe_dps(idx, val) for idx, val in sorted(dps.items())]

    def _set_dps(self, index: str, value: Any) -> bool:
        """
        Write one DPS value. If the session drops mid-write, waits for the
        worker to reconnect and retries once.
        """
        for attempt in (1, 2):
            cmd = self._call(lambda d: d.set_value(index, value), f"set DPS {index}",
                             wait_for_connection=0 if attempt == 1 else 20)
            if not cmd.error:
                logger.info(f"Set DPS {index} = {value}")
                with self._status_lock:
                    self._last_status[index] = value
                return True
            logger.warning(f"Set DPS {index} = {value} failed (attempt {attempt}): {cmd.error}")
        return False

    def set_dps_value(self, index: str, value: Any) -> bool:
        """Set an arbitrary DPS value (for testing/discovery)."""
        return self._set_dps(index, value)

    # ------------------------------------------------------------------ #
    # Pi-owned siren control
    # ------------------------------------------------------------------ #

    def ensure_home_muted(self) -> bool:
        """Set hub to HOME + MUTE if it has drifted (e.g. after a power cycle)."""
        status = self.status()
        if "error" in status:
            logger.warning(f"ensure_home_muted: status error — {status['error']}")
            return False
        ok = True
        if status.get(DPS_ALARM_MODE) != AlarmMode.HOME.value:
            ok &= self._set_dps(DPS_ALARM_MODE, AlarmMode.HOME.value)
        if status.get(DPS_VOLUME) != VolumeLevel.MUTE.value:
            ok &= self._set_dps(DPS_VOLUME, VolumeLevel.MUTE.value)
        logger.info("Hub: HOME+MUTE confirmed" if ok else "Hub: could not restore HOME+MUTE")
        return ok

    def siren_on(self) -> None:
        """Fire the siren directly via DPS 104."""
        self._set_dps(DPS_SIREN, True)
        logger.info("Siren: ON")

    def siren_off(self) -> None:
        """Silence the siren directly via DPS 104."""
        self._set_dps(DPS_SIREN, False)
        logger.info("Siren: OFF")

    def silence_siren(self) -> None:
        """
        Force-stop a triggered hub siren: DISARMED then back to HOME, then MUTE.

        While triggered (DPS 103=True) the hub ignores DPS 104/107 writes; a
        DPS 101 DISARMED write is the only reliable way to stop it.
        """
        logger.info("Silence siren: DISARM → HOME → MUTE")
        self._set_dps(DPS_ALARM_MODE, AlarmMode.DISARMED.value)
        time.sleep(0.5)
        self._set_dps(DPS_ALARM_MODE, AlarmMode.HOME.value)
        self._set_dps(DPS_VOLUME, VolumeLevel.MUTE.value)

    def set_night_light(self, on: bool) -> bool:
        """Turn the night light on or off (DPS 104)."""
        return self._set_dps(DPS_SIREN, on)

    # ------------------------------------------------------------------ #
    # Push events / monitor mode
    # ------------------------------------------------------------------ #

    def _handle_push(self, msg: dict):
        """Turn an unsolicited hub message into monitor events (worker thread)."""
        dps = msg.get("dps")
        if not dps and isinstance(msg.get("data"), dict):
            dps = msg["data"].get("dps")
        if not dps:
            return
        logger.debug(f"Push DPS: {dps}")
        with self._status_lock:
            self._last_status.update(dps)

        events = []
        if DPS_SENSOR_EVENT in dps:
            name = decode_utf16_base64(dps[DPS_SENSOR_EVENT])
            events.append({"type": "sensor", "message": name, "dps": dps})
            logger.info(f"Push: sensor event — {name}")
        if DPS_NOTIFICATION in dps:
            events.append({"type": "notification",
                           "message": decode_utf16_base64(dps[DPS_NOTIFICATION]), "dps": dps})
        if DPS_ALARM_TRIGGERED in dps:
            events.append({"type": "triggered", "message": str(dps[DPS_ALARM_TRIGGERED]), "dps": dps})
            logger.info(f"Push: DPS 103 triggered = {dps[DPS_ALARM_TRIGGERED]}")
        if DPS_ALARM_MODE in dps:
            events.append({"type": "mode", "message": dps[DPS_ALARM_MODE], "dps": dps})
            logger.info(f"Push: mode change — {dps[DPS_ALARM_MODE]}")
        if DPS_SIREN in dps:
            events.append({"type": "siren", "message": str(dps[DPS_SIREN]), "dps": dps})

        with self._events_lock:
            self._events.extend(events)

    @property
    def monitor_active(self) -> bool:
        return self._monitor_active

    def add_monitor_listener(self, callback: Callable[[str, str], None]):
        """Register callback(event_type, message) for monitor start/stop."""
        self._monitor_listeners.append(callback)

    def _notify_monitor(self, event_type: str, message: str):
        for listener in self._monitor_listeners:
            try:
                listener(event_type, message)
            except Exception as e:
                logger.error(f"Monitor listener error: {e}")

    def start_monitor(self, mode: str):
        """
        Record the Pi's current monitor mode ("night", "silent_night",
        "dog_door", "away"). Does not arm/disarm the hub. Discards push
        events queued while disarmed so stale triggers are not replayed.
        """
        with self._events_lock:
            self._events.clear()
        self._monitor_active = True
        self._monitor_mode = mode
        logger.info(f"Monitor started (mode: {mode})")
        self._notify_monitor("info", f"Monitor started ({mode})")

    def stop_monitor(self):
        """Exit monitor mode."""
        self._monitor_active = False
        self._monitor_mode = ""
        logger.info("Monitor stopped")
        self._notify_monitor("info", "Monitor stopped")

    def monitor_check_async(self) -> list[dict]:
        """
        Return push events received since the last call (never blocks, never
        touches the socket). Event dicts: {"type", "message", "dps"} with type
        one of sensor, triggered, mode, siren, notification.
        """
        with self._events_lock:
            events = list(self._events)
            self._events.clear()
        return events

    # ------------------------------------------------------------------ #
    # Utilities
    # ------------------------------------------------------------------ #

    def __repr__(self) -> str:
        status = "connected" if self.is_connected() else "disconnected"
        return f"AGSHomeHub(id={self.device_id}, ip={self.ip_address}, {status})"
