"""Tests for utilities/connectivity.py and the forecast staleness helper."""

import socket
import time

import pytest

from utilities import connectivity


def test_probe_true_when_any_host_connects(monkeypatch):
    calls = []

    class FakeSock:
        def close(self):
            pass

    def fake_connect(host, timeout):
        calls.append(host)
        if len(calls) < 2:
            raise OSError("unreachable")
        return FakeSock()

    monkeypatch.setattr(socket, "create_connection", fake_connect)
    assert connectivity._probe_once() is True
    assert len(calls) == 2  # first host failed, second succeeded


def test_probe_false_when_all_hosts_fail(monkeypatch):
    def fake_connect(host, timeout):
        raise OSError("unreachable")

    monkeypatch.setattr(socket, "create_connection", fake_connect)
    assert connectivity._probe_once() is False


def test_offline_seconds_counts_from_first_failure(monkeypatch):
    monkeypatch.setattr(connectivity, "_ensure_thread", lambda: None)

    with connectivity._lock:
        connectivity._online = True
        connectivity._offline_since = None
    assert connectivity.offline_seconds() == 0.0
    assert connectivity.is_online() is True

    with connectivity._lock:
        connectivity._online = False
        connectivity._offline_since = time.monotonic() - 42.0
    assert connectivity.offline_seconds() == pytest.approx(42.0, abs=2.0)
    assert connectivity.is_online() is False

    # restore pristine module state for other tests
    with connectivity._lock:
        connectivity._online = None
        connectivity._offline_since = None


def test_offline_unknown_reports_zero(monkeypatch):
    monkeypatch.setattr(connectivity, "_ensure_thread", lambda: None)
    with connectivity._lock:
        connectivity._online = None
        connectivity._offline_since = None
    assert connectivity.offline_seconds() == 0.0
    assert connectivity.is_online() is None


def test_forecast_age_seconds(monkeypatch):
    from utilities import temperature

    monkeypatch.setattr(temperature, "_cached_forecast", None)
    monkeypatch.setattr(temperature, "_cached_forecast_ts", 0.0)
    assert temperature.forecast_age_seconds() is None

    monkeypatch.setattr(temperature, "_cached_forecast", [{"startTime": "x"}])
    monkeypatch.setattr(temperature, "_cached_forecast_ts", time.time() - 100)
    age = temperature.forecast_age_seconds()
    assert age == pytest.approx(100, abs=5)
