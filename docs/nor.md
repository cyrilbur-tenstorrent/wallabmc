# The boot flash writer

The BMC can write an image to the host's boot flash while the host is
off: a mux on the board connects that SPI NOR flash to the host's SoC
or to the BMC's MCU. This page is the reference for the writer.

- To write an image you only need the command in the README:
  [Writing the boot flash](../README.md#writing-the-boot-flash).
- To validate the boot flash path of a new Atlantis SLT board at
  bring-up, see [nor-slt.md](nor-slt.md).

Contents:

- [Writing an image](#writing-an-image)
- [What the BMC does during a write](#what-the-bmc-does-during-a-write)
- [When a write fails or stalls](#when-a-write-fails-or-stalls)
- [HTTP endpoints](#http-endpoints)
- [Boards, devicetree and Kconfig](#boards-devicetree-and-kconfig)
- [Flash parts](#flash-parts)
- [Known issues and open questions](#known-issues-and-open-questions)
- [Testing the writer](#testing-the-writer)

## Writing an image

```
scripts/nor-write.py --insecure --password-file pw.txt --offset 0x10000 BMC fw.bin
```

[nor-write.py](../scripts/nor-write.py) sends the image and checks the
result against it. The host must be off. The flash is overwritten from
the offset for the length of the image; the rest is kept.

| Part of the command | Meaning |
| --- | --- |
| `--insecure`, or `-k` | Accept the BMC's self-signed certificate |
| `--cafile ca.pem` | In place of `--insecure`: check the BMC's certificate against the CA certificate in `ca.pem` |
| `--password-file pw.txt` | A file that holds the BMC's admin password. Without it the tool asks for the password |
| `--offset 0x10000` | Where in the flash the image goes, in bytes: decimal, or hexadecimal behind `0x`. Without it, at the start of the flash |
| `BMC` | The BMC's name or address, for example `wallabmc.local.net`. A BMC without `CONFIG_APP_HTTPS` is given with `http://` in front |
| `fw.bin` | The raw image: its bytes go into the flash as they are |
| `--pieces BYTES` | Send the image in requests of at most `BYTES` each, as a browser has to: see "In pieces" below. The tool needs no pieces |

A failure is one line that starts `nor-write:`, and exit status 1; a
command line that the tool does not take is its usage message, and exit
status 2. A good run ends in an `ok` line: this one of 2026-12-04 was
against the firmware under QEMU, whose flash, `simflash`, has four
sectors of 1 KiB:

```
$ scripts/nor-write.py --password-file pw.txt --offset 0x400 http://127.0.0.1:39375 fw.bin
fw.bin: 2000 bytes, crc32 23539111
simflash: sending to 127.0.0.1, at 0x400
sent 2000 of 2000 bytes, 100%, 1953 KB/s
ok, crc32 23539111 (2 sectors written, 0 unchanged)
```

The last line counts the sectors that had to be written and those that
held the image's bytes already. Sending an image again is the way to
check that the flash holds it: nothing is written then.

**Over HTTPS, use nor-write.py.** It sends the image in TLS records of
3 KiB, under the 4 KiB that the BMC takes
(`CONFIG_MBEDTLS_SSL_IN_CONTENT_LEN`), as a firmware update needs too.
curl and browsers send records of up to 16 KiB: the BMC takes no request
of more than 4 KiB from them.

**Over plain HTTP**, when the BMC serves it, curl works too. Here the
BMC's address is in `$BMC` and the admin password in `$PASSWORD`, and
`-T` makes curl send the file as it reads it:

```
curl -u admin:$PASSWORD -H 'Content-Type: application/octet-stream' \
  -X POST -T fw.bin "http://$BMC/nor/write?offset=0x10000"  # 200 and the status
```

The image is the body of a `POST` to `/nor/write`, and the BMC writes
it to the flash as it arrives. It comes as a firmware image comes to
the UpdateService: in one request, or in pieces.
[bmc_upload.py](../scripts/bmc_upload.py) is what nor-write.py and
[fw-upload.py](../scripts/fw-upload.py) both send with.

**In pieces.** Each piece is a `POST` with a `Content-Range`, which
says where the piece belongs: `bytes first-last/total`. The pieces
come in order, and each repeats the image's `?offset=N`.

- A request without the header, or with a range that starts at 0,
  starts a write. Any other must be the next piece of the write that
  is under way, and is answered 409 if it is not.
- The BMC answers 204 to a piece, and to the last one as to an image
  that came whole: 200 once every sector is written and read back.
- The flash stays taken between two pieces, and host power on is
  refused meanwhile. A write that gets no piece for 60 s ends as
  `upload stalled`.
- A new image gives up one in pieces that is under way.

`nor-write.py --pieces 3072` sends an image that way. That is for a
client that cannot bound its TLS records, which the tool can: it needs
no pieces.

The BMC answers 400 when it could not keep one of the headers it
reads, since that may have been a `Content-Range`. A BMC that serves
only HTTPS reads the `Host` header too, and cannot keep a `Host` of
more than 47 characters: where the BMC's name is that long, give its
address.

**An image can go at any offset.** Where it covers only part of a
sector, the 4 KiB that the flash erases at a time, the BMC keeps the
rest. Still, put data that is written separately in separate sectors: a
write that dies between erase and programming loses the whole sector.
No layout is built in: the offsets of the SoC's boot images come with
its boot firmware.

**Several images are several commands**, each a write of its own: host
power on is not refused between them. Nothing checks that images do not
overlap: no image may reach the offset of the next. An image of the
whole flash goes at offset 0, and only sectors that differ are written.

In the BMC shell, and only there: no request starts or stops a job
that brings no image.

| Command | What it does |
| --- | --- |
| `nor status` | Shows progress and the last result |
| `nor probe` | Takes the flash and reads its ID, without writing to it |
| `nor hold [seconds]` | Turns the mux to the BMC and leaves the flash alone, for a meter on the board: a minute unless told otherwise, 600 s at most |
| `nor abort` | Stops a job |

`power state` says whether the host is off, and `power off` turns it
off. The flash, not the network, sets the pace of a write: expect a
megabyte to take from a few seconds to a few tens of seconds, going by
an earlier form of the writer on a Nucleo board with a flash module
(2026-11-30). No board has been timed with this form of the writer.

## What the BMC does during a write

- **It keeps the host off.** A job (a write, a probe or a hold) starts
  only with the host off. Until it is over, host power on is refused:
  `power on` in the shell fails with `err=-16`, a Redfish `On` with 503.
- **It takes the flash.** It disconnects the mux, turns the select lines
  to the MCU and connects the mux again, a millisecond apart, and does
  the reverse before it allows host power on again.
- **A probe or a write starts the flash driver** if it has not started:
  at boot the mux is at the host, and the driver cannot reach the flash.
  The job reads the ID and checks the capacity and the 4 KiB erase.
- **A hold turns the mux and nothing else**, so it works where no flash
  answers. Until the first probe or write after a boot of the BMC, the
  MCU does not drive the flash's pins: clock, chip select and data. On
  the Atlantis SLT it pulls the chip select up from boot.
- **A write goes a 4 KiB sector at a time, as the image arrives.** Where
  the image covers only part of a sector, the rest is read from the
  flash. A sector that holds its bytes already is left alone. Any other
  sector is erased if one of its bits has to go from 0 to 1; then its
  256-byte pages that differ are programmed, and the whole sector is
  read back. A write that succeeds changes only the image's bytes.
- **A sector is one step.** An abort, a sender that has left and a
  silent sender are acted on between two sectors.
- **It reads the ID again after the last sector**, because a flash that
  stops answering reads back like an image of all zeroes or all ones.
- **It serves other requests in between.** The web server's one thread
  sleeps while the flash is busy with a sector, and other requests wait:
  for 5 s at most, after which the upload is given up. The upload's
  connection gets a smaller TCP receive window, a third of the BMC's
  receive buffers: a waiting image then leaves buffers for the others.

## When a write fails or stalls

A job that failed has `"result":"failed"` in `GET /nor`, and the reason
in `"error"`. `nor status` shows the same, and where a write stopped.

**A failed write leaves no mark**: nothing in the flash shows that the
image in it is incomplete. Send the image again before the host is
powered on. The flash holds the first `"done"` bytes of the image, as
`GET /nor` counts them, and behind them what it held before. After
`read failed`, `erase failed`, `write failed`, `verify mismatch` or a
reset of the BMC, the sector that was in progress may be blank or half
programmed, its bytes outside the image included. Where auto power-on
is enabled, the BMC powers the host on after a reset, with half an image
in the flash; `config host auto_poweron disable` in its shell stops it.

| What happens | What the BMC does |
| --- | --- |
| The sender goes away, or sends nothing for as long as the web server keeps a silent connection (30 s where the web interface is built in) | Ends the write before the next sector: `upload ended early` |
| No piece of an image in pieces comes for 60 s | Ends the write: `upload stalled` |
| The flash takes no data for 5 s | Gives the upload up and answers 503 |
| The flash stops answering, and never reads as ready | The flash driver waits without a time limit, and the job stands still: `nor status` says `(stalled)` after 15 s. The BMC keeps the flash and refuses host power on |
| The flash driver finds its controller busy | The driver gives up after some seconds: the job fails with `read failed` or `write failed`. From then on the driver refuses every command, and every later probe or write fails with `read failed` |

In the last two rows `nor abort` does not help. Only a reset of the BMC
makes the writer work again: `bmc reboot` in its shell, the Redfish
action `Manager.Reset`, or the board's reset button. That is how the
sources read: this form of the firmware has met neither.

**After a loss of power in a write**, write a file of zeroes of the
image's size (`head -c SIZE /dev/zero > zeroes.bin`) at its offset, then
the image. A sector whose erase was cut short may still read back as
blank, or as what it held, and the BMC erases only where a 0 has to
become 1. Zeroes program without an erase; the image then forces one.

| `"error"` | What went wrong |
| --- | --- |
| `no flash` | The flash driver could not start, or the ID read as 00 or ff: nothing answers |
| `unsupported flash` | The capacity in the ID is not the size that the flash driver reports, or the flash has no 4 KiB erase |
| `image beyond the flash` | Offset and size together are more than the flash has. The upload is answered 413 |
| `read failed`, `erase failed`, `write failed` | The flash driver reported an error |
| `unstable read` | A byte outside the image, in a sector that the image covers in part, read as two different values, before anything was erased |
| `verify mismatch` | A sector did not read back as written: write protection, or bad cells |
| `upload ended early` | The sender went away, the web server closed a connection that had gone silent, or the BMC gave the upload up because the flash took no data for 5 s (the 503 answer) |
| `upload stalled` | The writer got no data for 60 s: the next piece of an image in pieces did not come |
| `aborted` | `nor abort` |

## HTTP endpoints

The two endpoints are part of the Redfish server (`CONFIG_REDFISH`) and
need the admin login (HTTP Basic, user `admin`): 401 without it. An
answer to `POST /nor/write` has the JSON of `GET /nor` as its body,
except the 204, the 401 and the web server's own answers, below.

| Request | What it does | Answers |
| --- | --- | --- |
| `GET /nor` | The status of the flash and of its last job, as JSON. It is what `nor status` shows | 200 |
| `POST /nor/write[?offset=N]` | Writes its body to the flash: an image, or one piece of an image. The image goes at byte N, or at byte 0 without a query, and every piece of it repeats N. N is a decimal number with no leading zero, or a hexadecimal one behind `0x`. `offset=N` is the only query that is taken | The table below |

| Field of `GET /nor`, in this order | What it holds |
| --- | --- |
| `"flash"` | The flash's name: the label of its devicetree node |
| `"state"` | `idle`, or what the job is doing: `starting`, `writing` or `holding` |
| `"stalled"` | `true` when the job has not moved for 15 s |
| `"host_off"` | `true` when the host is off |
| `"size"` | The bytes of the job's image; 0 for a probe or a hold |
| `"done"` | The image's bytes in the sectors that are finished: found unchanged, or written and read back. It rises a sector at a time and is `"size"` when the result is `ok`. Until then `offset + done` is in the first sector that is not finished: the one that failed, or the one that the job stopped before |
| `"flash_size"` | The bytes of the flash, as the last probe or write found it. 0 before the first, and after one that found no flash that it can write |
| `"result"`, `"error"` | How the last job ended: `ok`, or `failed` with the reason in `"error"`. `none` while a job runs, and after a boot of the BMC |
| `"crc32"` | The CRC-32 of the image as the BMC received it, 8 hex digits; `00000000` until the flash has the image |
| `"offset"` | Where in the flash the job's image goes |
| `"flash_id"` | The JEDEC ID as the last probe or write read it, such as `"c2 20 18"`. Empty until then, and where the flash driver has no ID to give, as the simulated flash of QEMU. After `no flash` from a driver that had started, it has what was read: `00 00 00` where nothing drives the data line, `ff ff ff` where the line is held high |
| `"sectors_written"`, `"sectors_unchanged"` | The sectors that the job had to write, and those that held the image's bytes already. The two together are the sectors that are finished. No request reads the flash: to check what it holds, send the image again, which writes only what differs |

| Answer to `POST /nor/write` | When |
| --- | --- |
| 200 | The flash has the image: every sector written or found unchanged, and read back. The job is over |
| 202 | The BMC has the whole image, and the flash was still busy with the end of it 5 s later: the body says `"state":"writing"` and has no CRC-32 yet, and `GET /nor` says how the write ends. Rare |
| 204 | The BMC has the piece, and the next one is expected |
| 400 | A query other than `?offset=N`, such as `?offset=010`, `?offset=0x`, a sign or `?offset=16&x=1`; a `Content-Range` of another length than the `Content-Length`; a header that the BMC could not keep, such as a `Host` of more than 47 characters where it serves only HTTPS; over HTTP/2, a body that is shorter or longer than its `Content-Length` (the job fails with `upload ended early`, and the whole sectors that had arrived are written: `"done"` says how much) |
| 401 | No login |
| 409 | A job is already running, the host is not off, or a host power off did not complete (`power off` again, and see the BMC's log). Or the piece is not the next one of the write that is under way, or no write is. Without a body: the web server's own 409, for a request that comes while another one brings its body |
| 411 | No `Content-Length` |
| 413 | Offset and size together are more than the flash has |
| 416 | A `Content-Range` that is not `bytes first-last/total`, or whose range does not fit its total |
| 500 | The job failed. The reason is in `"error"`. Without the status in its body: the web server's own 500, for some forms of a `Content-Range` that it cannot read |
| 503 | A host power operation is in progress, the writer failed to start, or the flash took no data for 5 s |

**A 200 or a 202 means that the BMC has the whole image.** A client then
asks `GET /nor` until `"state"` is `idle`. The write is good when
`"result"` is `ok` and `"size"`, `"crc32"` and `"offset"` are what the
client sent. The body of any other answer may describe an older job.
Seven more things for somebody who writes a client:

- **An image that is turned down is answered before its body has been
  read**, and the BMC closes the connection behind that answer. curl
  prints the answer and then reports a transfer that was cut short.
- **Wait a second or two before trying again.** The BMC keeps such a
  closed connection for about 1.5 s, and it has few to spare.
- **One upload at a time.** While a request brings its body, the web
  server turns a second one away by itself, with a 409 that has no
  body. Between two pieces nothing does: a request that starts a write
  then gives up the image that is under way.
- **A piece can be sent again after a 409 that has no body.** That 409
  is the web server's: another request to `/nor/write` was open, be it
  one with no login that was answered 401, and the BMC has not seen
  the piece. The write still waits for it, for 60 s.
- **Compare the CRC-32 of an image that went in pieces.** Nothing in a
  piece says whose it is: where two senders bring images of one size
  to one offset at the same time, each piece that fits the write under
  way is taken, and the answer to the last one has the CRC-32 of what
  was written.
- **Over HTTP/2, end the body with its last frame.** The web server does
  not look at an empty frame that only ends the stream until something
  follows it on the connection. The answer still comes, but the request
  stays open until then, and a second upload is turned away.
- **Over HTTP/2, do not reset the stream of an upload.** The web server
  does not tell the writer of a reset. That write ends when the next
  upload arrives on the connection, as `upload ended early`; the BMC
  answers that next upload 409 and closes the connection. Send it again
  on a new one.

## Boards, devicetree and Kconfig

A board describes its boot flash with a `wallabmc,nor` devicetree node:
the flash and, where the board has a mux, its enable line, its select
lines and the values that turn them to the MCU and back.
[The binding](../dts/bindings/wallabmc,nor.yaml) has the properties.

| Board | Its flash |
| --- | --- |
| Atlantis SLT | U19, a 16 MiB MX25L12833F, behind the mux U21: [atlantis_slt_mcu.md](../boards/atlantis_slt_mcu.md#boot-flash) |
| Atlantis EVB | The same flash and mux, not enabled: [Known issues](#known-issues-and-open-questions) has the reason |
| `qemu_cortex_m3` | A simulated flash of four 1 KiB sectors, in RAM: [qemu_cortex_m3.md](../boards/qemu_cortex_m3.md#boot-flash-writer) |

- `CONFIG_APP_NOR` builds the writer. It is on wherever such a node is
  enabled and the BMC drives the host's power level: with a momentary
  power button (`CONFIG_APP_HOST_POWER_PULSE`) the BMC cannot keep the
  host off. Without `CONFIG_REDFISH` a build has only the `nor` shell
  command.
- `CONFIG_APP_NOR_SECTOR_SIZE` is what the flash erases at a time (4096
  bytes), and `CONFIG_APP_NOR_STACK_SIZE` the stack of the thread that
  does the flash work (2048 bytes).
- On the Atlantis SLT image (2026-12-04) the writer takes 4.4 KiB of the
  main RAM (94.9 % to 96.6 % full), 4 KiB of the DTCM, the MCU's second
  memory, for its sector buffer, and 17.8 KiB of the BMC's own flash.

## Flash parts

The Atlantis SLT carries the MX25L12833F, whose JEDEC ID is `c2 20 18`.
Any 16 MiB SPI NOR with SFDP tables and a 4 KiB sector erase, on the
same pins, is written the same way, if the last byte of its ID is its
capacity as a power of two: `18` for 16 MiB. A part that says its
capacity another way is turned down as `unsupported flash`.

All transfers are single-line, at 8 MHz, and the BMC never writes the
flash's status register. A part larger than 16 MiB is not supported: the
flash driver switches it to 4-byte addresses before the BMC turns it
down, and it stays that way until its supply is cycled. Reboot the BMC
after fitting another part.

## Known issues and open questions

No Atlantis board has run the writer, and no hardware has run this form
of it (2026-12-04): what follows is how the sources read.

| Issue or open question | What is known |
| --- | --- |
| The flash driver waits for the flash without a time limit | [Above](#when-a-write-fails-or-stalls) has what follows from that. On Atlantis the MCU pulls the flash's data output down, so a flash that is disconnected reads as ready, and as zeroes. One whose output is stuck high stalls a job |
| A QUADSPI controller that is left busy makes the driver give up for good | The known cause is a speculative read, by the Cortex-M7, of the controller's memory-mapped window: the QUADSPI then runs its last read command again, and nothing collects it. The devicetree node `quadspi_memory` makes the MPU guard that window, and the Atlantis board files keep the node for that reason |
| A BMC that halts on a fatal error in a job | It keeps the mux at the MCU until it is reset. A reset gives the flash back: on Atlantis, gpio-hogs have the mux at the SoC from boot, in MCUboot too |
| Who can write the flash | Whoever has the BMC's admin login can replace the host's boot firmware while the host is off, and have host power on refused for as long as a job runs. `CONFIG_APP_NOR=n` removes the writer |
| The EVB is not served | Its flash and mux are on a rail that the BMC turns on only to power the host: the flash cannot be written with the host off |
| Whose flash is it? | The plan for the BMC's own firmware update on Atlantis keeps its second image on a SPI NOR outside the MCU (`boards/nucleo_f767zi_atlantis.overlay` has that layout, switched off), and the only SPI NOR on the SLT is this one. The writer treats the whole flash as the SoC's |
| The QUADSPI data lines IO2 and IO3 | They reach the flash's write-protect and reset pins through the mux. What the QUADSPI does with them during single-line transfers is not known, nor whether the flash can be written at the levels that they then have |
| The chip select before the first job | The QUADSPI drives the flash's chip select only once the flash driver has started, at the first probe or write after a boot. That job, or a hold before it, connects the flash to the MCU's pin earlier. On the Atlantis SLT the MCU pulls the pin up from boot for that reason. It is not known whether the board has a pull-up of its own on the flash side of the mux |
| The state that the SoC's firmware leaves the flash in | The flash keeps its supply while the host is off, and the BMC does not reset it. Left in a mode that single-line commands do not reach, such as QPI, it would not answer until the board's power is cycled |
| The nor thread's stack | It has 2 KiB (`CONFIG_APP_NOR_STACK_SIZE`). What it uses on a board is not measured |
| Times on hardware | Nothing of this form has been timed on a board: how long a whole image takes over HTTPS, and how much a write slows the web interface |

## Testing the writer

| Test | What it needs | What it covers | Does CI run it |
| --- | --- | --- | --- |
| [run_qemu_ci.py](../scripts/run_qemu_ci.py) | The `qemu_cortex_m3` image, `qemu-system-arm`, `telnet`, and this computer's port 5023 free | The jobs that need no image, from the shell, on the simulated flash: a probe, a hold with the mux lines read back, host power on refused meanwhile, an abort, and a probe refused with the host on | yes |
| [run_qemu_nor.py](../scripts/run_qemu_nor.py) | A `qemu_cortex_m3` image with the Redfish server, `qemu-system-arm`, and curl for its HTTP/2 checks | The HTTP endpoints, over plain HTTP: images that are whole, in pieces, cut, aborted or turned down, with the simulated flash read out of the machine's memory and compared with what was sent; HTTP/2; the shell's `nor` commands; `nor-write.py` | no |
| [test-nor.py](../scripts/bringup/test-nor.py) | A board, with its host off, and the BMC's serial console, where the test types the shell's `nor` commands: `test-nor.py --tty TTY BMC`. pyserial. **The whole flash is overwritten** | The boot flash path of a board, through the BMC and over HTTPS: [nor-slt.md](nor-slt.md) has the tests and what each shows. `run_qemu_nor.py` runs it against the firmware on QEMU as well, with a pseudo-terminal for the console, and needs pyserial for that | no |
| [run_nor_selftest.py](../scripts/bringup/run_nor_selftest.py) | No board. pyserial, as the test itself | `test-nor.py` itself, against the simulated board [nor_sim.py](../scripts/bringup/nor_sim.py): a healthy one, and one for each fault. It does not run `src/nor.c`: the simulated board was written from the same reading of it as the test | no |

To test a change to `src/nor.c` or to its handler in `src/redfish.c`
without a board, run both QEMU tests. The image that CI builds has no
HTTP server and does not build the handler; the second image, with the
Redfish server over plain HTTP, does:

```
west build -p always -b qemu_cortex_m3
scripts/run_qemu_ci.py build/zephyr/zephyr.elf
west build -p always -b qemu_cortex_m3 -- -DEXTRA_CONF_FILE=scripts/qemu_redfish.conf
scripts/run_qemu_nor.py build/zephyr/zephyr.elf
```

**What no test of the firmware covers.** Without a board the firmware
runs on QEMU. Its simulated flash has no ID, always answers, never fails
and never hangs, and the machine has no room for TLS. So only a board
takes the firmware through an ID and its capacity check, a 4 KiB sector,
an offset beyond 4 KiB or an upload over HTTPS. No test takes it through
an ID that is turned down, a flash that does not answer, a driver error,
a read-back that differs or a driver that does not return.

An earlier form of the writer, with the same per-sector logic behind
another interface, met two of these on a NUCLEO-F756ZG with a W25Q128
module that stood in for the SLT (2026-11-27 and 2026-11-30): sectors
that did not read back as written, and a flash driver that had given up
on its controller. [nor-nucleo.md](nor-nucleo.md) has that bench.
