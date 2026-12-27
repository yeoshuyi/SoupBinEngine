# Dependencies

The [setup commands](../README.md#usage) use GNU Make and a Python environment in
`.venv`. The simulation and host checks run without the board.

## Simulation and host tests

Install Git, GNU Make, a C++ compiler, Tcl, [uv](https://docs.astral.sh/uv/) and
[Verilator](https://www.veripool.org/verilator/). The [CI job](../.github/workflows/ci.yml)
uses Verilator 5.050 and a system Python with its shared library for cocotb.
[The project](../pyproject.toml) requires Python 3.12 or later.

Clone with `--recurse-submodules` to include the board support package. In an existing
checkout, run `git submodule update --init --recursive`. Run `make venv` at the repository
root to install the simulation and development groups, including cocotb, pytest and the
linters. CI uses `uv sync --locked` to check the lockfile.

## Board builds

The [Makefile](../Makefile) looks for Vivado 2025.1 at
`/tools/Xilinx/2025.1/Vivado/settings64.sh`. Set `VIVADO_SETTINGS` in `local.mk` if your
installation lives elsewhere. Set `JTAG_SERIAL` there to select the board's cable.

## Handbook

Run `docs/handbook/build.sh` with Docker to build `docs/handbook/build/main.pdf` in
the TeX Live container. `docs/handbook/check_pdf.sh` builds the book and checks that the
[published handbook](handbook/main.pdf) matches it, as CI does on every handbook change; run it
with `--update` to replace the published copy. The
[chapter 11 scripts](handbook/scripts/ch11/README.md) explain how to regenerate the tables if you
have the original lab capture.
