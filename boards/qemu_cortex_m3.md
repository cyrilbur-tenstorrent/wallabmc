## QEMU Cortex M3 Documentation

The Zephyr QEMU Cortex M3 board is very limited but usable
for basic testing. It is used by CI, so that can show some
hints for how to use the machine, see
[scripts/run_qemu_ci.py](../scripts/run_qemu_ci.py).

### Building

QEMU does not use sysbuild.

```
cd wallabmc
west build -p always -b qemu_cortex_m3
```

### Boot flash writer

The overlay gives the machine a simulated flash of four 1 KiB sectors,
in RAM, as the host's boot flash, behind three mux lines that drive
nothing, so that CI builds the writer and runs its jobs that need no
image: the flash probed, held with its mux at the BMC, and host power
on refused meanwhile.

[The boot flash writer](../docs/nor.md) describes the writer, and its
section [Testing the writer](../docs/nor.md#testing-the-writer) lists
the tests. An image comes over HTTP, and the CI image has no HTTP
server. The options in
[scripts/qemu_redfish.conf](../scripts/qemu_redfish.conf) fit the
Redfish server, over plain HTTP and with the admin password `testpw`,
into the machine's 64 KB of RAM:

```
west build -p always -b qemu_cortex_m3 -- -DEXTRA_CONF_FILE=scripts/qemu_redfish.conf
```

That image has no TLS, for which the machine has no room, and CI does
not build it.

[scripts/run_qemu_nor.py](../scripts/run_qemu_nor.py) writes the
simulated flash through the writer's HTTP endpoints on that image, and
reads the flash's bytes out of the machine's memory to check them:

```
scripts/run_qemu_nor.py build/zephyr/zephyr.elf
```

The run needs `qemu-system-arm`, and curl for its HTTP/2 checks. It
takes a free port of this computer by itself, and `-v` prints the
BMC's console at the end. CI does not run it.

One of its checks runs the board test,
[scripts/bringup/test-nor.py](../scripts/bringup/test-nor.py), against
the firmware, with a pseudo-terminal for the BMC's console. That check
needs pyserial, and is left out without it.
