#!/usr/bin/env python3
"""Send success-only pings from outside Kubernetes and Ceph."""

import argparse
import http.client
import re
import ssl
import sys
import tomllib
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

TIMEOUT = 5


def fetch(url, *, ca_file=None, ping=False):
    parsed = urlsplit(url)
    if parsed.scheme != 'https' or not parsed.hostname or parsed.username is not None:
        raise ValueError('expected an HTTPS URL without credentials')
    context = ssl.create_default_context()
    if ca_file is not None:
        context.load_verify_locations(cafile=ca_file)
    target = urlunsplit(('', '', parsed.path or '/', parsed.query, ''))
    with closing(
        http.client.HTTPSConnection(parsed.hostname, parsed.port, timeout=TIMEOUT, context=context)
    ) as connection:
        connection.request('GET', target)
        with connection.getresponse() as response:
            return response.status == 200 and (not ping or response.read(3) == b'OK')


def backup_fresh(marker, max_age_hours, now):
    if type(max_age_hours) is not int or max_age_hours <= 0:
        raise ValueError('max_age_hours must be a positive integer')
    with Path(marker).open('rb') as stream:
        stamp = stream.read(22)
    if not re.fullmatch(rb'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\n?', stamp):
        raise ValueError('expected one UTC generation timestamp')
    generation = datetime.fromisoformat(stamp.decode('ascii').rstrip('\n'))
    return timedelta(0) <= now - generation <= timedelta(hours=max_age_hours)


def run(config):
    """Probe every configured check, so one failure cannot hide another."""
    checks = config.get('https', {})
    backup = config.get('backup')
    if not isinstance(checks, dict) or (backup is not None and not isinstance(backup, dict)):
        raise ValueError('expected [https.NAME] and [backup] tables')
    jobs = [(f'https.{name}', settings) for name, settings in checks.items()]
    if backup is not None:
        jobs.append(('backup', backup))
    if not jobs or len({settings['ping_url'] for _, settings in jobs}) != len(jobs):
        raise ValueError('configure at least one check and use distinct ping URLs')

    success = True
    for name, settings in jobs:
        stage = 'probe'
        try:
            if name == 'backup':
                healthy = backup_fresh(
                    settings['marker'], settings['max_age_hours'], datetime.now(UTC)
                )
            else:
                healthy = fetch(settings['url'], ca_file=settings.get('ca_file'))
            if not healthy:
                print(f'{name}: probe failed', file=sys.stderr)
                success = False
                continue
            stage = 'success ping'
            if not fetch(settings['ping_url'], ping=True):
                print(f'{name}: success ping rejected', file=sys.stderr)
                success = False
        except (
            OSError,
            ValueError,
            KeyError,
            TypeError,
            OverflowError,
            http.client.HTTPException,
        ) as error:
            # Exception text may contain the private ping URL.
            print(f'{name}: {stage} failed ({type(error).__name__})', file=sys.stderr)
            success = False
    return success


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('config', type=Path, help='local TOML file with check and ping settings')
    args = parser.parse_args()
    try:
        with args.config.open('rb') as stream:
            config = tomllib.load(stream)
        return 0 if run(config) else 1
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f'Invalid monitor configuration ({type(error).__name__})', file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
