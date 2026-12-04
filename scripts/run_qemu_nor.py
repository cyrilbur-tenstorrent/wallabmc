#!/usr/bin/env python3
# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
#
# Test the boot flash writer of the firmware itself, on QEMU: what the
# /nor endpoints answer, what a write leaves in the flash when its image
# comes in one request or in pieces, is cut short, aborted or turned
# down, the shell's nor commands, and scripts/nor-write.py.
# It also runs scripts/bringup/test-nor.py, the validation of a board,
# against the firmware, on this image's flash of four sectors: that
# test needs pyserial, and is left out without it.
#
# The script does not take the BMC's word for what the flash holds. The
# flash of this image is an array in its RAM: the script finds the array
# in the ELF file, has QEMU save those bytes, and compares them with a
# model of the flash that it keeps itself. The counts of sectors written
# and unchanged are the BMC's word all the same: the bytes cannot show a
# sector that was written again with what it held.
#
# It wants a qemu_cortex_m3 image with the Redfish server, which the
# image that CI tests does not have: boards/qemu_cortex_m3.md has the
# build line, and docs/nor.md, "Testing the writer", the other tests.
# It needs qemu-system-arm with user networking, and curl for the checks
# of HTTP/2 as curl speaks it.

import argparse
import base64
import http.client
import importlib.util
import json
import os
import re
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import tty
import zlib

CLIENT = os.path.join(os.path.dirname(__file__), "nor-write.py")
# nor-write.py with a pause before one of the requests that bring the
# image: before the first, for an upload that is turned down although the
# tool's look found the BMC ready, or before a later piece. The tool is
# loaded as a module, and the send() of its Flash is made to connect to a
# port of this script first and to wait there until this script has done
# what the check wants done meanwhile. The arguments: the tool's path,
# the port, the number of the request, then the tool's own.
GATED = """
import importlib.util, os, socket, sys
sys.path.insert(0, os.path.dirname(sys.argv[1]))
spec = importlib.util.spec_from_file_location("tool", sys.argv[1])
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)
send = tool.Flash.send
port, number = int(sys.argv[2]), int(sys.argv[3])
def gated(bmc, sock, method, *args, **kwargs):
    if method == "POST" and bmc.posts == number - 1:
        with socket.create_connection(("127.0.0.1", port)) as s:
            s.recv(1)
    return send(bmc, sock, method, *args, **kwargs)
tool.Flash.send = gated
del sys.argv[1:4]
try:
    tool.main()
except tool.NETERR as e:
    tool.fail(str(e))
"""
TEST = os.path.join(os.path.dirname(__file__), "bringup", "test-nor.py")
AUTH = "Basic " + base64.b64encode(b"admin:testpw").decode()
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
KEYS = ["flash", "state", "stalled", "host_off", "size", "done",
        "flash_size", "result", "error", "crc32", "offset", "flash_id",
        "sectors_written", "sectors_unchanged"]
BAD_QUERIES = ("?", "?offset=", "?offset=0x", "?offset=010", "?offset=0X10",
               "?offset=-1", "?offset=+1", "?offset=16&x=1", "?size=16")
RESET = "/redfish/v1/Systems/system/Actions/ComputerSystem.Reset"
# The bytes of the simulated flash of boards/qemu_cortex_m3.overlay are
# this array of Zephyr's flash simulator, in the image's RAM
FLASH_SYMBOL = "mock_flash_0"
# CONFIG_APP_NOR_SECTOR_SIZE of boards/qemu_cortex_m3.conf. The BMC
# reports the size of the flash and not that of a sector: the count of
# sectors in the answer to a write of the whole flash is checked with it.
SECTOR = 1024
# What an upload that stops in the middle has sent: a sector and a half
PART = SECTOR + SECTOR // 2
# The mux lines of qemu_cortex_m3.overlay, in the data register of their
# GPIO port: 0x6 while a job has the flash, 0x0 while the host has it
MUX_LINES = "devmem 0x400053fc"

# Seconds
BOOT_S = 60         # QEMU until the BMC has an address and a prompt
WAIT_S = 20         # an answer, a prompt, or a job where a check wants it
SILENT_S = 35       # the web server until it drops a silent sender
STALL_S = 60        # a write in pieces until it gives up waiting for one
TOOL_S = 60         # one run of a tool that the script starts
QUIET_S = 3         # a sender that is turned down until the BMC closes on it
HOLD_S = 8          # a hold: long enough to look at the mux lines
LINGER_S = 1.6      # the BMC keeps a connection that it closed for 1.5 s
POLL_S = 0.1        # between two looks, in every wait

# HTTP/2 frame types and flags, and the one byte that HPACK has for some
# values of :status
H2_DATA, H2_HEADERS, H2_RST_STREAM, H2_SETTINGS = 0, 1, 3, 4
H2_END_STREAM, H2_ACK, H2_END_HEADERS = 1, 1, 4
H2_STATUS = {0x88: 200, 0x89: 204, 0x8c: 400, 0x8d: 404, 0x8e: 500}


def elf_symbol(path, name):
    """The address and the size of a symbol, from the .symtab of an ELF32
    file with little-endian fields, as the image for a Cortex-M is"""
    with open(path, "rb") as f:
        elf = f.read()
    if elf[:6] != b"\x7fELF\x01\x01":
        sys.exit("%s: not a little-endian ELF32 file" % path)
    shoff, = struct.unpack_from("<I", elf, 32)
    shentsize, shnum = struct.unpack_from("<HH", elf, 46)
    sections = [struct.unpack_from("<10I", elf, shoff + i * shentsize)
                for i in range(shnum)]
    for _, kind, _, _, offset, size, link, _, _, entsize in sections:
        if kind != 2:   # SHT_SYMTAB
            continue
        strings = sections[link][4]     # sh_offset of its string table
        for at in range(offset, offset + size, entsize):
            st_name, st_value, st_size = struct.unpack_from("<3I", elf, at)
            start = strings + st_name
            if elf[start:elf.index(b"\0", start)] == name.encode():
                return st_value, st_size
    sys.exit("%s: no symbol %s: has this image the simulated flash?"
             % (path, name))


class Bmc:
    """The image under QEMU: its console, its HTTP port and its flash as
    QEMU sees it. Also what the checks share: a model of the flash, and
    the tally."""

    def __init__(self, elf):
        self.flash_at, self.flash_size = elf_symbol(elf, FLASH_SYMBOL)
        self.model = None       # what the flash should hold, a bytearray
        self.checks = self.failed = 0
        self.closed = []        # when the BMC closed a connection
        self.raw = ""           # what the console printed: read_console()
        self.tmp = tempfile.TemporaryDirectory(prefix="qemu-nor-")
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        # QEMU connects its monitor to this socket when it starts
        self.listener = socket.socket(socket.AF_UNIX)
        self.listener.bind(os.path.join(self.tmp.name, "qmp"))
        self.listener.listen(1)
        self.p = subprocess.Popen(
            ["qemu-system-arm", "-M", "lm3s6965evb", "-nographic",
             "-kernel", elf, "-net", "nic,model=stellaris", "-net",
             "user,hostfwd=tcp:127.0.0.1:%d-:80" % self.port,
             "-qmp", "unix:" + self.listener.getsockname()],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT)

    def boot(self):
        """Wait for QEMU's monitor, the BMC's address and its prompt"""
        threading.Thread(target=self.read_console, daemon=True).start()
        self.listener.settimeout(POLL_S)
        end = time.monotonic() + BOOT_S
        while True:
            try:
                conn = self.listener.accept()[0]
                break
            except socket.timeout:
                if self.p.poll() is not None or time.monotonic() > end:
                    raise RuntimeError("QEMU did not start, and said: %r"
                                       % self.said()[-300:]) from None
        conn.settimeout(WAIT_S)
        self.qmp = conn.makefile("rw")
        self.monitor("qmp_capabilities")
        self.wait(r"Address: ", timeout=BOOT_S)
        self.cmd("")

    def stop(self):
        self.p.kill()
        self.p.wait()
        self.tmp.cleanup()

    def read_console(self):
        while True:
            data = os.read(self.p.stdout.fileno(), 4096)
            if not data:
                return
            self.raw += data.decode(errors="replace")

    def serial(self):
        """A pseudo-terminal that is the BMC's console as well, for a tool
        that types on a serial port: its name. What the BMC prints from
        now on goes there too, and what is typed there goes to the BMC."""
        master, slave = os.openpty()    # the slave end stays open
        tty.setraw(slave)

        def relay(at=len(self.raw)):
            while True:
                if select.select([master], [], [], POLL_S)[0]:
                    self.p.stdin.write(os.read(master, 256))
                    self.p.stdin.flush()
                new = self.raw[at:]
                at += len(new)
                os.write(master, new.encode())

        threading.Thread(target=relay, daemon=True).start()
        return os.ttyname(slave)

    def said(self, mark=0):
        """What the console printed from raw[mark] on, without colours"""
        return ANSI.sub("", self.raw[mark:]).replace("\r", "")

    def wait(self, pattern, mark=0, timeout=WAIT_S):
        """Wait for the console to print what matches: the match"""
        end = time.monotonic() + timeout
        while True:
            found = re.search(pattern, self.said(mark), re.S)
            if found:
                return found
            if time.monotonic() > end or self.p.poll() is not None:
                raise RuntimeError("no %r on the console, which ends: %r"
                                   % (pattern, self.said(mark)[-200:]))
            time.sleep(POLL_S)

    def cmd(self, line):
        """Type a command at the shell: what it printed before the prompt.
        In one write: none here is as long as its receive ring, 64 bytes."""
        mark = len(self.raw)
        self.p.stdin.write(line.encode() + b"\n")
        self.p.stdin.flush()
        return self.wait(re.escape(line) + r"\n(.*)uart:~\$ $", mark)[1]

    def monitor(self, command, **arguments):
        """Have QEMU execute a command of its monitor protocol, QMP"""
        self.qmp.write(json.dumps({"execute": command,
                                   "arguments": arguments}) + "\n")
        self.qmp.flush()
        while True:
            answer = json.loads(self.qmp.readline())
            if "error" in answer:
                raise RuntimeError("QEMU: %s: %s" % (command, answer))
            if "return" in answer:      # else its greeting, or an event
                return

    def flash(self):
        """The bytes of the simulated flash, as QEMU reads them from the
        image's RAM: not as the BMC says they are"""
        path = os.path.join(self.tmp.name, "flash")
        self.monitor("pmemsave", val=self.flash_at, size=self.flash_size,
                     filename=path)
        with open(path, "rb") as f:
            return f.read()

    def check(self, what, ok, *detail):
        self.checks += 1
        self.failed += not ok
        why = "" if ok else ": " + " ".join(str(d) for d in detail)
        print("ok  " if ok else "FAIL", what + why, flush=True)

    def flash_is(self, what, ok=True, *detail):
        """A check that also wants the flash to hold what the model says.
        A difference is reported once: the model then takes the flash."""
        flash = self.flash()
        bad = [i for i in range(len(flash)) if flash[i] != self.model[i]]
        if bad:
            detail += ("%d bytes of the flash are wrong, the first at 0x%x: "
                       "%02x for %02x" % (len(bad), bad[0], flash[bad[0]],
                                          self.model[bad[0]]),)
            self.model = bytearray(flash)
        self.check(what, ok and not bad, *detail)

    def room(self):
        """Wait for room for one more connection. The BMC keeps one that
        it closed for 1.5 s more, as behind every answer that turns an
        image down, and this image has room for few: wait while three
        linger."""
        while len([at for at in self.closed
                   if time.monotonic() - at < LINGER_S]) >= 3:
            time.sleep(POLL_S)


def parse(body):
    """The JSON of an answer; an empty object where it has none"""
    try:
        return json.loads(body)
    except ValueError:
        return {}


def req(bmc, method, path, body=None, auth=True):
    """One request, its body as JSON: (HTTP status, JSON object)"""
    bmc.room()
    c = http.client.HTTPConnection("127.0.0.1", bmc.port, timeout=WAIT_S)
    head = {"Authorization": AUTH} if auth else {}
    if body is not None:
        body, head["Content-Type"] = json.dumps(body), "application/json"
    try:
        c.request(method, path, body, head)
        r = c.getresponse()
        return r.status, parse(r.read())
    finally:
        c.close()


def status(bmc):
    return req(bmc, "GET", "/nor")[1]


def has(st, **want):
    return all(st.get(key) == value for key, value in want.items())


def wait_status(bmc, timeout=WAIT_S, **want):
    """Poll GET /nor until it has these values: the status then"""
    end = time.monotonic() + timeout
    while True:
        st = status(bmc)
        if has(st, **want):
            return st
        if time.monotonic() > end:
            raise RuntimeError("GET /nor never had %s: %s" % (want, st))
        time.sleep(POLL_S)


class Upload(http.client.HTTPConnection):
    """One POST /nor/write, its body sent with send() in pieces. change:
    headers to add, to replace or, with None, to leave out."""

    def __init__(self, bmc, size, query="", change=()):
        bmc.room()
        super().__init__("127.0.0.1", bmc.port, timeout=WAIT_S)
        self.bmc = bmc
        head = {"Authorization": AUTH,
                "Content-Type": "application/octet-stream",
                "Content-Length": str(size)}
        head.update(change)
        self.putrequest("POST", "/nor/write" + query)
        for name, value in head.items():
            if value is not None:
                self.putheader(name, value)
        self.endheaders()

    def answer(self):
        """(HTTP status, the status of the flash in the body). An answer
        that turns the image down before its end has no end of its own:
        the BMC closes the connection behind it, which it must do at
        once."""
        sock = self.sock
        r = self.getresponse()
        body = b""
        sock.settimeout(QUIET_S)
        try:
            while True:
                piece = r.read1(4096)
                if not piece:
                    break
                body += piece
        except socket.timeout:
            self.bmc.check("the BMC closes the connection behind HTTP %d"
                           % r.status, False, "open %d s later" % QUIET_S)
        except (http.client.HTTPException, OSError):
            pass
        self.close()
        if r.status >= 400:
            self.bmc.closed.append(time.monotonic())
        return r.status, parse(body)


def post(bmc, size, query="", change=(), body=b""):
    """A POST /nor/write with as much of its body as the caller gives:
    what Upload.answer() returns"""
    u = Upload(bmc, size, query, change)
    u.send(body)
    return u.answer()


def piece(bmc, image, at, size, offset=0, total=None, change=()):
    """One request with a piece of image. at: the piece's first byte in
    the image. size: its length, or less at the image's end. offset:
    where the image goes in the flash. total: the size that the
    Content-Range gives the image, where a check wants another than its
    own. change: as for Upload. Returns what Upload.answer() returns."""
    part = image[at:at + size]
    head = {"Content-Range": "bytes %d-%d/%d" % (at, at + len(part) - 1,
                                                 total or len(image))}
    head.update(change)
    return post(bmc, len(part), "?offset=%d" % offset, head, part)


def in_pieces(bmc, image, size, offset=0):
    """An image in requests of size bytes: the HTTP status of each but
    the last, and what Upload.answer() returns for the last"""
    starts = range(0, len(image), size)
    return ([piece(bmc, image, at, size, offset)[0] for at in starts[:-1]],
            piece(bmc, image, starts[-1], size, offset))


def pattern(size, seed):
    """An image with no 00 and no ff in it, which differs from sector to
    sector and, at every byte, from one of another seed"""
    return bytes(1 + (7 * i + seed) % 254 for i in range(size))


def good(bmc, what, answer, data, offset, counts, code=200):
    """Check the answer to an upload of data at offset that must have
    gone well, with these counts of sectors (written, unchanged), and
    that the flash holds the data and is as it was around it"""
    got, st = answer
    bmc.model[offset:offset + len(data)] = data
    bmc.flash_is(what, got == code and has(
        st, state="idle", result="ok", error="", size=len(data),
        done=len(data), offset=offset, crc32="%08x" % zlib.crc32(data),
        sectors_written=counts[0], sectors_unchanged=counts[1]), got, st)


def write(bmc, what, data, offset, counts):
    """Upload data whole, and check it as good() does"""
    query = "?offset=0x%x" % offset if offset else ""
    good(bmc, what, post(bmc, len(data), query, body=data), data, offset,
         counts)


def half(bmc, image, offset=0):
    """Start an upload at a sector's first byte and send a sector and a
    half: the Upload, once the flash has that sector and the job waits
    for more"""
    u = Upload(bmc, len(image), "?offset=%d" % offset)
    u.send(image[:PART])
    wait_status(bmc, state="writing", done=SECTOR)
    return u


def cut_short(bmc, what, error, image, offset=0, timeout=WAIT_S):
    """Wait for the end of a job that half() started. It must have failed
    with this error, and have left the sector that it had finished in the
    flash and the rest of the flash as it was."""
    st = wait_status(bmc, timeout, state="idle")
    bmc.model[offset:offset + SECTOR] = image[:SECTOR]
    bmc.flash_is(what, has(st, result="failed", error=error, done=SECTOR,
                           sectors_written=1, sectors_unchanged=0), st)


def stranger(bmc, method, body):
    """A request to /nor/write with no login that asks to go on as HTTP/2
    ("Upgrade: h2c"), in a method that the resource does not take. The
    web server answers it itself, and hands its body to the resource all
    the same. Returns once the BMC has closed the connection."""
    bmc.room()
    with socket.create_connection(("127.0.0.1", bmc.port), QUIET_S) as s:
        s.sendall(("%s /nor/write HTTP/1.1\r\nHost: bmc\r\n"
                   "Connection: Upgrade, HTTP2-Settings\r\nUpgrade: h2c\r\n"
                   "HTTP2-Settings: AAMAAABkAAQAoAAAAAIAAAAA\r\n"
                   "Content-Length: %d\r\n\r\n"
                   % (method, len(body))).encode() + body)
        try:
            while s.recv(4096):
                pass
        except OSError:
            pass    # it went quiet instead
    bmc.closed.append(time.monotonic())


def h2_frame(kind, flags, stream, payload=b""):
    return (len(payload).to_bytes(3, "big") + bytes([kind, flags])
            + stream.to_bytes(4, "big") + payload)


def h2_fields(fields):
    """A header block. Each field is a literal with its name, no table
    and no Huffman coding: HPACK at its plainest."""
    return b"".join(bytes([0, len(name)]) + name.encode()
                    + bytes([len(value)]) + value.encode()
                    for name, value in fields)


def h2_post(stream, query, size, flags=H2_END_HEADERS, more=()):
    """The HEADERS frame of a POST /nor/write. more: fields to add."""
    return h2_frame(H2_HEADERS, flags, stream, h2_fields((
        (":method", "POST"), (":scheme", "http"),
        (":path", "/nor/write" + query), (":authority", "bmc"),
        ("authorization", AUTH), ("content-length", str(size))) + more))


def h2_answer(s, stream, frames=None):
    """Read frames until the BMC ends the stream or closes the connection:
    (HTTP status, JSON object in the body). The BMC sends the status
    first: as one byte, or as a literal of three digits for the codes that
    the checks expect. Any other coding is returned as it came. frames:
    s.makefile("rb"), where more than one answer is read from s."""
    frames = frames or s.makefile("rb")
    code, body = None, b""
    while True:
        head = frames.read(9)
        if len(head) < 9:
            return code, parse(body)
        payload = frames.read(int.from_bytes(head[:3], "big"))
        kind, flags = head[3], head[4]
        mine = int.from_bytes(head[5:], "big") == stream
        if kind == H2_SETTINGS and not flags & H2_ACK:
            s.sendall(h2_frame(H2_SETTINGS, H2_ACK, 0))
        elif kind == H2_HEADERS and mine:
            digits = payload[2:5].decode("latin-1")
            code = H2_STATUS.get(payload[0]) or (
                int(digits) if digits.isdigit() else payload[:8])
        elif kind == H2_DATA and mine:
            body += payload
        if kind in (H2_DATA, H2_HEADERS) and mine and flags & H2_END_STREAM:
            return code, parse(body)


def run(bmc, command, data):
    """Run a program that connects to the BMC by itself. The BMC may turn
    it down and keep the connection that it closed: room() counts one"""
    bmc.room()
    r = subprocess.run(command, input=data, capture_output=True,
                       timeout=TOOL_S)
    bmc.closed.append(time.monotonic())
    return r


def curl(bmc, flag, user, query, data):
    """POST data to /nor/write: ("<status> <HTTP version>", JSON object)"""
    r = run(bmc, ["curl", "-sS", flag, "-u", user, "--data-binary", "@-",
                  "-w", "\n%{http_code} %{http_version}",
                  "http://127.0.0.1:%d/nor/write%s" % (bmc.port, query)],
            data)
    body, _, tail = r.stdout.rpartition(b"\n")
    return tail.decode() or r.stderr.decode(), parse(body)


def client(bmc, what, args, exit_status, last, password=b"testpw\n",
           before=()):
    """Run scripts/nor-write.py, which reads the password from its
    standard input: check its exit status and its last line. before: the
    number of a request that brings the image, and what to do before the
    tool sends it; last is then a pattern, since the BMC may answer in
    more than one way."""
    command = [sys.executable, CLIENT]
    if before:
        gate = socket.create_server(("127.0.0.1", 0))
        gate.settimeout(TOOL_S)
        command = [sys.executable, "-B", "-c", GATED, CLIENT,
                   str(gate.getsockname()[1]), str(before[0])]
    bmc.room()
    p = subprocess.Popen(command + ["--password-file", "/dev/stdin"] + args,
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT)
    p.stdin.write(password)
    p.stdin.close()
    if before:
        with gate, gate.accept()[0] as waiting:
            before[1]()
            waiting.send(b"\n")
    p.wait(TOOL_S)
    bmc.closed.append(time.monotonic())
    lines = p.stdout.read().decode().strip().split("\n")
    same = re.fullmatch(last, lines[-1]) if before else lines[-1] == last
    bmc.check("nor-write.py, %s: exit %d, \"%s\"" % (what, exit_status, last),
              p.returncode == exit_status and same, p.returncode, lines[-3:])


def status_before(bmc):
    """GET /nor, before any job"""
    code, st = req(bmc, "GET", "/nor", auth=False)
    bmc.check("GET /nor without a login is 401", code == 401, code)
    codes = [req(bmc, "POST", path, {})[0]
             for path in ("/nor/probe", "/nor/hold", "/nor/abort")]
    bmc.check("POST /nor/probe, /nor/hold and /nor/abort are 404: a probe, "
              "a hold and an abort are the shell's", codes == [404] * 3, codes)
    code, st = req(bmc, "GET", "/nor")
    bmc.check("GET /nor has the fourteen keys of docs/nor.md, in that "
              "order: idle, no job yet, the host off",
              code == 200 and list(st) == KEYS
              and has(st, flash="simflash", state="idle", stalled=False,
                      host_off=True, size=0, flash_size=0, result="none",
                      error="", crc32="00000000", flash_id=""), code, st)


def refusals(bmc):
    """Images that are turned down: before a job starts, and by a job
    that finds them too large for the flash"""
    before = bmc.flash()
    cases = [("no login", "", {"Authorization": None}, 401),
             ("no Content-Length", "", {"Content-Length": None,
                                        "Transfer-Encoding": "chunked"}, 411),
             ("a Content-Range that is too long for the BMC to keep", "",
              {"Content-Range": "bytes 0-99/%040d" % 200}, 400),
             ("a Content-Range of another length than the body", "",
              {"Content-Range": "bytes 0-98/200"}, 400),
             ("a piece that is not the first, and no write under way", "",
              {"Content-Range": "bytes 100-199/200"}, 409)]
    cases += [("a Content-Range that %s" % what, "",
               {"Content-Range": value}, 416)
              for what, value in (("has no total", "bytes 0-99"),
                                  ("is in another unit", "octets 0-99/200"),
                                  ("has a sign", "bytes -1/200"),
                                  ("ends before it begins", "bytes 99-0/200"),
                                  ("goes beyond its total", "bytes 0-99/99"))]
    cases += [(query, query, {}, 400) for query in BAD_QUERIES]
    for what, query, change, want in cases:
        code, st = post(bmc, 100, query, change)
        # The status of the flash is the body of every answer but the 401
        bmc.check("POST /nor/write with %s is %d, before any of its body"
                  % (what, want),
                  code == want and (list(st) == KEYS) == (want != 401),
                  code, st)
    code, st = req(bmc, "GET", "/nor/write")
    bmc.check("GET /nor/write is 405", code == 405, code)
    bmc.check("none of those started a job or changed the flash",
              has(status(bmc), result="none") and bmc.flash() == before)

    # A job starts, finds how large the flash is, and gives up
    size = bmc.flash_size
    for what, length, query in (
            ("Content-Length: 4294967297", 4294967297, ""),
            ("one byte more than the flash has", size + 1, ""),
            ("an offset behind the flash", 1, "?offset=%d" % (size + 1)),
            ("an offset of 4294967296", 1, "?offset=4294967296"),
            ("an offset and a size that end one byte behind the flash",
             100, "?offset=0x%x" % (size - 99))):
        code, st = post(bmc, length, query, body=bytes(min(length, 64)))
        bmc.check("%s is 413, image beyond the flash" % what, code == 413
                  and has(st, state="idle", result="failed", done=0,
                          error="image beyond the flash"), code, st)
    bmc.check("flash_size is now the size of %s in the ELF file"
              % FLASH_SYMBOL, st.get("flash_size") == size, st)
    bmc.model = bytearray(b"\xff" * size)
    bmc.flash_is("the flash is blank: its driver has started, and nothing "
                 "was written")


def sector_step(bmc):
    """What a write does to each sector, the flash read back each time"""
    size, count = bmc.flash_size, bmc.flash_size // SECTOR
    image = pattern(size, 3)
    write(bmc, "an image of the whole flash: %d sectors of %d bytes are "
          "written" % (count, SECTOR), image, 0, (count, 0))
    write(bmc, "the same again: every sector is unchanged", image, 0,
          (0, count))
    at = SECTOR + 300
    write(bmc, "one byte to 00: one sector is written", b"\x00", at, (1, 0))
    write(bmc, "the same byte again: unchanged", b"\x00", at, (0, 1))
    write(bmc, "a bit that must rise, which takes an erase: the sector "
          "keeps its other bytes", image[at:at + 1], at, (1, 0))
    write(bmc, "an image that starts and ends inside sectors: only its "
          "bytes change", pattern(SECTOR, 5), SECTOR // 2, (2, 0))
    write(bmc, "the last byte of the flash", b"\x5a", size - 1, (1, 0))
    write(bmc, "ff over the whole flash: blank again", b"\xff" * size, 0,
          (count, 0))


def slow_upload(bmc):
    """`done` and the counts while an image arrives, at an offset that
    is inside a sector"""
    skip = 100
    image = bytearray(pattern(2 * SECTOR + 500, 7))
    # Its part of the second sector is blank, as the flash is
    image[SECTOR - skip:2 * SECTOR - skip] = b"\xff" * SECTOR
    u = Upload(bmc, len(image), "?offset=%d" % skip)
    u.send(image[:SECTOR])
    st = wait_status(bmc, state="writing", done=SECTOR - skip)
    bmc.check("part of an image at offset %d: done is its bytes in the "
              "first sector, which the flash has" % skip,
              has(st, result="none", crc32="00000000", size=len(image),
                  offset=skip, sectors_written=1, sectors_unchanged=0)
              and bmc.flash()[skip:SECTOR] == image[:SECTOR - skip], st)
    u.send(image[SECTOR:2 * SECTOR])
    st = wait_status(bmc, done=2 * SECTOR - skip)
    out = bmc.cmd("nor status")
    bmc.check("more of it: a sector that holds its bytes already counts as "
              "unchanged, and nor status in the shell says how far it is",
              has(st, state="writing", sectors_written=1, sectors_unchanged=1)
              and "simflash: writing, host off" in out
              and "last job: running, %d of %d bytes, at 0x%x"
              % (2 * SECTOR - skip, len(image), skip) in out, st, out)
    u.send(image[2 * SECTOR:])
    good(bmc, "the rest of it: 200, and the flash has the image",
         u.answer(), bytes(image), skip, (2, 1))


def pieces(bmc):
    """An image that comes in pieces, each a request with a Content-Range:
    what a piece must be, and what ends a write that waits for one"""
    image, second = pattern(2 * SECTOR + 500, 37), pattern(2 * SECTOR + 500, 43)
    size = 900      # of a piece: not a multiple of a sector
    at = SECTOR // 2
    codes, last = in_pieces(bmc, image, size, at)
    good(bmc, "an image in three pieces at offset %d: 204 for each but the "
         "last, which is answered as an image that came whole" % at,
         last if codes == [204, 204] else (codes, {}), image, at, (3, 0))

    code, st = piece(bmc, image, 0, size, total=bmc.flash_size + 1)
    bmc.flash_is("the first piece of an image of one byte more than the "
                 "flash has is 413, image beyond the flash", code == 413
                 and has(st, state="idle", result="failed", done=0,
                         error="image beyond the flash"), code, st)

    # What a piece must be: the next one of the write that is under way
    code, st = piece(bmc, image, 0, size)
    mid = status(bmc)
    bmc.check("the first piece of an image: 204 with no body, and the job "
              "then waits for the next one, writing",
              code == 204 and not st and has(mid, state="writing", done=0,
                                             result="none", size=len(image)),
              code, st, mid)
    for what, start, offset, total in (
            ("leaves a gap", 2 * size, 0, None),
            ("starts inside the one that was sent", size // 2, 0, None),
            ("is of an image of another size", size, 0, len(image) + 1),
            ("is for another offset", size, SECTOR, None)):
        code, st = piece(bmc, image, start, size, offset, total)
        bmc.check("a piece that %s is 409, and the write goes on" % what,
                  code == 409 and has(st, state="writing")
                  and has(status(bmc), state="writing", done=0), code, st)
    code, st = piece(bmc, image, size, size, change={"Authorization": None})
    bmc.check("the next piece with no login is 401, and the write goes on",
              code == 401 and has(status(bmc), state="writing", done=0), code)
    stranger(bmc, "PUT", b"\xee" * 400)
    out = bmc.cmd("power on") + bmc.cmd(MUX_LINES)
    bmc.check("between two pieces the flash stays taken: a PUT with Upgrade: "
              "h2c and no login changes nothing, power on in the shell fails "
              "with err=-16, the mux lines read 0x6",
              has(status(bmc), state="writing", done=0)
              and "power on failed (err=-16)" in out and "value 0x6" in out,
              out)
    code = piece(bmc, image, size, size)[0]
    good(bmc, "the pieces that are the next ones then end the write, with "
         "nothing else in the flash",
         piece(bmc, image, 2 * size, size) if code == 204 else (code, {}),
         image, 0, (3, 0))

    # A request that starts a write gives up a write in pieces that waits
    other = pattern(len(image), 41)
    first = piece(bmc, other, 0, size)[0]
    write(bmc, "an image in one request while one in pieces waits: that one "
          "is given up, and this one written", second, 0, (3, 0))
    code, st = piece(bmc, other, size, size)
    bmc.check("and the next piece of the one that was given up is 409",
              first == 204 and code == 409 and has(
                  st, state="idle", result="ok",
                  crc32="%08x" % zlib.crc32(second)), first, code, st)
    first = piece(bmc, other, 0, size)[0]
    codes, last = in_pieces(bmc, image, size)
    good(bmc, "an image in pieces while one in pieces waits: the same",
         last if [first] + codes == [204] * 3 else (first, codes), image, 0,
         (3, 0))
    gave = "NOR write: Given up at %d of %d bytes" % (size, len(other))
    end = time.monotonic() + WAIT_S     # the BMC's log comes late
    while bmc.said().count(gave) < 2 and time.monotonic() < end:
        time.sleep(POLL_S)
    bmc.check("the BMC logs each one that it gave up",
              bmc.said().count(gave) == 2, bmc.said().count(gave))

    # A piece that is cut short, an abort between two pieces, and a
    # sender of pieces that does not come back
    u = Upload(bmc, size, change={"Content-Range": "bytes 0-%d/%d"
                                  % (size - 1, len(image))})
    u.send(image[:size // 2])
    wait_status(bmc, state="writing")
    u.close()
    st = wait_status(bmc, state="idle")
    bmc.flash_is("a piece whose sender closes: upload ended early",
                 has(st, result="failed", error="upload ended early"), st)
    code = piece(bmc, image, 0, size)[0]
    bmc.cmd("nor abort")
    st = wait_status(bmc, state="idle")
    after = piece(bmc, image, size, size)
    bmc.flash_is("nor abort between two pieces: aborted, and the next piece "
                 "is 409", code == 204 and after[0] == 409
                 and has(st, result="failed", error="aborted"), code, st,
                 after)
    code = piece(bmc, image, 0, size)[0]
    began = time.monotonic()
    st = wait_status(bmc, STALL_S + WAIT_S, state="idle")
    took = time.monotonic() - began
    out = bmc.cmd("power on")
    wait_status(bmc, host_off=False)
    bmc.cmd("power off")
    wait_status(bmc, host_off=True)
    bmc.flash_is("no piece for %d s: upload stalled, and power on works "
                 "again" % STALL_S, code == 204 and "failed" not in out
                 and has(st, result="failed", error="upload stalled")
                 and STALL_S - 5 < took < STALL_S + 10, "%.0f s" % took, st,
                 out)


def sender_leaves(bmc):
    """A sender that goes away, and one that goes silent"""
    image = pattern(3 * SECTOR, 11)
    half(bmc, image).close()
    cut_short(bmc, "the sender closes: upload ended early, the sector that "
              "was finished holds the image and the rest is as it was",
              "upload ended early", image)
    out = bmc.cmd("nor status")
    bmc.check("nor status says where it stopped", re.search(
        r"last job: failed: upload ended early \(err=-\d+\), after %d of %d "
        r"bytes, stopped at 0x%x" % (SECTOR, len(image), SECTOR), out), out)
    # The web server drops a silent connection: after 10 s in this image
    u = half(bmc, image, SECTOR)
    cut_short(bmc, "a silent sender is dropped within %d s: upload ended "
              "early" % SILENT_S, "upload ended early", image, SECTOR,
              SILENT_S)
    u.close()
    bmc.closed.append(time.monotonic())


def meanwhile(bmc):
    """What is turned down while an image is on its way, and what a
    sender with no login cannot do to it"""
    image = pattern(3 * SECTOR, 13)
    u = half(bmc, image)
    sent = PART

    def trickle():
        """A byte of the image, with which the upload does not go silent
        for the web server while the checks take their time"""
        nonlocal sent
        u.send(image[sent:sent + 1])
        sent += 1

    for what, want, ask in (
            ("a second upload", 409, lambda: post(bmc, 100)),
            ("Redfish On", 503,
             lambda: req(bmc, "POST", RESET, {"ResetType": "On"}))):
        trickle()
        code, st = ask()
        bmc.check("%s meanwhile is %d" % (what, want), code == want, code, st)
    for command, says in (("nor probe", "a job is already running"),
                          ("nor hold 5", "a job is already running"),
                          ("power on", "power on failed (err=-16)")):
        trickle()
        out = bmc.cmd(command)
        bmc.check("%s in the shell meanwhile: %s" % (command, says),
                  says in out, out)
    out = bmc.cmd(MUX_LINES)
    bmc.check("the mux lines read 0x6 meanwhile", "value 0x6" in out, out)
    # The job waits for the rest of a sector now: bytes that the writer
    # took from anybody would go into that sector
    for method, body in (("PUT", b"\xee" * 400), ("PATCH", b"\xee")):
        trickle()
        stranger(bmc, method, body)
        st = status(bmc)
        bmc.check("a %s with Upgrade: h2c and no login does not end the "
                  "upload" % method, has(st, state="writing", done=SECTOR),
                  st)
    # Had the web server taken those two for requests that ended, this
    # one would start, and a request that starts ends the upload
    code, st = post(bmc, 100, change={"Authorization": None})
    bmc.check("an upload with no login after those is still 409, from the "
              "web server", code == 409 and not st, code, st)
    u.send(image[sent:])
    good(bmc, "the upload then completes, with not a byte of theirs in the "
         "flash", u.answer(), image, 0, (3, 0))
    out = bmc.cmd(MUX_LINES)
    bmc.check("the mux lines read 0x0 after", "value 0x0" in out, out)


def aborts(bmc):
    """A job that is stopped in the middle"""
    image = pattern(3 * SECTOR, 17)
    u = half(bmc, image)
    bmc.cmd("nor abort")
    cut_short(bmc, "nor abort in the middle: aborted, the sector that was "
              "finished stays", "aborted", image)
    u.send(image[PART:])
    code, st = u.answer()
    bmc.check("the rest of the image is then answered 500, aborted",
              code == 500 and has(st, error="aborted"), code, st)
    bmc.cmd("nor abort")
    write(bmc, "nor abort with no job does not stop the next write, which "
          "finds the sector of the first job unchanged", image, 0, (2, 1))


def host_on(bmc):
    """The flash is the host's while the host is on"""
    out = bmc.cmd("power on")
    wait_status(bmc, host_off=False)
    bmc.check("power on works once no job has the flash",
              "failed" not in out, out)
    code, st = post(bmc, 100)
    bmc.check("an upload with the host on is 409, host_off false",
              code == 409 and has(st, host_off=False, state="idle"),
              code, st)
    code, st = post(bmc, 100, change={"Content-Range": "bytes 0-99/200"})
    bmc.check("and so is the first piece of one",
              code == 409 and has(st, host_off=False, state="idle"), code, st)
    out = bmc.cmd("nor probe")
    bmc.check("nor probe with the host on is refused: host is not off",
              "nor probe failed: host is not off" in out, out)
    bmc.cmd("power off")
    wait_status(bmc, host_off=True)
    bmc.flash_is("the flash is as it was")


def probe_and_hold(bmc):
    """A probe, and a hold: the mux turned and the flash left alone. Both
    are the shell's."""
    out = bmc.cmd("nor probe")
    st = status(bmc)
    out += bmc.cmd("nor status")
    bmc.check("nor probe: the flash and its sectors, and ok in the status",
              has(st, state="idle", result="ok", size=0, flash_id="",
                  flash_size=bmc.flash_size) and "last job: probe ok" in out
              and out.count("flash: no ID, %d sectors"
                            % (bmc.flash_size // SECTOR)) == 2, st, out)
    for seconds in ("0", "601", "-1", "x"):
        out = bmc.cmd("nor hold " + seconds)
        bmc.check("nor hold %s is refused: 1 to 600 seconds" % seconds,
                  "nor hold failed: 1 to 600 seconds" in out, out)
    began = time.monotonic()
    out = bmc.cmd("nor hold %d" % HOLD_S)
    st = wait_status(bmc, state="holding")
    out += bmc.cmd(MUX_LINES) + bmc.cmd("nor status")
    bmc.check("nor hold %d: holding, the mux lines read 0x6" % HOLD_S,
              "simflash: held for %d s" % HOLD_S in out
              and has(st, result="none") and "value 0x6" in out
              and "last job: hold running" in out, st, out)
    code, st = post(bmc, 100, change={"Content-Range": "bytes 0-99/200"})
    bmc.check("the first piece of an image while the mux is held is 409",
              code == 409 and has(st, state="holding"), code, st)
    st = wait_status(bmc, state="idle")
    took = time.monotonic() - began
    out = bmc.cmd(MUX_LINES) + bmc.cmd("nor status")
    bmc.flash_is("the hold runs its %d s: last job: hold ok, the mux lines "
                 "read 0x0, the flash is as it was" % HOLD_S,
                 has(st, result="ok") and took >= HOLD_S - 1
                 and "value 0x0" in out and "last job: hold ok" in out,
                 "%.1f s" % took, st, out)


def http2(bmc):
    """HTTP/2: as curl speaks it, a stream that the client resets, a
    request that a HEADERS frame ends, and an image in pieces"""
    image = pattern(2 * SECTOR, 19)
    if shutil.which("curl"):
        good(bmc, "curl --http2-prior-knowledge: 200, and the flash has "
             "the image", curl(bmc, "--http2-prior-knowledge", "admin:testpw",
                               "", image), image, 0, (2, 0), "200 2")
        got = curl(bmc, "--http2-prior-knowledge", "admin:wrong", "",
                   pattern(2 * SECTOR, 21))
        bmc.flash_is("curl over HTTP/2 with a wrong password: 401, and "
                     "nothing of its image is written", got[0] == "401 2", got)
        good(bmc, "curl --http2, which starts as HTTP/1.1: 200, and the "
             "flash has the image",
             curl(bmc, "--http2", "admin:testpw", "?offset=0x800", image),
             image, 2 * SECTOR, (2, 0), "200 2")
    else:
        print("     (no curl: HTTP/2 as curl speaks it is not tried)")

    # By hand. The web server tells the writer nothing of a stream that
    # the client resets: the upload ends when the next request comes.
    first, second = pattern(3 * SECTOR, 23), pattern(2 * SECTOR, 29)
    preface = b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n" + h2_frame(H2_SETTINGS, 0, 0)
    bmc.room()
    with socket.create_connection(("127.0.0.1", bmc.port), WAIT_S) as s:
        s.sendall(preface + h2_post(1, "", len(first))
                  + h2_frame(H2_DATA, 0, 1, first[:PART]))
        wait_status(bmc, state="writing", done=SECTOR)
        s.sendall(h2_frame(H2_RST_STREAM, 0, 1, (8).to_bytes(4, "big"))
                  + h2_post(3, "?offset=0x800", len(second))
                  + h2_frame(H2_DATA, H2_END_STREAM, 3, second))
        code, st = h2_answer(s, 3)
    bmc.closed.append(time.monotonic())
    bmc.check("HTTP/2 by hand: an upload on the connection of one whose "
              "stream was reset is 409 once", code == 409, code, st)
    cut_short(bmc, "and that ends the upload that was reset: upload ended "
              "early", "upload ended early", first)
    write(bmc, "the second upload then goes through", second, 2 * SECTOR,
          (2, 0))

    # A HEADERS frame can end a request too: trailers, or headers with no
    # body. The image is not whole then, and the answer must not be the
    # web server's own 200. Nor has the flash the image where the body
    # is shorter or longer than the request said, which HTTP/2 lets a
    # client send.
    trailers = h2_frame(H2_HEADERS, H2_END_HEADERS | H2_END_STREAM, 1,
                        h2_fields((("x-trailer", "1"),)))
    for what, frames, done in (
            ("trailers before the image is whole",
             h2_post(1, "", len(first)) + h2_frame(H2_DATA, 0, 1, first[:PART])
             + trailers, SECTOR),
            ("headers that end the request, with no body",
             h2_post(1, "", SECTOR, H2_END_HEADERS | H2_END_STREAM), 0),
            ("a body that ends before its Content-Length",
             h2_post(1, "", len(first))
             + h2_frame(H2_DATA, H2_END_STREAM, 1, first[:PART]), SECTOR),
            ("a body that is longer than its Content-Length",
             h2_post(1, "", SECTOR // 2)
             + h2_frame(H2_DATA, H2_END_STREAM, 1, first[:SECTOR]), 0)):
        bmc.room()
        with socket.create_connection(("127.0.0.1", bmc.port), WAIT_S) as s:
            s.sendall(preface + frames)
            code, st = h2_answer(s, 1)
        bmc.closed.append(time.monotonic())
        st = wait_status(bmc, state="idle")
        bmc.flash_is("HTTP/2 by hand: %s: 400, upload ended early" % what,
                     code == 400 and has(st, result="failed", done=done,
                                         error="upload ended early"), code, st)

    # An image in pieces, each on a stream of its own. The second one
    # ends in trailers: the piece is whole by then, and has its answer.
    third = pattern(3 * SECTOR, 53)
    answers = []
    bmc.room()
    with socket.create_connection(("127.0.0.1", bmc.port), WAIT_S) as s:
        frames = s.makefile("rb")
        s.sendall(preface)
        for at in range(0, len(third), SECTOR):
            stream = 2 * len(answers) + 1
            ends = stream == 3 and h2_frame(
                H2_HEADERS, H2_END_HEADERS | H2_END_STREAM, stream,
                h2_fields((("x-trailer", "1"),)))
            s.sendall(h2_post(stream, "", SECTOR, more=((
                "content-range", "bytes %d-%d/%d"
                % (at, at + SECTOR - 1, len(third))),))
                + h2_frame(H2_DATA, 0 if ends else H2_END_STREAM, stream,
                           third[at:at + SECTOR]) + (ends or b""))
            answers.append(h2_answer(s, stream, frames))
    good(bmc, "HTTP/2 by hand: an image in three pieces, each on a stream of "
         "its own and one with trailers behind it, is 204, 204 and 200",
         answers[-1] if [a[0] for a in answers[:-1]] == [204, 204]
         else (answers, {}), third, 0, (3, 0))


def nor_write(bmc):
    """scripts/nor-write.py, as a user runs it"""
    image = pattern(2 * SECTOR + 100, 31)
    fw = os.path.join(bmc.tmp.name, "fw.bin")
    with open(fw, "wb") as f:
        f.write(image)
    args = ["http://127.0.0.1:%d" % bmc.port, fw]
    at = SECTOR + 0x234
    for what, option, offset, counts in (
            ("an image in pieces of 700 bytes", ["--pieces", "700"], 0, (3, 0)),
            ("the same again, in one request", [], 0, (0, 3)),
            ("--offset 0x%x" % at, ["--offset", "0x%x" % at], at, (3, 0))):
        bmc.model[offset:offset + len(image)] = image
        client(bmc, what, option + args, 0, "ok, crc32 %08x (%d sectors "
               "written, %d unchanged)" % ((zlib.crc32(image),) + counts))
    bmc.flash_is("the flash has the image at 0x%x, and at 0 what that "
                 "left of the first" % at)

    # Twice: the second time the BMC's status is what the tool found
    # before it sent the image
    for what in ("an image that ends behind the flash", "the same again"):
        client(bmc, what, ["--offset", str(bmc.flash_size - 100)] + args, 1,
               "nor-write: image beyond the flash")
    bmc.cmd("power on")
    wait_status(bmc, host_off=False)
    client(bmc, "the host on", args, 1, "nor-write: the host is not off")
    bmc.cmd("power off")
    wait_status(bmc, host_off=True)
    client(bmc, "a wrong password", args, 1, "nor-write: wrong password",
           b"wrong\n")
    # What the BMC turns down although the tool's look found it ready. An
    # answer that turns an image down can be lost on its way: the tool
    # then says what it finds when it asks.
    client(bmc, "the host powered on behind its look", args, 1,
           "nor-write: (the host is not off|the connection was lost while "
           "the image was sent, and the host is on now.*)",
           before=(1, lambda: (bmc.cmd("power on"),
                               wait_status(bmc, host_off=False))))
    bmc.cmd("power off")
    wait_status(bmc, host_off=True)
    client(bmc, "a hold started behind its look", args, 1,
           "nor-write: another job has the flash: it is holding",
           before=(1, lambda: (bmc.cmd("nor hold %d" % HOLD_S),
                               wait_status(bmc, state="holding"))))
    bmc.cmd("nor abort")
    wait_status(bmc, state="idle")
    bmc.flash_is("none of those six runs changed the flash")

    # What becomes of an image in pieces whose write ends before its
    # second piece: the first piece, 700 bytes, has filled no sector
    in_pieces = ["--pieces", "700"] + args
    for what in ("nor abort before its second piece", "the same again"):
        client(bmc, what, in_pieces, 1, "nor-write: aborted",
               before=(2, lambda: (bmc.cmd("nor abort"),
                                   wait_status(bmc, state="idle"))))
    other = pattern(SECTOR, 47)
    client(bmc, "another image written before its second piece", in_pieces, 1,
           "nor-write: the BMC no longer waits for the next piece of this "
           "image: .* send it again before the host is powered on",
           before=(2, lambda: write(
               bmc, "an image in one request while nor-write.py sends one "
               "in pieces", other, 3 * SECTOR, (1, 0))))
    # The web server turns a piece away by itself while another request
    # has the resource: here one that brings part of that same piece,
    # enough of it to fill a sector, which shows that the BMC has it
    twin = []
    client(bmc, "its second piece while another request is open", in_pieces,
           1, "nor-write: the BMC turned a piece of this image away while "
           "the flash is writing: .* send it again before the host is "
           "powered on",
           before=(2, lambda: (twin.append(Upload(bmc, 700, change={
               "Content-Range": "bytes 700-1399/%d" % len(image)})),
               twin[0].send(image[700:SECTOR + 100]),
               wait_status(bmc, state="writing", done=SECTOR))))
    twin[0].close()
    st = wait_status(bmc, state="idle")
    bmc.flash_is("that write then ends as upload ended early, and the "
                 "flash is as it was",
                 has(st, result="failed", error="upload ended early",
                     done=SECTOR, sectors_written=0, sectors_unchanged=1), st)


def board_test(bmc):
    """scripts/bringup/test-nor.py, the validation of a board, on the
    four sectors of this image's flash. It types its probes and holds on
    the BMC's console, which it wants as a serial port."""
    if not importlib.util.find_spec("serial"):
        print("     (no pyserial: scripts/bringup/test-nor.py is not run)")
        return
    r = run(bmc, [sys.executable, TEST, "--qemu", "--yes", "--password-file",
                  "/dev/stdin", "--log-dir", bmc.tmp.name, "--tty",
                  bmc.serial(), "http://127.0.0.1:%d" % bmc.port], b"testpw\n")
    out = r.stdout.decode()
    bmc.model = bytearray(b"\xff" * bmc.flash_size)
    bmc.flash_is("test-nor.py --qemu: exit 0, its seven tests pass, and the "
                 "flash is left blank",
                 r.returncode == 0 and "=== PASS: 7 passed" in out,
                 r.returncode, out[-300:])


def console(bmc):
    """Nothing went wrong in the BMC that it could say"""
    bad = [line for line in bmc.said().splitlines()
           if re.search(r"FATAL|Fault|(?i:assert)", line)]
    bmc.check("no fault and no assert on the console", not bad, bad[:3])


GROUPS = (status_before, refusals, sector_step, slow_upload, pieces,
          sender_leaves, meanwhile, aborts, host_on, probe_and_hold, http2,
          nor_write, board_test, console)


def main():
    ap = argparse.ArgumentParser(
        description="Test the boot flash writer on a qemu_cortex_m3 image "
                    "that has the Redfish server (boards/qemu_cortex_m3.md).")
    ap.add_argument("-v", "--verbose", action="store_true",
                    help="print the BMC's console at the end")
    ap.add_argument("elf", metavar="ZEPHYR.ELF")
    args = ap.parse_args()

    # QEMU must not outlive this, also on Ctrl-C or when the terminal goes
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, lambda signum, frame: sys.exit(128 + signum))
    bmc = Bmc(args.elf)
    try:
        bmc.boot()
        for group in GROUPS:
            group(bmc)
    except (OSError, http.client.HTTPException, subprocess.SubprocessError,
            RuntimeError, ValueError) as e:
        bmc.check("the run gets to its end", False, type(e).__name__, e)
    finally:
        bmc.stop()
        if args.verbose:
            print(bmc.said())
    print("%d checks, %d failed" % (bmc.checks, bmc.failed))
    return 1 if bmc.failed else 0


if __name__ == "__main__":
    sys.exit(main())
