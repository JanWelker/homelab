#!/usr/bin/env python3
"""Sample HTTPS through a Gateway VIP with a fresh connection per request.

Run separately for each Gateway and network path. Stdout is CSV with UTC
epoch seconds. An interrupted or unsuccessful request is never retried.
"""

import argparse
import csv
import ipaddress
import os
import re
import shutil
import subprocess
import sys
import time


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('host', help='HTTPS hostname (Host, SNI and certificate name)')
    parser.add_argument('vip', type=ipaddress.ip_address, help='Gateway load balancer IP')
    parser.add_argument('path', help='unauthenticated path expected to return HTTP 200')
    parser.add_argument('--seconds', type=int, default=120, help='sampling duration (default: 120)')
    args = parser.parse_args()
    if not re.fullmatch(r'[a-zA-Z0-9.-]+', args.host) or not args.path.startswith('/'):
        parser.error('provide a DNS hostname and a path starting with /')
    if args.seconds <= 0:
        parser.error('--seconds must be positive')
    curl = shutil.which('curl')
    if not curl:
        parser.error('curl is required')

    address = f'[{args.vip}]' if args.vip.version == 6 else str(args.vip)
    command = [
        curl,
        '-q',  # Ignore curlrc settings that can bypass TLS checks or add retries.
        '--silent',
        '--noproxy',
        '*',
        '--globoff',
        '--max-time',
        '2',
        '--retry',
        '0',
        '--resolve',
        f'{args.host}:443:{address}',
        '--output',
        os.devnull,
        '--write-out',
        '%{http_code},%{local_port}',
        f'https://{args.host}{args.path}',
    ]
    csv_rows = csv.writer(sys.stdout)
    csv_rows.writerow(('start_epoch', 'end_epoch', 'status', 'source_port', 'curl_exit'))
    deadline = time.monotonic() + args.seconds
    while time.monotonic() < deadline:
        start = time.time()
        response = subprocess.run(command, check=False, capture_output=True, text=True)
        end = time.time()
        status, _, source_port = response.stdout.partition(',')
        csv_rows.writerow((f'{start:.6f}', f'{end:.6f}', status, source_port, response.returncode))
        sys.stdout.flush()
        time.sleep(0.25)


if __name__ == '__main__':
    main()
