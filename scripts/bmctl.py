#!/usr/bin/env python3
# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""
A terminal UI for a WallaBMC: the host consoles, BMC shell and JTAG
websockets brought out to local TCP ports, for a terminal program or
OpenOCD's remote_bitbang, the host's power state and controls, and the BMC's
firmware version, reboot and update.

    bmctl.py -k wallabmc.local.net
        then  openocd -c 'set BMC 127.0.0.1' -f ascalon-bmc.cfg
              nc 127.0.0.1 5001

Up and Down select an endpoint or an action, through all the menus, and
Enter opens the endpoint's menu, or runs the action after a confirmation.
An endpoint's menu attaches the terminal to the console, Enter ~ . brings
it back, arms the YMODEM sender with a file, or disconnects the endpoint's
local client. Input to the host console is paced by pings, so that it is
never far ahead of the BMC's UART: see ws-pipe.py, which connects a console
to a pipeline.

Armed, the YMODEM sender watches a host console for a receiver asking for
a file, U-Boot's loady or lrzsz's rb on the host, sends it the file, and
gives the console back to the terminal or the local client, which see
nothing of the transfer but its progress; Ctrl-C aborts one. The sender
stays armed for the next receiver, until disarmed.

The firmware update asks for the image, offering the last one, typed with
Tab completion or picked from a tree of the directory typed so far, and
runs fw-upload.py from the same directory on it, with the terminal; the
BMC reboot then installs it.

The admin password is -p, $WALLABMC_PASSWORD or prompted for. Requires the
websockets package, version 14 or later, and textual.
"""
import argparse
import asyncio
import base64
import fcntl
import getpass
import glob
import json
import os
import socket
import ssl
import sys
import termios
import time
import tty
import urllib.error
import urllib.request

import websockets
import websockets.exceptions
from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, DataTable, DirectoryTree, Footer, Header, Input, Static

if int(websockets.__version__.split(".")[0]) < 14:
    sys.exit(f"websockets {websockets.__version__} is too old, 14 or later is needed")

# The firmware's Redfish URLs are fixed
SYSTEM = "/redfish/v1/Systems/system"
MANAGER = "/redfish/v1/Managers/bmc"
CONSOLES = MANAGER + "/SerialInterfaces"  # the host consoles, each with its websocket path
NETWORK_PROTOCOL = MANAGER + "/NetworkProtocol"  # lists the JTAG chains, each with its websocket path
BMC_SHELL = "/console/bmc"
HOST_CONSOLE = "/console/host"  # the one console of a BMC that doesn't list them

# The websockets brought out to local TCP ports. Input to a host console is
# paced by pings, which it answers once the input before has gone out of the
# UART; the BMC shell doesn't answer pings; JTAG answers each request anyway,
# and a pong per write would only add a round trip.
LOCAL = "127.0.0.1"
BMC_SHELL_PORT = 5000
CONSOLE_PORT = 5001  # the first host console; the next ones follow, in Redfish's order
JTAG_PORT = 7777  # the first JTAG chain, likewise: the numbers of the BMC's own TCP ports

# The host menu is the ComputerSystem.Reset types; the BMC menu is the
# firmware update, which is fw-upload.py beside this script, and the reboot
POWER = {"On": "Host power on", "ForceOff": "Host power off", "PowerCycle": "Host power cycle",
         "ForceRestart": "Host reset"}
BMC_ACTIONS = {"fw_update": "BMC firmware update", "bmc_reboot": "BMC reboot"}
FW_UPLOAD = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fw-upload.py")

# Each frame is one TLS record, which the BMC can't receive beyond 4 KiB
CHUNK = 2048
PROBE_TIMEOUT = 2  # seconds for the first pong before concluding they don't come
PONG_TIMEOUT = 10  # seconds for a later pong before giving up on pacing
REDFISH_TIMEOUT = 20  # seconds, a TLS handshake with the BMC takes several
POLL = 5  # seconds between status polls

# YMODEM, to a receiver on the host such as U-Boot's loady or lrzsz's rb
SOH, STX, EOT, ACK, NAK, CAN = 1, 2, 4, 6, 0x15, 0x18
ASKS = (ord("C"), NAK, ord("G"))  # how a receiver asks for a file: with CRC blocks, checksum ones or streaming
YMODEM_ASKS = 3  # how many times a receiver asks, over at least YMODEM_ASKING seconds, before it is served
YMODEM_ASKING = 2
YMODEM_TIMEOUT = 10  # seconds for the receiver to answer a block before it is sent again
YMODEM_RETRIES = 10


def crc16_table():
    table = []
    for i in range(256):
        crc = i << 8
        for _ in range(8):
            crc = (crc << 1) ^ 0x1021 if crc & 0x8000 else crc << 1
        table.append(crc & 0xFFFF)
    return table


CRC16 = crc16_table()


def crc16(data):
    """CRC-16/XMODEM"""
    crc = 0
    for b in data:
        crc = ((crc << 8) & 0xFFFF) ^ CRC16[(crc >> 8) ^ b]
    return crc


def kib(n):
    return f"{n / 1024:.1f} KiB"


class Ymodem:
    """The sender of a file to a YMODEM receiver on the host, U-Boot's loady or lrzsz's rb.

    armed() is the file to send, or None. A receiver asks for a file with
    C, for blocks with a CRC, NAK, for a checksum, or G, for streaming
    without an answer per block, every second or so until a sender starts:
    ask() sees the asking in the host's output, and send() then does the
    transfer on the websocket, which carries nothing else meanwhile; the
    receiver's own progress report on the console is noise to it. Ctrl-C
    from the terminal or the local client aborts.
    """

    def __init__(self, armed):
        self.armed = armed
        self.active = False
        self.aborted = False
        self.pending = bytearray()  # the host's bytes received and not yet looked at
        self.asks = 0  # how many times the receiver has asked, with nothing else said
        self.asking = None  # with which byte
        self.since = 0  # when it first asked

    def ask(self, chunk):
        """The receiver's asking byte, once it has asked YMODEM_ASKS times over YMODEM_ASKING seconds, else None.

        A chunk of the host's output that is nothing but the asking byte
        counts, the first one also when the asking ends a line of
        something else, the receiver's banner; anything else said starts
        the count over. A line of ordinary output that ends in a C, say,
        doesn't start a transfer alone.
        """
        line = chunk.rsplit(b"\n", 1)[-1].rsplit(b"\r", 1)[-1]
        asking = line[-1] if line and line[-1] in ASKS and line.count(line[-1]) == len(line) else None
        if self.active or asking is None or not self.armed() or asking != self.asking or len(line) != len(chunk):
            self.asks = 0
        if asking is None:
            return None
        if not self.asks:
            self.asking = asking
            self.since = time.monotonic()
        self.asks += len(line)
        if self.asks >= YMODEM_ASKS and time.monotonic() - self.since >= YMODEM_ASKING:
            self.asks = 0
            return asking
        return None

    def abort(self):
        self.aborted = True

    @staticmethod
    def block(seq, data, crc):
        head = bytes([STX if len(data) == 1024 else SOH, seq & 0xFF, 0xFF - (seq & 0xFF)])
        tail = crc16(data).to_bytes(2, "big") if crc else bytes([sum(data) & 0xFF])
        return head + data + tail

    async def answer(self, ws):
        """The receiver's next byte, None when none comes in time."""
        while not self.pending:
            try:
                message = await asyncio.wait_for(ws.recv(), YMODEM_TIMEOUT)
            except asyncio.TimeoutError:
                return None
            self.pending += message.encode("utf-8") if isinstance(message, str) else message
        return self.pending.pop(0)

    async def asked(self, ws):
        """The receiver's next asking byte, None when it doesn't come."""
        while (b := await self.answer(ws)) is not None:
            if b in ASKS:
                return b
        return None

    async def exchange(self, ws, block, wait=True, first=False):
        """Send a block until the receiver ACKs it. None, or why it failed.

        The receiver NAKs a damaged block, or asks again, for it to be
        sent again. Not for the first block: a receiver asks over and over
        until it has that, and an asking that crossed the block isn't a
        request for it again.
        """
        for _ in range(YMODEM_RETRIES):
            if self.aborted:
                await ws.send(bytes([CAN] * 8 + [8] * 8))  # as lrzsz does: the backspaces tidy a terminal
                return "aborted"
            await ws.send(block)
            if not wait:
                return None
            while (b := await self.answer(ws)) is not None:
                if b == ACK:
                    return None
                if b == CAN:
                    return "the receiver cancelled"
                if b in (NAK, *ASKS) and not first:
                    break  # sent again
        return "no answer from the receiver"

    async def send(self, ws, mode, report):
        """Send the armed file to the receiver asking with mode. Returns the outcome, a line; report() gets the progress."""
        path = self.armed()
        name = os.path.basename(path)
        try:
            with open(path, "rb") as f:
                data = f.read()
            stat = os.stat(path)
        except OSError as e:
            return str(e)
        self.active = True
        self.aborted = False
        self.pending.clear()
        start = time.monotonic()
        try:
            # The receiver ACKs the file's header block, then asks again for its data
            info = f"{name}\0{len(data)} {int(stat.st_mtime):o} {stat.st_mode & 0o777:o}".encode()
            info = info.ljust(128 if len(info) <= 128 else 1024, b"\0")
            failed = await self.exchange(ws, self.block(0, info, mode != NAK), first=True)
            if failed:
                return f"{name}: {failed}"
            mode = await self.asked(ws)
            if mode is None:
                return f"{name}: the receiver didn't ask for the data"
            crc = mode != NAK
            streaming = mode == ord("G")
            seq = 1
            sent = 0
            reported = 0
            while sent < len(data):
                size = 128 if len(data) - sent <= 128 else 1024
                block = data[sent:sent + size].ljust(size, b"\x1a")
                failed = await self.exchange(ws, self.block(seq, block, crc), wait=not streaming)
                if failed:
                    return f"{name}: {failed} after {kib(sent)}"
                sent += len(block)
                seq += 1
                if time.monotonic() - reported > 0.5:
                    reported = time.monotonic()
                    report(f"{name}: {kib(min(sent, len(data)))} of {kib(len(data))}")
            # EOT, which the receiver may NAK once, then its asking for the next
            # file, which the empty header ends: lrzsz doesn't answer that
            failed = await self.exchange(ws, bytes([EOT]))
            if failed:
                return f"{name}: {failed} after the last block"
            if await self.asked(ws) is not None:
                await ws.send(self.block(0, bytes(128), crc))
            return f"sent {name}, {len(data)} bytes in {time.monotonic() - start:.0f} s"
        finally:
            self.active = False


def nodelay(sock):
    """Small writes answered one at a time must not wait for delayed ACKs."""
    if sock is not None and sock.family != socket.AF_UNIX:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)


def socket_owner(local, peer):
    """The name and pid of the process behind the TCP peer of a local socket, "name (pid n)".

    Linux only, and only for the user's own processes: the socket's inode
    comes from /proc/net/tcp, the process from a link to it in /proc/*/fd.
    None when it can't be found.
    """
    def hex_addr(addr):
        host, port = addr
        return "%s:%04X" % (socket.inet_aton(host)[::-1].hex().upper(), port)

    try:
        with open("/proc/net/tcp") as f:
            rows = [line.split() for line in f.readlines()[1:]]
        inode = next(row[9] for row in rows if row[1] == hex_addr(peer) and row[2] == hex_addr(local))
        target = f"socket:[{inode}]"
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                fds = os.listdir(f"/proc/{pid}/fd")
                if any(os.readlink(f"/proc/{pid}/fd/{fd}") == target for fd in fds):
                    with open(f"/proc/{pid}/comm") as f:
                        return f"{f.read().strip()} (pid {pid})"
            except OSError:
                continue  # another user's process, or one that has gone
    except (OSError, StopIteration, ValueError):
        pass
    return None


class BMC:
    """A BMC's address and credentials, and the Redfish and websocket connections to it."""

    def __init__(self, host, password, insecure):
        self.host = host
        self.password = password
        self.insecure = insecure
        self.ssl = ssl.create_default_context()
        if insecure:
            self.ssl.check_hostname = False
            self.ssl.verify_mode = ssl.CERT_NONE
        auth = base64.b64encode(f"admin:{password}".encode()).decode()
        self.headers = {"Authorization": f"Basic {auth}"}

    def _request(self, method, path, body):
        data = None
        headers = dict(self.headers)
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(f"https://{self.host}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=REDFISH_TIMEOUT, context=self.ssl) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    async def request(self, method, path, body=None):
        """A Redfish request. Returns (status, decoded JSON or None)."""
        status, raw = await asyncio.to_thread(self._request, method, path, body)
        try:
            return status, json.loads(raw) if raw.strip() else None
        except ValueError:
            return status, raw.decode(errors="replace")

    async def get(self, path):
        status, data = await self.request("GET", path)
        if status != 200:
            raise RuntimeError(f"GET {path}: HTTP {status}")
        return data

    async def post(self, path, body):
        status, data = await self.request("POST", path, body)
        if status // 100 != 2:
            detail = ""
            if isinstance(data, dict) and "error" in data:
                detail = f": {data['error'].get('message', data['error'])}"
            raise RuntimeError(f"POST {path}: HTTP {status}{detail}")
        return data

    def websocket(self, path):
        """The websocket connection to path, as an async context manager."""
        return websockets.connect(
            f"wss://{self.host}{path}",
            ssl=self.ssl,
            ping_interval=None,
            close_timeout=2,  # the BMC may not answer the close handshake
        )

    async def auth(self, ws):
        await ws.send(f"Auth:admin_{self.password}")
        nodelay(ws.transport.get_extra_info("socket"))


# Console and JTAG bridging, as ws-pipe.py does it

async def pong(ws, timeout):
    """Send a ping and wait for its pong. False if it doesn't come in time."""
    try:
        waiter = await ws.ping()
        await asyncio.wait_for(asyncio.shield(waiter), timeout)
        return True
    except asyncio.TimeoutError:
        return False


async def pump_in(ws, reader, escape, probe, sender=None):
    """Send what is read from reader to the websocket, at most CHUNK bytes a frame.

    With escape, Enter ~ . ends the session like ssh. The ~ is held back
    until the next byte shows whether it was an escape.

    probe is the task finding out whether to pace input by pings: each
    frame is then followed by a ping and the next waits for the pong.

    While the sender has the websocket, input only aborts, with Ctrl-C.
    """
    esc = 0  # 0: normal, 1: after Enter, 2: after Enter ~ (the ~ is held)
    pace = None  # not known until the probe is done
    try:
        while True:
            data = await reader.read(CHUNK)
            if not data:
                return "eof"
            if sender and sender.active:
                if 3 in data:
                    sender.abort()
                continue

            out = bytearray()
            if escape:
                for b in data:
                    if esc == 2:
                        if b == ord("."):
                            return "escape"
                        out.append(ord("~"))  # not an escape after all
                        esc = 0
                        if b == ord("~"):
                            continue  # Enter ~ ~ sends one ~
                    if b in (10, 13):
                        esc = 1
                    elif esc == 1 and b == ord("~"):
                        esc = 2
                        continue
                    else:
                        esc = 0
                    out.append(b)
            else:
                out = data

            if out:  # an empty frame reads as a closed connection on the BMC
                if pace is None:
                    pace = await probe
                await ws.send(bytes(out))
                if pace and not await pong(ws, PONG_TIMEOUT):
                    pace = False  # the BMC has stopped answering pings
    except (asyncio.CancelledError, websockets.exceptions.ConnectionClosed):
        return "closed"


async def pump_out(ws, write, sender=None, report=None):
    """Write what the websocket receives with write(bytes), and serve the YMODEM receiver seen in it.

    The sender's progress and outcome go to report(line, done).
    """
    try:
        async for message in ws:
            if isinstance(message, str):
                message = message.encode("utf-8")
            await write(message)
            if sender and (mode := sender.ask(message)):
                report(await sender.send(ws, mode, report), True)
                if sender.pending:  # what the host said right after the transfer
                    await write(bytes(sender.pending))
                    sender.pending.clear()
    except (asyncio.CancelledError, websockets.exceptions.ConnectionClosed, ConnectionError):
        pass
    return "closed"


async def bridge(ws, reader, write, pace, escape=False, armed=None, report=None):
    """Run a session until either side finishes. Returns how the input side ended.

    armed() is the file for a YMODEM receiver on the far side, when one is
    armed, whose transfer report(line, done) hears about.
    """
    if pace:
        probe = asyncio.create_task(pong(ws, PROBE_TIMEOUT))
    else:
        probe = asyncio.create_task(asyncio.sleep(0, result=False))
    sender = Ymodem(armed) if armed else None
    reading = asyncio.create_task(pump_in(ws, reader, escape, probe, sender))
    writing = asyncio.create_task(pump_out(ws, write, sender, report))
    await asyncio.wait({reading, writing}, return_when=asyncio.FIRST_COMPLETED)
    for task in (reading, writing, probe):
        task.cancel()
    await asyncio.gather(reading, writing, probe, return_exceptions=True)
    return reading.result() if reading.done() and not reading.cancelled() else "closed"


def closed_by_bmc(ws):
    """A close code the BMC gives for a bad password, or a console taken by another client."""
    return ws.close_code not in (None, 1000)


async def stdout_write(data):
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()


def raw_tty(fd):
    """Raw input, but keep output processing so a bare LF still starts a new line."""
    old = termios.tcgetattr(fd)
    tty.setraw(fd)
    attrs = termios.tcgetattr(fd)
    attrs[1] |= termios.OPOST
    termios.tcsetattr(fd, termios.TCSANOW, attrs)
    return old


async def attach(bmc, path, pace, armed=None):
    """The terminal on a console websocket, until Enter ~ . or the BMC closes it."""
    def report(line, done=False):
        sys.stdout.write("\r\x1b[KYMODEM: " + line + ("\r\n" if done else ""))
        sys.stdout.flush()

    old_tty = raw_tty(sys.stdin.fileno())
    # A reader on a copy of stdin, so that closing it leaves stdin open.
    # asyncio makes the copy non-blocking, which the terminal's stdin and
    # stdout share with it: the TUI's output must not get EAGAIN afterwards
    flags = fcntl.fcntl(sys.stdin.fileno(), fcntl.F_GETFL)
    reader = asyncio.StreamReader()
    protocol = asyncio.StreamReaderProtocol(reader)
    pipe = os.fdopen(os.dup(sys.stdin.fileno()), "rb", buffering=0)
    transport, _ = await asyncio.get_running_loop().connect_read_pipe(lambda: protocol, pipe)
    try:
        async with bmc.websocket(path) as ws:
            await bmc.auth(ws)
            await bridge(ws, reader, stdout_write, pace, escape=True, armed=armed, report=report)
            if closed_by_bmc(ws):
                return f"closed by the BMC (code {ws.close_code})"
            return None
    finally:
        transport.close()
        fcntl.fcntl(sys.stdin.fileno(), fcntl.F_SETFL, flags)
        termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, old_tty)
        print("\r")


# The UI

class Confirm(ModalScreen[bool]):
    """Yes or no to a question. y, n and Escape work too."""

    DEFAULT_CSS = """
    Confirm { align: center middle; }
    Confirm > Vertical { width: auto; height: auto; padding: 1 2; border: thick $primary; background: $surface; }
    Confirm Static { margin-bottom: 1; }
    Confirm Horizontal { width: auto; height: auto; }
    Confirm Button { margin-right: 2; }
    """
    BINDINGS = [Binding("y", "answer(True)", "Yes"), Binding("n", "answer(False)", "No"),
                Binding("escape", "answer(False)", "No", show=False)]

    def __init__(self, question):
        super().__init__()
        self.question = question

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static(self.question)
            with Horizontal():
                yield Button("Yes", id="yes", variant="error")
                yield Button("No", id="no")

    def on_mount(self):
        self.query_one("#no").focus()

    def on_button_pressed(self, event):
        self.dismiss(event.button.id == "yes")

    def action_answer(self, answer):
        self.dismiss(answer)


class PathInput(Input):
    """A path, which Tab completes like a shell. Down moves to the directory tree below."""

    BINDINGS = [Binding("tab", "complete", "Complete", show=False), Binding("down", "tree", "Tree", show=False)]

    def action_complete(self):
        matches = glob.glob(glob.escape(os.path.expanduser(self.value)) + "*")
        if matches:
            matches = [m + os.sep if os.path.isdir(m) else m for m in matches]
            self.value = os.path.commonprefix(matches)
            self.cursor_position = len(self.value)

    def action_tree(self):
        self.screen.query_one(DirectoryTree).focus()


class ImageTree(DirectoryTree):
    """Directories and the files with one of the suffixes, all files with none, without the hidden ones."""

    def __init__(self, path, suffixes):
        super().__init__(path)
        self.suffixes = suffixes

    def filter_paths(self, paths):
        return [p for p in paths if not p.name.startswith(".")
                and (p.is_dir() or not self.suffixes or p.suffix in self.suffixes)]


class PickFile(ModalScreen[str]):
    """A file: typed, with Tab completion, or picked from a tree of the typed directory. Escape gives None.

    The tree shows the files with one of the suffixes, or all of them.
    """

    DEFAULT_CSS = """
    PickFile { align: center middle; }
    PickFile > Vertical { width: 80%; height: auto; padding: 1 2; border: thick $primary; background: $surface; }
    PickFile Static { margin-bottom: 1; }
    PickFile ImageTree { height: 12; margin-top: 1; }
    """
    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, question, value, suffixes=None):
        super().__init__()
        self.question = question
        self.value = value
        self.suffixes = suffixes

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static(self.question)
            yield PathInput(value=self.value)
            yield ImageTree(self.directory(self.value), self.suffixes)

    def directory(self, value):
        """The tree's root, the directory of the path typed so far, if there is one, else the current directory."""
        directory = os.path.dirname(os.path.expanduser(value))
        return directory if os.path.isdir(directory) else os.getcwd()

    def on_mount(self):
        self.query_one(PathInput).focus()

    def on_input_changed(self, event):
        tree = self.query_one(ImageTree)
        directory = self.directory(event.value)
        if os.path.realpath(directory) != os.path.realpath(tree.path):
            tree.path = directory

    def on_input_submitted(self, event):
        self.dismiss(event.value)

    def on_directory_tree_file_selected(self, event):
        self.dismiss(str(event.path))

    def action_cancel(self):
        self.dismiss(None)


class Choose(ModalScreen[str]):
    """One of the options, (key, label) each: Enter gives the key, Escape None."""

    DEFAULT_CSS = """
    Choose { align: center middle; }
    Choose > Vertical { width: auto; height: auto; padding: 1 2; border: thick $primary; background: $surface; }
    Choose Static { margin-bottom: 1; }
    Choose DataTable { width: auto; height: auto; }
    """
    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, question, options):
        super().__init__()
        self.question = question
        self.options = options

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static(self.question)
            yield DataTable(cursor_type="row", show_header=False)

    def on_mount(self):
        table = self.query_one(DataTable)
        table.add_column("Option")
        for key, label in self.options:
            table.add_row(label, key=key)
        table.focus()

    def on_data_table_row_selected(self, event):
        event.stop()
        self.dismiss(event.row_key.value)

    def action_cancel(self):
        self.dismiss(None)


class Menu(DataTable):
    """A list to select from, which Up and Down leave at either end for the next or previous one."""

    def __init__(self, **kw):
        super().__init__(cursor_type="row", **kw)

    def action_cursor_down(self):
        if self.cursor_row < self.row_count - 1:
            super().action_cursor_down()
        else:
            self.app.action_focus_next()
            if isinstance(self.app.focused, Menu):
                self.app.focused.move_cursor(row=0)

    def action_cursor_up(self):
        if self.cursor_row > 0:
            super().action_cursor_up()
        else:
            self.app.action_focus_previous()
            if isinstance(self.app.focused, Menu):
                self.app.focused.move_cursor(row=self.app.focused.row_count - 1)


class Bmctl(App):
    CSS = """
    #status { padding: 0 1; height: auto; }
    Menu { height: auto; border: round $primary; border-title-align: left; }
    Menu:blur > .datatable--cursor { background: $surface; color: $foreground; text-style: none; }
    .control { height: auto; border: round $primary; border-title-align: left; }
    .control Static { padding: 0 1; height: auto; }
    .control Menu { border: none; }
    #hint { padding: 0 1; color: $text-muted; }
    """
    BINDINGS = [Binding("q", "quit", "Quit"), Binding("ctrl+q", "quit", "Quit", show=False)]
    ENABLE_COMMAND_PALETTE = False

    def __init__(self, bmc):
        super().__init__()
        self.bmc = bmc
        self.endpoints = {}  # name: (path, port, kind), kind "shell", "console" or "jtag", in menu order
        self.states = {}  # endpoint name: its State cell
        self.absent = {}  # endpoint name: why the BMC doesn't have it
        self.discovered = False  # the consoles and JTAG chains, once the BMC has listed them
        self.polling = False
        self.reachable = None  # not known until the first poll
        self.image = ""  # the firmware image path, kept for the next update
        self.locks = {}  # endpoint name: its lock, one client at a time
        self.clients = {}  # endpoint name: the local client that has it
        self.writers = {}  # endpoint name: that client's writer, closed to disconnect it
        self.ymodem = {}  # console name: the file its YMODEM sender is armed with
        self.sent = ""  # the file last armed, offered for the next

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static("Connecting...", id="status")
        yield Menu(id="endpoints")
        with Vertical(id="host", classes="control"):
            yield Static("", id="host_state")
            yield Menu(id="host_actions", show_header=False)
        with Vertical(id="bmc", classes="control"):
            yield Static("", id="bmc_state")
            yield Menu(id="bmc_actions", show_header=False)
        yield Static("Up and Down select, Enter opens the endpoint's menu or does the action", id="hint")
        yield Footer()

    def on_mount(self):
        self.title = f"WallaBMC {self.bmc.host}"
        endpoints = self.query_one("#endpoints")
        endpoints.border_title = "Endpoints"
        endpoints.add_columns("Endpoint", "Local socket")
        endpoints.add_column("State", key="state")
        endpoints.add_column("YMODEM", key="ymodem")
        self.add_endpoint("BMC shell", BMC_SHELL, BMC_SHELL_PORT, "shell")  # the rest once the BMC lists them
        self.query_one("#host").border_title = "Host control"
        self.query_one("#bmc").border_title = "BMC control"
        for menu, actions in (("#host_actions", POWER), ("#bmc_actions", BMC_ACTIONS)):
            menu = self.query_one(menu)
            menu.add_column("Action", key="action")
            for key, name in actions.items():
                menu.add_row(name, key=key)
        endpoints.focus()
        self.run_worker(self.poll())
        self.set_interval(POLL, lambda: self.run_worker(self.poll()))
        self.run_worker(self.probe(), name="probe")

    def add_endpoint(self, name, path, port, kind):
        """Serve the websocket at path on the local port, listed last."""
        self.endpoints[name] = (path, port, kind)
        self.locks[name] = asyncio.Lock()
        self.states[name] = ""
        self.query_one("#endpoints").add_row(name, f"{LOCAL}:{port}", "", "", key=name)
        self.run_worker(self.serve(name, path, port, kind == "console"), name=name)

    def set_state(self, name, state):
        self.states[name] = state
        self.query_one("#endpoints").update_cell(name, "state", state, update_width=True)

    def idle_state(self, name):
        return self.absent.get(name, "listening")

    def set_ymodem(self, name, text=None):
        """The YMODEM cell: text, or the armed file."""
        if text is None:
            text = f"armed: {os.path.basename(self.ymodem[name])}" if name in self.ymodem else ""
        self.query_one("#endpoints").update_cell(name, "ymodem", text, update_width=True)

    # Status

    async def poll(self):
        if self.polling:
            return
        self.polling = True
        try:
            system = await self.bmc.get(SYSTEM)
            manager = await self.bmc.get(MANAGER)
        except Exception as e:
            status = self.query_one("#status")
            status.update(Text.assemble(("BMC unreachable: ", "bold red"), str(e)))
            status.display = True
            self.sub_title = "unreachable"
            if self.reachable:
                self.notify("BMC unreachable", severity="warning")
            self.reachable = False
        else:
            if self.reachable is False:
                self.notify("BMC reachable again")
                self.run_worker(self.probe(), name="probe")  # it may have other endpoints now
            self.reachable = True
            if not self.discovered:
                await self.discover()
            self.query_one("#status").display = False
            power = system.get("PowerState") or "unknown"
            colour = {"On": "green", "Off": "red"}.get(power, "yellow")
            text = Text.assemble(("Host power: ", "bold"), (power, colour))
            host = " ".join(str(system[k]) for k in ("Manufacturer", "Model") if system.get(k))
            if host:
                text.append(f"    {host}")
            if system.get("SerialNumber"):
                text.append(f"    serial {system['SerialNumber']}")
            self.query_one("#host_state").update(text)
            self.query_one("#bmc_state").update(
                Text.assemble(("BMC firmware: ", "bold"), str(manager.get("FirmwareVersion") or "unknown")))
            self.sub_title = f"host {power}"
        finally:
            self.polling = False

    async def discover(self):
        """List the host consoles and the JTAG chains, each on the next local port of its kind."""
        status, collection = await self.bmc.request("GET", CONSOLES)
        if status == 404:
            consoles = [("Host console", HOST_CONSOLE)]  # a BMC that doesn't list them has the one
        elif status != 200 or not isinstance(collection, dict):
            return  # the next poll tries again
        else:
            consoles = []
            for member in collection.get("Members", []):
                status, console = await self.bmc.request("GET", member["@odata.id"])
                if status != 200 or not isinstance(console, dict):
                    return
                path = console.get("Oem", {}).get("WallaBMC", {}).get("WebSocketUri")
                if console.get("InterfaceEnabled") and isinstance(path, str):
                    consoles.append((f"{console.get('Name') or console.get('Id')} console", path))
        status, protocol = await self.bmc.request("GET", NETWORK_PROTOCOL)
        if status != 200 or not isinstance(protocol, dict):
            return
        chains = []
        for chain in protocol.get("Oem", {}).get("WallaBMC", {}).get("JTAG", []):
            path = chain.get("WebSocketUri")
            if chain.get("ProtocolEnabled") and isinstance(path, str):
                chains.append((f"JTAG {chain.get('Name')}", path))
        self.discovered = True
        for i, (name, path) in enumerate(consoles):
            self.add_endpoint(name, path, CONSOLE_PORT + i, "console")
        for i, (name, path) in enumerate(chains):
            self.add_endpoint(name, path, JTAG_PORT + i, "jtag")
        self.run_worker(self.probe(), name="probe")

    # The menus

    def on_data_table_row_selected(self, event):
        key = event.row_key.value
        if key in POWER:
            self.run_worker(self.do_power(key))
        elif key == "bmc_reboot":
            self.run_worker(self.do_bmc_reboot())
        elif key == "fw_update":
            self.run_worker(self.do_fw_update())
        elif key in self.endpoints:
            self.run_worker(self.do_endpoint(key))

    async def confirm(self, question):
        return await self.push_screen(Confirm(question), wait_for_dismiss=True)

    async def do_power(self, reset_type):
        if not await self.confirm(f"{POWER[reset_type]}?"):
            return
        try:
            await self.bmc.post(SYSTEM + "/Actions/ComputerSystem.Reset", {"ResetType": reset_type})
        except Exception as e:
            if "HTTP 503" in str(e):
                self.notify("Another power operation is in progress, try again shortly", severity="warning")
            else:
                self.notify(str(e), severity="error")
            return
        self.notify(f"{POWER[reset_type]}: sent")
        self.set_timer(1, lambda: self.run_worker(self.poll()))

    async def do_bmc_reboot(self):
        if not await self.confirm("Reboot the BMC?"):
            return
        # The BMC reboots without answering, or answers 500 first
        try:
            await self.bmc.post(MANAGER + "/Actions/Manager.Reset", {"ResetType": "ForceRestart"})
        except RuntimeError as e:
            if "HTTP 500" not in str(e):
                self.notify(str(e), severity="error")
                return
        except (urllib.error.URLError, ConnectionError, OSError):
            pass
        self.notify("BMC rebooting")

    async def do_fw_update(self):
        if not sys.stdin.isatty():
            self.notify("The firmware update needs a terminal", severity="warning")
            return
        # The last image is offered, so Enter uploads the next build of it
        path = await self.push_screen(
            PickFile("Firmware image to upload, the build's zephyr.signed.bin: type it, Tab completes, "
                     "or Down to the tree. Enter uploads, Escape cancels.", self.image, (".bin",)),
            wait_for_dismiss=True)
        if path is None:
            return
        path = os.path.expanduser(path.strip())
        if not os.path.isfile(path):
            self.notify(f"{path or 'no image'}: no such file", severity="error")
            return
        self.image = path
        command = [sys.executable, FW_UPLOAD, f"https://{self.bmc.host}", path, "-p", self.bmc.password]
        if self.bmc.insecure:
            command.append("-k")
        with self.suspend():
            print(f"Firmware update of {self.bmc.host}", flush=True)
            process = await asyncio.create_subprocess_exec(*command)
            status = await process.wait()
        if status:
            self.notify(f"Firmware update failed, fw-upload.py exited with status {status}", severity="error")
        else:
            self.notify("Firmware uploaded, the BMC reboot installs it")

    async def do_endpoint(self, name):
        """The endpoint's menu: attach the terminal, arm or disarm the YMODEM sender, disconnect the client."""
        path, port, kind = self.endpoints[name]
        options = []
        if kind != "jtag":
            options.append(("attach", "Attach the terminal, Enter ~ . brings it back"))
        if kind == "console":
            if name in self.ymodem:
                options.append(("arm", "Arm the YMODEM sender with another file"))
                options.append(("disarm", f"Disarm the YMODEM sender, {os.path.basename(self.ymodem[name])}"))
            else:
                options.append(("arm", "Arm the YMODEM sender with a file"))
        if name in self.clients:
            options.append(("disconnect", f"Disconnect the client, {self.clients[name]}"))
        if kind == "jtag":
            what = f"{name} is for OpenOCD's remote_bitbang, on {LOCAL}:{port}"
        else:
            what = f"{name}, {path} on {LOCAL}:{port}"
        if not options:
            self.notify(what)
            return
        choice = await self.push_screen(Choose(what, options), wait_for_dismiss=True)
        if choice == "attach":
            await self.do_attach(name)
        elif choice == "arm":
            await self.do_arm(name)
        elif choice == "disarm":
            del self.ymodem[name]
            self.set_ymodem(name)
        elif choice == "disconnect" and name in self.writers:
            self.writers[name].close()  # the session ends as on the client's EOF

    async def do_arm(self, name):
        path = await self.push_screen(
            PickFile(f"File for the YMODEM receiver on the {name}, U-Boot's loady or rb: type it, Tab completes, "
                     "or Down to the tree. Enter arms, Escape cancels.", self.ymodem.get(name) or self.sent),
            wait_for_dismiss=True)
        if path is None:
            return
        path = os.path.expanduser(path.strip())
        if not os.path.isfile(path):
            self.notify(f"{path or 'no file'}: no such file", severity="error")
            return
        self.ymodem[name] = self.sent = path
        self.set_ymodem(name)

    async def do_attach(self, name):
        path, port, kind = self.endpoints[name]
        if not sys.stdin.isatty():
            self.notify(f"The {name} needs a terminal", severity="warning")
            return
        pace = kind == "console"
        armed = None
        if pace:  # a host console, which keeps a history for a person to see, and may run a YMODEM receiver
            path += "?history=1"
            armed = lambda: self.ymodem.get(name)
        if name in self.clients:
            # The BMC gives a console to its latest client
            if not await self.confirm(f"{name} has a client, {self.clients[name]}, which would lose it. Attach anyway?"):
                return
            closed = await self.do_attach_session(name, path, pace, armed)
        else:
            async with self.locks[name]:  # a local client arriving meanwhile waits
                self.set_state(name, "attached")
                closed = await self.do_attach_session(name, path, pace, armed)
                self.set_state(name, self.idle_state(name))
        if closed:
            self.notify(f"{name} {closed}", severity="warning")

    async def do_attach_session(self, name, path, pace, armed):
        with self.suspend():
            print(f"{name} of {self.bmc.host}, Enter ~ . to come back", flush=True)
            try:
                return await attach(self.bmc, path, pace, armed)
            except Exception as e:
                return str(e)

    # Local sockets

    async def probe(self):
        """See which of the endpoints this BMC has."""
        for name, (path, port, kind) in list(self.endpoints.items()):
            try:
                async with self.bmc.websocket(path) as ws:
                    await self.bmc.auth(ws)
            except websockets.exceptions.InvalidStatus as e:
                self.absent[name] = f"not on BMC (HTTP {e.response.status_code})"
                self.set_state(name, self.absent[name])
            except Exception:
                pass  # the status line says the BMC is unreachable

    async def serve(self, name, path, port, pace):
        """Connect each local client of the port to a websocket on path, one at a time."""

        async def client(reader, writer):
            peer = writer.get_extra_info("peername")[:2]
            who = await asyncio.to_thread(socket_owner, writer.get_extra_info("sockname")[:2], peer)
            peer = who or "%s:%d" % peer
            nodelay(writer.get_extra_info("socket"))
            async with self.locks[name]:  # a second client waits for the first to finish
                self.clients[name] = peer
                self.writers[name] = writer
                self.set_state(name, f"client {peer}")
                try:
                    async with self.bmc.websocket(path) as ws:
                        await self.bmc.auth(ws)

                        async def write(data):
                            writer.write(data)
                            await writer.drain()

                        def report(line, done=False):
                            if done:
                                self.notify(f"YMODEM: {line}")
                                self.set_ymodem(name)
                            else:
                                self.set_ymodem(name, line)

                        armed = (lambda: self.ymodem.get(name)) if pace else None
                        how = await bridge(ws, reader, write, pace, armed=armed, report=report)
                        if how != "eof" and closed_by_bmc(ws):
                            self.notify(f"{name}: closed by the BMC (code {ws.close_code})", severity="warning")
                except Exception as e:
                    self.notify(f"{name}: {e}", severity="error")
                finally:
                    writer.close()
                    try:
                        await writer.wait_closed()
                    except (ConnectionError, OSError):
                        pass
                    del self.clients[name]
                    del self.writers[name]
                    self.set_state(name, self.idle_state(name))

        try:
            server = await asyncio.start_server(client, LOCAL, port)
        except OSError as e:
            self.set_state(name, f"not listening: {e.strerror}")
            return
        self.set_state(name, self.idle_state(name))
        async with server:
            await server.serve_forever()


def main():
    parser = argparse.ArgumentParser(description="A terminal UI for a WallaBMC and its host")
    parser.add_argument("bmc", nargs="?", default=os.environ.get("WALLABMC", "wallabmc"),
                        help="BMC address (default $WALLABMC or wallabmc)")
    parser.add_argument("-p", "--password", default=os.environ.get("WALLABMC_PASSWORD"),
                        help="BMC admin password (default $WALLABMC_PASSWORD, else prompted for)")
    parser.add_argument("-k", "--insecure", action="store_true",
                        help="do not verify the TLS certificate")
    args = parser.parse_args()

    if args.password is None:
        args.password = getpass.getpass("BMC password: ")

    Bmctl(BMC(args.bmc, args.password, args.insecure)).run()


if __name__ == "__main__":
    main()
