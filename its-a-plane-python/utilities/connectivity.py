"""
connectivity.py — is the internet reachable right now?

A Pi that loses its uplink keeps rendering happily from stale caches: no
flights (FR24 unreachable) and a forecast that silently shrinks a day at a
time. The display should gently SAY it is offline instead.

A background daemon thread probes once a minute: one TCP connect to any of
several anycast DNS hosts (connection refused still proves the network path
works; only timeout/unreachable count as down). The render path calls
is_online()/offline_seconds(), which read the last known state and never
block.

    is_online()        True / False / None (first probe not done yet)
    offline_seconds()  how long we've been offline, 0.0 when online/unknown

State transitions are logged once (warning on loss, info on restore).
"""

import logging
import socket
import threading
import time

logger = logging.getLogger(__name__)

# Well-known public resolvers (anycast, highly available). Any successful
# TCP handshake to any of them means the internet path works.
_PROBE_HOSTS = (("1.1.1.1", 53), ("8.8.8.8", 53), ("9.9.9.9", 53))
_PROBE_TIMEOUT = 3.0
_PROBE_INTERVAL = 60.0

_lock = threading.Lock()
_online = None            # None = unknown (no probe completed yet)
_offline_since = None     # time.monotonic() of the first failed probe
_thread = None


def _probe_once():
    for host in _PROBE_HOSTS:
        try:
            sock = socket.create_connection(host, timeout=_PROBE_TIMEOUT)
            sock.close()
            return True
        except OSError:
            continue
    return False


def _loop():
    global _online, _offline_since
    while True:
        up = _probe_once()
        with _lock:
            prev = _online
            _online = up
            if up:
                _offline_since = None
            elif _offline_since is None:
                _offline_since = time.monotonic()
        if not up and prev is not False:
            logger.warning(
                "Internet connectivity lost — flights and weather cannot "
                "refresh until it returns (offline indicator shown)."
            )
        elif up and prev is False:
            logger.info("Internet connectivity restored.")
        time.sleep(_PROBE_INTERVAL)


def _ensure_thread():
    global _thread
    with _lock:
        if _thread is None or not _thread.is_alive():
            _thread = threading.Thread(
                target=_loop, name="connectivity-probe", daemon=True
            )
            _thread.start()


def is_online():
    """Last known connectivity: True / False / None (unknown). Never blocks."""
    _ensure_thread()
    with _lock:
        return _online


def offline_seconds():
    """Seconds spent offline so far; 0.0 while online or undetermined."""
    _ensure_thread()
    with _lock:
        if _offline_since is None:
            return 0.0
        return time.monotonic() - _offline_since
