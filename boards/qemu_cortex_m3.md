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
