"""`CsrBus` on the board through its JTAG-to-AXI master, in one persistent Vivado hardware session.

Each access is a Tcl command that Vivado runs with the BSP's AXI helper
(`bsp/scripts/tcl/as02mc04_axi.tcl`); a run of words goes in one command. The design's JTAG-to-AXI
master is AXI-Lite, so the helper still makes one transaction per word: about 5 ms each, under
1 KB/s. A 200-byte frame takes about 0.2 s. That is enough for registers, ping and session
control, not for a feed at full rate.

`JtagBus.open` opens only the JTAG cable it is given (`serial`, or `$JTAG_SERIAL`). It never
auto-detects, which would open every cable on the server. A bitstream is loaded over JTAG only,
which is volatile; the configuration flash is never touched.
"""

from __future__ import annotations

import os
import queue
import re
import shlex
import subprocess
import threading
from collections import deque
from collections.abc import Sequence
from pathlib import Path
from types import TracebackType

from sw.hal.csr import WORD_BYTES, BusError

ROOT = Path(__file__).resolve().parents[2]
BSP_TCL = ROOT / "bsp" / "scripts" / "tcl"
_MARK = "@@hal "
_PRELUDE = r"""
proc __hal_eval {seq hex} {
    set rc [catch {uplevel #0 [encoding convertfrom utf-8 [binary decode hex $hex]]} result]
    puts "@@hal $seq $rc [string map {\\ \\\\ \n \\n \r \\r} $result]"
    flush stdout
}
"""
_UNESCAPE = {"n": "\n", "r": "\r", "\\": "\\"}
RUN_WORDS = 1024  # words per command; keeps each reply line modest


class TclError(BusError):
    """A Tcl command failed, or the Tcl process stopped answering."""


_TCL_ESCAPES = {"\n": "\\n", "\r": "\\r", "\t": "\\t"}


def tcl_word(text: str) -> str:
    """`text` as one Tcl word, taken literally."""
    if not text:
        return "{}"
    return "".join(_TCL_ESCAPES.get(c) or ("\\" + c if c in '\\[]{}"$; ' else c) for c in text)


def vivado_argv() -> list[str]:
    """Vivado's Tcl shell, with Vivado put on PATH by scripts/vivado_env.sh."""
    env_script = shlex.quote(str(ROOT / "scripts" / "vivado_env.sh"))
    return ["bash", "-c", f". {env_script} && exec vivado -mode tcl -nolog -nojournal -notrace"]


class TclShell:
    """A Tcl interpreter on pipes that runs one command at a time and returns its result.

    Lines the interpreter prints on its own (Vivado's messages, a prompt) are kept, the latest few,
    to explain a failure.
    """

    def __init__(self, argv: Sequence[str], timeout: float = 300.0) -> None:
        self.timeout = timeout
        self.log: deque[str] = deque(maxlen=40)
        self._seq = 0
        self._proc = subprocess.Popen(
            list(argv),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        self._lines: queue.Queue[str | None] = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()
        self._send(_PRELUDE)
        self.eval("info patchlevel")

    def _read(self) -> None:
        assert self._proc.stdout is not None
        for line in self._proc.stdout:
            self._lines.put(line.rstrip("\n"))
        self._lines.put(None)

    def _send(self, text: str) -> None:
        assert self._proc.stdin is not None
        try:
            self._proc.stdin.write(text)
            self._proc.stdin.flush()
        except (BrokenPipeError, ValueError) as e:
            raise self._failure("the Tcl process has gone") from e

    def _failure(self, what: str) -> TclError:
        recent = "\n".join(self.log)
        return TclError(f"{what}; its last output:\n{recent}" if recent else what)

    def eval(self, script: str) -> str:
        """Run `script` at global level and return its result; raise TclError if it fails."""
        self._seq += 1
        self._send(f"__hal_eval {self._seq} {{{script.encode().hex()}}}\n")
        while True:
            try:
                line = self._lines.get(timeout=self.timeout)
            except queue.Empty:
                self.close()
                raise self._failure(f"no answer in {self.timeout} s") from None
            if line is None:
                raise self._failure(f"the Tcl process exited ({self._proc.wait()})")
            at = line.find(_MARK)
            if at < 0:
                self.log.append(line)
                continue
            seq, rc, result = line[at + len(_MARK) :].split(" ", 2)
            if int(seq) != self._seq:
                continue
            result = re.sub(r"\\(.)", lambda m: _UNESCAPE.get(m[1], m[1]), result)
            if rc != "0":
                raise TclError(f"{script.splitlines()[0][:80]}: {result}")
            return result

    def close(self) -> None:
        if self._proc.poll() is None:
            try:
                self._send("exit\n")
                self._proc.wait(timeout=30)
            except (TclError, subprocess.TimeoutExpired):
                self._proc.kill()
                self._proc.wait()


class JtagBus:
    """`CsrBus` over the BSP's AXI helper in a Tcl session that has opened the board."""

    def __init__(self, shell: TclShell) -> None:
        self.shell = shell

    @classmethod
    def open(
        cls,
        serial: str | None = None,
        bitstream: Path | None = None,
        shell: TclShell | None = None,
        bsp_tcl: Path = BSP_TCL,
    ) -> JtagBus:
        """Open the board on JTAG cable `serial`, optionally load `bitstream`, and pick the
        design's JTAG-to-AXI master. `shell` defaults to a new Vivado session."""
        serial = serial or os.environ.get("JTAG_SERIAL", "")
        if not serial:
            raise ValueError("name the JTAG cable: serial=... or JTAG_SERIAL")
        if bitstream is not None and not bitstream.is_file():
            raise FileNotFoundError(bitstream)
        shell = shell or TclShell(vivado_argv())
        try:
            for name in ("as02mc04_hw.tcl", "as02mc04_axi.tcl"):
                shell.eval(f"source {tcl_word(str(bsp_tcl / name))}")
            shell.eval(f"set ::env(JTAG_SERIAL) {tcl_word(serial)}")
            shell.eval("set ::hal_dev [bsp::open_board]")
            if bitstream is not None:
                shell.eval(
                    f"set_property PROGRAM.FILE {tcl_word(str(bitstream.resolve()))} $::hal_dev\n"
                    "set_property PROBES.FILE {} $::hal_dev\n"
                    "set_property FULL_PROBES.FILE {} $::hal_dev\n"
                    "program_hw_devices $::hal_dev\n"
                    "refresh_hw_device $::hal_dev"
                )
            shell.eval("bsp::axi::use lite")
        except BaseException:
            shell.close()
            raise
        return cls(shell)

    def read_words(self, address: int, count: int) -> list[int]:
        out: list[int] = []
        for start in range(0, count, RUN_WORDS):
            n = min(RUN_WORDS, count - start)
            reply = self.shell.eval(f"bsp::axi::read {address + WORD_BYTES * start:#x} {n}")
            words = [int(w, 0) for w in reply.split()]
            if len(words) != n:
                raise BusError(f"read {address:#x}: {len(words)} words back, not {n}")
            out += words
        return out

    def write_words(self, address: int, words: Sequence[int]) -> None:
        for start in range(0, len(words), RUN_WORDS):
            run = words[start : start + RUN_WORDS]
            if not all(0 <= w < 1 << 32 for w in run):
                raise ValueError("words are 32-bit values")
            listed = " ".join(f"{w:#x}" for w in run)
            self.shell.eval(f"bsp::axi::write {address + WORD_BYTES * start:#x} {{{listed}}}")

    def read32(self, address: int) -> int:
        return self.read_words(address, 1)[0]

    def write32(self, address: int, value: int) -> None:
        self.write_words(address, [value])

    def close(self) -> None:
        try:
            self.shell.eval("bsp::close_board")
        finally:
            self.shell.close()

    def __enter__(self) -> JtagBus:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()
