"""
TFTP and HTTP boot server for the bare metal nodes.

Serves output/tftp and output/http, narrates what each node is collecting, and
switches a node's PXE menu back to local boot once it has the OS image -- so the
reboot at the end of an install boots the disk instead of the installer again.
"""

import argparse
import contextlib
import errno
import itertools
import json
import logging
import os
import re
import stat
import sys
import tempfile
import threading
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import tftpy
import yaml
from tftpy.TftpContexts import TftpContextServer
from tftpy.TftpShared import TftpException

TFTP_PORT = 69
HTTP_PORT = 8000
MENU_SUBDIR = 'pxelinux.cfg'

# Where the servers answer and what they serve. configure() fills these in
# from the command line; until then importing the module touches nothing,
# which is what the tests rely on.
BIND_IP = None
HTTP_DIR = None
TFTP_DIR = None
PXE_DIR = None
INVENTORY = None
# Lower-case host name -> ansible_host, from the inventory; who may fetch which Ignition config.
NODE_ADDRESSES = {}


OS_IMAGE = 'flatcar_production_image.bin.bz2'
MENU_NAME = re.compile(r'^01-[0-9a-f]{2}(?:-[0-9a-f]{2}){5}$', re.IGNORECASE)
INSTALL_SUFFIX = '-install'
# The menu points at the installer config and the installed system reads the
# other one. Both name the host; non-greedy so the suffix is not read as part
# of it. See docs/architecture/boot-process.md#wiping-the-disk.
IGNITION_NAME = re.compile(r'^ignition-(.+?)(?:' + INSTALL_SUFFIX + r')?\.json$')
# Any config that is not an installer config carries the join credentials and the etcd key.
NODE_CONFIG = re.compile(r'^ignition-(.+)\.json$', re.IGNORECASE)
MENU_HOST = re.compile(r'ignition-([^/\s]+?)(?:' + INSTALL_SUFFIX + r')?\.json')

# What a PXE client does on the way in that tftpy reports as a failure.
TFTP_NOISE = (
    # UEFI firmware asks for TFTP options, is refused, aborts and retries
    # without them. RFC 2347 errorcode 8 is that handshake, not a failure.
    re.compile(r'errorcode[ :=]+8\b'),
    # PXELINUX works down a search list -- client UUID, then 01-<mac>, then
    # the IP in hex, then 'default' -- so misses are how it finds the menu.
    # announce_tftp reports the one miss that matters, and says what to do.
    re.compile(r'File not found: .*[/\\]' + MENU_SUBDIR + r'[/\\]'),
    # A refused upload: refuse_upload already named the client and the file.
    re.compile(r'Dynamic path .* not permitted'),
)

# role, name, address, MAC -- the width the identity column is padded to.
COLUMNS = (13, 8, 15, 17)
WHO_WIDTH = sum(COLUMNS) + len(COLUMNS) - 1

# Bold yellow for a warning, bold red for an error, and only on a terminal.
COLOURS = {'ok': '\033[1;32m', 'warn': '\033[1;33m', 'error': '\033[1;31m'}
RESET = '\033[0m'
WARNING_MARK = '\u26a0'
# File names in a line come from the client; the table http.server's own log_message uses.
CONTROL_CHARS = str.maketrans(
    {c: f'\\x{c:02x}' for c in itertools.chain(range(0x20), range(0x7F, 0xA0))}
)


def _read_inventory(required):
    """The inventory that generated the menus, or an exit that names the problem.

    Not required when --bind names the address: the server then runs without
    node addresses and hands no node its Ignition config.
    """
    try:
        with open(INVENTORY, encoding='utf-8') as handle:
            inventory = yaml.safe_load(handle) or {}
    except FileNotFoundError:
        if not required:
            return {}
        sys.exit(
            f'{INVENTORY} not found -- run make serve from the repository root, or pass --root'
        )
    except yaml.YAMLError as error:
        sys.exit(f'{INVENTORY} is not valid YAML: {error}')
    return inventory


def _boot_server_ip(inventory):
    """The address to answer on, read from the inventory that generated the menus.

    Every kernel, initrd and Ignition URL under output/tftp was rendered from
    boot_server_ip, so that value is the only address a node ever asks at. A
    second copy kept here would be one more thing to change on a new network,
    and the symptom of forgetting is a server answering where nobody is asking.
    """
    address = (inventory.get('all', {}).get('vars', {}) or {}).get('boot_server_ip')
    if not address:
        sys.exit(f'boot_server_ip is not set under all.vars in {INVENTORY}')
    return str(address)


def _node_addresses(group):
    """Lower-case host name -> ansible_host for every host under an inventory group.

    ansible_host is the address the node's DHCP reservation hands out, which is
    the address its installer fetches from; see docs/quickstart.md.
    """
    found = {}
    for name, host in (group.get('hosts') or {}).items():
        address = (host or {}).get('ansible_host')
        if address:
            found[str(name).lower()] = str(address)
    for child in (group.get('children') or {}).values():
        found.update(_node_addresses(child or {}))
    return found


def configure(root, bind=None, http_port=None, tftp_port=None):
    """Point the servers at a checkout, an address and two ports.

    The document roots and the inventory all hang off the checkout, so one
    --root moves them together. The address defaults to the inventory's
    boot_server_ip, the one every generated menu points at; a port left out
    keeps its well-known value.
    """
    global BIND_IP, HTTP_DIR, TFTP_DIR, PXE_DIR, INVENTORY, NODE_ADDRESSES  # noqa: PLW0603
    global HTTP_PORT, TFTP_PORT  # noqa: PLW0603
    HTTP_DIR = os.path.join(root, 'output', 'http')
    TFTP_DIR = os.path.join(root, 'output', 'tftp')
    PXE_DIR = os.path.join(TFTP_DIR, MENU_SUBDIR)
    INVENTORY = os.path.join(root, 'ansible', 'inventory.yaml')
    if http_port is not None:
        HTTP_PORT = http_port
    if tftp_port is not None:
        TFTP_PORT = tftp_port
    inventory = _read_inventory(required=not bind)
    NODE_ADDRESSES = _node_addresses(inventory.get('all') or {})
    BIND_IP = bind or _boot_server_ip(inventory)


logger = logging.getLogger('bootserver')
hosts_by_ip = {}
menus_by_ip = {}
roles_by_host = {}
menu_lock = threading.Lock()


class DropKnownTftpNoise(logging.Filter):
    """Keep tftpy's warnings and errors, minus the ones every PXE boot causes."""

    def filter(self, record):
        if not record.name.startswith('tftpy'):
            return True
        message = record.getMessage()
        return not any(noise.search(message) for noise in TFTP_NOISE)


class Console(logging.Formatter):
    """Timestamp, who it is about, what it is doing. Anything above INFO in colour."""

    def __init__(self, tint=False):
        super().__init__()
        self.tint = tint

    def format(self, record):
        message = record.getMessage()
        if getattr(record, 'banner', False):
            return self.paint(record, message)
        who = getattr(record, 'who', None)
        if who is None:
            who = 'tftp' if record.name.startswith('tftpy') else 'server'
        if record.levelno > logging.INFO:
            message = f'{record.levelname.lower()}: {message}'
        line = f'{self.formatTime(record, "%H:%M:%S")}  {who:<{WHO_WIDTH}}  {message}'
        return self.paint(record, line.translate(CONTROL_CHARS))

    def paint(self, record, line):
        """Colour the line, or leave it alone if this is not going to a terminal."""
        colour = COLOURS.get(getattr(record, 'tint', None))
        if colour is None and record.levelno >= logging.WARNING:
            colour = COLOURS['error' if record.levelno >= logging.ERROR else 'warn']
        return f'{colour}{line}{RESET}' if self.tint and colour else line


def in_colour(stream):
    """Terminals get colour. Anything redirected to a file or a pipe does not."""
    if os.environ.get('NO_COLOR') or os.environ.get('TERM') == 'dumb':
        return False
    return hasattr(stream, 'isatty') and stream.isatty()


def node_role(host):
    """control-plane or worker, read out of the config generated for that host."""
    if host not in roles_by_host:
        role = None
        try:
            with open(os.path.join(HTTP_DIR, f'ignition-{host}.json'), encoding='utf-8') as config:
                units = json.load(config).get('systemd', {}).get('units', [])
            unit = next(u for u in units if u['name'] == 'bootstrap-k8s.service')
            contents = unit.get('contents', '')
            role = (
                'control-plane'
                if 'kubeadm init' in contents or '--control-plane' in contents
                else 'worker'
            )
        except OSError, ValueError, KeyError, StopIteration:
            pass
        roles_by_host[host] = role
    return roles_by_host[host]


def node_mac(host):
    """The MAC the node's menu is named after, colon-separated as the inventory has it."""
    if host is None:
        return None
    names = [name for name, (menu_host, _) in pxe_menus().items() if menu_host == host]
    return names[0][len('01-') :].replace('-', ':') if len(names) == 1 else None


def identity(ip):
    """The who column: role, name, address and MAC, as far as they are known."""
    host = hosts_by_ip.get(ip)
    menu = menus_by_ip.get(ip)
    mac = menu[0][len('01-') :].replace('-', ':') if menu and menu[1] == host else node_mac(host)
    fields = (node_role(host) if host else None, host, ip, mac)
    return ' '.join(
        f'{value or "-":<{width}}' for value, width in zip(fields, COLUMNS, strict=True)
    ).rstrip()


def banner(headline, *body, tint='warn'):
    """A message worth the whole width, rather than a line in the node column."""
    lines = [f'  {WARNING_MARK}  {headline}', ''] + [f'     {line}'.rstrip() for line in body]
    logger.warning('\n%s\n', '\n'.join(lines), extra={'banner': True, 'tint': tint})


def say(ip, message, *args, level=logging.INFO, tint=None):
    """Log a line against whoever made the request, or against the server itself."""
    who = ip if ip == 'server' else identity(ip)
    logger.log(level, message, *args, extra={'who': who, 'tint': tint})


def human_size(path):
    """A parenthesised size, or nothing at all if the file is not there."""
    try:
        size = os.path.getsize(path)
    except OSError:
        return ''
    for unit in ('B', 'KB', 'MB', 'GB'):
        if size < 1024 or unit == 'GB':
            return f' ({size:.0f} B)' if unit == 'B' else f' ({size:.1f} {unit})'
        size /= 1024
    return ''


def pxe_menus():
    """Menu filename -> (host, path), read back from what make config generated."""
    menus = {}
    try:
        names = os.listdir(PXE_DIR)
    except OSError:
        return menus
    for name in names:
        if not MENU_NAME.match(name):
            continue
        path = os.path.join(PXE_DIR, name)
        try:
            with open(path, encoding='utf-8') as menu:
                host = MENU_HOST.search(menu.read())
        except OSError, UnicodeError:
            continue
        if host:
            menus[name] = (host.group(1), path)
    return menus


def pxe_default(path):
    """What the menu will boot if nobody touches the keyboard: install or localboot."""
    try:
        with open(path, encoding='utf-8') as menu:
            for line in menu:
                if line.startswith('DEFAULT '):
                    return line.split(None, 1)[1].strip()
    except OSError:
        pass
    return None


def switch_to_local_boot(name, host):
    """Atomically disarm this exact menu. False means it already boots locally."""
    path = os.path.join(PXE_DIR, name)
    with open(path, encoding='utf-8') as menu:
        text = menu.read()
        mode = stat.S_IMODE(os.fstat(menu.fileno()).st_mode)
    defaults = re.findall(r'^DEFAULT (\S+)[ \t]*$', text, re.MULTILINE)
    if MENU_HOST.findall(text) != [host] or defaults not in (['install'], ['localboot']):
        raise ValueError('menu owner or DEFAULT changed or is ambiguous')
    if defaults == ['localboot']:
        return False
    with tempfile.NamedTemporaryFile(
        mode='w', encoding='utf-8', dir=PXE_DIR, delete_on_close=False
    ) as menu:
        menu.write(re.sub(r'^DEFAULT .+$', 'DEFAULT localboot', text, flags=re.MULTILINE))
        menu.close()
        os.chmod(menu.name, mode)
        os.replace(menu.name, path)
    return True


def disarm_menu(ip, name, host):
    """Tell the operator about any menu we could not put back to local boot."""
    try:
        return switch_to_local_boot(name, host)
    except (OSError, ValueError) as error:
        say(
            ip,
            'could not disarm %s (%s): %s -- check DEFAULT before rebooting',
            host,
            name,
            error,
            level=logging.ERROR,
        )
        return False


class NarratingContext(TftpContextServer):
    """tftpy offers no per-request hook; the session context is the narrowest wrap."""

    def start(self, buffer):
        """Handle the request as tftpy would, then say which node asked for what."""
        # tftpy can send the whole menu before start() returns. Keep the first
        # reply and its registration atomic with respect to the image request.
        with menu_lock:
            started = False
            try:
                with ending_session_on_socket_error(self.host):
                    super().start(buffer)
                    started = True
            finally:
                # A missing file raises, and that request is the one worth naming.
                if self.file_to_transfer:
                    requested = self.fileobj.name if started else self.file_to_transfer
                    announce_tftp(self.host, requested, started=started)

    def cycle(self):
        """Answer the next packet of the transfer, as tftpy would."""
        with ending_session_on_socket_error(self.host):
            super().cycle()


@contextlib.contextmanager
def ending_session_on_socket_error(ip):
    """End one transfer on a failed send, not the server every other node needs.

    tftpy only drops a session on a TftpException; any other OSError leaves
    listen() and stops the whole server.
    """
    try:
        yield
    except OSError as error:
        say(ip, 'TFTP transfer failed: %s', error, level=logging.ERROR)
        raise TftpException(str(error)) from error


def announce_tftp(ip, requested, *, started=True):
    """Narrate TFTP and record the client's exact MAC menu under the caller's menu_lock."""
    name = os.path.basename(requested)
    directory = os.path.dirname(requested)
    if os.path.basename(directory) != MENU_SUBDIR:
        say(ip, 'collecting the bootloader (%s)', name)
        return
    if not MENU_NAME.fullmatch(name):
        return
    menus_by_ip.pop(ip, None)
    menus = (
        pxe_menus() if started and os.path.abspath(directory) == os.path.abspath(PXE_DIR) else {}
    )
    menu = menus.get(name)
    if menu is None:
        # A case-insensitive filesystem can serve an RRQ whose spelling differs.
        matches = [key for key in menus if key.lower() == name.lower()]
        if len(matches) == 1:
            name = matches[0]
            menu = menus[name]
    if menu is None:
        say(
            ip,
            'asked for %s -- no generated menu has that MAC, check mac_address in inventory.yaml',
            name,
            level=logging.WARNING,
        )
        return
    host, path = menu
    hosts_by_ip[ip] = host
    if [node for node, address in NODE_ADDRESSES.items() if address == ip] == [host.lower()]:
        menus_by_ip[ip] = (name, host)
    else:
        say(ip, 'cannot match %s to a unique inventory address', name, level=logging.WARNING)
    if pxe_default(path) == 'install':
        say(ip, 'collecting its boot menu -- armed, so it will install', tint='warn')
    else:
        say(ip, 'collecting its boot menu -- booting from its local disk')


def describe(name, path):
    """A phrase for the file a node just asked for, in the words the docs use."""
    size = human_size(path)
    if name == f'{OS_IMAGE}.sig':
        return 'the OS image signature'
    if name == OS_IMAGE:
        return f'the OS image{size} -- this is the long one'
    if IGNITION_NAME.match(name):
        if name.endswith(f'{INSTALL_SUFFIX}.json'):
            return 'its installer config'
        return 'its Ignition config'
    phrases = {
        '.vmlinuz': 'the kernel',
        '.cpio.gz': f'the initrd{size}',
        '.raw': f'the {name.split("-")[0]} sysext{size}',
    }
    for suffix, phrase in phrases.items():
        if name.endswith(suffix):
            return phrase
    return name


def may_fetch(name, ip):
    """Whether this address may have this file.

    A node's own Ignition config goes to that node's ansible_host and nobody
    else; a host the inventory does not name gets none. Matching ignores case,
    since a case-insensitive filesystem would serve ignition-ODIN.json as well.
    """
    named = NODE_CONFIG.match(name)
    if not named or named.group(1).lower().endswith(INSTALL_SUFFIX):
        return True
    return NODE_ADDRESSES.get(named.group(1).lower()) == ip


class BootHandler(SimpleHTTPRequestHandler):
    """Serves output/http and narrates each request against the node that made it."""

    # A client that stalls holds a thread and its file open; idle seconds, per read or write.
    timeout = 60

    def __init__(self, *args, **kwargs):
        self.status = None
        self.refused = False
        super().__init__(*args, directory=HTTP_DIR, **kwargs)

    def log_message(self, *args):
        """Silenced -- do_GET narrates instead."""

    def send_response(self, code, message=None):
        self.status = code
        super().send_response(code, message)

    def list_directory(self, path):
        """No listings: a node asks for files by name, and the Ignition configs
        here carry the cluster's join credentials and etcd encryption key."""
        self.send_error(HTTPStatus.FORBIDDEN, 'Directory listing is off')

    def send_head(self):
        """GET and HEAD both pass here, so neither can read a config that is not theirs."""
        name = os.path.basename(self.translate_path(self.path))
        if not may_fetch(name, self.client_address[0]):
            self.refused = True
            self.send_error(HTTPStatus.FORBIDDEN, 'Not for this address')
            return None
        return super().send_head()

    def do_GET(self):
        # translate_path is what confines a request to output/http; going
        # around it to name the file would let a crafted URL stat anything.
        served = self.translate_path(self.path)
        name = '/' if os.path.isdir(served) else os.path.basename(served)
        ip = self.client_address[0]
        menu = None
        if name == OS_IMAGE:
            with menu_lock:
                menu = menus_by_ip.get(ip)
        named = IGNITION_NAME.match(name)
        allowed = may_fetch(name, ip)
        if named and allowed:
            hosts_by_ip[ip] = named.group(1)

        self.status = 200
        if allowed:
            say(ip, 'collecting %s', describe(name, served))
        super().do_GET()

        if self.refused:
            say(
                ip,
                'asked for %s, which belongs to another address -- refused',
                name,
                level=logging.WARNING,
            )
        elif self.status == HTTPStatus.FORBIDDEN:
            say(
                ip,
                'asked for a directory listing -- refused; files are served by name only',
                level=logging.WARNING,
            )
        elif self.status != HTTPStatus.OK:
            say(ip, '%s is not in output/http -- run make artifacts', name, level=logging.WARNING)
        elif name == OS_IMAGE:
            self.disarm(ip, menu)

    def disarm(self, ip, menu):
        """The node has the image and is about to reboot: send it to its disk."""
        with menu_lock:
            if menu is None or menu is not menus_by_ip.get(ip):
                say(
                    ip,
                    'OS image delivered without an unambiguous PXE menu -- '
                    'check DEFAULT and run make reinstall-cancel before rebooting',
                    level=logging.WARNING,
                )
            elif disarm_menu(ip, *menu):
                say(
                    ip,
                    'OS image delivered -- %s switched to local boot',
                    menu[0],
                    tint='ok',
                )


def bind_http():
    """Bind the HTTP server on the boot address, or exit.

    One address, on purpose: the Ignition configs served here carry the join
    token, the certificate key and the etcd encryption key, and a listener on
    every interface hands them to any network the deployment host happens to
    be on. Binding is fatal because a node that gets its menu over
    TFTP and then fails on the kernel fetch is far harder to read than a server
    that refused to start.
    """
    os.makedirs(HTTP_DIR, exist_ok=True)
    try:
        return ThreadingHTTPServer((BIND_IP, HTTP_PORT), BootHandler)
    except OSError as error:
        if error.errno == errno.EADDRNOTAVAIL:
            say(
                'server',
                'no interface on this machine holds %s -- that is '
                'boot_server_ip in ansible/inventory.yaml, and the '
                'address every generated PXE menu points at. Fix it '
                'there and re-run make config',
                BIND_IP,
                level=logging.ERROR,
            )
        elif error.errno == errno.EADDRINUSE:
            say(
                'server',
                'port %s is already in use -- another make serve, or '
                'something else on the deployment host, holds it',
                HTTP_PORT,
                level=logging.ERROR,
            )
        else:
            say(
                'server',
                'HTTP failed to bind %s:%s: %s',
                BIND_IP,
                HTTP_PORT,
                error,
                level=logging.ERROR,
            )
        sys.exit(1)


def refuse_upload(path, context):
    """Answer every TFTP write request with an access violation.

    tftpy refuses the request when this hook returns None instead of a file;
    without the hook it opens the path for writing, and output/tftp holds
    the bootloaders and every node's menu: a planted menu outlives the server
    and installs someone else's image at the node's next power cycle.
    """
    say(
        context.host,
        'tried to upload %s -- refused, this server only serves files',
        os.path.basename(path),
        level=logging.WARNING,
    )
    # NarratingContext.start would otherwise narrate the name as a download.
    context.file_to_transfer = None


def tftp_server():
    """The TFTP server for output/tftp, read-only."""
    return tftpy.TftpServer(TFTP_DIR, upload_open=refuse_upload)


def run_tftp():
    """Serve output/tftp until the process is killed. Blocks the main thread.

    Every interface rather than the boot address: macOS lets an ordinary user
    bind port 69 only on the wildcard. The server must not run as root, since a
    process that drops root loses macOS Local Network access and every reply
    fails with EHOSTUNREACH. Nothing served here is secret, and nothing can be
    written: refuse_upload turns away every write request.
    """
    os.makedirs(TFTP_DIR, exist_ok=True)
    sys.modules['tftpy.TftpServer'].TftpContextServer = NarratingContext
    tftp_server().listen('0.0.0.0', TFTP_PORT)


def armed_menus(menus):
    """Host and filename of each menu that will boot the installer."""
    return sorted(
        (host, name) for name, (host, path) in menus.items() if pxe_default(path) == 'install'
    )


def offer_to_disarm():
    """On the way out, an armed menu stays armed. Say so, and offer to fix it."""
    armed = armed_menus(pxe_menus())
    if not armed:
        say('server', 'nothing is left armed', tint='ok')
        return

    labels = ', '.join(f'{host} ({name})' for host, name in armed)
    banner(
        f'STILL ARMED: {labels}',
        'Leaving them armed means the next time any of them powers on it',
        'installs, wipes its disk, and does not ask first. The boot server',
        'does not have to be running for that -- the menu is already on disk.',
        '',
        'To cancel later, run:  make reinstall-cancel',
    )

    if not sys.stdin.isatty():
        say(
            'server',
            'not a terminal, so leaving them armed. To cancel, run: make reinstall-cancel',
            level=logging.WARNING,
        )
        return

    try:
        answer = input(f'  Disarm {len(armed)} menu(s) now? [Y/n] ').strip().lower()
    except EOFError, KeyboardInterrupt:
        print()
        answer = 'n'

    if answer not in ('', 'y', 'yes'):
        say(
            'server',
            'left armed: %s. To cancel, run: make reinstall-cancel',
            labels,
            level=logging.WARNING,
        )
        return

    with menu_lock:
        for host, name in armed:
            if disarm_menu('server', name, host):
                say('server', '%s (%s) switched to local boot', host, name, tint='ok')


def announce_start():
    """Say where the servers are and which nodes are armed, before anything boots."""
    say('server', 'http on %s:%s from output/http', BIND_IP, HTTP_PORT)
    say('server', 'tftp on every interface, port %s, from output/tftp', TFTP_PORT)

    menus = pxe_menus()
    if not menus:
        say(
            'server',
            'no PXE menus in output/tftp/pxelinux.cfg -- run make config, or no node can boot',
            level=logging.WARNING,
        )
        return

    armed = armed_menus(menus)
    local = sorted(h for h, p in menus.values() if pxe_default(p) != 'install')
    if armed:
        labels = ', '.join(f'{host} ({name})' for host, name in armed)
        banner(
            f'ARMED TO INSTALL: {labels}',
            'Every disk above is wiped on boot -- the partition table, every',
            'partition on it, and the Ceph OSD with them. No data survives, and',
            'nothing asks for confirmation at the console.',
            '',
            'To cancel, run:  make reinstall-cancel',
            '                 make reinstall-cancel LIMIT=<node>  for one',
        )
    else:
        say('server', 'nothing is armed -- every menu says local boot, make reinstall arms one')
    if local:
        say('server', 'booting from disk: %s', ', '.join(local))


def parse_args(argv=None):
    """The command line: where to answer, on which ports, from which checkout."""
    parser = argparse.ArgumentParser(
        prog='boot-server', description='TFTP and HTTP boot server for the bare metal nodes.'
    )
    parser.add_argument(
        '--bind',
        metavar='IP',
        help='address to answer on (default: boot_server_ip from the inventory)',
    )
    parser.add_argument(
        '--http-port',
        type=int,
        default=HTTP_PORT,
        metavar='PORT',
        help='HTTP port (default: %(default)s)',
    )
    parser.add_argument(
        '--tftp-port',
        type=int,
        default=TFTP_PORT,
        metavar='PORT',
        help='TFTP port (default: %(default)s)',
    )
    parser.add_argument(
        '--root',
        default=os.getcwd(),
        metavar='DIR',
        help='repository checkout holding ansible/ and output/ (default: the working directory)',
    )
    return parser.parse_args(argv)


def main(argv=None):
    """Serve until Ctrl-C, then offer to disarm whatever is still armed."""
    args = parse_args(argv)
    configure(args.root, args.bind, args.http_port, args.tftp_port)

    console = logging.StreamHandler()
    console.setFormatter(Console(tint=in_colour(console.stream)))
    console.addFilter(DropKnownTftpNoise())
    logging.basicConfig(level=logging.INFO, handlers=[console])
    logging.getLogger('tftpy').setLevel(logging.WARNING)

    announce_start()

    http_server = bind_http()
    http_thread = threading.Thread(target=http_server.serve_forever, daemon=True)
    http_thread.start()

    try:
        run_tftp()
    except KeyboardInterrupt:
        # Ctrl-C is how this is meant to end, so it should not look like a crash.
        print()
        say('server', 'stopping')
        offer_to_disarm()
    except PermissionError:
        say(
            'server',
            'cannot bind port %s -- on Linux, allow it with '
            'sysctl net.ipv4.ip_unprivileged_port_start=%s',
            TFTP_PORT,
            TFTP_PORT,
            level=logging.ERROR,
        )
        sys.exit(1)
    except Exception as error:
        say('server', 'TFTP failed to start: %s', error, level=logging.ERROR)
        sys.exit(1)


if __name__ == '__main__':
    main()
