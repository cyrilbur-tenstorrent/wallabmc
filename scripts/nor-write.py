#!/usr/bin/env python3
# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
#
# Write an image to the host's boot flash through a WallaBMC board. The
# flash is overwritten from --offset for the length of the image; the
# rest of it is kept. README.md, "Writing the boot flash", has the
# command, and docs/nor.md the rest.
#
# The image is the body of one POST to /nor/write or, with --pieces, of
# several that each have a Content-Range, as a browser has to send it.
# The BMC writes it to the flash as it arrives, a sector at a time, each
# read back, and the answer says that the flash has the image. The host
# must be off. bmc_upload.py, beside this script, does the sending, as
# it does for fw-upload.py.

import argparse
import getpass
import json
import re
import sys
import time
import urllib.parse
import zlib

# No __pycache__ beside the scripts for the module that this one imports
sys.dont_write_bytecode = True
from bmc_upload import CHUNK, Bmc, HttpError  # noqa: E402

# What a request to the BMC can die of
NETERR = (OSError, HttpError, ValueError)
STALLED = ("the flash driver does not return (the job is %s, stalled): "
           "reset the BMC; until then it keeps the flash and refuses host "
           "power on")
# What the status of the flash says of the last job
JOB = ("result", "error", "size", "offset", "done", "crc32",
       "sectors_written", "sectors_unchanged")
AGAIN = ("the flash may hold a part of the image: %ssend it again before "
         "the host is powered on")


class Flash(Bmc):
    """The BMC, and one connection to it that is kept for GET /nor: no TLS
    handshake, which stops the BMC for a moment, for every look at a job."""
    keep = None
    posts = 0       # requests that brought the image, or a piece of it

    def send(self, sock, method, *args, **kwargs):
        self.posts += method == "POST"
        return super().send(sock, method, *args, **kwargs)

    @staticmethod
    def response(sock, whole=True):
        """An answer that turns a request down has no end, also where all
        of a small body had gone before it came: take what comes"""
        return Bmc.response(sock, False)

    def status(self):
        for attempt in (0, 1):
            try:
                if self.keep is None:
                    self.keep = self.connect()
                code, _, body, _ = self.send(self.keep, "GET", "/nor", close=False)
            except NETERR:
                # The BMC closes a connection that was idle for too long
                self.close()
                if attempt:
                    raise
                continue
            if code == 401:
                fail("wrong password")
            if code in (301, 302, 307, 308) and not self.tls:
                fail("the BMC serves HTTPS only: leave out http://")
            if code != 200:
                fail("GET /nor: HTTP %d: has this BMC the boot flash writer?"
                     % code)
            return json.loads(body)

    def close(self):
        """Let go of the connection that status() keeps. The BMC serves
        few clients at once, and waits for an idle one to time out before
        it takes another."""
        if self.keep is not None:
            self.keep.close()
            self.keep = None


# A line of progress stands unfinished on the terminal; when the last
# line went to something that is no terminal
OPEN = [False]
QUIET = [0.0]
# What an interrupt finds, by how far the upload has got
ASK = "GET /nor, or \"nor status\" in the BMC's shell, says "
NOTHING = "nothing was sent"
SENDING = ("the BMC ends a write whose sender has gone, within a minute where "
           "it waits for a piece, and the flash keeps the part of the image "
           "that it has")
WHOLE = ("the BMC has the whole image and goes on to write it: " + ASK +
         "how that ends")
STAGE = [NOTHING]


def fail(msg):
    if OPEN[0]:
        print()
    sys.stdout.flush()
    print("nor-write: " + msg, file=sys.stderr)
    sys.exit(1)


def progress(what, done, size, start, last=False):
    rate = done / 1024 / max(time.monotonic() - start, 0.001)
    line = "%s %d of %d bytes, %d%%, %d KB/s" % (
        what, done, size, done * 100 // size, rate)
    if sys.stdout.isatty():
        print("\r" + line + "   ", end="\n" if last else "", flush=True)
        OPEN[0] = not last
    elif last or time.monotonic() - QUIET[0] >= 30:
        # A log gets a line every 30 s, not one a second
        QUIET[0] = time.monotonic()
        print(line, flush=True)


def upload(bmc, image, size, offset, pieces):
    """POST the image. Returns the HTTP status and the BMC's status of the
    flash, or (None, None) where the connection died without an answer."""
    start = time.monotonic()
    shown = [start]

    def sent(done, total):
        if done == total:
            STAGE[0] = WHOLE
        if time.monotonic() - shown[0] >= 1 or done == total:
            shown[0] = time.monotonic()
            progress("sent", done, total, start, done == total)

    STAGE[0] = SENDING
    try:
        code, _, body = bmc.upload("/nor/write?offset=%d" % offset, image,
                                   size, CHUNK, pieces, 0, sent)
    except (OSError, HttpError):
        code, body = None, b""
    if OPEN[0]:
        print()
        OPEN[0] = False
    if code is None and image.seek(0, 2) < size:
        fail("%s shrank while it was being sent" % image.name)
    try:
        return code, json.loads(body)
    except ValueError:
        return code, None


def settle(bmc, st):
    """Wait for the job that st shows to be over. Six lost polls in a row
    end the wait, and so does another job in its place."""
    job = (st["size"], st["offset"])
    misses = 0
    while st["state"] != "idle" and (st["size"], st["offset"]) == job:
        if st["stalled"]:
            fail(STALLED % st["state"])
        time.sleep(1)
        try:
            st = bmc.status()
            misses = 0
        except NETERR as e:
            misses += 1
            if misses > 5:
                fail("the BMC no longer answers (%s): GET /nor says how the "
                     "write ended, once it does" % e)
    return st


def turned_down(bmc, code, st, body, later):
    """The upload started no write, or lost the one it had started, by the
    status st of the flash: say why. body: st came with the answer, which
    is then the boot flash writer's. later: the upload had got past its
    first piece."""
    busy = "another job has the flash: it is %s%s" % (
        st["state"], " (stalled)" if st["stalled"] else "")
    off = "" if st["host_off"] else "power the host off and "
    if later and code == 409 and st["state"] != "idle":
        fail("the BMC turned a piece of this image away while the flash is "
             "%s: its web server had another request for the flash open, or "
             "another sender has taken the write. A write that gets no "
             "piece ends within a minute; " % st["state"] + AGAIN % off)
    if later and code in (None, 409) and st["state"] == "idle":
        # The answer to a piece that is turned down can be lost on its way
        fail("the BMC no longer waits for the next piece of this image: its "
             "write has ended, and another job or a reset of the BMC came "
             "after it; " + AGAIN % off)
    if code is None and st["state"] == "idle":
        # A BMC that has reset knows of no job; one with auto power-on
        # has the host on by now
        fail("the connection was lost while the image was sent%s. If the "
             "BMC has reset, %s" % (
                 "" if st["host_off"] else ", and the host is on now",
                 AGAIN % off))
    if code == 409 and not st["host_off"]:
        fail("the host is not off")
    if code in (None, 409) and st["state"] != "idle":
        fail(busy)
    if code == 409 and not body:
        fail("the BMC's web server has not let go of another upload: it "
             "does when that upload's connection closes; try again")
    if code == 409:
        fail("the BMC turned the write down with the host off and the flash "
             "idle: another writer of the BMC has the host's hardware, or a "
             "host power off did not complete (see the BMC's log)")
    if code == 503:
        fail("a host power operation is in progress (try again), or the "
             "boot flash writer failed to start (see the BMC's log)")
    if code == 413 and body:
        fail(st["error"])
    if code == 400 and len(bmc.host) > 47:
        fail("the BMC turned the request down (HTTP 400): it takes no "
             "header of more than 47 characters, and its name here has %d. "
             "Give its address" % len(bmc.host))
    if code in (200, 202) and body:
        fail("the BMC answered HTTP %d for a job of %d bytes at 0x%x, which "
             "is not this image" % (code, st["size"], st["offset"]))
    fail("POST /nor/write: HTTP %d%s" % (
        code, " (the BMC's log says why)" if body else
        ", which is not the boot flash writer's answer"))


def number(text):
    """An offset as the BMC takes it"""
    if not re.fullmatch(r"0x[0-9a-fA-F]+|0|[1-9][0-9]*", text):
        raise argparse.ArgumentTypeError(
            "%s: a decimal number with no leading zero, or a hexadecimal "
            "one behind 0x" % text)
    return int(text, 0)


def main():
    ap = argparse.ArgumentParser(
        allow_abbrev=False,
        description="Write an image to the host's boot flash through a "
                    "WallaBMC board. The host must be off. THE FLASH IS "
                    "OVERWRITTEN from --offset for the length of the image; "
                    "the rest of it is kept.",
        epilog="Example: nor-write.py -k --password-file pw.txt --offset "
               "0x10000 192.0.2.10 fw.bin. README.md, \"Writing the boot "
               "flash\", says more, and docs/nor.md the rest.")
    ap.add_argument("-k", "--insecure", action="store_true",
                    help="do not check the BMC's TLS certificate")
    ap.add_argument("--cafile", metavar="F",
                    help="CA certificate to check the BMC's against")
    ap.add_argument("--offset", metavar="N", type=number, default=0,
                    help="where in the flash the image goes, in bytes: "
                         "decimal, or hexadecimal behind 0x (default: 0)")
    ap.add_argument("--pieces", type=int, default=0, metavar="BYTES",
                    help="send the image in requests of at most BYTES, each "
                         "with a Content-Range (default: in one request)")
    ap.add_argument("--password-file", metavar="F",
                    help="file with the admin password (default: ask)")
    ap.add_argument("bmc", metavar="BMC",
                    help="host name or address; https unless it starts "
                         "with http://")
    ap.add_argument("image", metavar="IMAGE")
    args = ap.parse_args()

    # Anything else would be spoken to in the clear, the password with it
    u = urllib.parse.urlsplit(args.bmc if "://" in args.bmc
                              else "https://" + args.bmc)
    if u.scheme not in ("http", "https") or not u.hostname:
        ap.error("%s: BMC is a host name or address, or http[s]://host[:port]"
                 % args.bmc)
    if args.pieces < 0:
        ap.error("--pieces is a number of bytes")

    if args.password_file:
        with open(args.password_file) as f:
            password = f.read().rstrip("\r\n")
    else:
        password = getpass.getpass("admin password: ")
    bmc = Flash(u.geturl(), password, args.insecure, args.cafile)

    crc = 0
    size = 0
    with open(args.image, "rb") as image:
        while True:
            piece = image.read(1024 * 1024)
            if not piece:
                break
            crc = zlib.crc32(piece, crc)
            size += len(piece)
        if size == 0:
            fail("%s is empty" % args.image)
        print("%s: %d bytes, crc32 %08x" % (args.image, size, crc))

        # Before the image goes: the BMC turns a write down only once its
        # body is on the way
        before = bmc.status()
        if not before["host_off"]:
            fail("the host is not off")
        if before["state"] != "idle":
            fail("another job has the flash: it is %s%s" % (
                before["state"], " (stalled)" if before["stalled"] else ""))
        print("%s: sending to %s, at 0x%x" % (before["flash"], bmc.host,
                                              args.offset))
        bmc.close()

        image.seek(0)
        code, st = upload(bmc, image, size, args.offset, args.pieces)

    if code == 401:
        fail("wrong password")
    # Every answer of the boot flash writer but that to a piece has the
    # status of the flash. No answer, or one from the web server itself:
    # ask.
    body = st is not None
    if not body:
        try:
            st = bmc.status()
        except NETERR as e:
            fail("%s, and the BMC does not answer now (%s). If it has "
                 "reset, %s" % (
                     "the connection was lost while the image was sent"
                     if code is None else "POST /nor/write: HTTP %d" % code,
                     e, AGAIN % ""))

    # Has the upload started a write? Then the status tells of a job with
    # this size and offset. It is this upload's if it is running, if the
    # writer's own answer tells how a write went, or if the look before
    # the upload did not see it: that look saw what an older job left. A
    # first piece that was taken has started one for certain. A 409 turns
    # the first request down; to a later piece, with the flash idle, it
    # says that the write which this upload had started is over, and the
    # status says how. With the flash not idle, turned_down() says why.
    later = bmc.posts > 1
    mine = ((code != 409 or (later and st["state"] == "idle"))
            and (st["size"], st["offset"]) == (size, args.offset)
            and (later or st["state"] != "idle"
                 or (body and code in (200, 202, 500))
                 or [st[k] for k in JOB] != [before[k] for k in JOB]))
    if not mine:
        turned_down(bmc, code, st, body, later)

    st = settle(bmc, st)
    if st["state"] != "idle" or (st["result"] != "none" and (
            st["size"], st["offset"]) != (size, args.offset)):
        fail("another job has had the flash since: GET /nor no longer says "
             "how this write ended; " + AGAIN % "")
    if st["result"] == "none":
        fail("the BMC has reset since it took the image, and "
             + AGAIN % ("" if st["host_off"] else
                        "the host is on now, so power it off and "))
    if st["result"] != "ok":
        why = st["error"]
        if code == 503 and why == "upload ended early":
            why = ("the flash took no data for 5 s and the BMC gave the "
                   "upload up")
        if 0 < st["done"] < st["size"]:
            why += (", after %d of %d bytes: the flash holds that much of "
                    "the image" % (st["done"], st["size"]))
        fail(why)
    if (st["size"], st["offset"], st["crc32"]) != (size, args.offset,
                                                   "%08x" % crc):
        fail("the BMC wrote %d bytes at 0x%x, crc32 %s; the image has %d for "
             "0x%x, crc32 %08x" % (st["size"], st["offset"], st["crc32"],
                                   size, args.offset, crc))

    print("ok, crc32 %08x (%d sectors written, %d unchanged)" % (
        crc, st["sectors_written"], st["sectors_unchanged"]))


if __name__ == "__main__":
    try:
        main()
    except NETERR as e:
        fail(str(e))
    except KeyboardInterrupt:
        fail("interrupted; " + STAGE[0])
