#!/usr/bin/env python3
# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
#
# A simulated board with the boot flash writer, for trying
# scripts/bringup/test-nor.py and scripts/nor-write.py without a board
# and for seeing what they say about a faulty one: --help names the
# faults. It serves the writer's HTTP endpoints on 127.0.0.1, over plain
# HTTP, and the nor commands of the BMC's shell on a pseudo-terminal that
# is its console, whose name it prints first. It keeps the flash in RAM or
# in a file. It does not run the firmware: it follows src/nor.c and the
# /nor handlers of src/redfish.c, state for state and answer for answer,
# and serves three connections at a time as the BMC does. It has a thread
# for each of them, where the BMC has one for all, and no TLS.
# run_nor_selftest.py uses it, and docs/nor-slt.md, "Try it without a
# board", shows a run by hand.

import argparse
import base64
import contextlib
import http.server
import json
import mmap
import os
import re
import select
import threading
import time
import tty
import zlib

MIB = 1024 * 1024
SECTOR = 4096           # what the flash erases
PAGE = 256              # what one read of it brings
UPLOAD_S = 60           # NOR_UPLOAD_S: a write that gets no data
ROOM_S = 5              # NOR_ROOM_MS: a sender that gets no room
STALL_S = 15            # NOR_STALL_MS: a job that has not moved
HOLD_S = 60             # a hold that names no time
HOLD_MAX_S = 600        # NOR_HOLD_MAX_S
SHELL_S = 30            # nor_wait(): the shell waits this long for a job
GIVEN_UP_S = 3          # nor_wait_idle(): and a new image for one given up
IDLE_S = 30             # the web server drops a connection this long silent
RESET_S = 3             # a BMC that resets answers no request for this long
CLIENTS = 3             # connections that the BMC serves at a time
HEADER = 47             # characters of a header's value that it keeps
TICK_S = 0.1            # a job that waits looks this often for an abort
PROMPT = b"uart:~$ "    # of the BMC's shell
BEYOND = "image beyond the flash"
# The number behind an error in what the shell prints, as src/nor.c
# returns it: Zephyr's errno. An error that is not here is EIO, 5.
ERRNO = {
    "a job is already running": 120, "host is not off": 1,
    "host power operation in progress": 16, "no flash": 19,
    "unsupported flash": 134, BEYOND: 27, "verify mismatch": 138,
    "upload ended early": 104, "upload stalled": 116, "aborted": 140}
# GET /nor after a boot of the BMC: the fields of nor_status_encode() in
# src/redfish.c, in its order. boot-flash is the flash of an Atlantis SLT.
BOOTED = {
    "flash": "boot-flash", "state": "idle", "stalled": False,
    "host_off": True, "size": 0, "done": 0, "flash_size": 0,
    "result": "none", "error": "", "crc32": "00000000", "offset": 0,
    "flash_id": "", "sectors_written": 0, "sectors_unchanged": 0}
# The path of a write as nor_query_offset() takes it: ?offset=N or no query
QUERY = re.compile(r"[^?]*(\?offset=(0x[0-9a-fA-F]+|0|[1-9][0-9]*))?")
# The Content-Range of a piece as get_content_range() takes it
RANGE = re.compile(r"bytes (\d+)-(\d+)/(\d+)")

# NAME or NAME=VALUE: its line of --help. "After N sectors" counts what
# writes have finished since the simulator started. A cell is bit 0 of a byte.
FAULTS = {
    "host-on": "the host is on: every job is refused",
    "power-busy": "a host power operation is in progress, whenever asked",
    "busy": "a hold has the flash from the start, until an abort",
    "no-service": "this firmware has no boot flash writer: no /nor",
    "no-flash": "no flash answers",
    "cold": "no flash answers the first probe or write after a boot",
    "protected": "the flash takes every command and changes nothing",
    "bad=OFF[+N]": "a cell at OFF does not program; +N: in each of N sectors",
    "stuck0=OFF": "the cell at OFF does not erase once it is programmed",
    "flaky=N": "every Nth read of a page has a bit wrong",
    "forget=OFF": "the byte at OFF changes after every job",
    "dead=N": "after N sectors every probe and write ends in read failed",
    "lost=N": "after N sectors the flash answers no more: all reads 00",
    "odd=N": "after N sectors the job fails with an error that no test knows",
    "stall=N": "after N sectors the job stands still for good",
    "reset=N": "after N sectors the BMC resets, once: no HTTP answer for 3 s",
    "gone=N": "after N sectors nothing answers: connections are dropped",
    "drop=N": "the Nth request with a piece of an image gets no answer",
    "late-hold": "a hold takes the flash once an upload was turned down",
    "late-host": "the host comes on once an upload was turned down",
    "late-reset": "the BMC resets once an upload was turned down",
    "interlock": "host power on is not refused while a job has the flash",
    "rxerr": "the console logs an RX buffer error for every megabyte"}


def parse_faults(words, size):
    """["bad=0x3000+2", "cold"] as {"bad": (0x3000, 2), "cold": True}"""
    forms = {form.partition("=")[0]: form for form in FAULTS}
    faults = {}
    for word in words:
        name, eq, value = word.partition("=")
        form = forms.get(name, "")
        first, plus, count = value.partition("+")
        try:
            at, count = int(first if eq else "0", 0), int(count or "1", 0)
        except ValueError:
            at, count = -1, 1
        if not form or bool(eq) != ("=" in form) or count < 1 \
                or at < (1 if name == "flaky" else 0) \
                or plus and "+" not in form or "OFF" in form and at >= size:
            raise ValueError(f"{word}: not a fault as --help writes them, "
                             "with OFF inside the flash")
        faults[name] = (at, count) if "+" in form else (at if eq else True)
    return faults


def flash_line(st):
    """nor_print_flash(): the flash as the last probe or write found it"""
    return (f"flash: {st['flash_id'] or 'no ID'}, "
            f"{st['flash_size'] // SECTOR} sectors "
            f"({st['flash_size'] >> 20} MiB)")


class Failed(Exception):
    """A job ends with this error of src/nor.c"""


class Gone(Exception):
    """A job gets no end: the BMC reset, or its flash driver does not return"""


class Flash:
    """The flash: an erase sets a sector to ff, a program only clears bits"""

    def __init__(self, size, path, faults):
        self.size, self.f = size, faults
        self.pages = self.erased = 0    # page reads (flaky=N), sectors erased
        self.lost = False       # it answers no more (lost=N)
        self.mem = bytearray(b"\xff" * size)
        if path is not None:
            fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
            if os.fstat(fd).st_size == 0:
                os.write(fd, self.mem)
            if os.fstat(fd).st_size != size:
                raise ValueError(f"{path} is not a flash of {size} bytes")
            # The file itself: what a job writes is in it at once
            self.mem = mmap.mmap(fd, size)

    def read(self, off, n):
        """With flaky=N, the read that has every Nth page has a bit wrong"""
        data = bytes(n) if self.lost else bytes(self.mem[off:off + n])
        every = self.f.get("flaky", 0)
        before, self.pages = self.pages, self.pages + -(-n // PAGE)
        if every and before // every != self.pages // every:
            data = bytes([data[0] ^ 0x10]) + data[1:]
        return data

    def write(self, off, data, erase):
        """A sector erased, if it must be, and its pages programmed"""
        if "protected" in self.f or self.lost:
            return
        was = self.mem[off:off + SECTOR]
        old = b"\xff" * SECTOR if erase else was
        cells = int.from_bytes(old, "big") & int.from_bytes(data, "big")
        self.mem[off:off + SECTOR] = cells.to_bytes(SECTOR, "big")
        self.erased += erase
        stuck = self.f.get("stuck0", -1) - off
        if erase and 0 <= stuck < SECTOR and not was[stuck] & 1:
            self.mem[off + stuck] &= 0xfe       # the cell did not erase
        at, count = self.f.get("bad", (0, 0))
        if 0 <= off // SECTOR - at // SECTOR < count:
            # The cell did not program: it keeps what it held
            self.mem[off + at % SECTOR] |= old[at % SECTOR] & 1


class Feed:
    """The image on its way from the thread of the request to that of the
    job, as nor_in in src/nor.c: the job says how much it wants and sleeps
    until it has it, the request sleeps while the flash is busy."""

    def __init__(self, size=0, offset=0):
        self.cond = threading.Condition()
        self.want, self.buf = 0, b""    # what the job waits for, and has
        self.size, self.offset = size, offset   # of the image
        self.left = size        # bytes of it that the sender still owes
        self.stamp = 0.0        # when the last of them came
        self.ended = False      # nor_write_end(): the sender has no more
        self.code = None        # nor_in_close(): the sender's HTTP status

    def fill(self, n, board):
        """nor_fill(): the next n bytes of the image"""
        with self.cond:
            self.want, self.stamp = n, time.monotonic()
            self.cond.notify_all()
            while len(self.buf) < n:
                board.alive = time.monotonic()
                if board.abort:
                    raise Failed("aborted")
                if self.ended:
                    raise Failed("upload ended early")
                if time.monotonic() - self.stamp > board.upload_s:
                    raise Failed("upload stalled")
                self.cond.wait(TICK_S)
            data, self.buf, self.want = self.buf, b"", 0
            return data

    def push(self, data):
        """nor_write_data(): None if more is wanted, else the HTTP status
        that the request is answered with, 0 for no answer at all"""
        end = time.monotonic() + ROOM_S     # one limit, however often it waits
        with self.cond:
            self.left -= len(data)      # what the sender owes behind data
            while self.code is None:
                room = self.want - len(self.buf)
                if data and room:
                    self.buf, data = self.buf + data[:room], data[room:]
                    self.stamp = time.monotonic()
                    self.cond.notify_all()
                elif not data and self.left:
                    return None
                elif time.monotonic() >= end:
                    return 503 if data else 202     # no room; a slow end
                else:
                    self.cond.wait(end - time.monotonic())
            return self.code

    def next(self):
        """nor_write_next(): the size and the offset of the write that
        takes data and the bytes of it that have come, or None"""
        with self.cond:
            if self.code is None and not self.ended and self.left:
                return self.size, self.offset, self.size - self.left
            return None

    def close(self, code):
        """nor_in_close(): the write takes no more data"""
        with self.cond:
            self.code = code
            self.cond.notify_all()


class Board:
    """The BMC, as src/nor.c: one job at a time, in a thread of its own"""

    def __init__(self, args, faults, flash, console):
        self.id, self.rate = args.id, args.rate
        self.upload_s = args.upload_wait
        self.f, self.flash = faults, flash
        self.auth = "Basic " + base64.b64encode(
            b"admin:" + args.password.encode()).decode()
        self.lock = threading.Lock()    # jobs start and end under it
        self.console = console  # the BMC's end of it
        self.late = None        # log lines that wait for a shell command,
        self.out = threading.Lock()     # and what they wait under
        self.down = 0.0         # a BMC that resets: no answer before then
        self.jobs = 0           # started
        self.sectors = 0        # finished by writes, for dead=N and the like
        self.written = 0        # of which written
        self.pieces = 0         # requests that came with one, for drop=N
        self.aborts = 0         # that the shell took
        self.posting = False    # a request with an image is on its way
        self.dead = False       # the flash driver has given up
        self.boot()
        if "busy" in faults:
            self.start(hold=float("inf"))

    def boot(self):
        """What a reset of the BMC leaves"""
        self.t0 = self.alive = time.monotonic()
        self.st = dict(BOOTED, host_off="host-on" not in self.f)
        self.abort, self.cold, self.hold = False, "cold" in self.f, False
        self.feed = None        # the write that takes data, or took it last

    def log(self, level, text, module="wallabmc_nor"):
        """A line of the BMC's log on its console, as Zephyr prints one:
        the prompt behind it, and after a command that the shell runs"""
        t = time.monotonic() - self.t0
        stamp = time.strftime("%H:%M:%S", time.gmtime(t))
        if module == "wallabmc_nor":    # src/nor.c names the flash
            text = f"{self.st['flash']}: {text}"
        line = (f"[{stamp}.{int(t * 1000) % 1000:03d},000] "
                f"<{level}> {module}: {text}\r\n").encode() + PROMPT
        with self.out:
            if self.late is None:
                self.console.write(line)
            else:
                self.late.append(line)

    def status(self):
        """GET /nor"""
        return dict(self.st, stalled=self.st["state"] != "idle" and
                    time.monotonic() - self.alive > STALL_S)

    def start(self, size=0, offset=0, probe=False, hold=0, feed=None):
        """nor_start(): a job in a thread of its own, or why none starts,
        in the words of nor_start_error()"""
        with self.lock:
            if self.st["state"] != "idle":
                return "a job is already running"
            if "power-busy" in self.f:
                return "host power operation in progress"
            if not self.st["host_off"]:
                return "host is not off"
            self.alive = time.monotonic()
            self.abort = False  # an abort from here on is meant for this job
            self.hold = bool(hold)
            self.st.update(state="starting", size=size, offset=offset,
                           done=0, result="none", error="", crc32="00000000",
                           sectors_written=0, sectors_unchanged=0)
            self.jobs += 1
        threading.Thread(target=self.run, daemon=True, args=(
            size, offset, probe, hold, feed or Feed())).start()
        return None

    def shell(self):
        """The BMC's shell on its console, as Zephyr's on a serial port:
        what is typed is echoed, and Enter runs the line"""
        line = b""
        while True:
            select.select([self.console], [], [])
            keys = self.console.read(256) or b""
            if self.down == float("inf"):
                continue        # a BMC that is gone
            for key in keys:
                if key != ord("\r"):
                    line += bytes([key])
                    self.console.write(bytes([key]))
                    continue
                with self.out:
                    self.late = []
                self.console.write(b"\r\n")
                said = self.command(line.decode(errors="replace").split())
                with self.out:
                    self.console.write(
                        "".join(text + "\r\n" for text in said).encode() +
                        PROMPT + b"".join(self.late))
                    self.late = None
                line = b""

    def command(self, words):
        """A line of the shell: what it prints. The nor commands are
        cmd_nor_status() and the three behind it in src/nor.c"""
        name = " ".join(words[:2])
        if name == "nor status" and "no-service" not in self.f:
            return self.nor_status()
        if name not in ("nor probe", "nor hold", "nor abort") or \
                "no-service" in self.f:
            return [words[0] + ": command not found"] if words else []
        if time.monotonic() < self.down:
            return ["must wait for boot to finish"]
        if name == "nor abort":
            self.abort = True
            self.aborts += 1
            return []
        seconds = 0
        if name == "nor hold":
            with contextlib.suppress(ValueError):
                seconds = int(words[2], 0) if words[2:] else HOLD_S
            if not 1 <= seconds <= HOLD_MAX_S:
                return [f"nor hold failed: 1 to {HOLD_MAX_S} seconds (err=-22)"]
        why = self.start(probe=not seconds, hold=seconds)
        if why:
            return [f"{name} failed: {why} (err=-{ERRNO[why]})"]
        end = time.monotonic() + SHELL_S    # nor_wait()
        while self.st["state"] == "starting" and time.monotonic() < end:
            time.sleep(TICK_S)
        st = self.status()
        if st["state"] == "starting":
            return [f"{name} still {'starting' if seconds else 'running'}, "
                    "see nor status"]
        if seconds:
            return [f"{st['flash']}: held for {seconds} s, nor abort ends it"]
        if st["result"] == "failed":
            return [f"nor probe failed: {st['error']} "
                    f"(err=-{ERRNO.get(st['error'], 5)})"]
        return [flash_line(st)]

    def nor_status(self):
        """cmd_nor_status(): the flash, and its last job"""
        st = self.status()
        err = f"failed: {st['error']} (err=-{ERRNO.get(st['error'], 5)})"
        if st["result"] == "none" and st["state"] == "idle":
            job = "none"
        elif st["size"] == 0 and st["result"] == "failed":
            job = err
        elif st["size"] == 0:
            job = (f"{'hold' if self.hold else 'probe'} "
                   f"{'ok' if st['result'] == 'ok' else 'running'}")
        elif st["result"] == "failed":
            job = (f"{err}, after {st['done']} of {st['size']} bytes, "
                   f"stopped at 0x{st['offset'] + st['done']:x}")
        elif st["result"] == "ok":
            job = (f"ok, {st['size']} bytes, crc32 {st['crc32']}, at "
                   f"0x{st['offset']:x}, {st['sectors_written']} sectors "
                   f"written, {st['sectors_unchanged']} unchanged")
        else:
            job = (f"running, {st['done']} of {st['size']} bytes, at "
                   f"0x{st['offset']:x}")
        return ([f"{st['flash']}: {st['state']}{' (stalled)' * st['stalled']}"
                 f", host {'off' if st['host_off'] else 'on'}"] +
                [flash_line(st)] * bool(st["flash_size"]) +
                ["last job: " + job])

    def reset(self):
        """A BMC that resets, from its boot banner to the end of its boot:
        its shell says to wait meanwhile"""
        self.console.write(b"*** Booting MCUboot sim ***\r\n")
        time.sleep(max(self.down - time.monotonic(), 0))
        self.log("inf", "BMC boot complete", "wallabmc")

    def turned(self):
        """The late-* faults, once: what follows the first upload that the
        BMC turned down, which the look of test-nor.py has it do before
        it types its probe"""
        if self.f.pop("late-hold", None):
            self.start(hold=HOLD_S)
        if self.f.pop("late-host", None):
            self.st["host_off"] = False
        if self.f.pop("late-reset", None):
            # Long enough for that probe to be typed meanwhile
            self.down = time.monotonic() + 3 * RESET_S
            self.boot()
            threading.Thread(target=self.reset, daemon=True).start()

    def power(self, kind):
        """Redfish ComputerSystem.Reset: the HTTP status"""
        on = kind == "On"
        if kind not in ("On", "ForceOff"):
            return 400
        if on and self.st["state"] != "idle" and "interlock" not in self.f:
            self.log("wrn", "Host power on locked out", "wallabmc_power")
            return 503
        if "power-busy" in self.f:
            return 503
        self.st["host_off"] = not on
        return 204

    def run(self, size, offset, probe, hold, feed):
        """nor_job(): the job, its result, and the flash given back"""
        st, error = self.st, None
        try:
            if hold:
                st["state"] = "holding"     # nor_hold(): only the mux turns
                self.log("inf", f"held for {hold} s")
                end = time.monotonic() + hold
                while time.monotonic() < end and not self.abort:
                    self.alive = time.monotonic()
                    time.sleep(TICK_S)
                if self.abort:
                    raise Failed("aborted")
            else:
                self.open(probe)
                if not probe:
                    self.receive(size, offset, feed)
        except Failed as e:
            error = str(e)
            self.log("err", error)
        except Gone:
            return
        if "forget" in self.f:
            at = self.f["forget"]
            self.flash.mem[at] = (self.flash.mem[at] + 1) % 256
        st["error"], st["result"] = error or "", "failed" if error else "ok"
        # Last and in one step, as nor_in_close(): a sender that still
        # waits can write again at once, and no new job comes between
        with self.lock:
            st["state"] = "idle"
            feed.close(200 if not error else 413 if error == BEYOND else 500)

    def open(self, probe):
        """nor_open(): the flash driver started, the ID read and checked"""
        st, sectors = self.st, self.flash.size // SECTOR
        st["flash_size"], st["flash_id"] = 0, ""
        cold, self.cold = self.cold, False
        if cold or "no-flash" in self.f:
            raise Failed("no flash")
        if self.dead:
            raise Failed("read failed")
        self.read_id()
        if 1 << int(self.id[4:], 16) != self.flash.size:
            raise Failed("unsupported flash")   # by the capacity in the ID
        st["flash_size"] = self.flash.size
        if probe:
            self.log("inf", f"a flash of {sectors} sectors answers")

    def read_id(self):
        """nor_read_id(): an ID that starts 00 or ff is no flash's"""
        ident = "000000" if self.flash.lost else self.id
        self.st["flash_id"] = " ".join(ident[i:i + 2] for i in (0, 2, 4))
        if ident[:2] in ("00", "ff"):
            raise Failed("no flash")

    def receive(self, size, offset, feed):
        """nor_receive(): the image, a sector at a time as it arrives; then
        the ID once more, which a flash that stopped answering fails"""
        st = self.st
        if offset > self.flash.size or size > self.flash.size - offset:
            raise Failed(BEYOND)
        st["state"] = "writing"
        self.log("inf", f"writing {size} bytes at 0x{offset:x}")
        off = offset - offset % SECTOR
        skip, crc = offset - off, 0
        while st["done"] < size:
            data = feed.fill(min(size - st["done"], SECTOR - skip), self)
            crc = zlib.crc32(data, crc)
            self.counted(off, feed)
            wrote = self.sector(off, skip, data)
            time.sleep(wrote * SECTOR / 1024 / self.rate)   # --rate
            st["sectors_written" if wrote else "sectors_unchanged"] += 1
            self.written += wrote
            self.sectors += 1
            st["done"] += len(data)
            if "rxerr" in self.f and st["done"] % MIB < len(data):
                self.log("err", "Failed to obtain RX buffer", "eth_stm32_hal")
            off, skip = off + SECTOR, 0
        st["crc32"] = "%08x" % crc
        self.read_id()
        self.log("inf", "wrote %d bytes, crc32 %08x, at 0x%x, %d sectors "
                 "written, %d unchanged" % (size, crc, offset,
                 st["sectors_written"], st["sectors_unchanged"]))

    def counted(self, off, feed):
        """The faults that act after N sectors, before the next one"""
        f, n = self.f, self.sectors
        if f.get("gone") == n:
            # Nothing answers from here on. The port stays this board's:
            # a new one in its place would answer for it
            self.down = float("inf")
            feed.close(0)
        if n in (f.get("gone"), f.get("stall")):
            raise Gone          # no thread, and the job keeps its state
        if f.get("reset") == n:
            del f["reset"]      # once
            self.down = time.monotonic() + RESET_S
            self.boot()
            feed.close(0)       # the BMC knows of no sender any more
            self.reset()
            raise Gone
        if f.get("odd") == n:
            raise Failed("odd failure")     # which src/nor.c does not have
        self.flash.lost |= f.get("lost") == n
        if self.dead or f.get("dead") == n:
            self.dead = True
            self.log("err", f"read at 0x{off:x} failed")
            raise Failed("read failed")

    def sector(self, off, skip, data):
        """nor_sector(): make the sector at off hold data from skip on, and
        around it what the flash holds now. True if it had to be written."""
        flash, end = self.flash, skip + len(data)
        new = flash.read(off, skip) + data + \
            flash.read(off + end, SECTOR - end)
        old = flash.read(off, SECTOR)
        if old == new:
            return False
        if old[:skip] + old[end:] != new[:skip] + new[end:]:
            # A byte that is not the image's differs only if a read went wrong
            self.log("err", f"two reads of 0x{off:x} differ")
            raise Failed("unstable read")
        cells, want = int.from_bytes(old, "big"), int.from_bytes(new, "big")
        flash.write(off, new, cells & want != want)  # erased if a 0 must be 1
        # The flash reports neither a failed erase nor write protection
        if flash.read(off, SECTOR) != new:
            self.log("err", f"verify mismatch at 0x{off:x}")
            raise Failed("verify mismatch")
        return True


class Handler(http.server.BaseHTTPRequestHandler):
    """The BMC's web server: route() takes every request"""

    protocol_version = "HTTP/1.1"
    timeout = IDLE_S

    slots = threading.BoundedSemaphore(CLIENTS)

    def setup(self):
        """A connection waits here, unanswered, while the BMC has three"""
        self.slots.acquire()
        self.born = time.monotonic()
        super().setup()

    def finish(self):
        super().finish()
        self.slots.release()

    def log_message(self, *args):
        pass

    def route(self):
        """The web server's own checks, then the function of the path"""
        board = self.server.board
        if self.born < board.down and not self.path.startswith("/sim/"):
            # A BMC that resets has lost the connections that it had, and
            # takes none until it is back: no answer. /sim is not the BMC's
            self.close_connection = True
            return
        length = self.headers.get("Content-Length", "")
        self.left = int(length) if length.isdigit() else 0
        path = self.path.partition("?")[0]
        method, login, serve = ROUTES.get(path, (None, None, None))
        if path.startswith("/nor") and "no-service" in board.f:
            serve = None
        upload = serve == Handler.upload and self.command == method
        try:
            if not upload:      # which reads its body itself
                self.body, self.left = self.rfile.read(self.left), 0
            if serve is None:
                self.answer(404)
            elif self.command != method:
                self.answer(405)
            elif login and self.headers.get("Authorization") != board.auth:
                self.answer(401)
            else:
                serve(self, board)
        except OSError:
            self.close_connection = True    # the client has gone

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = route

    def answer(self, code, body=None):
        """An answer as the web server sends one for src/redfish.c: in
        chunks. One that does not wait for the request's body lacks the
        chunk that ends an answer, and the connection is closed behind it."""
        head = f"HTTP/1.1 {code}\r\nTransfer-Encoding: chunked\r\n"
        head += 'www-authenticate: Basic realm="BMC"\r\n' * (code == 401)
        if body is None:
            head += "Content-Type: text/html\r\n\r\n"
        else:
            text = json.dumps(body, separators=(",", ":"))
            head += ("content-type: application/json\r\ncache-control: "
                     f"no-cache\r\n\r\n{len(text):x}\r\n{text}\r\n")
        self.close_connection |= self.left > 0
        self.wfile.write((head + "0\r\n\r\n" * (self.left == 0)).encode())

    def field(self, name, default=None):
        """A field of the JSON object that the request brings, or None"""
        try:
            return json.loads(self.body).get(name, default)
        except (ValueError, AttributeError):
            return None

    def upload(self, board):
        """nor_write_handler() of src/redfish.c: the body, an image or one
        piece of it, goes to the job as it arrives, and a request that is
        turned down is answered at once"""
        if board.posting:
            # One upload at a time: the web server's own answer to another,
            # for as long as the first one's request is on its way, whether
            # its job still runs or not
            self.close_connection = True
            return self.wfile.write(b"HTTP/1.1 409 Conflict\r\n\r\n")
        if self.headers.get("Authorization") != board.auth:
            return self.answer(401)
        feed = self.begin(board)
        if not feed:
            return None
        board.posting, code = True, None
        while code is None and self.left:
            try:
                piece = self.rfile.read1(min(SECTOR, self.left))
            except OSError:
                piece = b""     # silent for IDLE_S
            self.left -= len(piece)
            code = feed.push(piece) if piece else 0
        board.posting = False
        if code is None:        # the job has the piece, and waits for the next
            return self.answer(204)
        feed.ended = True       # this sender has no more for the write
        self.close_connection |= code == 0  # gone or reset: no answer
        return code and self.answer(code, board.status())

    def begin(self, board):
        """What nor_write_handler() does with the headers of a request: the
        write that the body is for, which a piece that is not the first
        goes on with and anything else starts. None for a request that is
        turned down: it has its answer, and the log its line"""
        def refuse(code, why):
            board.log("err", "NOR write: " + why, "redfish_app")
            self.answer(code, board.status())
            board.turned()
        size, query = self.left, QUERY.fullmatch(self.path)
        rng = self.headers.get("Content-Range")
        board.pieces += rng is not None
        if rng is not None and board.pieces == board.f.get("drop"):
            self.close_connection = True    # lost on its way: no answer
            return None
        if not query:
            return refuse(400, "Bad query")
        if len(rng or "") > HEADER:
            return refuse(400, f"Header dropped, longer than {HEADER} "
                          "characters? It may be a Content-Range")
        if size == 0:
            return refuse(411, "No content-length")
        found = RANGE.fullmatch(
            f"bytes 0-{size - 1}/{size}" if rng is None else rng)
        at, last, total = map(int, found.groups()) if found else (1, 0, 0)
        if not at <= last < total:
            return refuse(416, "Bad content-range")
        if size != last - at + 1:
            return refuse(400, "Content-range does not match the "
                          "content-length")
        # More than any flash has is still a number: the job turns it down
        offset, feed = min(int(query[2] or "0", 0), 0xffffffff), board.feed
        if at:
            # The next piece of the write that is under way, or of none
            if not feed or feed.next() != (total, offset, at):
                return refuse(409, f"Piece at {at} of {total} out of order")
            return feed
        was = feed and feed.next()
        if was:
            # One in pieces is under way: it is given up for the new image
            board.log("wrn", f"NOR write: Given up at {was[2]} of {was[0]} "
                      "bytes", "redfish_app")
            feed.ended = True
            end = time.monotonic() + GIVEN_UP_S     # nor_wait_idle()
            while board.st["state"] != "idle" and time.monotonic() < end:
                time.sleep(TICK_S)
        feed = Feed(min(total, 0xffffffff), offset)
        why = board.start(feed.size, offset, feed=feed)
        if why:     # nor_start_status(): 503 for a host power operation
            return self.answer(503 if "power" in why else 409, board.status())
        board.feed = feed
        return feed


SYSTEM = "/redfish/v1/Systems/system"
RESET = SYSTEM + "/Actions/ComputerSystem.Reset"
# Path: its method, whether the web server asks for the admin's login (an
# upload asks for it itself, in an answer of its own), and its function
ROUTES = {
    "/": ("GET", False, lambda h, b: h.answer(200)),    # the web interface
    # Not the BMC's: what this board did, for run_nor_selftest.py
    "/sim/state": ("GET", False, lambda h, b: h.answer(200, {
        "jobs": b.jobs, "host_on": not b.st["host_off"],
        "state": b.st["state"], "written": b.written,
        "erased": b.flash.erased, "aborts": b.aborts})),
    "/nor": ("GET", True, lambda h, b: h.answer(200, b.status())),
    "/nor/write": ("POST", False, Handler.upload),
    "/redfish/v1/Managers/bmc": ("GET", True, lambda h, b: h.answer(
        200, {"FirmwareVersion": "sim"})),
    SYSTEM: ("GET", True, lambda h, b: h.answer(200, {
        "PowerRestorePolicy": "AlwaysOff",
        "PowerState": "Off" if b.st["host_off"] else "On"})),
    RESET: ("POST", True, lambda h, b: h.answer(b.power(h.field("ResetType"))))}


def main():
    ap = argparse.ArgumentParser(
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="A simulated board with the boot flash writer. It "
                    "prints the name of its console, a pseudo-terminal for "
                    "the --tty of test-nor.py, and then its address.",
        epilog="A FAULT is one of:\n" + "\n".join(
            f"  {name:<13} {text}" for name, text in FAULTS.items()))
    opt = ap.add_argument
    opt("faults", nargs="*", metavar="FAULT")
    opt("--http", type=int, default=8026, metavar="PORT",
        help="the port to serve on (8026; 0: any free one)")
    opt("--password", default="sim", metavar="PW", help="admin password (sim)")
    opt("--flash", metavar="FILE", help="keep the flash in FILE")
    opt("--id", metavar="HEX6",
        help="the flash's JEDEC ID (c220 and the capacity: c22018)")
    opt("--size", type=int, default=16 * MIB, metavar="BYTES",
        help="the flash's size, a power of two (16777216)")
    opt("--rate", type=float, default=65536, metavar="KIB_PER_S",
        help="kilobytes that the flash writes in a second (65536)")
    opt("--upload-wait", type=float, default=UPLOAD_S, metavar="S",
        help="seconds that a write waits for its next data (60)")
    a = ap.parse_args()
    a.id = (a.id or "c220%02x" % (a.size.bit_length() - 1)).lower()
    # A pseudo-terminal that is the BMC's console: the slave end stays open
    master, slave = os.openpty()
    tty.setraw(slave)
    os.set_blocking(master, False)
    try:
        if a.size < SECTOR or a.size > 256 * MIB or a.size & (a.size - 1):
            raise ValueError("--size is a power of two, 4096 to 268435456")
        if not re.fullmatch("[0-9a-f]{6}", a.id) or \
                not min(a.rate, a.upload_wait) > 0:
            raise ValueError("--id is six hexadecimal digits, --rate and "
                             "--upload-wait above 0")
        faults = parse_faults(a.faults, a.size)
        flash = Flash(a.size, a.flash, faults)
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", a.http), Handler)
        srv.board = Board(a, faults, flash, open(master, "r+b", buffering=0))
    except (ValueError, OSError, OverflowError) as e:
        ap.error(str(e))
    threading.Thread(target=srv.board.shell, daemon=True).start()
    print(f"console {os.ttyname(slave)}", flush=True)
    print(f"Boot flash writer on http://127.0.0.1:{srv.server_address[1]}, "
          f"password {a.password}", flush=True)
    with contextlib.suppress(KeyboardInterrupt):
        srv.serve_forever()


if __name__ == "__main__":
    main()
