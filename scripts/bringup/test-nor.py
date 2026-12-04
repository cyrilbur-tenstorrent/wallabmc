#!/usr/bin/env python3
# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Validate the boot flash path of a board through its BMC.

docs/nor-slt.md is the procedure: read it first. The test starts jobs of
the BMC's boot flash writer (src/nor.c) on a board whose host is off. It
sends test data for every sector of the flash over the network, and it
types its probes, holds and aborts in the BMC's shell, on the serial
console that --tty names. It compares what the BMC reports with what was
sent, and under a failure it says what that means for the board. THE
FLASH IS OVERWRITTEN. Each test is one function, t_NAME(), and TESTS is
the table of them.
"""
import argparse
import base64
import collections
import getpass
import hashlib
import json
import os
import re
import select
import socket
import ssl
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import urllib.parse
import zlib
from http.client import HTTPConnection, HTTPException, HTTPSConnection

NOR_WRITE = os.path.join(os.path.dirname(__file__), "..", "nor-write.py")
POWER = "/redfish/v1/Systems/system/Actions/ComputerSystem.Reset"
MIB = 1024 * 1024
SECTOR = 4096       # what the flash erases: the BMC writes one at a time
PIECE = 3072        # bytes per send(): one TLS record, the BMC takes 4096
SLT = ("c2 20 18", 16 * MIB)    # the flash of an Atlantis SLT: ID, bytes
NETERR = (OSError, HTTPException, ValueError)   # how a request can die
# The job errors of one sector that refused its data: a test steps over it
REFUSALS = ("verify mismatch", "unstable read")
RESEND = 8          # refused sectors of a test that are sent once more
GIVE_UP = 200       # refused sectors after which a test gives up
SHOWN = 12          # refused ranges in a result line; the log has all
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")     # colours on the console
BOOT = r"\*\*\* Booting |BMC boot complete"     # there: a BMC that boots
RXERR = "Failed to obtain RX buffer"    # and its Ethernet driver in need
# And what its shell answers to nor probe or nor hold, as src/nor.c has
# it: the flash, the hold, a job that still runs, or an error. Group 1 is
# the error of a job or the reason why none started; group 2, that the BMC
# has not finished its boot
SHELL = (r"flash: .*, \d+ sectors \(\d+ MiB\)|held for \d+ s, nor abort|"
         r"nor \w+ still \w+, see|nor \w+ failed: (.*) \(err=|"
         r"(must wait for boot to finish)")
# Every time limit, in seconds
ANSWER_S = 20       # for the BMC to answer a request
POWER_S = 40        # for it to answer a host power request
UPLOAD_S = 60       # for it to take the next piece of an upload
POLL_S = 0.5        # between two looks at a job
GONE_S = 20         # a BMC that resets answers again within this
STALL_S = 30        # a job that stays stalled this long stops the run
BUSY_S = 45         # the look waits this long for somebody else's job
COLD_S = 2          # between the two probes of a look that found no flash
TURNED_DOWN_S = 2   # the BMC keeps a connection that it closed for 1.5 s
TTY_S = 5           # the console must show what the look has the BMC log
SHELL_S = 40        # the BMC's shell waits 30 s for a probe, then answers
LATE_S = 1.2        # the BMC's log thread prints late
HOLD_S = 600        # the longest hold that the BMC takes
CLIENT_S = 600      # one run of nor-write.py
PACE_S = 0.02       # between the pieces of the upload that abort stops
FETCH_S = 0.3       # between two fetches of soak
SLOW_S = 3          # an answer of soak that took too long


class Fail(Exception):
    """A test failed or a run cannot start; key: its entry of EXPLAIN or None"""

    def __init__(self, text, key="log"):
        super().__init__(text)
        self.key = key


class Skip(Exception):
    """A test that cannot run here: nothing failed"""


# What is printed under a failure, by name: what it means, what to check,
# the state of the board now, and the heading of docs/nor-slt.md that says
# more (STEPS for the entries of SETUP, else HOW). The texts give no pin
# number and no designator of a part: that document has them.
STEPS, HOW = "The steps", "When a test fails"
STEP2, STEP4 = "Step 2: check that the flash answers", \
    "Step 4: power cycle and reread"
CLIENTS = ("The BMC serves three clients at a time: close its web interface "
           "and other tools, then run this again.")
EXPLAIN = {
    "unreachable": dict(
        means="Nothing answers at the address: the BMC has no power, is not "
              "on the network, has another address or is still booting.",
        check=["The board's power and its network cable; `ping ADDRESS`.",
               "The BMC's console prints `Address: a.b.c.d` when it has one. "
               "A BMC without HTTPS wants http:// before the address.",
               CLIENTS]),
    "login": dict(
        means="The BMC does not take the password (HTTP 401): it wants the "
              "password of its user admin.",
        check=["--password-file F names a file that holds the password.",
               "`config bmc password PASSWORD` in its shell sets one."]),
    "no-service": dict(
        means="The BMC has no /nor (HTTP 404): its firmware was built "
              "without the boot flash writer.",
        check=["Of the Atlantis images, atlantis_slt_mcu has the writer.",
               "`nor status` in the BMC's shell fails on such an image."]),
    "host-on": dict(
        means="The host is not off. The BMC takes the boot flash only while "
              "the host is off, and keeps it off for as long as a job runs.",
        check=["`power off` in the BMC's shell, then run this again.",
               "A host that is on after every reset of the BMC has auto "
               "power-on enabled: `config host auto_poweron disable`."],
        now="If this run wrote before, the host may have started from that."),
    "busy": dict(
        means="The BMC did not take the job: another job has the flash, or a "
              "host power operation is in progress.",
        check=["`nor status` in the BMC's shell says what runs; `nor abort` "
               "stops it. Let another client finish.",
               "A power operation is over in seconds: run this again."]),
    "tty": dict(
        means="The console of --tty shows nothing of this BMC: the BMC logs "
              "a request that it turns down, one was sent, and no such line "
              "came there within 5 s. Or its shell did not answer a command "
              "that was typed there, or the port was lost in mid-run.",
        check=["Is it the console of this BMC, at 115200 baud?",
               "Close other programs that read the same port."]),
    "part": dict(
        means="A flash answers and the BMC can write it, but it is not the "
              "flash of an Atlantis SLT: ID c2 20 18, 16 MiB.",
        check=["The stand-in wants --nucleo, the firmware under QEMU --qemu.",
               "An ID that changes between runs is the signals, not a part."],
        now="Nothing was written.", see=STEP2),
    "no-flash": dict(
        means="No flash answered the BMC. A mux that did not turn and a "
              "flash that is not there look the same from here.",
        check=["The ID in the line above: none means that the flash driver "
               "could not start, all 00 that nothing drives the flash's data "
               "line, all ff that the line is held high.",
               "`test-nor.py --tty DEV BMC hold` turns the mux for a meter: "
               "step 1.",
               "After the host has run, cycle the board's power and probe."],
        now="Nothing was written.", see=STEP2),
    "cold": dict(
        means="No flash answered the first probe and one answered the next. "
              "Only the first probe or write after a boot of the BMC can fail "
              "so: the mux turns before the flash driver has started, and "
              "until then only a pull-up holds the flash's chip select.",
        check=["The pull-up of the flash's chip select: a chip select that "
               "floats until the BMC drives it can upset the flash.",
               "Does the first probe fail after every reset of the BMC?"],
        now="A finding, not a stop: the run goes on.", see=STEP2),
    "unsupported": dict(
        means="A flash answers, but not one that the BMC writes: the size in "
              "its ID is not the firmware's, or it has no 4 KiB erase.",
        check=["The ID in the line above, against the part on the board.",
               "An ID that changes between runs is the signals, not a part."],
        now="Nothing was written.", see=STEP2),
    "protected": dict(
        means="The flash takes commands and keeps no data, or none reads "
              "back right: the two look the same. No sector was written in "
              "this run, and its last sector refused the data too.",
        check=["The block protection bits of the flash: the BMC never writes "
               "the flash's status register, so bits that are set stay set.",
               "The flash's write-protect and reset pins during a write.",
               "Bad signals read back wrong as well: see unstable."],
        now="A flash that is protected holds what it held. One that is not "
            "holds neither old data nor new in the sectors that were tried."),
    "cells": dict(
        means="Sectors refuse the data, twice in a pass, while others take "
              "it: cells that do not program or erase, or a protected range.",
        check=["Run the test again: the same sectors every time are the "
               "flash, other sectors every time are the signals.",
               "The result line and the log have the sectors."],
        now="A refused sector may hold neither the old data nor the new."),
    "unstable": dict(
        means="The flash did not read or write the same way twice: a sector "
              "refused the data and then took it, or two reads differed. "
              "Faults that move are the signals, not the flash's cells.",
        check=["Build the firmware with nor_slow.overlay, the flash at 1 MHz: "
               "a board that passes with it has a problem of its signals.",
               "Run the test again and compare where it fails."],
        now="A sector refused twice may hold neither old data nor new."),
    "changed": dict(
        means="Sectors did not hold the data that was written to them "
              "before, and the BMC has written them again. The flash lost "
              "data, or one read went wrong: the two look the same.",
        check=["For reread: was unique the last test that wrote the flash?",
               "Run `test-nor.py --tty DEV BMC unique reread`: sectors that "
               "differ in other places each time point at the signals, not "
               "the flash."],
        now="The BMC has written those sectors again.", see=STEP4),
    "driver": dict(
        means="The BMC's flash driver reported an error, or the flash that "
              "answered at the start no longer does. A driver that has given "
              "up fails every job until the BMC is reset.",
        check=["Reset the BMC before anything else, then probe.",
               "soak tests for a flash controller that stalls under load."],
        now="The sector in progress may be erased or half programmed."),
    "upload": dict(
        means="The data did not reach the BMC whole: the connection was cut, "
              "nothing came for too long, somebody aborted the job, or the "
              "flash took no data for 5 s (HTTP 503).",
        check=["The network between this computer and the BMC.",
               "Is somebody else at this BMC? `nor abort` stops any job."],
        now="The flash holds the sectors that were finished."),
    "stalled": dict(
        means="The job stands still: the flash driver waits for the flash to "
              "be ready, without a time limit. `nor abort` does not end it.",
        check=["Before the reset, with a scope: the flash's data output, "
               "which the driver keeps asking.",
               "Only a reset of the BMC ends the job. See first that auto "
               "power-on is disabled: `config show`."],
        now="Until the reset the BMC has the flash and refuses host power on."),
    "reset": dict(
        means="The BMC reset in the middle of the test: it knows of no job "
              "where one was running, or its console shows it boot.",
        check=["On its console, `Rebooting BMC` before the boot banner is the "
               "firmware's own reset; nothing before it, the button or supply.",
               "Is the host off? A BMC with auto power-on powers it on."],
        now="The reset gave the flash back; a sector may be half programmed."),
    "gone": dict(
        means="The BMC stopped answering: it lost its power or its network, "
              "it halted, or it reset and has not come back at this address.",
        check=["The board's power and its network cable; `ping ADDRESS`.",
               "On the BMC's console a boot banner is a reset; `Halting "
               "system` and no banner is a BMC that stays halted.",
               CLIENTS],
        now="A BMC that reset has given the flash back, and powers the host "
            "on if auto power-on is enabled; one that halted still has it."),
    "interlock": dict(
        means="The BMC did not refuse a host power on while it had the "
              "flash: a fault of the firmware, not of the board. The host "
              "and the BMC must never have the flash together.",
        check=["Is the host off now? `power state` in the BMC's shell says, "
               "and `power force-off` turns it off.",
               "The BMC logs `Host power on locked out` when it refuses."],
        now="The test has asked the BMC to power the host off again."),
    "client": dict(
        means="scripts/nor-write.py did not end with its ok line, and the "
              "BMC reports no failed job of its own.",
        check=["The tool's last line is in the result line above.",
               "By hand: `scripts/nor-write.py -k --offset N BMC FILE`."],
        now="The flash may hold part of the tool's data.",
        see="What each test shows"),
    "firmware": dict(
        means="The BMC did something that the test does not expect, and no "
              "error of the flash explains it: the two disagree.",
        check=["Are the test and the firmware of the same tree? The look "
               "prints the firmware's version.",
               "The result line above has what was asked and what came.",
               "From soak: an answer that is late under load is the flash "
               "controller or the BMC's network, not the trees."]),
    "log": dict(
        means="No explanation fits what was seen.",
        check=["The result line above has what the BMC said.",
               "What the BMC printed on its console is beside the log of the "
               "run, in test-nor-console.log."]),
}
# A look that ends in one of these is not ready, which is no failure
SETUP = ("unreachable", "login", "no-service", "host-on", "busy", "tty")
# The explanation for each error that a job of the BMC can end with
ERRORS = {
    "no flash": "no-flash", "unsupported flash": "unsupported",
    "read failed": "driver", "erase failed": "driver", "write failed": "driver",
    "verify mismatch": "cells", "unstable read": "unstable",
    "upload ended early": "upload", "upload stalled": "upload",
    "aborted": "upload", "image beyond the flash": "firmware"}
# And for what the BMC's shell says where it starts no job
TURNED_DOWN = {
    "a job is already running": "busy", "host is not off": "host-on",
    "host power operation in progress": "busy",
    "boot flash writer not initialised": "firmware",
    "must wait for boot to finish": "reset"}
assert set(ERRORS.values()) | set(TURNED_DOWN.values()) | set(SETUP) <= \
    set(EXPLAIN)


def pick(st, code=None):
    """The name of the explanation for a request that the BMC turned down
    with the HTTP status code, or for the job that st says failed"""
    if code == 409:
        return "busy" if st["host_off"] else "host-on"
    if code is not None:
        return {401: "login", 404: "no-service", 503: "busy"}.get(
            code, "firmware")
    if st["result"] == "none":
        return "reset"      # only a boot leaves the BMC with no job
    if st["error"] == "no flash" and st["done"]:
        return "unstable"   # it answered before the job's first sector
    return ERRORS.get(st["error"], "log")


def clock(seconds):
    """Seconds as 1:05"""
    return f"{int(seconds) // 60}:{int(seconds) % 60:02d}"


class Run:
    """What one run knows, and its two outputs: the terminal and the log"""

    def __init__(self, args, logpath):
        self.args, self.logpath = args, logpath
        self.nucleo = args.nucleo or args.qemu      # not an SLT: --qemu too
        self.log = open(logpath, "a")
        self.shown, self.drawn = 0, 0.0     # the progress line: width, when
        self.test, self.began = "look", time.monotonic()    # what runs now
        self.bmc = self.con = None
        self.size = 0           # bytes of the flash; 0 until a probe
        self.flash = ""         # the flash in words, as the look found it
        self.wrote = 0          # sectors that the BMC wrote in this run
        self.holds = None       # what this run left in the flash
        self.last = None        # the BMC's status behind the last write
        self.explained = {}     # explanation: the test it stands under
        self.stop = None        # why no further test is run

    def say(self, line, show=True):
        """A line for the terminal and the log; show=False: the log only"""
        if show:    # over the progress line, if one is there
            print("\r" * bool(self.shown) + line.ljust(self.shown), flush=True)
            self.shown = 0
        self.log.write(line + "\n")
        self.log.flush()

    def tell(self, first, text, hang=8):
        """A paragraph: first, text wrapped behind it, the rest hanging"""
        for line in textwrap.wrap(text, 100, initial_indent=first,
                                  subsequent_indent=" " * hang,
                                  break_on_hyphens=False) or [first.rstrip()]:
            self.say(line)

    def step(self, what=""):
        """On a terminal: what the test does now, redrawn in place"""
        if sys.stdout.isatty() and time.monotonic() - self.drawn >= POLL_S:
            self.drawn = time.monotonic()
            line = f"RUN  {self.test} {what}"[:os.get_terminal_size()[0] - 1]
            print("\r" + line.ljust(self.shown), end="\r", flush=True)
            self.shown = len(line)


def explain(x, key, test=None, logged=()):
    """Under a failure: the console's lines, then the entry key of EXPLAIN"""
    entry = EXPLAIN[key]
    for line in logged:
        x.tell("     Its console: ", line, 9)
    if key in x.explained:
        return x.say(f"     What it means ({key}): as under "
                     f"{x.explained[key]}, above.")
    x.explained[key] = test
    x.tell(f"     What it means ({key}): ", entry["means"], 9)
    x.say("     What to check:")
    for check in entry["check"]:
        x.tell("       - ", check, 9)
    if "now" in entry:
        x.tell("     Now: ", entry["now"], 9)
    see = entry.get("see", STEPS if key in SETUP else HOW)
    x.say(f"     See: docs/nor-slt.md, \"{see}\"")


class Console:
    """The BMC's serial console of --tty: read and logged, and where the
    commands of a probe, a hold and an abort are typed in the BMC's shell"""

    def __init__(self, port, logpath):
        import serial           # pyserial: --help and --list need none
        self.port = serial.Serial(baudrate=115200, timeout=POLL_S)
        self.port.port = port
        self.port.dtr = self.port.rts = False   # a board may reset on them
        self.port.open()
        self.log = open(logpath, "a")
        self.text = ""
        self.lost = None        # why nothing more is read, once that is so
        threading.Thread(target=self.read, daemon=True).start()

    def read(self):
        """The thread that reads: it ends when the port is lost"""
        while True:
            try:
                new = self.port.read(4096).decode("utf-8", "replace")
            except OSError as e:    # unplugged, or another program has it
                self.lost = str(e)
                return
            self.text += ANSI.sub("", new).replace("\r", "")
            self.log.write(new)
            self.log.flush()

    def since(self, mark, pattern):
        """The lines after mark that match pattern, without the prompt"""
        return [line.replace("uart:~$ ", "").strip() for line in
                self.text[mark:].split("\n") if re.search(pattern, line)]

    def wait(self, mark, pattern, seconds):
        """The first of those lines, or None if none comes in seconds"""
        end = time.monotonic() + seconds
        while not self.since(mark, pattern) and time.monotonic() < end:
            time.sleep(POLL_S)
        return (self.since(mark, pattern) or [None])[0]

    def type(self, command):
        """Type a command in the BMC's shell: the mark of what it prints"""
        mark = len(self.text)
        try:
            self.port.write(command.encode() + b"\r")
        except OSError as e:    # unplugged
            raise Fail(f"`{command}` on the console: {e}", "tty") from None
        return mark


def answer(c):
    """The BMC's answer to an upload: HTTP status, flash status, or Nones"""
    code, body = None, b""
    try:
        r = c.getresponse()
        code = r.status
        for piece in iter(lambda: r.read1(4096), b""):
            body += piece
    except NETERR:
        pass    # an early answer has no end: the BMC closes behind it
    try:
        return code, json.loads(body)
    except ValueError:
        return code, None


class Bmc:
    """The BMC's HTTP server. Its certificate is not checked: it is its own."""

    def __init__(self, url, password):
        self.host, self.port = url.hostname, url.port
        self.auth = "Basic " + base64.b64encode(
            b"admin:" + password.encode()).decode()
        self.tls = self.keep = None
        if url.scheme == "https":
            self.tls = ssl.create_default_context()
            self.tls.check_hostname = False
            self.tls.verify_mode = ssl.CERT_NONE

    def connection(self, timeout=ANSWER_S):
        if self.tls:
            return HTTPSConnection(self.host, self.port, timeout=timeout,
                                   context=self.tls)
        return HTTPConnection(self.host, self.port, timeout=timeout)

    def request(self, method, path, body=None, timeout=ANSWER_S, c=None):
        """One request, body as JSON: the HTTP status and the answer's body"""
        own = c is None
        c = c or self.connection(timeout)
        try:
            c.request(method, path, headers={"Authorization": self.auth},
                      body=None if body is None else json.dumps(body))
            r = c.getresponse()
            return r.status, r.read()
        finally:
            if own:
                c.close()

    def post(self, path, body=None, timeout=ANSWER_S):
        """POST, with the body that every endpoint wants: the HTTP status"""
        return self.request("POST", path, body or {}, timeout)[0]

    def status(self):
        """GET /nor, on a connection that is kept: no TLS handshake each time"""
        try:
            self.keep = self.keep or self.connection()
            code, body = self.request("GET", "/nor", c=self.keep)
        except NETERR:      # the BMC closes a connection that is idle long
            self.keep.close()
            self.keep = self.connection()
            code, body = self.request("GET", "/nor", c=self.keep)
        if code == 308 and not self.tls:
            raise Fail("the BMC serves HTTPS only: leave out http://", None)
        if code != 200:
            raise Fail(f"GET /nor: HTTP {code}", pick(None, code))
        return json.loads(body)

    def upload(self, data, offset, each=None, pace=0, piece=PIECE, rng=None,
               c=None):
        """POST /nor/write with data as its body, in pieces of one TLS
        record each; each(bytes sent) is called after every piece. rng: the
        Content-Range of a request that brings one part of an image; c: the
        connection that the parts share, which an answer of 204 keeps"""
        c = c or self.connection(UPLOAD_S)
        try:
            if not c.sock:
                c.connect()
            # Small, so that what was sent says what the BMC has
            c.sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 64 * 1024)
            c.putrequest("POST", f"/nor/write?offset={offset}")
            c.putheader("Content-Length", len(data))
            c.putheader("Authorization", self.auth)
            if rng:
                c.putheader("Content-Range", rng)
            c.endheaders()
            for sent in range(0, len(data), piece):
                # An early answer turns the data down; the BMC sends no other
                if getattr(c.sock, "pending", int)() or \
                        select.select([c.sock], [], [], 0)[0]:
                    break
                c.send(data[sent:sent + piece])
                if each:
                    each(min(sent + piece, len(data)))
                time.sleep(pace)
        except OSError:
            pass    # closed by the BMC behind its answer, or no connection
        code, st = answer(c) if c.sock else (None, None)
        if code != 204:
            c.close()
        if code is None or code >= 400:
            time.sleep(TURNED_DOWN_S)   # the BMC still has the connection
        return code, st


def flash(st):
    """The flash as the last probe or write found it, in words"""
    size = st["flash_size"]
    return f"{st['flash_id'] or 'no ID'}, {size} bytes" + (
        f" ({size // MIB} MiB)" if size >= MIB else "")


def failed(st, what=""):
    """The Fail for a job that the BMC's status st says did not end ok"""
    if st["result"] == "none":
        return Fail(what + "the BMC knows of no job where one was running: "
                    "it has reset", "reset")
    text = f"{what}the BMC says: {st['error']}"
    if st["size"]:      # in the first sector that is not finished
        text += f", at {st['offset'] + st['done']:#x}"
    if st["error"] in ("no flash", "unsupported flash"):
        text += f" (the ID read: {st['flash_id'] or 'none'})"
    if st.get("http") == 503:   # how the BMC answered the job's upload
        text += "; the flash took no data for 5 s (HTTP 503)"
    return Fail(text, pick(st))


def settle(x, st=None, until="idle"):
    """Wait for the job to be over, or in the state until: its status (st,
    where the caller has it). A silent BMC gets GONE_S, as one that resets."""
    silent = stalled = None
    while True:
        now = time.monotonic()
        try:
            st = st or x.bmc.status()
            silent = None
        except NETERR:
            silent = silent or now
            if now - silent > GONE_S:
                raise
        if st and st["state"] in ("idle", until):
            return st
        stalled = (stalled or now) if st and st["stalled"] else None
        if stalled and now - stalled > STALL_S:
            x.stop = "a job is stuck in the BMC"
            raise Fail(f"the job is {st['state']} and stands still: the BMC "
                       f"has reported it stalled for {STALL_S} s", "stalled")
        st = None
        time.sleep(POLL_S)


def start(x, command):
    """Type nor probe or nor hold in the BMC's shell, which must start the
    job: back once the shell has answered, a probe over and a hold begun"""
    said = x.con.wait(x.con.type(command), SHELL, SHELL_S)
    if not said:
        raise Fail(f"`{command}` on the console: the BMC's shell gave no "
                   f"answer that the test knows in {SHELL_S} s", "tty")
    found = re.search(SHELL, said)
    why = found[1] or found[2]
    # A job that failed is the caller's to report, from the BMC's status.
    # Any other reason is raised here
    if why and why not in ERRORS:
        raise Fail(f"`{command}` on the console: the BMC says: {why}",
                   TURNED_DOWN.get(why, "firmware"))


def probe(x):
    """One probe, waited for: the BMC's status then, whatever the result"""
    start(x, "nor probe")
    return settle(x)


def abort(x):
    """Type nor abort in the BMC's shell on the way out of a test: it stops
    whatever job runs. Never raises: False where the console is lost"""
    try:
        x.con.type("nor abort")
        return True
    except Fail:
        return False


def write(x, data, offset, each=None, pace=0, piece=PIECE, sent=None):
    """One POST /nor/write and its job, waited for: the BMC's status of it.
    sent: the BMC's answer to the last part of data, where the caller has
    sent data in parts itself"""
    x.holds = "test data"
    code, st = sent or x.bmc.upload(data, offset, each, pace, piece)
    runs = st is not None and st["state"] != "idle"
    st = settle(x, st)
    # No answer that tells of a job, and the status that the write before
    # left: this upload started none
    stale = not runs and code in (None, 400, 503) and st == x.last
    x.last, st = st, dict(st, http=code)
    if st["result"] == "none":
        raise failed(st)
    if stale or code in (401, 409, 411) or \
            (st["size"], st["offset"]) != (len(data), offset):
        raise Fail(f"POST /nor/write at {offset:#x}: " +
                   (f"HTTP {code}" if code else "the connection was lost") +
                   ", and the BMC started no job for it",
                   pick(st, code) if code else "upload")
    x.wrote += st["sectors_written"]
    crc = f"{zlib.crc32(data):08x}"
    if st["result"] == "ok" and st["crc32"] != crc:
        raise Fail(f"the BMC says ok with crc32 {st['crc32']} for data of "
                   f"crc32 {crc}, at {offset:#x}", "upload")
    return st


class Found:
    """What a test found on its way through the flash, in sectors"""
    written = unchanged = taken = 0     # taken: at the second try

    def __init__(self):
        self.refused = []       # the addresses of those that refused data


def unique(size):
    """Data that differs in every 256-byte page: its address, then a hash"""
    return b"".join(
        at.to_bytes(4, "big") + hashlib.shake_256(b"%d" % at).digest(252)
        for at in range(0, size, 256))[:size]


def refusals(x, found, what=""):
    """The Fail of a test that sectors refused, with their ranges"""
    runs = []
    for at in sorted(set(found.refused)):
        if runs and at == runs[-1][1] + 1:
            runs[-1][1] += SECTOR
        else:
            runs.append([at, at + SECTOR - 1])
    runs = [f"{first:#x}-{last:#x}" for first, last in runs]
    x.say("     refused: " + ", ".join(runs), show=False)
    more = f" and {len(runs) - SHOWN} more ranges, all in the log"
    return Fail(f"sectors that refused the data: {len(found.refused)}, " +
                ", ".join(runs[:SHOWN]) + more * (len(runs) > SHOWN) +
                f"; sent once more, {found.taken} of the first "
                f"{min(len(found.refused), RESEND)} took it{what}",
                "unstable" if found.taken else "cells")


def refuse(x, data, bad, found):
    """The sector at bad refused its data: note it, send it once more by
    itself, and raise where the test must not go on"""
    def again(at):
        st = write(x, data[at:at + SECTOR], at)
        found.written += st["sectors_written"]
        if st["result"] != "ok" and st["error"] not in REFUSALS:
            raise failed(st)
        return st["result"] == "ok"
    found.refused.append(bad)
    count = len(found.refused)
    if count <= RESEND and again(bad):
        found.taken += 1
    if count == RESEND and x.wrote == 0 and not again(len(data) - SECTOR):
        # Nothing was written in the whole run, nor is it at the far end
        x.stop = "the flash takes no data"
        raise Fail(f"{refusals(x, found)}; the last sector of the flash "
                   "refused it too, and no sector was written", "protected")
    if count >= GIVE_UP:
        raise Fail(f"{refusals(x, found)}; gave up at {bad:#x}", "cells")


def sweep(x, data, first, end, found):
    """Write data[first:end] in one request. Where a sector refuses its
    data, note it and go on behind it with a new request."""
    at = first
    while at < end:
        def each(sent, at=at):
            left = (time.monotonic() - x.began) * (x.size / (at + sent) - 1)
            x.step(f"{100 * (at + sent) // x.size}%, {at + sent:#x}, "
                   f"{clock(left)} left")
        st = write(x, data[at:end], at, each)
        found.written += st["sectors_written"]
        found.unchanged += st["sectors_unchanged"]
        if st["result"] == "ok":
            return
        if st["error"] not in REFUSALS:
            raise failed(st)
        bad = (at + st["done"]) // SECTOR * SECTOR
        refuse(x, data, bad, found)
        at = bad + SECTOR


def whole(x, data):
    """A pass, data over the whole flash: the detail of its PASS line"""
    mark = len(x.con.text)
    found = Found()
    sweep(x, memoryview(data), 0, len(data), found)
    took = time.monotonic() - x.began
    detail = f"sectors written: {found.written}"
    if found.written:
        detail += f", {1000 * took / found.written:.0f} ms each"
    detail += ("; sectors that held the data already and prove nothing: "
               f"{found.unchanged}") * bool(found.unchanged)
    time.sleep(LATE_S)
    detail += f"; RX buffer errors logged: {len(x.con.since(mark, RXERR))}"
    if found.refused:
        raise refusals(x, found, f" ({detail})")
    return detail


# The tests. Each returns its PASS detail or raises; --list has its docstring
def t_probe(x, arg):
    """probe[:N]: N probes (3). The BMC takes the flash and reads its ID.
    A pass shows the same flash through the mux every time."""
    count = int(arg or "3", 0)
    for i in range(count):
        st = probe(x)
        if st["result"] != "ok":
            raise failed(st, f"probe {i + 1} of {count}: ")
        if flash(st) != x.flash:
            raise Fail(f"probe {i + 1} of {count} found {flash(st)}, and the "
                       f"look {x.flash}", "unstable")
    return f"{count} probes: {x.flash} each time"


def t_interlock(x, arg):
    """A hold, and a real host power on meanwhile, which the BMC must
    refuse. If it does not, the test powers the host off and the run stops."""
    start(x, f"nor hold {2 * POWER_S}")
    try:
        if settle(x, until="holding")["state"] != "holding":
            raise Fail("the hold ended before the flash was held", "firmware")
        code = x.bmc.post(POWER, {"ResetType": "On"}, POWER_S)
        off = x.bmc.status()["host_off"]
    finally:
        abort(x)
    settle(x)
    if code == 503 and off:
        return "Redfish On, the BMC holding the flash: 503, the host stayed off"
    x.stop = "the BMC did not refuse a host power on"
    back = x.bmc.post(POWER, {"ResetType": "ForceOff"}, POWER_S)
    raise Fail(f"Redfish On while the BMC held the flash: HTTP {code} where "
               "503 was expected" + ("" if off else ", and THE HOST WAS ON") +
               f"; the test asked for a power off: HTTP {back}", "interlock")


def t_zero(x, arg):
    """00 over the whole flash, in one request. A pass shows that every
    sector programs: no write protection, no cell stuck at 1."""
    return whole(x, bytes(x.size))


def t_unique(x, arg):
    """Data that differs in every 256-byte page, over the whole flash. A
    pass shows that every sector takes its own data and, after zero, that
    it erases."""
    return whole(x, unique(x.size))


def t_reread(x, arg):
    """The data of unique again, in pieces. A pass shows that nothing had
    to be written: every sector still holds its own data. Run alone after
    a power cycle, it shows that the data survived it."""
    data = memoryview(unique(x.size))
    first, piece = min(64 * 1024, x.size // 64), min(MIB, x.size // 16)
    starts = [0, first] + list(range(piece, x.size, piece))
    found, changed = Found(), []
    for at, end in zip(starts, starts[1:] + [x.size]):
        before = found.written
        sweep(x, data, at, end, found)
        if at == 0 and found.unchanged == 0 and not found.refused:
            raise Fail("the flash does not hold unique's data: no sector of "
                       f"the first piece did, {at:#x}-{end - 1:#x}. The BMC "
                       "has written it; the rest was not compared", "changed")
        if found.written > before:
            changed.append(f"{found.written - before} in {at:#x}-{end - 1:#x}")
    text = ("sectors that differed and were written again: " +
            ", ".join(changed))
    if found.refused:
        raise refusals(x, found, f"; {text}" if changed else "")
    if changed:
        raise Fail(text, "changed")
    return f"nothing was written: all {len(starts)} pieces hold unique's data"


def t_client(x, arg):
    """client[:OFFSET]: scripts/nor-write.py writes random data, a megabyte
    at most, at an offset inside a sector, twice. A pass shows the users'
    tool over the real network; its second run finds nothing to write."""
    size = min(MIB, x.size // 2)
    offset = int(arg, 0) if arg else x.size // 4 + 0x123
    if offset + size > x.size:
        raise Skip(f"{size} bytes at {offset:#x} do not fit this flash")
    x.holds = "test data"
    said = []
    x.bmc.keep.close()      # the BMC has few connections: none stays idle
    with tempfile.TemporaryDirectory(prefix="test-nor-") as tmp:
        for name, content in (("image", os.urandom(size)),
                              ("pw", x.password.encode() + b"\n")):
            with open(os.path.join(tmp, name), "wb") as f:  # tmp is private
                f.write(content)
        cmd = [sys.executable, NOR_WRITE, "--insecure", "--password-file",
               f"{tmp}/pw", "--offset", hex(offset), x.args.bmc, f"{tmp}/image"]
        for which in ("first", "second"):
            r = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=CLIENT_S)
            said.append((r.stdout + r.stderr).strip().split("\n")[-1])
            m = re.match(r"ok, crc32 \w+ \((\d+) sectors written", said[-1])
            if r.returncode != 0 or not m:  # the BMC's job may say why
                st = settle(x)
                mine = (st["offset"], st["result"]) == (offset, "failed")
                raise Fail(f"the {which} run of nor-write.py ended with "
                           f"status {r.returncode} and said: {said[-1]}",
                           pick(st) if mine or st["result"] == "none"
                           else "client")
            x.wrote += int(m.group(1))
    if m.group(1) != "0":
        raise Fail("the second run of nor-write.py wrote sectors that the "
                   f"first had written: {said[1]}", "unstable")
    return f"nor-write.py, {size} bytes at {offset:#x}: {'; then: '.join(said)}"


def t_abort(x, arg):
    """A slow upload, nor abort in the BMC's shell in the middle, then the
    same data whole. A pass shows that the job ends and what was done holds
    its data."""
    data = os.urandom(min(MIB, x.size // 2))
    cut = []

    def each(sent):
        if sent >= len(data) // 2 and not cut:
            cut.append(x.con.type("nor abort"))
            settle(x)       # the BMC acts on an abort between two sectors
    st = write(x, data, 0, each, PACE_S, min(PIECE, len(data) // 16))
    if not cut:
        raise failed(st, "before the middle of the upload, where nor abort "
                     "was to be typed: ")
    if st["result"] != "ok" and st["error"].startswith("upload "):
        raise Fail("`nor abort` was typed in the BMC's shell in the middle "
                   "of the upload and did not end the job, which ended as: "
                   + st["error"], "tty")
    if st["result"] == "ok" or st["error"] != "aborted":
        raise Fail("the job that was aborted in the middle of its upload "
                   f"ended as: {st['error'] or st['result']}",
                   pick(st) if st["result"] != "ok" else "firmware")
    done = st["sectors_written"] + st["sectors_unchanged"]
    again = write(x, data, 0)
    if again["result"] != "ok":
        raise failed(again, "the same data again, whole: ")
    if again["sectors_unchanged"] < done:
        raise Fail(f"sectors done before the abort: {done}; of them, the same "
                   f"data again found {again['sectors_unchanged']} unchanged",
                   "unstable")
    return (f"aborted after {st['done']} of {len(data)} bytes, which the same "
            "data, sent again whole, found unchanged")


def t_pieces(x, arg):
    """An image of 64 KiB at most in four requests on one connection, each
    with a Content-Range, as a browser has to send one, and after the
    first a piece that is not the next. A pass shows that the BMC answers
    204 to a piece that another follows and 409 to one out of its turn,
    and that the write goes on: the flash has the image."""
    step = min(4 * SECTOR, x.size // 8)
    data, c = os.urandom(4 * step), x.bmc.connection(UPLOAD_S)
    x.holds, turn = "test data", (None, None)
    x.bmc.keep.close()      # the BMC has few connections: none stays idle

    def send(at, c=None):
        return x.bmc.upload(data[at:at + step], 0, c=c, rng="bytes "
                            f"{at}-{at + step - 1}/{len(data)}")
    for at in range(0, len(data), step):
        code, st = send(at, c)
        if code != 204:
            break       # the last piece, or one that the BMC did not take
        if at == 0:
            turn = send(2 * step)   # on a connection of its own
    if code == 204:
        c.close()
        raise Fail("the last piece was answered HTTP 204, as a piece that "
                   "another follows", "firmware")
    # A 409 to a piece behind the first, with the status of this image's
    # job, failed: the job ended between two pieces, and that is the news
    if at and code == 409 and st and (st["state"], st["result"], st["size"],
                                      st["offset"]) == ("idle", "failed",
                                                        len(data), 0):
        code = None
    st = write(x, data, 0, sent=(code, st))
    if st["result"] != "ok":
        raise failed(st)
    if turn[0] is None:
        raise Fail("a piece that was not the next got no answer. " + CLIENTS,
                   None)
    if turn[0] != 409 or not turn[1]:
        raise Fail(f"a piece that was not the next: HTTP {turn[0]}, expected "
                   "HTTP 409 with the status of the flash", "firmware")
    return (f"{len(data)} bytes in 4 pieces: 204 for each but the last, 409 "
            "for one out of its turn; sectors written: "
            f"{st['sectors_written']}")


def t_soak(x, arg):
    """soak[:SECONDS]: one-sector writes of changing data in the first
    megabyte for SECONDS (300), while a second thread fetches a page over
    a new connection every 0.3 s. A pass shows that no job fails and none
    takes over 3 s: the flash controller does not stall under load."""
    end = x.began + int(arg or "300", 0)
    came, lost = [], []
    over = threading.Event()
    x.bmc.keep.close()      # the BMC has few connections: none stays idle

    def fetch():
        while not over.wait(FETCH_S):
            try:
                came.append(x.bmc.request("GET", "/")[0])
            except NETERR as e:
                lost.append(e)
    threading.Thread(target=fetch, daemon=True).start()
    count, slowest = 0, 0.0
    try:
        while time.monotonic() < end:
            x.step(f"{clock(end - time.monotonic())} left, {count} writes")
            at = count % (min(MIB, x.size) // SECTOR) * SECTOR
            began = time.monotonic()
            st = write(x, os.urandom(SECTOR), at)
            took = time.monotonic() - began
            if st["result"] != "ok":
                raise failed(st, f"write {count + 1}: ")
            if took > SLOW_S:
                raise Fail(f"write {count + 1}, at {at:#x}, was answered "
                           f"after {took:.1f} s: over {SLOW_S} s", "firmware")
            count, slowest = count + 1, max(slowest, took)
    finally:
        over.set()
    return (f"{count} one-sector writes, the slowest {1000 * slowest:.0f} "
            f"ms; {len(came)} pages fetched meanwhile" +
            f", {len(lost)} did not come" * bool(lost))


def t_erase(x, arg):
    """ff over the whole flash, in one request. A pass shows that every
    sector erases. The flash is left blank."""
    detail = whole(x, b"\xff" * x.size)
    x.holds = "blank"
    return detail


def t_hold(x, arg):
    """hold[:SECONDS]: keeps the mux turned to the BMC for SECONDS (60) and
    leaves the flash alone, for a meter on the mux lines. Needs no flash."""
    seconds = int(arg or "60", 0)
    end, held = x.began + seconds, False
    try:
        while end - time.monotonic() >= POLL_S:
            # The BMC holds the flash for ten minutes at most at a time
            piece = max(1, min(HOLD_S, round(end - time.monotonic())))
            try:
                start(x, f"nor hold {piece}")
            except Fail as e:
                held = held or e.key == "tty"   # typed, and no answer seen
                raise
            held = True
            st = settle(x, until="holding")
            while st["state"] == "holding":
                left = max(end - time.monotonic(), 0)
                x.step(f"measure now, {clock(left)} left")
                time.sleep(POLL_S)
                st = x.bmc.status()
            if st["result"] != "ok":
                raise failed(st, "the hold ended before its time: ")
    finally:
        # After Ctrl-C as well: the mux is not left turned. Not where the
        # BMC's shell said that it took no hold: the job that runs is then
        # another's, and is left alone
        if held:
            abort(x)
    return f"the mux was turned to the BMC for {seconds} s"


# The tests, in the order of a set: name, sets, function, its argument,
# whether it writes the flash, and the seconds it takes on 16 MiB, which
# were the stand-in's on 2026-11-30 with an earlier form of the writer
# (pieces: an estimate, it has not run there)
Test = collections.namedtuple("Test", "name sets run arg writes seconds")
SETS = ["board", "all"]
TESTS = [
    Test("probe", "board all", t_probe, "N", False, 1),
    Test("interlock", "board all", t_interlock, None, False, 2),
    Test("zero", "board all", t_zero, None, True, 136),
    Test("unique", "board all", t_unique, None, True, 314),
    Test("reread", "board all", t_reread, None, True, 69),
    Test("client", "board all", t_client, "OFFSET", True, 20),
    Test("abort", "all", t_abort, None, True, 20),
    Test("pieces", "all", t_pieces, None, True, 4),
    Test("soak", "all", t_soak, "SECONDS", True, 300),
    Test("erase", "board all", t_erase, None, True, 232),
    Test("hold", "", t_hold, "SECONDS", False, 60),
]


def connect(x):
    """What a run needs before it asks the BMC: the password, the console"""
    try:
        if x.args.password_file:
            with open(x.args.password_file) as f:
                x.password = f.read().rstrip("\r\n")
        elif sys.stdin.isatty():
            x.password = getpass.getpass(f"Admin password of {x.host}: ")
        else:
            raise Fail("no password: --password-file F names a file that "
                       "holds it, and there is no terminal to ask on", None)
        x.con = Console(x.args.tty, os.path.join(
            os.path.dirname(x.logpath), "test-nor-console.log"))
    except ImportError:
        raise Fail("--tty needs pyserial: pip install pyserial", None) from None
    except OSError as e:
        raise Fail(str(e), None) from None
    if x.args.url.scheme == "https" and len(x.args.url.netloc) > 47:
        raise Fail("a BMC that serves only HTTPS keeps no Host header of more "
                   "than 47 characters and turns such an upload down: give "
                   "the BMC's address in place of its name", None)
    x.bmc, x.began = Bmc(x.args.url, x.password), time.monotonic()


def fail_look(x, done, e):
    """The result line of a look that found a fault of the flash path"""
    x.tell(f"FAIL look{'':13}{time.monotonic() - x.began:6.1f} s  ", str(e), 32)
    explain(x, e.key, "look")
    done.append(("FAIL", "look"))


def look(x, todo, done):
    """Is the BMC there, the host off, the flash free, the console the
    BMC's, and does the flash answer"""
    def redfish(path, field):
        code, out = x.bmc.request("GET", "/redfish/v1/" + path)
        return json.loads(out).get(field) if code == 200 else None
    st = None
    try:
        st = x.bmc.status()
        x.tell("  ok    ", f"{x.host} answers and takes the password")
        version = redfish("Managers/bmc", "FirmwareVersion")
        auto_on = redfish("Systems/system", "PowerRestorePolicy") == "AlwaysOn"
        while st["state"] != "idle":    # a short job is over soon
            if st["stalled"]:
                raise Fail(f"a job, {st['state']}, stands still", "stalled")
            if time.monotonic() - x.began > BUSY_S:
                raise Fail(f"the flash is {st['state']}, for {BUSY_S} s now: "
                           "somebody else's job", "busy")
            time.sleep(POLL_S)
            st = x.bmc.status()
        if not st["host_off"]:
            raise Fail("the BMC says that the host is not off", "host-on")
        x.tell("  ok    ", f"firmware {version}, flash {st['flash']}: idle, "
               "the host is off")
        # Is the console this BMC's? Asked before anything is typed there:
        # the BMC logs a request that it turns down, as this bad query
        mark = len(x.con.text)
        code = x.bmc.upload(b"\0", "")[0]
        if code is None:
            raise OSError("no answer to POST /nor/write?offset=")
        if code == 409:     # the web server's own, for somebody's upload
            raise Fail("somebody else's upload has the flash", "busy")
        if code != 400:
            raise Fail("POST /nor/write?offset=, which the BMC is to turn "
                       f"down and log: HTTP {code}, expected HTTP 400",
                       "firmware")
        if not x.con.wait(mark, "NOR write: Bad query", TTY_S):
            raise Fail(f"{x.args.tty} shows nothing of this BMC", "tty")
        x.tell("  ok    ", f"the console on {x.args.tty} is this BMC's")
        # The flash driver starts with the first probe or write
        fresh = not (st["flash_size"] or st["flash_id"])
        if fresh:
            x.tell("  note  ", "no flash has answered since the BMC booted")
        if auto_on:
            x.tell("  note  ", "auto power-on is enabled: a BMC that is reset "
                   "powers the host on, whatever the flash holds")
        # No probe for hold alone: it must work where no flash answers
        if any(test.name != "hold" for test, _ in todo):
            first_probe(x, done, fresh)
    except NETERR as e:
        if st is None:
            raise Fail(f"no answer from {x.args.bmc}: {e}",
                       "unreachable") from None
        try:        # it answered before: has it gone, or has it no room?
            x.bmc.status()
        except NETERR:
            raise Fail(f"no more answer from {x.args.bmc}: {e}",
                       "gone") from None
        raise Fail(f"{x.args.bmc} answers on one connection and not on "
                   f"another ({e}). {CLIENTS}", None) from None


def first_probe(x, done, fresh):
    """The look's probe: the flash that the options say must answer. fresh:
    no flash has answered since the BMC booted"""
    st = probe(x)
    if st["result"] == "failed" and st["error"] == "no flash":
        time.sleep(COLD_S)
        first, st = st, probe(x)
        if st["result"] == "ok":
            fail_look(x, done, Fail("the first probe found no flash (the ID "
                                    f"read: {first['flash_id'] or 'none'}), "
                                    f"and one {COLD_S} s later did",
                                    "cold" if fresh else "unstable"))
    if st["result"] != "ok":
        raise failed(st)
    if not x.nucleo and (st["flash_id"], st["flash_size"]) != SLT:
        raise Fail(f"a flash answers: {flash(st)}. The flash of an Atlantis "
                   f"SLT is {SLT[0]}, {SLT[1]} bytes", "part")
    if not (x.args.qemu or st["flash_id"]):
        raise Fail(f"the flash has no ID ({flash(st)}), as the simulated "
                   "flash of the firmware under QEMU: say --qemu", None)
    x.size, x.flash = st["flash_size"], flash(st)
    x.tell("  ok    ", f"a flash answers: {x.flash}")


def ask(x, todo):
    """Say what the run will do and overwrite, and ask: only yes goes on"""
    seconds = sum(
        int(arg or str(test.seconds), 0) if test.arg == "SECONDS" else
        test.seconds * (x.size / SLT[1] if test.writes else 1)
        for test, arg in todo)
    names = [test.name for test, _ in todo]
    x.tell("To run: ", " ".join(names) + ". About " +
           ("a minute" if seconds < 90 else f"{round(seconds / 60)} minutes") +
           ", going by the stand-in's flash" +
           ("." if x.nucleo else ": no Atlantis board has been timed."), 0)
    if "interlock" in names:
        x.tell("", "interlock asks the BMC for a real host power on, which "
               "the BMC must refuse.", 0)
    writes = [test.name for test, _ in todo if test.writes]
    if not writes:
        return
    x.tell("", "THE BOOT FLASH WILL BE OVERWRITTEN with test data, and "
           "nothing puts back what it held. " +
           ("erase comes last and leaves it blank." if writes[-1] == "erase"
            else "It is left holding test data."), 0)
    if x.args.yes:
        return
    if not sys.stdin.isatty():
        raise Fail("this run overwrites the boot flash and there is no "
                   "terminal to ask on: say --yes", None)
    print(f"Overwrite the boot flash of the board at {x.host}? Type yes to "
          "go on: ", end="", flush=True)
    if sys.stdin.readline().strip().lower() != "yes":
        raise Fail("not answered with yes", None)


def one(x, test, arg, mark):
    """Run one test: its verdict, the detail and the explanation's name"""
    verdict, key = "FAIL", None
    try:
        verdict, detail = "PASS", test.run(x, arg)
    except Skip as e:
        return "SKIP", str(e), None
    except Fail as e:
        detail, key = str(e), e.key
    except subprocess.TimeoutExpired as e:
        detail, key = f"nor-write.py did not end in {e.timeout:.0f} s", "client"
    except NETERR as e:
        x.stop = "the BMC does not answer"
        detail, key = f"no answer from the BMC: {e}", "gone"
    time.sleep(LATE_S)
    if x.con.since(mark, BOOT):
        verdict, key = "FAIL", "reset"
        detail += "; the BMC reset during the test, says its console"
    if x.con.lost:
        # Nothing of the BMC is seen from here on, and nothing can be typed
        verdict, key, x.stop = "FAIL", "tty", x.stop or "the console is lost"
        detail += f"; the console was lost during the test: {x.con.lost}"
    if verdict == "FAIL" and not x.stop and x.size:
        # A flash that answered the look and no probe now: the driver's
        try:
            settle(x)
            st = probe(x)
            if st["result"] != "ok":
                x.stop, key = "the flash no longer answers a probe", "driver"
                detail += f"; and a probe after it: {failed(st)}"
        except (Fail, *NETERR) as e:
            x.stop = "the BMC takes no probe"
            detail += f"; and a probe after it: {e}"
    return verdict, detail, key


def run(x, todo, done):
    """The tests, a result line and a (verdict, item) in done each: the
    tests that were not run"""
    for n, (test, arg) in enumerate(todo):
        item = test.name + (f":{arg}" if arg else "")
        mark = len(x.con.text)      # what comes later is new
        x.test, x.began, x.drawn = test.name, time.monotonic(), 0
        x.step()
        try:
            verdict, detail, key = one(x, test, arg, mark)
        except KeyboardInterrupt:
            verdict, key = "STOP", None
            detail = "interrupted" + ("; nor abort was typed in the BMC's "
                                      "shell") * abort(x)
        x.tell(f"{verdict} {item:<16} {time.monotonic() - x.began:6.1f} s  ",
               detail, 32)
        done.append((verdict, item))
        if verdict == "FAIL" and key:
            logged = x.con.since(mark, "<(wrn|err)> ")
            explain(x, key, test.name, logged[:2] + logged[2:][-2:])
        if x.stop or verdict == "STOP":
            return todo[n + 1:]
    return []


def finish(x, done, left, began, ready):
    """The closing block, down to what the flash holds now: the exit status"""
    fails, skips, cut, passes = ([item for verdict, item in done if verdict
                                  == which] for which in
                                 ("FAIL", "SKIP", "STOP", "PASS"))
    left = [test.name for test, _ in left]
    m, s = divmod(round(time.monotonic() - began), 60)
    if ready and left:
        x.tell("NOT RUN: ", " ".join(left) + f" ({x.stop})" * bool(x.stop))
    if ready or fails:
        x.tell("=== ", (f"INTERRUPTED during {cut[0]}" if cut else "FAIL"
                        if fails else "INCOMPLETE" if skips or left else
                        "PASS") + ": " +
               f"{' '.join(fails)} failed; " * bool(fails) +
               f"{len(passes)} passed" +
               f", {len(skips)} skipped ({' '.join(skips)})" * bool(skips) +
               f", {len(left)} not run" * bool(left) +
               (f", in {m} min {s} s" if m else f", in {s} s"))
    host = not x.nucleo     # the stand-in has no host that boots from it
    x.tell("    ", {
        None: "Nothing was written to the flash.",
        "blank": "The flash is blank." + " Write the boot images before the "
                 "host is to boot from it." * host,
        "test data": "The flash holds test data" + (": write the boot images "
                     "before the host is powered on." if host else ".")
        }[x.holds])
    board = [test.name for test in TESTS if "board" in test.sets]
    if host and not (fails or cut) and all(n in passes for n in board):
        x.tell("    ", "That is the BMC's side of the boot flash. A pass does "
               "not show that the mux gives the flash back to the SoC, what "
               "the flash's write-protect and reset pins do, that the data "
               "survives a power cycle (unique, a power cycle, then reread "
               "alone, does) or that the SoC boots from the flash: "
               "docs/nor-slt.md, \"What a pass does not show\".")
    x.say(f"    Log: {x.logpath}")
    return 130 if cut else 1 if fails else 3 if not ready or skips or left \
        else 0


def parse():
    """The options, and the (test, argument) pairs or --explain's words"""
    ap = argparse.ArgumentParser(
        allow_abbrev=False,
        description="Validate the boot flash path of a board through its BMC. "
                    "The host must be off. THE BOOT FLASH IS OVERWRITTEN with "
                    "test data. docs/nor-slt.md has the procedure.")
    ap.add_argument("bmc", nargs="?", metavar="BMC",
                    help="name or address of the BMC; https unless http://")
    ap.add_argument("tests", nargs="*", metavar="TEST[:ARG]",
                    help="tests and sets to run, in place of the set board")
    ap.add_argument("--list", action="store_true",
                    help="name the tests and the sets, and exit")
    ap.add_argument("--explain", action="store_true",
                    help="print what is said under each kind of failure, or "
                         "under those named where the BMC goes, and exit")
    board = ap.add_mutually_exclusive_group()
    board.add_argument("--nucleo", action="store_true",
                       help="the stand-in bench: a flash with any ID is taken")
    board.add_argument("--qemu", action="store_true",
                       help="the firmware under QEMU: a flash with no ID too")
    ap.add_argument("--yes", action="store_true",
                    help="do not ask before the flash is overwritten")
    ap.add_argument("--password-file", metavar="F",
                    help="file with the admin password (default: ask)")
    ap.add_argument("--tty", metavar="DEV",
                    help="the BMC's serial console, which every run needs: "
                         "its probes, holds and aborts are typed in the BMC's "
                         "shell, and what the BMC prints is read")
    ap.add_argument("--log-dir", metavar="DIR",
                    help="where the logs are kept (default: a new directory)")
    args = ap.parse_intermixed_args()
    words = ([args.bmc] if args.bmc else []) + args.tests
    if args.explain and set(words) - set(EXPLAIN):
        ap.error(f"the explanations are: {' '.join(EXPLAIN)}")
    if args.list or args.explain:
        return args, words
    try:
        args.url = urllib.parse.urlsplit(
            args.bmc if "://" in args.bmc else "https://" + args.bmc)
        if args.url.scheme not in ("http", "https") or args.url.path.strip(
                "/") or not args.url.hostname or args.url.port == 0 or \
                args.bmc.partition(":")[0] in [t.name for t in TESTS] + SETS:
            raise ValueError
    except (TypeError, ValueError):
        ap.error("BMC is the BMC's name or address, with http:// in front "
                 "for a BMC without HTTPS and :PORT behind for another port")
    if not args.tty:
        ap.error("--tty DEV is missing, the BMC's serial console: the test "
                 "types its probes, holds and aborts in the BMC's shell there")
    return args, chosen(ap, args)


def chosen(ap, args):
    """The (test, argument) pairs that the command line names"""
    todo = []
    for item in args.tests or ["board"]:
        name, _, arg = item.partition(":")
        tests = [t for t in TESTS if item in t.sets.split() or t.name == name]
        if not tests:
            ap.error(f"{item}: unknown test, --list names them and the sets")
        if arg and not (tests[0].arg and re.fullmatch(
                "0[xX][0-9a-fA-F]+|[1-9][0-9]*", arg)):
            ap.error(f"{item}: {name} takes " + (
                f"{tests[0].arg}, a number" if tests[0].arg else "no argument"))
        todo += [(t, arg or None) for t in tests     # a set repeats no test
                 if item not in SETS or (t, None) not in todo]
    return todo


def main():
    args, todo = parse()
    if args.list:
        for test in TESTS:
            print(textwrap.fill(" ".join(test.run.__doc__.split()), 78,
                                initial_indent=f"{test.name:<10}",
                                subsequent_indent=" " * 10))
        for name in SETS:
            print(f"set {name:<6}" +
                  " ".join(t.name for t in TESTS if name in t.sets))
        return 0
    if args.explain:
        x = Run(args, os.devnull)
        for name in dict.fromkeys(todo or EXPLAIN):
            explain(x, name)
            x.say("")
        return 0
    log_dir = args.log_dir or tempfile.mkdtemp(
        prefix=time.strftime("test-nor-%Y%m%d-%H%M%S-"))
    os.makedirs(log_dir, exist_ok=True)
    x = Run(args, os.path.join(log_dir, "test-nor-results.log"))
    x.host = args.url.hostname
    x.tell("=== ", f"{time.strftime('%F %T')} test-nor {args.bmc}, the boot "
           "flash path of " +
           ("the firmware under QEMU" if args.qemu else "the stand-in bench"
            if x.nucleo else "an Atlantis SLT board") + ": " +
           " ".join(t.name + (f":{arg}" if arg else "") for t, arg in todo))
    x.say(f"    Log: {x.logpath}")
    done, left, ready, began = [], todo, True, time.monotonic()
    try:
        connect(x)
        x.say("First, a look that writes nothing:")
        look(x, todo, done)
        x.test = "question"
        ask(x, todo)
        left = run(x, todo, done)
    except Fail as e:
        if e.key is None or e.key in SETUP:
            ready = False
            x.tell("=== NOT READY: ", str(e))
            if e.key:
                explain(x, e.key, "look")
        else:
            fail_look(x, done, e)
            x.stop = "the first look failed"
    except KeyboardInterrupt:
        x.say("")
        done.append(("STOP", f"the {x.test}"))
    return finish(x, done, left, began, ready)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
