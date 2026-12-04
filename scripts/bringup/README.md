# Bring-up scripts

What is run against a board when it is brought up, to validate its
hardware from the outside, and what tries those tests without a board.
The clients that a BMC's user runs, such as
[nor-write.py](../nor-write.py), and the tests of the firmware on QEMU,
such as [run_qemu_nor.py](../run_qemu_nor.py), are in `scripts`.

| Script | What it is |
| --- | --- |
| [test-nor.py](test-nor.py) | Validates the boot flash path of an Atlantis SLT board through its BMC, over the network and on the BMC's serial console. **It overwrites the boot flash**, and asks before it does. Read [docs/nor-slt.md](../../docs/nor-slt.md) first: it has the steps in order, and what to ask about the board before them |
| [nor_sim.py](nor_sim.py) | A simulated board for `test-nor.py` and `nor-write.py`, to try them without a board and to see what a failure looks like: [Try it without a board](../../docs/nor-slt.md#try-it-without-a-board) |
| [run_nor_selftest.py](run_nor_selftest.py) | Runs `test-nor.py` against simulated boards, a healthy one and one for each fault, and checks what it says of each. It tests the test, not the firmware: [Testing the writer](../../docs/nor.md#testing-the-writer) says what does. Run it after a change to `test-nor.py` or `nor_sim.py` |
