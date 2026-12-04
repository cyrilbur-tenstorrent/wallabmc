# Bring-up scripts

What is run against a board when it is brought up, to validate its
hardware from the outside.
The clients that a BMC's user runs, such as
[nor-write.py](../nor-write.py), and the tests of the firmware on QEMU,
such as [run_qemu_nor.py](../run_qemu_nor.py), are in `scripts`.

| Script | What it is |
| --- | --- |
| [test-nor.py](test-nor.py) | Validates the boot flash path of an Atlantis SLT board through its BMC, over the network and on the BMC's serial console. **It overwrites the boot flash**, and asks before it does. Read [docs/nor-slt.md](../../docs/nor-slt.md) first: it has the steps in order, and what to ask about the board before them |
