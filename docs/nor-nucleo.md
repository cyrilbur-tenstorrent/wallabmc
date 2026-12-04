# A NUCLEO-F756ZG with a flash module as the Atlantis SLT boot flash

The BMC can write an image to the host's boot flash while the host is
off: [Writing the boot flash](../README.md#writing-the-boot-flash) in
the README has the command, and [nor.md](nor.md) the rest. On the SLT
that flash is on the board, behind a mux. On a NUCLEO-F756ZG standing
in for the SLT there is no flash, so a W25Q128 SPI NOR module is
jumper-wired to the same MCU pins: six leads and a second ground, and
no soldering. The Nucleo runs the `atlantis_slt_mcu` image itself, with
one overlay, so the writer can be tried without the board.

The stand-in has no mux, and its flash is not the part that the SLT
has: it cannot stand in for either. The BMC still drives the three mux
lines, which go nowhere here and can be probed.

## Wiring table

Wire by the names printed on the module, not by the order of its
header, which differs from module to module. DI is the flash's input
(MOSI) and DO its output (MISO). All leads go to the Zio sockets, the
female headers on top of the board.

| Module pin | Signal | MCU pin | Zio socket, pin, name |
| --- | --- | --- | --- |
| VCC | 3.3 V supply, about 25 mA at most | - | CN8 pin 7, "+3V3" |
| GND | ground | - | CN9 pin 23, "GND" |
| GND, second lead | ground beside the clock | - | CN10 pin 17, "GND" |
| CS | QUADSPI_BK1_NCS | PB6 | CN10 pin 13, D26 "QSPI_CS" |
| CLK | QUADSPI_CLK | PB2 | CN10 pin 15, D27 "QSPI_CLK" |
| DI (IO0) | QUADSPI_BK1_IO0 | PF8 | CN9 pin 24, D61 "SAI_B_SCK" |
| DO (IO1) | QUADSPI_BK1_IO1 | PF9 | CN9 pin 28, D63 "SAI_B_FS" |
| WP (IO2) | QUADSPI_BK1_IO2 | PF7 | **do not wire** (it is CN9 pin 26, D62) |
| HOLD (IO3) | QUADSPI_BK1_IO3 | PF6 | **do not wire** (it is on no Zio socket) |

Seen from above with the ST-LINK at the top, pin 1 of every Zio socket
is at the ST-LINK end, the odd pins are its left column and the even
pins its right. Two traps:

- **+5V is the next hole below +3V3 in the same column of CN8**, pin 9
  under pin 7. One row off destroys the flash. Before the module is
  connected, check with a meter: with the board powered, CN8 pin 7
  reads 3.3 V to ground and the hole below it 5 V. With the board
  unpowered, CN9 pin 23 and CN10 pin 17 must read as ground: that
  checks the count on the two sockets that carry the signals.
- The Nucleo's manual names CN10 pins 19, 21, 23 and 25 QSPI_BK1_IO3,
  IO1, IO0 and IO2. They are not the pins of the Atlantis boards,
  whose IO0 and IO1 are on CN9, under the manual's name SAI_B.

The SLT's three mux lines are not wired, and useful as probe points:
the BMC drives them here as it does there. A job is a probe, a write
or a hold, and `nor hold` in the BMC's shell lasts a minute.

| Signal | MCU pin | Zio socket, pin, name | Level |
| --- | --- | --- | --- |
| QSPI_MUX_EN | PE5 | CN9 pin 18, D58 | low; high for a moment where a job starts and where it ends |
| QSPI_MUX_IN1 | PE6 | CN9 pin 20, D59 | low; high during a job |
| QSPI_MUX_IN2 | PE7 | CN10 pin 20, D41 | low; high during a job |

The Zio positions are from ST's user manual of the Nucleo-144 boards,
UM1974; the MCU pins are those of the `quadspi` node and of the mux
lines in `boards/tenstorrent/common/atlantis_mcu.dtsi`.

## Rules

1. **3V3 only.** VCC goes to CN8 pin 7, never to +5V (CN8 pin 9), VIN,
   IOREF or AVDD: the flash is a 2.7 to 3.6 V part. A module with a
   regulator or a level shifter will not do.
2. **CS needs a 10 kΩ pull-up to 3V3**, unless the module has one:
   4.7 to 10 kΩ from its CS pin to VCC says that it has. The MCU does
   not drive PB6 from its reset until the first probe or write, and a
   CS that floats can select the flash at random. The BMC pulls PB6
   up itself once it runs, but weakly, and not while it is in reset.
3. **PF7 and PF6 stay off the module**, and CN9 pin 26 stays empty.
   Single-line transfers need neither pin. Once the BMC has used the
   flash the QUADSPI has both and may drive them: PF7 driven low on a
   WP pin that the module ties to VCC would be a short.
4. **WP and HOLD must be high at the module**, tied to VCC or pulled
   up on its PCB: pins 3 and 7 of the chip, whose pin 8 is VCC. Where
   they float, fit 10 kΩ from each to VCC, or the chip may sit in hold.
5. **Leads of 10 cm or less, all of one length**, and the second
   ground lead beside the clock lead. CN9 and CN10 are on opposite
   sides of the board: the module goes between them, over the MCU.
6. **Wire with the board unpowered**, GND first and VCC last. Never
   leave signal leads on a module without its VCC while the board has
   power: after the first probe or write the BMC drives CS, CLK and
   DI, and would feed the chip through its inputs.
7. **Nothing else changes on the Nucleo**: no solder bridge and no
   jumper. The overlay below uses none of the pins in the two tables.

## Build and flash

The stand-in runs the `atlantis_slt_mcu` image, with the SLT's pins:
the Nucleo's STM32F756ZG is the SLT's STM32F746ZG with a crypto
processor that WallaBMC does not use. It is not the `nucleo_f756zg`
build, which is WallaBMC for the Nucleo itself
([nucleo_f7.md](../boards/nucleo_f7.md)) and has no boot flash writer.

The image needs a few devicetree changes to run on the Nucleo, none of
them for the flash. `nucleo_f756zg_test.overlay`, in
`boards/tenstorrent/atlantis_slt_mcu/support`, makes them:

- the BMC's shell and log are on the ST-LINK's serial port, USART3.
  The Host console, which has USART3 on the board, goes to UART8,
  which the shell has there;
- the 8 MHz clock comes from the ST-LINK: the Nucleo has no crystal;
- the Ethernet PHY is the Nucleo's, in RMII mode at address 0 and with
  no reset line;
- the Ascalon JTAG chain is off. Two of its pins, PG11 and PG13, are
  RMII lines of the Nucleo, and its daemon would make them inputs.

The application and MCUboot both take the overlay:

```
cd wallabmc
S=$PWD/boards/tenstorrent/atlantis_slt_mcu/support
west build -p --sysbuild -b atlantis_slt_mcu -- \
    -DEXTRA_DTC_OVERLAY_FILE=$S/nucleo_f756zg_test.overlay \
    -Dmcuboot_EXTRA_DTC_OVERLAY_FILE=$S/nucleo_f756zg_test.overlay
```

Flash MCUboot and the signed application with the on-board ST-LINK:

```
openocd -f board/st_nucleo_f7.cfg \
  -c 'init; reset halt; flash write_image erase build/mcuboot/zephyr/zephyr.hex; flash write_image erase build/wallabmc/zephyr/zephyr.signed.hex; reset run; exit'
```

`nor_slow.overlay`, in the same directory, is for leads that are too
long: the flash at 1 MHz, where the board has 8 MHz, and softer edges
on CLK, CS and IO0. If that build writes the flash and the other does
not, the leads are the problem and not the firmware: 8 MHz is what the
SLT's image has. Only the application takes it, last in its list:
this line in place of the first `-D` line above.

```
    "-DEXTRA_DTC_OVERLAY_FILE=$S/nucleo_f756zg_test.overlay;$S/nor_slow.overlay" \
```

## First use

The BMC's console is the ST-LINK's serial port, at 115200 baud, 8N1.
Its boot log says nothing about the flash: the BMC does not touch it
until a job starts, and takes `nor` commands once it has printed
`BMC boot complete`. Put the Nucleo's Ethernet socket on a network
that gives out addresses: the console prints the Nucleo's when it has
one, `New lease`, then `Address: a.b.c.d`. The build gives the image a
random admin password: type `config bmc password NEW` on the console to
set your own, and put it in a file, `pw.txt` below.

`nor probe` takes the flash and reads its ID, and writes nothing.
`nor status` shows the writer's state and the last job:

```
uart:~$ nor probe
uart:~$ nor status
```

The probe prints the flash's ID, its number of 4 KiB sectors and its
size. A W25Q128 answers `ef 40 18` or `ef 70 18`, the second where
its marking ends in JVSM, with 4096 sectors and 16 MiB.
[Flash parts](nor.md#flash-parts) says what else is served. The first
line of the status must end in `host off`: no job starts otherwise.

Then write a megabyte of random data, twice, from the top of this
tree. `BMC` is the Nucleo's address:

```
$ head -c 1048576 /dev/urandom > /tmp/nor-test.bin
$ scripts/nor-write.py --insecure --password-file pw.txt --offset 0x400000 BMC /tmp/nor-test.bin
$ scripts/nor-write.py --insecure --password-file pw.txt --offset 0x400000 BMC /tmp/nor-test.bin
```

The last line of a run starts `ok, crc32` and has, in brackets, the
sectors that were written and those that were found unchanged. A
megabyte is 256 sectors. The first run writes them: a blank module is
only programmed, and one that holds other data is erased as well,
which takes longer. The second run writes none and finds 256
unchanged. So must a third, after the board's power has been off and
on: the data is in the flash.

A job that fails names its error in the shell, in the BMC's log and in
the last line of `nor-write.py`. After `no flash`, a log line just
before the error says what the data line read. Where no flash has
answered since the BMC booted, it is the flash driver's:
`SFDP magic ... invalid`. Once one has, it is `the ID reads ...`, and
`flash_id` in `GET /nor` has the same bytes
(`curl -k -u admin https://BMC/nor`). After `verify mismatch` the log
has the address.

| What you see | What to check |
| --- | --- |
| `no flash`, and what was read is zeroes | Nothing drives DO. Measure 3.3 V across the module's VCC and GND. Check CS at CN10 pin 13, CLK at CN10 pin 15, DI at CN9 pin 24 and DO at CN9 pin 28 (not pin 26, not CN10), and that HOLD is high at the chip. A part without SFDP tables looks the same |
| `no flash`, and what was read is ones (`ff`) | DO is held high: look at where its lead goes |
| `no flash` at the first probe after a boot of the BMC, and the next probe finds the flash | CS is not held high until the BMC first drives it: fit the pull-up of rule 2 |
| `unsupported flash` | The last byte of the ID is not `18`, which is 16 MiB, or the part has no 4 KiB erase. `flash_id` in `GET /nor` has the ID: compare it with the chip's marking |
| `verify mismatch` in the first sector of every write | The flash takes commands and keeps no data: block protection bits are set in its status register, as on a used chip. The BMC never writes that register. Clear them with a programmer, or use another module |
| `verify mismatch` at the same addresses in every run, while other sectors take data | Cells of the module that no longer program, as the module of [What it measured](#what-it-measured) has. Use another module, or keep clear of those sectors |
| `verify mismatch` at addresses that vary, `unstable read`, or an ID that changes from probe to probe | The leads. In this order: shorter leads of one length and the second ground; `nor_slow.overlay`; 33 to 100 Ω in series with CLK at the Nucleo's end, CN10 pin 15 |

[When a write fails or stalls](nor.md#when-a-write-fails-or-stalls)
has every error, and what a failed write leaves in the flash.

## The hardware test

`scripts/bringup/test-nor.py` sends test data over HTTPS, types the
shell's `nor` commands on the BMC's console and compares what the BMC
reports with what it sent. **It overwrites the whole flash.**
[nor-slt.md](nor-slt.md) describes the test and how to read its
results. What is different on this bench:

- `--nucleo` says that the board is this stand-in. The run then takes
  whatever flash ID answers, where an SLT must answer `c2 20 18`, and
  its texts do not speak of an SLT.
- `TTY` below is the ST-LINK's serial port, the BMC's console:
  `/dev/ttyACM0` on most Linux computers. Every run needs it, and
  pyserial: the test types its probes, holds and aborts there, and
  reads the console as well. Nothing else may read that port meanwhile.

```
$ scripts/bringup/test-nor.py --nucleo --password-file pw.txt --tty TTY BMC
$ scripts/bringup/test-nor.py --nucleo --password-file pw.txt --tty TTY BMC all
```

The first line runs the set `board`, the validation of a board as for
an SLT, and the second the set `all`, which adds `abort`, `pieces` and
`soak`. Each asks before it writes. `--list` names the tests and the
sets.

## What it measured

These figures are of an earlier form of the writer: the same
per-sector logic behind another interface. That form ran on this bench
on 2026-11-27 and 2026-11-30, with the CPU caches on, the flash at
8 MHz, a module that answers `ef 40 18`, and a TCP window of 20480
bytes where an upload now has 4096. The times are those of 2026-11-30.
They are the module's and the per-sector logic's, and say nothing of
what HTTPS and the web server add.

| What | Result |
| --- | --- |
| One 4 KiB sector, the BMC's time | unchanged 6 ms, programmed onto blank 22 ms, programmed over data 21 ms, erased 54 ms, erased and programmed 66 ms |
| A megabyte from the client of that form | programmed in 5.8 s, found unchanged in 1.6 s, erased and programmed in 17.0 s |
| The whole flash | zeroes 136 s, data derived from the address 314 s, the same data again 69 s, erased 232 s |
| One-sector writes for five minutes while the web UI was fetched | 17 passes over a megabyte, 706 fetches, the slowest write answered after 0.2 s. On 2026-11-27, on an image without the MPU region over the QUADSPI memory-mapped window, the same test failed in four runs of four, within a minute, and a write of 768 sectors failed in 15 runs of 20 while curl sent HTTPS requests in a loop; with the region, in none of 8. [nor.md](nor.md#known-issues-and-open-questions) has the cause |
| The module of that bench | 64 sectors have cells that do not program: four in every eight from 0x184000 to 0x1fffff. Data that wants a 0 in such a cell failed its read-back every time. The whole-flash times include these sectors |

The writer as it is in this tree has been built for the stand-in, with
and without `nor_slow.overlay`, on 2026-12-04. It has not run on it.

## What the stand-in does not cover

The bring-up of an SLT must show what the Nucleo does not have:

- the mux: PE5, PE6 and PE7 toggle into nothing here. Only the board
  can show that they turn the flash to the BMC, and back to the SoC;
- a boot of the SoC from what the BMC wrote: the Nucleo has no SoC;
- the flash part: the SLT has an MX25L12833F, which answers
  `c2 20 18`, where the module is a W25Q128;
- the board's power: the flash and its mux must have their supply
  while the host is off, which is when the BMC writes. The module is
  on the Nucleo's 3V3, which is always there;
- the write-protect and reset pins: on the SLT, PF7 and PF6 reach
  those pins of the flash through the mux. Here they are not wired;
- the first job after a boot of the BMC: on the SLT the mux connects
  the flash to MCU pins that nothing drives yet, and the chip select
  has only the MCU's own pull-up. Here the module has the pull-up of
  rule 2.
