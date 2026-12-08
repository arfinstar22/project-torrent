"""Regresi untuk cancellation downloader dan batas konfigurasi aria2."""
import threading
from pathlib import Path

import pytest
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import config
import downloaders


def test_cancel_event_raises_at_checkpoint():
    event = threading.Event()
    event.set()
    with pytest.raises(InterruptedError, match="dibatalkan"):
        downloaders._check_cancel(event)


def test_aria2_uses_configured_safe_concurrency(monkeypatch, tmp_path):
    captured = {}

    class FakeProc:
        stdout = []
        returncode = 0
        def wait(self, *args, **kwargs): return 0
        def poll(self): return 0

    def fake_popen(cmd, **kwargs):
        captured['cmd'] = cmd
        return FakeProc()

    target = tmp_path / 'result.bin'
    target.write_bytes(b'data')
    monkeypatch.setattr(downloaders.subprocess, 'Popen', fake_popen)
    monkeypatch.setattr(downloaders, 'ARIA2_CONNECTIONS', 6)
    monkeypatch.setattr(downloaders, 'ARIA2_SPLIT', 5)
    monkeypatch.setattr(Path, 'iterdir', lambda self: iter([target]))
    result = downloaders._download_with_aria2('https://example.org/file', tmp_path)
    assert result == target
    assert captured['cmd'][captured['cmd'].index('-x') + 1] == '6'
    assert captured['cmd'][captured['cmd'].index('-s') + 1] == '5'


def test_config_aria2_defaults_are_bounded():
    assert 1 <= config.ARIA2_CONNECTIONS <= 16
    assert 1 <= config.ARIA2_SPLIT <= 16
