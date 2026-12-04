#!/usr/bin/env python3
# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Check scripts/bringup/test-nor.py itself, without a board.

Each case of CASES starts a simulated board (nor_sim.py), healthy or with
a fault, runs test-nor.py against it as a person would, and compares what
the run said and left behind with what the case expects: the exit status,
the verdict lines, the names of the explanations, a few addresses and
counts, and the state of the board and of its flash. The sentences of the
test are not compared whole: they can change. A case's data names the few
words of them that the case relies on, such as "the BMC says:" and what a
run says of the flash at its end, which a person acts on. Every explanation
of test-nor.py and every fault of nor_sim.py must have a case.

This tests the test, not the firmware: the simulated board was written
from the same reading of src/nor.c as the test. The test needs pyserial
for the board's console: where it is missing, only the cases whose command
line names no BMC are run.
"""
import argparse
import collections
import concurrent.futures
import importlib.util
import json
import os
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

# The simulated boards are on this computer: no proxy is asked for them
os.environ["no_proxy"] = "*"
HERE = os.path.dirname(os.path.abspath(__file__))
TEST = os.path.join(HERE, "test-nor.py")
SIM = os.path.join(HERE, "nor_sim.py")
QUICK_S = 120       # the longest that one run of the test may take
SLOW_S = 900        # and one of a case that only --slow runs
ANSWER_S = 10       # for the simulator to answer a request
BOARD_S = 3         # for the board to be left as a case expects
POLL_S = 0.05       # between two looks at the board
# Python that runs its arguments as a command on a terminal of its own:
# its input is typed there, and its output is what the terminal shows
ON_TERMINAL = "import pty, sys; sys.exit(pty.spawn(sys.argv[1:]) >> 8)"
# What said() keeps of a run: the verdict lines, the names of the
# explanations, the tests that were not run and the closing word, which
# follows the question on its line where the answer was typed ahead
SAID = re.compile(r"^(?:PASS|FAIL|SKIP|STOP) \S+|^ +What it means \([\w-]+\)|"
                  r"^NOT RUN: [\w ]*\w|=== [A-Z]+(?: [A-Z]+)*", re.M)


class Bad(Exception):
    """A case did not go as it expects: what was different"""


class Board:
    """A simulated board in a process of its own, with its flash in a file,
    and what a run of the test against it needs"""

    def __init__(self, args, tmp):
        self.args, self.tmp, self.sim = args, tmp, None
        self.flash = os.path.join(tmp, "flash")
        self.script = TEST
        # A console that nobody is behind, for a case that has no board
        self.fds = os.openpty()
        self.tty = os.ttyname(self.fds[1])
        self.password = os.path.join(tmp, "password")
        with open(self.password, "w") as f:
            f.write("sim\n")
        # Where nothing listens, for a case that has no board: a port that
        # stays bound, so that no simulator of another case is given it
        self.nobody = socket.socket()
        self.nobody.bind(("127.0.0.1", 0))
        self.url = "http://127.0.0.1:%d" % self.nobody.getsockname()[1]

    def start(self):
        """Start the simulator, again after a power cycle: the flash stays"""
        self.stop()
        self.sim = subprocess.Popen(
            [sys.executable, SIM, "--http", "0", "--flash", self.flash] +
            self.args.split(), stdout=subprocess.PIPE, text=True)
        lines = self.sim.stdout.readline() + self.sim.stdout.readline()
        found = re.fullmatch(r"console (\S+)\n.* (http://[\d.:]+),.*\n", lines)
        if not found:
            raise Bad(f"nor_sim.py {self.args} did not start")
        self.tty, self.url = found.groups()

    def stop(self):
        """End the simulator, if one runs"""
        self.nobody.close()
        if self.sim:
            self.sim.kill()
            self.sim.wait()
            self.sim.stdout.close()

    def state(self):
        """GET /sim/state; {} where no simulator answers"""
        try:
            with urllib.request.urlopen(self.url + "/sim/state",
                                        timeout=ANSWER_S) as answer:
                return json.load(answer)
        except OSError:
            return {}


def run(board, line, during=None, typed=None, limit=QUICK_S):
    """Run test-nor.py with the command line, where BMC stands for the
    board's console and address: its exit status and what it printed.
    during(board, test) is called once the board writes or holds its
    flash. With typed, the test has a terminal, and that is typed there."""
    argv = [sys.executable, board.script, "--password-file", board.password,
            "--log-dir", os.path.join(board.tmp, "log")]
    for word in line.split():
        argv += ["--tty", board.tty, board.url] if word == "BMC" else [word]
    if typed:
        argv = [sys.executable, "-c", ON_TERMINAL] + argv
    with subprocess.Popen(
            argv, stdin=subprocess.PIPE if typed else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            env=dict(os.environ, TMPDIR=board.tmp)) as test:
        try:
            while during and test.poll() is None:
                if board.state().get("state") in ("writing", "holding"):
                    during(board, test)
                    break
                time.sleep(POLL_S)
            out = test.communicate(typed, timeout=limit)[0]
            return test.returncode, out
        except BaseException:
            test.kill()
            raise


def said(out):
    """A run's output reduced to what a case expects of it, as
    ["FAIL zero", "(cells)", "NOT RUN: unique", "=== FAIL"]"""
    return [line.strip().replace("What it means ", "")
            for line in SAID.findall(out)]


def check(case, show):
    """Run one case; raises Bad where it is not as the case expects"""
    tmp = tempfile.mkdtemp(prefix="nor-selftest-")
    board = Board(case.sim, tmp)
    try:
        if case.sim is not None:
            board.start()
        if case.before:
            case.before(board)
        status, out = run(board, case.test, case.during, case.typed,
                          SLOW_S if case.slow else QUICK_S)
        if show:
            print(f"$ nor_sim.py {case.sim}\n" * (case.sim is not None) +
                  f"$ test-nor.py {case.test.strip()}\n{out}", end="")
        if "Traceback" in out:
            raise Bad("test-nor.py fell over: " + out.strip().split("\n")[-1])
        if select.select([board.fds[0]], [], [], 0)[0]:
            raise Bad("it typed on a console that is not the board's")
        if said(out) != case.said:
            raise Bad(f"it said {said(out)}, expected {case.said}")
        if status != case.status:
            raise Bad(f"exit status {status}, expected {case.status}")
        for datum in case.data:
            if datum not in " ".join(out.split()):
                raise Bad(f"its output lacks {datum}")
        log = os.path.join(tmp, "log", "test-nor-results.log")
        if os.path.exists(log):     # which has all that a run said
            with open(log) as f:
                if said(f.read())[-len(case.said):] != case.said:
                    raise Bad(f"{log} does not end as the run did")
        end = time.monotonic() + BOARD_S
        while True:     # a job that was aborted ends a moment later
            state = board.state()
            wrong = {key: state.get(key) for key in case.board
                     if state.get(key) != case.board[key]}
            if not wrong or time.monotonic() > end:
                break
            time.sleep(POLL_S)
        if wrong:
            raise Bad(f"the board was left with {wrong}, expected {case.board}")
        if case.blank:
            with open(board.flash, "rb") as f:
                if f.read().strip(b"\xff"):
                    raise Bad("the flash was not left blank")
    finally:
        board.stop()
        for fd in board.fds:
            os.close(fd)
        shutil.rmtree(tmp, ignore_errors=True)


def power_cycle(board):
    """Before: unique's data is written, then the board loses its power"""
    run(board, "--yes --nucleo BMC unique")
    board.start()


def no_tool(board):
    """Before: test-nor.py is put where no nor-write.py is beside it"""
    os.mkdir(os.path.join(board.tmp, "alone"))
    board.script = os.path.join(board.tmp, "alone", "test-nor.py")
    os.symlink(TEST, board.script)


def quiet_tty(board):
    """Before: --tty will name a console that shows nothing"""
    board.tty = os.ttyname(board.fds[1])


def ctrl_c(board, test):
    """During: somebody presses Ctrl-C"""
    test.send_signal(signal.SIGINT)


def shell(board, command):
    """Somebody else types a command in the shell of the board's BMC"""
    with open(board.tty, "wb", buffering=0) as console:
        console.write(command + b"\r")


def abort(board, test):
    """During: somebody else stops the job that the test started"""
    shell(board, b"nor abort")


# One run of test-nor.py against one simulated board, and what it must give:
#   sim     the board's options and faults; None: no board, nothing listens
#   test    its command line; BMC is the board's console and address
#   status  the exit status
#   said    the output, as said() reduces it
#   data    addresses, counts and a few words that the output must have as well
#   board   what GET /sim/state must give afterwards
#   blank   the flash must be blank afterwards
#   before  called with the board before the run
#   during  called with the board and the test once the board writes or
#           holds its flash
#   typed   the test runs on a terminal, where this is typed ahead
#   slow    the case takes most of a minute, or minutes: only with --slow
Case = collections.namedtuple(
    "Case", "name what sim test status said data board blank before during "
    "typed slow", defaults=((), {}, False, None, None, None, False))
SMALL = "--size 1048576 "       # a flash of 256 sectors: a pass takes no time
RUN = "--yes --nucleo BMC "     # which only --nucleo takes; then the tests
SEVEN = ["PASS probe", "PASS interlock", "PASS zero", "PASS unique",
         "PASS reread", "PASS client", "PASS erase", "=== PASS"]
NOT_RUN = "NOT RUN: probe interlock zero unique reread client erase"
CASES = [
    Case("healthy", "an Atlantis SLT board passes; its flash is left blank",
         "", "--yes BMC", 0, SEVEN, board={"host_on": False}, blank=True),
    Case("part", "a flash that is not the SLT's: nothing is written",
         "--id ef4018", "--yes BMC", 1,
         ["FAIL look", "(part)", NOT_RUN, "=== FAIL"], board={"written": 0}),
    Case("stand-in", "the same flash passes with --nucleo",
         "--id ef4018", "--yes --nucleo BMC", 0, SEVEN, blank=True),
    Case("unsupported", "an ID whose capacity is not the flash's",
         SMALL + "--id c22018", RUN, 1,
         ["FAIL look", "(unsupported)", NOT_RUN, "=== FAIL"]),
    Case("nobody", "no --yes and no terminal: nothing is written",
         SMALL, "--nucleo BMC", 3, ["=== NOT READY"], board={"written": 0}),
    Case("typed-yes", "on a terminal: the question, and lines of progress",
         SMALL + "--rate 512", "--nucleo BMC zero erase", 0,
         ["PASS zero", "PASS erase", "=== PASS"], data=["RUN zero", "%, 0x"],
         blank=True, typed="yes\n"),
    Case("typed-no", "on a terminal: another answer, and nothing is written",
         SMALL, "--nucleo BMC", 3, ["=== NOT READY"], board={"written": 0},
         typed="y\n"),
    Case("password", "the wrong password",
         SMALL + "--password other", RUN, 3, ["=== NOT READY", "(login)"],
         board={"jobs": 0}),
    Case("closed", "nothing listens at the address",
         None, RUN, 3, ["=== NOT READY", "(unreachable)"]),
    Case("host-on", "the host is on: no job is started",
         SMALL + "host-on", RUN, 3, ["=== NOT READY", "(host-on)"],
         board={"jobs": 0}),
    Case("power-busy", "a host power operation: the shell turns a probe down",
         SMALL + "power-busy", RUN, 3, ["=== NOT READY", "(busy)"],
         data=["host power operation in progress"], board={"jobs": 0}),
    Case("busy", "somebody else's job has the flash, and is left alone",
         SMALL + "busy", RUN, 3, ["=== NOT READY", "(busy)"],
         board={"jobs": 1, "state": "holding", "aborts": 0}),
    Case("shell-busy", "a hold starts before the look's probe: turned down",
         SMALL + "late-hold", RUN, 3, ["=== NOT READY", "(busy)"],
         data=["the BMC says: a job is already running"],
         board={"jobs": 1, "state": "holding", "aborts": 0}),
    Case("shell-host", "the host comes on before the look's probe: turned down",
         SMALL + "late-host", RUN, 3, ["=== NOT READY", "(host-on)"],
         data=["the BMC says: host is not off"],
         board={"jobs": 0, "host_on": True}),
    Case("shell-boot", "the BMC resets before the look's probe: turned down",
         SMALL + "late-reset", RUN, 1,
         ["FAIL look", "(reset)", NOT_RUN, "=== FAIL"],
         data=["the BMC says: must wait for boot to finish"],
         board={"written": 0}),
    Case("no-service", "a BMC without the boot flash writer",
         SMALL + "no-service", RUN, 3, ["=== NOT READY", "(no-service)"]),
    Case("no-flash", "no flash answers: nothing is written",
         SMALL + "no-flash", RUN, 1, ["FAIL look", "(no-flash)", NOT_RUN,
                                      "=== FAIL"], board={"written": 0}),
    Case("cold", "no flash at the first probe only: the run goes on",
         SMALL + "cold", RUN + "probe", 1,
         ["FAIL look", "(cold)", "PASS probe", "=== FAIL"],
         board={"jobs": 5}),
    Case("cold-nobody", "a cold look, then nobody to ask: both are said",
         SMALL + "cold", "--nucleo BMC", 1,
         ["FAIL look", "(cold)", "=== NOT READY", "=== FAIL"]),
    Case("protected", "a flash that keeps no data: the run stops",
         SMALL + "protected", RUN + "zero unique", 1,
         ["FAIL zero", "(protected)", "NOT RUN: unique", "=== FAIL"],
         data=["0x0-0x7fff", "holds test data"],
         board={"written": 0, "erased": 0}, blank=True),
    Case("cells", "three sectors refuse the data, the others take it",
         SMALL + "bad=0x8000+3", RUN + "zero client", 1,
         ["FAIL zero", "(cells)", "PASS client", "=== FAIL"],
         data=["0x8000-0xafff"]),
    Case("first-eight", "the first eight sectors refuse: not protected",
         SMALL + "bad=0+8", RUN + "zero", 1,
         ["FAIL zero", "(cells)", "=== FAIL"], data=["0x0-0x7fff"]),
    Case("give-up", "300 sectors refuse: the test gives up at 200",
         "--size 2097152 bad=0x10000+300", RUN + "zero", 1,
         ["FAIL zero", "(cells)", "=== FAIL"], board={"jobs": 210}, slow=True),
    Case("stuck0", "a cell that does not erase: twice, explained once",
         SMALL + "stuck0=0x9000", RUN + "zero erase erase", 1,
         ["PASS zero", "FAIL erase", "(cells)", "FAIL erase", "(cells)",
          "=== FAIL"], data=["0x9000-0x9fff", "holds test data"]),
    Case("flaky", "reads that go wrong: sectors refuse, then take the data",
         SMALL + "flaky=1000", RUN + "zero", 1,
         ["FAIL zero", "(unstable)", "=== FAIL"]),
    Case("forget", "a byte changes after unique: reread names its piece",
         SMALL + "forget=0x23456", RUN + "unique reread", 1,
         ["PASS unique", "FAIL reread", "(changed)", "=== FAIL"],
         data=["0x20000-0x2ffff"]),
    Case("forget-two", "a byte changes behind abort's and the tool's backs",
         SMALL + "forget=0x1000", RUN + "abort client:0x123", 1,
         ["FAIL abort", "(unstable)", "FAIL client:0x123", "(unstable)",
          "=== FAIL"]),
    Case("first-piece", "reread: sectors that refuse are no lost data",
         SMALL + "bad=0+4", RUN + "reread", 1,
         ["FAIL reread", "(cells)", "=== FAIL"], data=["0x0-0x3fff"]),
    Case("blank", "reread on a blank flash stops after its first piece",
         SMALL, RUN + "client:0xff000 reread", 1,
         ["SKIP client:0xff000", "FAIL reread", "(changed)", "=== FAIL"],
         board={"written": 4}),
    Case("power-cycle", "unique, a power cycle, then reread and erase",
         SMALL, RUN + "reread erase", 0,
         ["PASS reread", "PASS erase", "=== PASS"],
         data=["flash is blank"], board={"written": 256}, blank=True,
         before=power_cycle),
    Case("tool-cells", "nor-write.py meets a flash that keeps no data",
         SMALL + "protected", RUN + "client", 1,
         ["FAIL client", "(cells)", "=== FAIL"]),
    Case("tool-flaky", "nor-write.py meets reads that go wrong",
         SMALL + "flaky=3", RUN + "client", 1,
         ["FAIL client", "(unstable)", "=== FAIL"]),
    Case("lost", "the flash answers no more in a pass: the run stops",
         SMALL + "lost=100", RUN + "zero unique", 1,
         ["FAIL zero", "(driver)", "NOT RUN: unique", "=== FAIL"],
         data=["the ID read: 00 00 00"]),
    Case("dead", "the flash driver gives up: the run stops",
         SMALL + "dead=100", RUN + "zero unique", 1,
         ["FAIL zero", "(driver)", "NOT RUN: unique", "=== FAIL"]),
    Case("stall", "a job that stands still: the run stops",
         SMALL + "stall=100", RUN + "zero unique", 1,
         ["FAIL zero", "(stalled)", "NOT RUN: unique", "=== FAIL"],
         board={"state": "writing"}, slow=True),
    Case("reset", "the BMC resets in a write",
         SMALL + "reset=100", RUN + "zero", 1,
         ["FAIL zero", "(reset)", "=== FAIL"]),
    Case("tool-reset", "the BMC resets while nor-write.py writes",
         SMALL + "reset=10", RUN + "client", 1,
         ["FAIL client", "(reset)", "=== FAIL"]),
    Case("gone", "the BMC stops answering in a write: the run stops",
         SMALL + "gone=100", RUN + "zero unique", 1,
         ["FAIL zero", "(gone)", "NOT RUN: unique", "=== FAIL"]),
    Case("interlock", "a power on is not refused: the run stops, host off",
         SMALL + "interlock", RUN + "interlock zero", 1,
         ["FAIL interlock", "(interlock)", "NOT RUN: zero", "=== FAIL"],
         board={"host_on": False, "written": 0}),
    Case("interrupt", "Ctrl-C in a write: the job ends",
         SMALL + "--rate 128", RUN + "zero unique", 130,
         ["STOP zero", "NOT RUN: unique", "=== INTERRUPTED"],
         board={"state": "idle"}, during=ctrl_c),
    Case("let-go", "Ctrl-C in a hold: the test aborts it",
         SMALL, RUN + "hold:60 zero", 130,
         ["STOP hold:60", "NOT RUN: zero", "=== INTERRUPTED"],
         board={"state": "idle", "jobs": 2}, during=ctrl_c),
    Case("aborted", "somebody else aborts the job of a test",
         SMALL + "--rate 128", RUN + "zero", 1,
         ["FAIL zero", "(upload)", "=== FAIL"], during=abort),
    Case("no-room", "the flash takes no data for 5 s: the BMC gives up",
         SMALL + "--rate 0.5", RUN + "zero", 1,
         ["FAIL zero", "(upload)", "=== FAIL"],
         data=["; the flash took"]),
    Case("slow-flash", "a sector takes four seconds: too long for soak",
         SMALL + "--rate 1", RUN + "soak:1", 1,
         ["FAIL soak:1", "(firmware)", "=== FAIL"]),
    Case("odd", "a job fails with an error that the test does not know",
         SMALL + "odd=10", RUN + "zero", 1, ["FAIL zero", "(log)", "=== FAIL"]),
    Case("no-tool", "client where no nor-write.py is beside the test",
         SMALL, RUN + "client", 1, ["FAIL client", "(client)", "=== FAIL"],
         before=no_tool),
    Case("skip", "client at an offset where its data does not fit",
         SMALL, RUN + "probe abort client:0xff000", 3,
         ["PASS probe", "PASS abort", "SKIP client:0xff000",
          "=== INCOMPLETE"], board={"written": 128, "jobs": 6}),
    Case("hold", "a hold needs no flash, and the look does not probe",
         SMALL + "no-flash", RUN + "hold:2", 0, ["PASS hold:2", "=== PASS"],
         board={"jobs": 1, "written": 0}),
    Case("more", "abort, pieces and soak, which only the set all has",
         SMALL, RUN + "abort pieces soak:2", 0,
         ["PASS abort", "PASS pieces", "PASS soak:2", "=== PASS"]),
    Case("lost-piece", "a piece gets lost: the write waits for it, then ends",
         SMALL + "--upload-wait 5 drop=3", RUN + "pieces", 1,
         ["FAIL pieces", "(upload)", "=== FAIL"],
         data=["the BMC says: upload stalled"]),
    Case("late-piece", "a sector fails behind a piece that was taken",
         SMALL + "odd=3", RUN + "pieces", 1,
         ["FAIL pieces", "(log)", "=== FAIL"],
         data=["the BMC says: odd failure"]),
    Case("console", "RX buffer errors counted, a failure's log lines",
         "--size 2097152 rxerr dead=600", RUN + "zero erase", 1,
         ["PASS zero", "FAIL erase", "(driver)", "=== FAIL"],
         data=["RX buffer errors logged: 2", "Its console:",
               "read at 0x58000 failed"]),
    Case("wrong-tty", "--tty names a console that is not the BMC's",
         SMALL, RUN, 3, ["=== NOT READY", "(tty)"],
         board={"written": 0, "jobs": 0}, before=quiet_tty),
    Case("no-tty", "a command line without the BMC's console",
         None, "--yes 127.0.0.1", 2, [], data=["BMC's serial console"]),
    Case("no-bmc", "a command line without a BMC", None, "--yes", 2, []),
    Case("no-test", "a test that does not exist",
         None, "--yes BMC nosuch", 2, []),
    Case("no-arg", "an argument for a test that takes none",
         None, "--yes BMC zero:5", 2, []),
    Case("list", "--list names the tests", None, "--list", 0, []),
    Case("explain", "--explain with the name of an explanation",
         None, "--explain cells", 0, ["(cells)"]),
]


def uncovered():
    """The explanations of test-nor.py and the faults of nor_sim.py that
    no case has: the two must stay in step with this table. Also the
    headings that an explanation cites and its document does not have"""
    def names(script, option, pattern):
        out = subprocess.run([sys.executable, script, option], text=True,
                             capture_output=True, timeout=QUICK_S).stdout
        return re.findall(pattern, out, re.M)
    explanations = names(TEST, "--explain", r"What it means \(([\w-]+)\)")
    faults = names(SIM, "--help", r"^  ([a-z][\w-]*)")
    lost = []
    for path, heading in set(names(TEST, "--explain", r'See: (\S+), "(.+)"')):
        try:
            with open(os.path.join(HERE, "..", "..", path)) as f:
                lost += [] if f"\n## {heading}\n" in f.read() else [heading]
        except OSError:
            lost.append(path)
    expected = {word for case in CASES for word in case.said}
    used = {word.partition("=")[0] for case in CASES
            for word in (case.sim or "").split()}
    return (["--explain or --help names nothing"] * (
                not explanations or not faults) +
            [f"an explanation cites {name}, which is not there"
             for name in sorted(lost)] +
            [f"no case produces the explanation {name}"
             for name in explanations if f"({name})" not in expected] +
            [f"no case uses the fault {name}"
             for name in faults if name not in used])


def one(case, show):
    """Run a case: its verdict, why, and the seconds it took"""
    began = time.monotonic()
    verdict, why = "ok", ""
    try:
        if "BMC" in case.test and not importlib.util.find_spec("serial"):
            verdict, why = "left", "the test needs pyserial, which is not here"
        else:
            check(case, show)
    except (Bad, OSError, subprocess.SubprocessError) as e:
        verdict, why = "BAD", str(e)
    return verdict, why, time.monotonic() - began


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("cases", nargs="*", metavar="CASE",
                    help="the cases to run, in place of all but the slow ones")
    ap.add_argument("--list", action="store_true",
                    help="name the cases, and exit")
    ap.add_argument("--show", metavar="CASE",
                    help="run CASE alone and print its run of test-nor.py, "
                         "as a user sees it")
    ap.add_argument("--jobs", type=int, default=8, metavar="N",
                    help="cases to run at a time (8)")
    ap.add_argument("--slow", action="store_true",
                    help="run the slow cases as well: about seven minutes")
    args = ap.parse_args()
    if args.list:
        for case in CASES:
            print(f"{case.name:<13}{'(slow) ' * case.slow}{case.what}")
        return 0
    named = args.cases + [args.show] * bool(args.show)
    for name in named:
        if name not in [case.name for case in CASES]:
            ap.error(f"{name}: no such case, --list names them")
    todo = [case for case in CASES
            if case.name in named or not named and (args.slow or not case.slow)]
    counts = collections.Counter()
    for lack in uncovered():
        print(f"BAD  {lack}")
        counts["BAD"] += 1
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    with concurrent.futures.ThreadPoolExecutor(max(1, args.jobs)) as pool:
        results = pool.map(lambda case: one(case, case.name == args.show),
                           todo)
        try:
            for case, (verdict, why, took) in zip(todo, results):
                print(f"{verdict:<5}{case.name:<13}{took:6.1f} s  {why}",
                      flush=True)
                counts[verdict] += 1
        except KeyboardInterrupt:   # the cases that run end and clean up
            pool.shutdown(cancel_futures=True)
            return 130
    print(f"{counts['BAD']} failed" if counts["BAD"] else
          f"{counts['ok']} cases passed" +
          f", {counts['left']} left: no pyserial" * bool(counts["left"]))
    return 1 if counts["BAD"] else 0


if __name__ == "__main__":
    sys.exit(main())
