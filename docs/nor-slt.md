# Validating the boot flash path of an Atlantis SLT board

This is the bring-up procedure for the boot flash path of a new
Atlantis SLT board: the flash, U19, and the mux U21, which connects it
to the host's SoC or to the BMC's MCU.
[scripts/bringup/test-nor.py](../scripts/bringup/test-nor.py) runs on a
computer that is on the network and has the BMC's serial console, and
works through the BMC's boot flash writer ([nor.md](nor.md)). It checks
that the mux gives the flash to the BMC, that the flash is the part
that the board carries, and that every sector takes data, keeps it and
erases. Under a failure it says what to check next.

- **The run overwrites the whole boot flash and leaves it blank.**
  Nothing can read the flash first, so what it held is lost.
- **Ask before step 2**, and question 1 before step 1 if you can.
  [Questions to ask first](#questions-to-ask-first) has three questions
  that this repository cannot answer.
- **No Atlantis board has run any of this.** Every expectation here
  comes from the
  [hardware reference](../boards/tenstorrent/atlantis_slt_mcu/doc/hardware.rst)
  and from the sources, not from a board:
  [What has run where](#what-has-run-where).

## The steps

| Step | Command | Writes to the flash |
| --- | --- | --- |
| [1: hold the flash and measure](#step-1-hold-the-flash-and-measure) | `test-nor.py BMC hold:300` | no |
| [2: check that the flash answers](#step-2-check-that-the-flash-answers) | `bmc reboot` in the BMC's shell, then `test-nor.py BMC probe`. Three times | no |
| [3: run the validation](#step-3-run-the-validation) | `test-nor.py BMC` | **yes, all of it**, and leaves it blank |
| [4: power cycle and reread](#step-4-power-cycle-and-reread) | `test-nor.py BMC unique`, the board's power off and on, `test-nor.py BMC reread`, then `test-nor.py BMC erase` | **yes, all of it**, and leaves it blank |
| [5: write the boot images and boot](#step-5-write-the-boot-images-and-boot) | `scripts/nor-write.py --offset OFFSET BMC IMAGE` for each image, then `power on` | **yes**: the boot images |

| You see | Put in its place |
| --- | --- |
| `test-nor.py`, in the table above | `scripts/bringup/test-nor.py --password-file pw.txt --tty TTY --log-dir logs/BOARD`. Each step gives its command in full |
| `BMC` | The address or the name of the board's BMC, such as `192.0.2.10`. The test speaks HTTPS to it and does not check its certificate |
| `TTY` | The serial device of the BMC's console on your computer. Every run needs it: a probe, a hold and an abort are commands of the BMC's shell, `nor probe`, `nor hold` and `nor abort`, and the test types them there. The run also reads the BMC's log there: it shows the log's lines under a failure, sees a reset of the BMC, and counts the Ethernet driver's `RX buffer` errors |
| `logs/BOARD` | A directory for the logs, such as `logs/slt-1`. The test makes it |
| `pw.txt` | A file whose one line is the BMC's admin password. Without `--password-file` the run asks for it |

Do the steps in this order, from the top of a checkout of this
repository. Tests named behind `BMC` run in place of the validation,
in the order given: `--list` names the tests and the sets. `--yes`
answers the question that a run asks before it writes, for a script.

Every run ends with one of these lines, and has its exit status.
A command line that makes no sense ends with exit status 2.

| The line starts | Meaning | Exit status |
| --- | --- | --- |
| `=== PASS` | The first look and every test passed. A run starts with that look, which writes nothing | 0 |
| `=== FAIL` | The first look or a test failed: [When a test fails](#when-a-test-fails) | 1 |
| `=== INCOMPLETE` | Nothing failed, but a test was skipped (`SKIP`) or not run (`NOT RUN`) | 3 |
| `=== NOT READY` | The run could not start, and says why. That is no fault of the flash path: [What you need](#what-you-need) has what a run needs | 3 |
| `=== INTERRUPTED` | You pressed Ctrl-C. The line says during what | 130 |

## Questions to ask first

These need people who know the board: ask them a day ahead.

**1. Has the mux U21 its supply while the host is off?** Needed before
step 2, and better before step 1: a hold puts 3.3 V on two inputs of
the mux. The flash is on P3V3, which is there whenever the board has
12 V. What supplies its mux is not in this repository. The mux of
the SD slot, a part of the same type, is on a rail that is off while
the host is off. If U21 is too, stop: the BMC takes the flash only
while the host is off, and could never reach it.

**2. Are the flash's write-protect and reset pins tied straight to a
rail?** Needed before step 2. PF7 and PF6 of the MCU, the QUADSPI
lines IO2 and IO3, reach those two pins through the mux. A hold does
not drive them. The first probe or write after a boot starts the flash
driver, and from then on the QUADSPI has both lines: what it does with
them is not in this repository. A pin with a resistor to its rail is
fine. If one is tied straight to a rail, stop after step 1: the MCU
may drive against that rail.

**3. Which boot-mode setting boots from the flash, and which images go
at which offsets?** Needed before step 5. The boot-mode switches are
sections 1 to 3 of J42. This repository has neither their setting for
a boot from the flash, nor the SoC's boot images, nor their offsets.

## What you need

| You need | How to check | If not |
| --- | --- | --- |
| The board on its 12 V supply | The LED DS3 (12V Ready) is lit | "What comes up by itself" in the hardware reference has what the 12 V passes on its way |
| The `atlantis_slt_mcu` image of this repository on the BMC | `nor status` in the BMC's shell answers, and its first line is `boot-flash: idle, host off` | Build and flash it: [atlantis_slt_mcu.md](../boards/atlantis_slt_mcu.md) |
| The network, and the BMC's address | The BMC's console prints `New lease`, then `Address: a.b.c.d`, when it gets an address | `bmc reboot` in the shell makes it print them again. Look at auto power-on (below) first |
| The BMC's admin password, in a file | The first look of any run takes it, or the run ends as `NOT READY` | `config bmc password NEW` in the BMC's shell sets one |
| The host off | `power state` in the BMC's shell answers `Host power state: off` | `power off` |
| Auto power-on off: steps 1, 2 and 4 restart the BMC, and a BMC that starts with it on powers the host on, whatever the flash holds | `config show` in the shell says `Host auto poweron: 0`. The first look of a run also says when it is enabled | `config host auto_poweron disable` |
| The board's power cycled, if the host has run since the board got its power | Nothing shows it. The flash keeps its supply and the BMC does not reset it: the SoC's firmware may have left it in a mode in which it does not answer the BMC | Cycle the power as in [step 4](#step-4-power-cycle-and-reread) |
| No other HTTPS client of the BMC during a run, such as a browser on its web interface | The BMC serves three HTTPS connections at once at most ([https-certificates.md](https-certificates.md#tls-record-size)), and the test needs two | Close them |
| The BMC's console, for its shell and for the test | [atlantis_slt_mcu.md](../boards/atlantis_slt_mcu.md#bmc-serial-console) says which port it is: on the USB-C port J39, at 115200 baud, 8N1. The test needs pyserial (`pip install pyserial`) and the port to itself: close your terminal program for the length of a run | No run starts: without `--tty TTY` the command line makes no sense, and without pyserial, or on a console that shows nothing of this BMC, the run ends as `NOT READY` |
| The boot images, and the answers to question 3 | Step 3 erases what the flash holds, and nothing can read it back first | Without them the board has nothing to boot from after step 3 |
| A meter and a scope, and a way to find the MCU's pins on the board | For steps 1 and 3. This page names the points by the MCU's pins: where they are on the board is not in this repository | |
| One log directory for each board | `--log-dir logs/BOARD`, the same in every run for that board: each run adds to its files | |

## Step 1: hold the flash and measure

A hold turns the mux to the BMC for as long as you ask, and does
nothing else. It sends the flash nothing, so this step works where no
flash answers. Reset the BMC first: type `bmc reboot` in its shell and
wait for `BMC boot complete` and for `Address:`, in either order: a run
that comes before the address ends `NOT READY`. Until the first probe
or write after a boot the MCU drives none of the flash's pins, and the
chip select row below is about that state. Take the readings
`At rest`, close the terminal program, then run:

```
$ scripts/bringup/test-nor.py --password-file pw.txt --tty TTY --log-dir logs/BOARD BMC hold:300
```

`hold:300` holds the flash for five minutes, and `hold` for one. On a
terminal the run shows a line that says `measure now` and the time
left. Measure then, and once more after the line that starts
`PASS hold`. Ctrl-C ends a hold early. Without the network,
`nor hold 300` in the BMC's shell does the same: `nor abort` ends it.

| Where | At rest: before and after | While the flash is held |
| --- | --- | --- |
| PE5 (QSPI_MUX_EN) | low | low. On a scope it is high for about two milliseconds where the hold starts and where it ends: PE6 and PE7 change in the middle of that |
| PE6 and PE7 (QSPI_MUX_IN1 and IN2) | both low | both high |
| `devmem 0x40021010` in the BMC's shell: port E as the MCU reads it. Bits 7, 6 and 5 of the value are IN2, IN1 and EN. To type it while the flash is held, hold the flash with `nor hold 300` in the shell, not with a run: for a run the terminal program has to be closed | 000: the second hexadecimal digit from the right is `0` or `1` | 110: that digit is `c` or `d` (`0xc0` under the mask `0xe0`) |
| The flash's chip select: PB6 at the MCU | PB6 is high. The level at the flash is not in this repository: the mux has it at the SoC | high, 3.3 V on a meter, at PB6 and at the flash. Only the MCU's pull-up holds it: nothing drives it yet, and whether the board has a pull-up of its own is not known |

| What you see | What it means, what to do |
| --- | --- |
| PE5 high at rest | The mux is disconnected: the board pulls EN up, and a BMC that runs drives it low. The SoC cannot reach the flash either. Stop, and see whether the BMC runs |
| PE6 or PE7 high after the line `PASS hold` | The BMC still has the flash: `nor status` says what runs. A BMC that halted on a fatal error keeps the mux until it is reset with the button B3 |
| PE6 and PE7 at different levels | The bus is split between the SoC and the MCU. Press Ctrl-C, and do not go on to step 2 |
| PE6 or PE7 not high, or PE5 not low, while the flash is held | The flash does not reach the BMC, and step 2 would find no flash. The jumpers J57 and J58 strap IN1 and IN2 through 4.7K, and the MCU's outputs must override them: look there first |
| `devmem` as expected, the meter not | The fault is between the MCU's pin and the point that you measure |
| The chip select low, or between the rails, while the flash is held | The MCU's pull-up does not hold the line high against the board. Write the level down: step 2 shows whether the first probe after a boot suffers from it |

The flash's write-protect and reset pins carry no signal from the BMC in
a hold: measure them in step 3, while `zero` runs.

## Step 2: check that the flash answers

Have the answers to questions 1 and 2. A probe takes the flash, reads
its ID and gives the flash back: it writes nothing. The first probe
after a boot of the BMC is the one to watch: it starts the flash
driver, and the MCU begins to drive the flash's pins. So do this three
times: type `bmc reboot` in the BMC's shell, wait for
`BMC boot complete` and `Address:`, close the terminal program and run
the line below. A run probes once in its first look and three times in
`probe`.

```
$ scripts/bringup/test-nor.py --password-file pw.txt --tty TTY --log-dir logs/BOARD BMC probe
```

| What you see | What it means, what to do |
| --- | --- |
| `note  no flash has answered since the BMC booted`, `ok    a flash answers: c2 20 18, 16777216 bytes (16 MiB)`, then `PASS probe`, `=== PASS: 1 passed` and `Nothing was written to the flash.` | The mux gives the flash to the BMC, and the flash answers as the SLT's part every time, the first time after a boot too. Go on |
| The same, without the `note` line | A probe or a write has run since the BMC booted, and has started the flash driver. This run did not see the first probe after the boot: `bmc reboot`, and run the line again |
| `FAIL look` with the explanation `cold` (the line under it starts `What it means (cold)`), then `PASS probe` and `=== FAIL: look failed` | The first probe after the boot found no flash, and one two seconds later did. In that first job the mux turns before the flash driver starts: until it has started, nothing but the MCU's pull-up holds the flash's chip select. A finding, not a reason to stop: write down whether it happens after every reset, and go on |
| `FAIL look` with the explanation `no-flash`, and no test is run | No flash answered either probe. A mux that did not turn and a flash that is not there look the same. The explanation says how to read the ID that came. Then: the table of step 1, question 1, and a power cycle of the board if the host has run |
| `FAIL look` with the explanation `part` or `unsupported` | A flash answers, but not one that the test or the BMC takes for the SLT's. Nothing was written. Compare the ID in the `FAIL` line with the part on the board: an ID that changes from run to run points at the signals |

**For a scope on a flash that does not answer**: each run probes
twice in its look, two seconds apart, and each `nor probe` in the
BMC's shell probes once more. At the MCU the lines are PB6 (chip
select), PB2 (clock), PF8 (data to the flash) and PF9 (data from it,
which the MCU pulls down). `probe:200` in place of `probe` is for a
flash that answers the look: 200 probes in a row. The first one
that fails or reads another ID ends the test.

## Step 3: run the validation

```
$ scripts/bringup/test-nor.py --password-file pw.txt --tty TTY --log-dir logs/BOARD BMC
```

The run starts with a look that writes nothing:

| The look prints | What it has checked |
| --- | --- |
| `ok    BMC answers and takes the password` | The BMC is reachable, takes the login and has the boot flash writer |
| `ok    firmware VERSION, flash boot-flash: idle, the host is off` | No job has the flash, and the host is off. `VERSION` is the build that is tested. A line that starts `note  auto power-on is enabled` follows where it is: [What you need](#what-you-need) |
| `ok    the console on TTY is this BMC's` | The console is this BMC's: the BMC logs a request that it turns down, and the look sends one, which starts no job, before it types anything there |
| `ok    a flash answers: c2 20 18, 16777216 bytes (16 MiB)` | One probe. Any other ID or size ends the run here, as in step 2 |

Then the run names its tests and estimates its time. It says that the
boot flash will be overwritten and left blank and that `interlock`
asks for a real host power on, which the BMC must refuse. It asks, and
only the word `yes` goes on. The tests run in this order: `probe`,
`interlock`, `zero`, `unique`, `reread`, `client`, `erase`
([What each test shows](#what-each-test-shows)). On a terminal a line
says how far a test is, with the address and the time left. Each test
ends with its result line, which starts `PASS`, `FAIL` or `SKIP`.

**The board is validated when all seven tests of one run pass.** The
run then ends with `=== PASS: 7 passed`, `The flash is blank.` and a
paragraph that starts `That is the BMC's side of the boot flash.`
Steps 4 and 5 still follow:
[What a pass does not show](#what-a-pass-does-not-show).

- **The time.** For the 16 MiB of an SLT's flash the run prints
  `About 13 minutes, going by the stand-in's flash`, and that no
  Atlantis board has been timed. The figure is from an earlier form of
  the writer, on the stand-in, a Nucleo board with another flash part,
  on 2026-11-30:
  [nor-nucleo.md](nor-nucleo.md#what-it-measured).
- **Keep the host off until step 5.** The BMC refuses host power on
  while a job runs, not between two tests or two steps, and the flash
  holds test data or nothing all that time.
- **The scope, while `zero` runs.** `zero` is one job, which has the
  flash for about two minutes of that estimate. Look at the flash's
  write-protect and reset pins, PF7 and PF6 at the MCU, during a
  transfer and between two. This repository has no level to expect
  there: write down what you see. A level between the rails means that
  the board and the MCU drive the pin against each other (question 2).
  Look at the clock (PB2, 8 MHz) and the data lines (PF8, PF9) too.

## Step 4: power cycle and reread

This shows that the flash keeps its data without power. Step 3 left
it blank, so first write data that differs in every page. The run ends
with `=== PASS: 1 passed` and says that the flash holds test data:

```
$ scripts/bringup/test-nor.py --password-file pw.txt --tty TTY --log-dir logs/BOARD BMC unique
```

1. Cycle the board's power, **never while a run or a job is in
   progress**: a write that loses its power can leave a sector half
   erased. The button B1 disables the board's 12 V: hold it until the
   LED DS3 (12V Ready) has been dark for some seconds, so that the
   flash's 3.3 V has gone too. A reset of the BMC is not enough,
   because the flash keeps its supply.
2. Wait for `BMC boot complete` on the BMC's console. The MCU is on
   the flash's 3.3 V: no new boot means that the power was not off.
3. Type `power state` in the BMC's shell: the host must be off. If it
   is on, auto power-on is enabled and the SoC has started from test
   data: `power off`, `config host auto_poweron disable`, and cycle the
   power once more. Then:

   ```
   $ scripts/bringup/test-nor.py --password-file pw.txt --tty TTY --log-dir logs/BOARD BMC reread
   ```
4. When `reread` has passed, run the same line with `erase` in place of
   `reread`: it ends `=== PASS: 1 passed` and `The flash is blank.`

| What you see | What it means, what to do |
| --- | --- |
| `PASS reread` ... `nothing was written: all 17 pieces hold unique's data`, then `=== PASS: 1 passed` | Every sector held its own data after the power cycle. Go on to `erase`. On a board that showed `cold` in step 2, the look of this run, the first job after the boot, can fail the same way: the run then ends `=== FAIL: look failed; 1 passed`, and `PASS reread` still stands |
| `FAIL reread` ... `the flash does not hold unique's data`, explanation `changed` | No sector of the first piece held the data, and the test stopped there. Was `unique` the last test that wrote the flash? If it was, the flash lost its data |
| `FAIL reread` ... `sectors that differed and were written again:` and the pieces, explanation `changed` | Those pieces held other data, and the BMC has written them again. Run the line with `unique reread` in place of `reread`, without a power cycle: pieces that differ again, in other places each time, point at the signals and not at the flash. To see whether the flash loses data without power, do the whole step once more |

## Step 5: write the boot images and boot

Have the answers to question 3. The host is still off.

1. Write each boot image at its offset:

   ```
   $ scripts/nor-write.py --insecure --password-file pw.txt --offset OFFSET BMC IMAGE
   ```

   The last line starts `ok, crc32` and counts the sectors that the
   BMC wrote and those that held the image already. A failure is one
   line that starts `nor-write:`. Then keep the host off, and read
   [When a write fails or stalls](nor.md#when-a-write-fails-or-stalls).
   [nor.md](nor.md#writing-an-image) has the options and a sample run.
   Each image is a write of its own: nothing checks that two images
   do not overlap, and the host can be powered on between two.
2. Set the boot-mode switches on J42 for a boot from the flash.
3. Open the SoC's two consoles through the BMC, then type `power on`
   in the BMC's shell: `nc BMC 23` has the boot ROM and the
   first-stage boot loader, `nc BMC 22` OpenSBI and Linux. What they
   print for a boot from the flash comes with the SoC's boot firmware.

A boot of the SoC from the flash is the only proof that the mux gives
the flash back, and that the SoC reads what the BMC wrote. A boot that
fails proves nothing about the mux by itself: "SoC reset" and the
`power on` item of the bring-up checklist, in the hardware reference,
have what else keeps the SoC from starting.

## When a test fails

Under a `FAIL` the run prints what it knows, in these parts:

| Part | What it is |
| --- | --- |
| The `FAIL` line | The test, its seconds, and what went wrong: what the BMC said, or what the test found |
| `Its console` | What the BMC logged during the test: its first two warnings and errors, and its last two |
| `What it means` | What the failure says about the board. The name in brackets is the name of the explanation |
| `What to check` | What to measure or look at next. Start here |
| `Now`, `See` | The state that the flash and the BMC are left in, where the explanation has one, and the heading of this page that says more |

This `FAIL` is from the simulated board,
[nor_sim.py](../scripts/bringup/nor_sim.py), on 2026-12-04, with a
cell that does not program in each of three sectors:

```
FAIL zero               15.7 s  sectors that refused the data: 3, 0x184000-0x186fff; sent once more,
                                0 of the first 3 took it (sectors written: 4093, 3 ms each; RX
                                buffer errors logged: 0)
     Its console: [00:00:18.647,000] <err> wallabmc_nor: boot-flash: verify mismatch at 0x184000
     Its console: [00:00:18.647,000] <err> wallabmc_nor: boot-flash: verify mismatch
     Its console: [00:00:28.677,000] <err> wallabmc_nor: boot-flash: verify mismatch at 0x186000
     Its console: [00:00:28.677,000] <err> wallabmc_nor: boot-flash: verify mismatch
     What it means (cells): Sectors refuse the data, twice in a pass, while others take it: cells
         that do not program or erase, or a protected range.
     What to check:
       - Run the test again: the same sectors every time are the flash, other sectors every time are
         the signals.
       - The result line and the log have the sectors.
     Now: A refused sector may hold neither the old data nor the new.
     See: docs/nor-slt.md, "When a test fails"
```

`scripts/bringup/test-nor.py --explain` prints every explanation, and
`--explain NAME` one: this page does not repeat them. They were
written before any board had failed: a failure may fit none of them.

**A failure does not stop the run**, and an explanation that was
printed once is only named the next time. Seven things stop it, and a
line that starts `NOT RUN` then names the tests that were left: a look
that fails, unless a second probe found the flash (`cold`, or
`unstable` after an earlier probe), a BMC that stops answering, a
console that is lost, a job that stands still, a flash that takes no
data (`protected`), a power on that the BMC did not refuse
(`interlock`), and after a failed test a probe that the BMC does not
take or the flash does not answer (`driver`).

**A test goes on behind a sector that refuses its data.** `zero`,
`unique` and `erase` each send the whole flash in one request. Where a
sector does not read back as written, the BMC ends that job. The test
sends that sector once more by itself, the first eight of them only,
and goes on behind it with a new request. Its result line then has the
number of refused sectors and their address ranges: the first twelve,
and the log has all in a line that starts `refused:`. It also says how
many took the data the second time, the sectors written, and those
`that held the data already and prove nothing`. Refused twice is the
explanation `cells`, taken the second time `unstable`. Every refused
sector costs seconds, and a test gives up after 200. The explanation
`unstable` names `nor_slow.overlay`: it is in
`boards/tenstorrent/atlantis_slt_mcu/support`, and its first lines say
how a build takes it.

**A job that stands still.** The BMC reports a job that has not moved
for 15 s as stalled, and `nor status` then says `(stalled)`. The test
waits 30 s more, fails with the explanation `stalled` and stops the
run. The flash driver waits for the flash without a time limit:
`nor abort` does not end such a job. Until the BMC is reset, it keeps
the flash and refuses host power on
([nor.md](nor.md#when-a-write-fails-or-stalls)). Before the reset,
look with a scope at the flash's data output, PF9 at the MCU, which
the driver keeps asking. Check with `config show` that auto power-on
is off: a BMC that is reset with it on powers the host on, whatever
the flash holds. Then reset the BMC, with `bmc reboot` in its shell or
the button B3, and probe again as in step 2. Not the button B2: held
for ten seconds it clears the BMC's settings.

**The log.** `test-nor-results.log` in the directory of `--log-dir`
has what every run there printed, except the question and the line
that says how far a test is. The password is not in it.
`test-nor-console.log` beside it has what the BMC's console printed.
Without `--log-dir` the run makes a new directory under the system's
temporary directory, and names it at its start and its end.

## What each test shows

| Test | Sets | What it does | What a pass shows about the board |
| --- | --- | --- | --- |
| the look | every run | Asks the BMC for its status, checks that the console is this BMC's, then probes once. No probe where only `hold` runs | The BMC is reachable and has the writer, and the host is off. The mux gives the flash to the BMC, and the flash answers `c2 20 18`, 16 MiB |
| `probe` | `board`, `all` | Three probes, or `probe:N` for N: the BMC takes the flash and reads its ID | The same flash answers through the mux every time |
| `interlock` | `board`, `all` | A hold, a real host power on through Redfish meanwhile, then an abort | The BMC refuses the power on and the host stays off: the SoC and the BMC never have the flash together. If it does not refuse, the test powers the host off and the run stops |
| `zero` | `board`, `all` | 00 over the whole flash | Every sector programs: no write protection, no cell stuck at 1 |
| `unique` | `board`, `all` | Data that differs in every 256-byte page, over the whole flash | Every sector takes its own data, and after `zero` every sector had to be erased for it. On a blank flash it erases nothing |
| `reread` | `board`, `all` | `unique`'s data again, in 17 pieces: 64 KiB first, then up to a megabyte each | Nothing had to be written: every sector still holds its own data. Run alone after a power cycle, it shows that the data survived it |
| `client` | `board`, `all` | `scripts/nor-write.py` writes a megabyte of random data at `0x400123`, an offset inside a sector, twice. `client:OFFSET` puts it elsewhere | The tool that writes the boot images works with this board over the network, and its second run finds nothing to write |
| `abort` | `all` | A slow upload, an abort in the middle of it, then the same data whole | The firmware more than the board: the job ends, and the sectors that were done hold their data |
| `pieces` | `all` | An image of 64 KiB in four requests on one connection, each one piece of it with a `Content-Range` ([nor.md](nor.md#writing-an-image) has the rules), and after the first a piece that is not the next | The firmware more than the board: the BMC answers 204 to a piece that another follows and 409 to the one out of its turn, the write goes on, and the flash has the image |
| `soak` | `all` | One-sector writes of changing data in the first megabyte for five minutes, or `soak:SECONDS`, while a second thread fetches a page over a new connection every 0.3 s | No job fails and none takes over 3 s: the flash controller does not stall under load |
| `erase` | `board`, `all` | ff over the whole flash | Every sector erases. The flash is left blank |
| `hold` | by name only | Keeps the mux at the BMC for a minute, or `hold:SECONDS`, and leaves the flash alone | Nothing by itself: it is for the meter of step 1. It needs no flash |

The validation is the set `board`. In its order no sector is left out:
after `zero`, `unique` has to erase every sector, and `erase` again.

## What a pass does not show

The BMC reads the flash back through the pins that it wrote through,
and does not read the mux lines back: a pass shows its side only.

| Not shown by a pass | Where it is checked |
| --- | --- |
| The mux gives the flash back to the SoC | The meter of [step 1](#step-1-hold-the-flash-and-measure) sees the lines go back. Only [step 5](#step-5-write-the-boot-images-and-boot) proves it |
| What the flash's write-protect and reset pins do while the BMC has the flash | Question 2, and the scope of [step 3](#step-3-run-the-validation) |
| The data survives without power | [Step 4](#step-4-power-cycle-and-reread) |
| The SoC boots from the flash | [Step 5](#step-5-write-the-boot-images-and-boot) |
| Another reader finds in the flash what the BMC wrote | Nothing but the BMC has read the flash: the writer has no request that returns its content. The SoC is the first other reader, in step 5 |

## Try it without a board

[nor_sim.py](../scripts/bringup/nor_sim.py) is a simulated board: the
BMC's boot flash writer on this computer, over plain HTTP, with the
flash of an SLT in memory and a pseudo-terminal as its console. Use it
to see a run, and a failure, before a board is on the bench. Start it
in one terminal, with a fault if you like, and run the test in another
with the console and the address that it printed. The password is
`sim`:

```
$ scripts/bringup/nor_sim.py --http 0 bad=0x184000+3
console /dev/pts/11
Boot flash writer on http://127.0.0.1:38787, password sim

$ scripts/bringup/test-nor.py --tty /dev/pts/11 http://127.0.0.1:38787
```

`--http 0` takes any free port. `bad=0x184000+3` is a cell that does
not program in each of three sectors. Among the other faults are
`no-flash`, `cold`, `protected` and `stall=100`: `--help` names them
all. `--flash FILE` keeps the flash in a file: stop the simulated
board after `unique`, start it again on that file, and it has been
through the power cycle of step 4. `scripts/nor-write.py` writes to it
too.

[run_nor_selftest.py](../scripts/bringup/run_nor_selftest.py) checks
the test itself. It runs the test against a healthy simulated board
and one for each fault, and compares the exit status, the verdicts and
the names of the explanations with what it expects. `--list` names its
cases, and `--show protected` prints the run of that case as a user
sees it. Neither script runs the firmware: the simulated board was
written from the same reading of `src/nor.c` as the test.
[Testing the writer](nor.md#testing-the-writer) says what does.

## What has run where

| Where | What | When |
| --- | --- | --- |
| An Atlantis board | Nothing | |
| The NUCLEO-F756ZG stand-in | Not this form of the writer or of the test. An earlier form of both, with the same per-sector logic behind another interface: [nor-nucleo.md](nor-nucleo.md#what-it-measured) | 2026-11-27 and 2026-11-30 |
| QEMU | The firmware, with `test-nor.py --qemu`: the validation of step 3 over plain HTTP, on a simulated flash of four 1 KiB sectors that has no ID, with a pseudo-terminal as the BMC's console. [run_qemu_nor.py](../scripts/run_qemu_nor.py) runs it | 2026-12-04 |
| The firmware built as a Linux program (Zephyr's `native_sim`) | The upload over HTTPS: `scripts/nor-write.py` in one request and in pieces, and eleven tests of `test-nor.py`, with the program's own console, on a flash of 2 MiB in RAM. It used the computer's sockets in place of Zephyr's TCP, on a bed that is not in this repository | 2026-12-04 |
| The simulated board | The test, not the firmware: all 59 cases of [run_nor_selftest.py](../scripts/bringup/run_nor_selftest.py), its two slow ones among them | 2026-12-04 |
