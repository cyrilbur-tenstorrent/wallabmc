## Atlantis SLT MCU Documentation

The STM32F746ZGT6 BMC on the Tenstorrent Atlantis SLT board. The board
definition, pin map and bring-up notes are in
[tenstorrent/atlantis_slt_mcu/doc](tenstorrent/atlantis_slt_mcu/doc/index.rst).
The port has so far run only on a
NUCLEO-F756ZG stand-in, not on an Atlantis board; see Known issues and the
bring-up checklist in the hardware reference.

### BMC serial console

The MCU console (UART8) is channel C of the FT4232H behind the USB-C debug
port and header J70.

### Host serial consoles

Two consoles come through the board's UART muxes, which the MCU points
at itself. USART3 carries SoC UART1, the OpenSBI/Linux console: TCP port
22 and the web UI's Host Console. USART2 carries SoC UART0, the RCPU
boot ROM and HILT console at 9600 baud (set ``current-speed`` on
``usart2`` to 115200 once the OTP option is fused): TCP port 23 and the
RCPU Console. The TCP ports are raw; use ``nc``, not ``telnet``.

### Boot flash

The SoC's boot flash is behind a mux that the BMC controls, and while
the host is off the BMC can write an image to it:
[scripts/nor-write.py](../scripts/nor-write.py) sends one, and the
`nor` shell command shows what the writer is doing. The BMC takes the
flash for the length of a write, writes the 4 KiB sectors that differ
from the image, reads each back and gives the flash back to the SoC;
host power on is refused meanwhile.
[The boot flash writer](../docs/nor.md) has the rest. No Atlantis board
has run it.

[scripts/bringup/test-nor.py](../scripts/bringup/test-nor.py) validates
the flash path of a board at bring-up, and overwrites the flash to do
it: [docs/nor-slt.md](../docs/nor-slt.md) is the procedure.

### Building
```
cd wallabmc
west build -p --sysbuild -b atlantis_slt_mcu
```

### Flashing

```
west flash --runner openocd
```

Also see instructions on
[flashing the Atlantis SLT](tenstorrent/atlantis_slt_mcu/support/README.md)
