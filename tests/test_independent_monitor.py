import importlib.util
import ssl
import sys
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock

import pytest

spec = importlib.util.spec_from_file_location(
    'independent_monitor', Path(__file__).resolve().parents[1] / 'scripts/independent-monitor.py'
)
monitor = importlib.util.module_from_spec(spec)
spec.loader.exec_module(monitor)


@pytest.mark.parametrize(
    ('stamp', 'fresh'),
    [
        ('2026-12-15T00:00:00Z\n', True),  # exactly 36 hours old
        ('2026-12-14T23:59:59Z\n', False),
        ('2026-12-16T12:00:01Z\n', False),
    ],
)
def test_backup_age_comes_from_generation_not_file_mtime(tmp_path, stamp, fresh):
    marker = tmp_path / 'verified-at'
    marker.write_text(stamp)
    assert monitor.backup_fresh(marker, 36, datetime(2026, 12, 16, 12, tzinfo=UTC)) is fresh


@pytest.mark.parametrize(
    'stamp',
    [
        '',
        '2026-12-16T12:00:00',
        '2026-12-16T12:00:00+00:00',
        '2026-12-16T12:00:00Z\nunexpected',
        '2026-02-30T12:00:00Z',
    ],
)
def test_backup_rejects_invalid_evidence(tmp_path, stamp):
    marker = tmp_path / 'verified-at'
    marker.write_text(stamp)
    with pytest.raises(ValueError):
        monitor.backup_fresh(marker, 36, datetime(2026, 12, 16, 12, tzinfo=UTC))


def test_misses_and_recovery_report_only_success(tmp_path, monkeypatch, capsys):
    marker = tmp_path / 'verified-at'
    config = tmp_path / 'checks.toml'
    config.write_text(f"""
        [https.api]
        url = "https://api.example.test:6443/readyz"
        ping_url = "https://receiver.example.test/api-token"

        [https.public]
        url = "https://public.example.test/health"
        ping_url = "https://receiver.example.test/public-token"

        [backup]
        marker = "{marker}"
        max_age_hours = 36
        ping_url = "https://receiver.example.test/nas-token"
        """)
    monkeypatch.setattr(sys, 'argv', ['independent-monitor.py', str(config)])
    receiver = Mock()
    api_status = False

    def fetch(url, *, ca_file=None, ping=False):
        if ping:
            receiver(url)
        return 'api.example.test' not in url or api_status

    monkeypatch.setattr(monitor, 'fetch', fetch)

    assert monitor.main() == 1  # API failed; marker missing; public sent
    receiver.assert_called_once_with('https://receiver.example.test/public-token')
    assert 'https.api: probe failed' in capsys.readouterr().err

    receiver.reset_mock()
    api_status = True
    marker.write_text(datetime.now(UTC).strftime('%Y-%m-%dT%H:%M:%SZ\n'))
    assert monitor.main() == 0
    assert [call.args[0].rsplit('/', 1)[-1] for call in receiver.call_args_list] == [
        'api-token',
        'public-token',
        'nas-token',
    ]


@pytest.mark.parametrize(
    ('status', 'body', 'ping', 'healthy'),
    [
        (200, b'', False, True),
        (302, b'', False, False),
        (503, b'', False, False),
        (200, b'OK', True, True),
        (200, b'OK ', True, False),  # Healthchecks also returns HTTP 200 for some ignored pings.
    ],
)
def test_https_requires_direct_200_and_receiver_ack(monkeypatch, status, body, ping, healthy):
    response = Mock(status=status)
    response.read.return_value = body
    response.__enter__ = lambda self: self
    response.__exit__ = lambda *_: None
    connection = Mock()
    connection.getresponse.return_value = response
    connect = Mock(return_value=connection)
    monkeypatch.setattr(monitor.http.client, 'HTTPSConnection', connect)

    assert monitor.fetch('https://probe.example.test:6443/health', ping=ping) is healthy
    assert connect.call_args.args == ('probe.example.test', 6443)
    context = connect.call_args.kwargs['context']
    assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
    connection.request.assert_called_once_with('GET', '/health')
    connection.close.assert_called_once()


def test_send_error_does_not_expose_ping_url(monkeypatch, capsys):
    settings = {'url': 'https://api.example.test', 'ping_url': 'https://hc-ping.com/private-token'}
    monkeypatch.setattr(monitor, 'fetch', Mock(side_effect=[True, OSError(settings['ping_url'])]))
    assert not monitor.run({'https': {'api': settings}})
    assert capsys.readouterr().err == 'https.api: success ping failed (OSError)\n'
