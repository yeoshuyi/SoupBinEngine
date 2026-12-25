"""Unit tests for csrgen: YAML checking, port naming, generated text and the check mode."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest

from sw.hal.csr import Access
from tools.csrgen import csrgen, gen_py, gen_sv
from tools.csrgen.model import CsrError, load, parse
from tools.csrgen.naming import port_names

TESTDATA = Path(__file__).parent / "testdata"


def _block(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "block": "demo",
        "address_bits": 6,
        "registers": [
            {"name": "ctrl", "offset": 0, "fields": [{"name": "go", "bits": 0, "access": "rw"}]},
            {
                "name": "stat",
                "offset": 4,
                "fields": [{"name": "value", "bits": [7, 0], "access": "ro"}],
            },
        ],
    }
    data.update(overrides)
    return data


def _with_field(**field: Any) -> dict[str, Any]:
    base = {"name": "f", "bits": [3, 0], "access": "rw"}
    base.update(field)
    return _block(registers=[{"name": "r", "offset": 0, "fields": [base]}])


def _reg(name: str, offset: int, *fields: dict[str, Any], **extra: Any) -> dict[str, Any]:
    flds = list(fields) or [{"name": "f", "bits": 0, "access": "rw"}]
    return {"name": name, "offset": offset, "fields": flds, **extra}


def _rw(name: str, bits: Any) -> dict[str, Any]:
    return {"name": name, "bits": bits, "access": "rw"}


def test_parse_builds_the_model() -> None:
    block = parse(_block())
    assert block.name == "demo"
    ctrl, stat = block.registers
    assert ctrl.field("go").access is Access.RW
    assert (stat.fields[0].lsb, stat.fields[0].width) == (0, 8)


def test_the_self_test_yaml_loads() -> None:
    block = load(TESTDATA / "access_types.yaml")
    lane = block.register("lane")
    assert [lane.address(i) for i in range(3)] == [0x10, 0x18, 0x20]
    assert {f.access for r in block.registers for f in r.fields} == set(Access)


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (_block(block="Demo"), "lower case"),
        (_block(address_bits=3), "address_bits"),
        (_block(extra=1), "unknown key"),
        (_with_field(bits=[32, 0]), "not within"),
        (_with_field(bits=[1, 2]), "not within"),
        (_with_field(bits="3:0"), "bits must be"),
        (_with_field(access="rx"), "access"),
        (_with_field(reset=16), "does not fit"),
        (_with_field(access="ro", reset=1), "reset value"),
        (_with_field(param=True), "only const"),
        (_block(registers=[_reg("r", 2)]), "multiples"),
        (_block(registers=[_reg("r", 64)]), "does not fit"),
        (_block(registers=[_reg("r", 0, _rw("a", [3, 0]), _rw("b", [4, 3]))]), "overlaps"),
        (_block(registers=[_reg("a", 0, count=2, stride=8), _reg("b", 8)]), "share"),
        (_block(registers=[_reg("a", 0), _reg("a", 4)]), "duplicate register"),
        (_block(registers=[_reg("r", 0, _rw("a", 0), _rw("a", 1))]), "duplicate field"),
        (_block(registers=[_reg("r", 0, _rw("a", 0), strobe="yes")]), "true or false"),
        (
            _block(registers=[_reg("r", 0, {"name": "v", "bits": 0, "access": "ro"}, strobe=True)]),
            "cannot write",
        ),
    ],
)
def test_parse_rejects(data: dict[str, Any], message: str) -> None:
    with pytest.raises(CsrError, match=message):
        parse(data)


def test_load_wants_the_file_named_after_the_block(tmp_path: Path) -> None:
    path = tmp_path / "other.yaml"
    shutil.copy(TESTDATA / "access_types.yaml", path)
    with pytest.raises(CsrError, match=r"access_types\.yaml"):
        load(path)


def test_port_names() -> None:
    block = load(TESTDATA / "access_types.yaml")
    names = port_names(block)
    assert "ident" not in " ".join(names), "constants have no ports"
    for port in ["mode_enable", "mode_busy", "mode_errors", "mode_errors_set", "command_wr"]:
        assert port in names
    assert "credit" in names and "credit_wr" in names, (
        "a lone 'value' field takes the register name"
    )


def test_port_name_clash_is_an_error() -> None:
    block = parse(_block(registers=[_reg("a_b", 0, _rw("c", 0)), _reg("a", 4, _rw("b_c", 0))]))
    with pytest.raises(CsrError, match="clash"):
        gen_sv.generate(block, "demo.yaml")


def _wo(name: str, bits: Any) -> dict[str, Any]:
    return {"name": name, "bits": bits, "access": "wo"}


def _param(name: str, bits: Any) -> dict[str, Any]:
    return {"name": name, "bits": bits, "access": "const", "param": True}


@pytest.mark.parametrize(
    ("registers", "message"),
    [
        ([_reg("reg", 0, _rw("wr", 0))], r"reg_wr.*clash"),  # the csr_axil write pulse
        ([_reg("wmask", 0, _rw("value", 0))], r"wmask.*clash"),  # the byte-strobe mask
        ([_reg("wr", 0, _rw("foo", 0)), _reg("foo", 4)], r"wr_foo.*clash"),  # a hit wire
        ([_reg("x_y", 0, _param("value", 0)), _reg("x", 4, _param("y", 0))], r"X_Y.*clash"),
        ([_reg("output", 0, _rw("value", 0))], r"output.*keyword"),
        ([_reg("cmd", 0, _wo("go", 0)), _reg("cmd_wr", 4, _rw("value", 0))], r"cmd_wr.*clash"),
    ],
)
def test_names_the_generated_module_cannot_declare_are_errors(
    registers: list[dict[str, Any]], message: str
) -> None:
    block = parse(_block(registers=registers))
    with pytest.raises(CsrError, match=message):
        gen_sv.generate(block, "demo.yaml")


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (_block(registers=[_reg("r", -4)]), "negative"),
        (_with_field(name="index"), "reserved"),
        (_with_field(name="register"), "reserved"),
        (_with_field(name="self"), "reserved"),
        (_with_field(name="lambda"), "reserved"),
    ],
)
def test_parse_rejects_negative_offsets_and_names_the_host_api_uses(
    data: dict[str, Any], message: str
) -> None:
    with pytest.raises(CsrError, match=message):
        parse(data)


def test_sv_declares_ports_parameters_and_decode() -> None:
    block = load(TESTDATA / "access_types.yaml")
    text = gen_sv.generate(block, "access_types.yaml")
    assert "module access_types_csr #(" in text
    assert "parameter logic [15:0] IDENT_BUILD = 16'h1234" in text
    assert "output logic [2:0][9:0]  lane_limit," in text
    assert "input  wire  [2:0]       lane_drop_set," in text
    assert "wire wr_lane_2 = reg_wr && reg_waddr == 6'h20;" in text
    assert "default: reg_rerr = 1'b1;" in text
    assert all(len(line) <= 100 for line in text.splitlines())


def test_a_strobed_register_pulses_on_every_write() -> None:
    block = parse(_block(registers=[_reg("timeout", 0, _rw("value", [31, 0]), strobe=True)]))
    assert block.register("timeout").strobe
    text = gen_sv.generate(block, "demo.yaml")
    assert "output logic        timeout_wr" in text
    assert "timeout_wr <= wr_timeout;" in text
    namespace: dict[str, Any] = {}
    exec(gen_py.regmap(block, "demo.yaml"), namespace)
    assert namespace["BLOCK"] == block


def test_python_map_round_trips(tmp_path: Path) -> None:
    block = load(TESTDATA / "access_types.yaml")
    namespace: dict[str, Any] = {}
    exec(gen_py.regmap(block, "access_types.yaml"), namespace)
    assert namespace["BLOCK"] == block


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "csr").mkdir(parents=True)
    shutil.copy(TESTDATA / "access_types.yaml", root / "csr")
    shutil.copy(Path(csrgen.ROOT) / "pyproject.toml", root)
    return root


def test_generate_then_check(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = _repo(tmp_path)
    assert csrgen.main(["--root", str(root), "--check"]) == 1
    assert "out of date" in capsys.readouterr().err
    assert csrgen.main(["--root", str(root)]) == 0
    for rel in [
        "rtl/csr/access_types_csr.sv",
        "sw/hal/regmaps/access_types.py",
        "tb/csr/test_access_types_csr.py",
    ]:
        assert (root / rel).read_text().count(csrgen.GENERATED_MARK) == 1
    assert csrgen.main(["--root", str(root), "--check"]) == 0
    sv = root / "rtl" / "csr" / "access_types_csr.sv"
    sv.write_text(sv.read_text() + "\n")
    assert csrgen.main(["--root", str(root), "--check"]) == 1


def test_check_reports_outputs_without_yaml(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _repo(tmp_path)
    assert csrgen.main(["--root", str(root)]) == 0
    (root / "csr" / "access_types.yaml").unlink()
    assert csrgen.main(["--root", str(root), "--check"]) == 1
    assert "no YAML generates" in capsys.readouterr().err


def test_bad_yaml_exits_2(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    (root / "csr" / "access_types.yaml").write_text("block: access_types\n")
    assert csrgen.main(["--root", str(root), "--check"]) == 2
