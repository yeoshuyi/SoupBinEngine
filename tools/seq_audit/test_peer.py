import pytest

from tools.seq_audit.peer import counters

PROC = """Ip: Forwarding
Ip: 1
Tcp: ActiveOpens EstabResets MaxConn
Tcp: 123 8 -1
TcpExt: TCPOFODrop TCPAbortOnData Other TCPOFOQueue
TcpExt: 3 4 11 2
"""


def test_counters() -> None:
    assert counters(PROC) == {
        "TcpEstabResets": 8,
        "TcpExtTCPOFODrop": 3,
        "TcpExtTCPAbortOnData": 4,
        "TcpExtTCPOFOQueue": 2,
    }


@pytest.mark.parametrize("bad", ["", PROC.replace("TCPOFODrop", "Unknown"), PROC[:-3]])
def test_incomplete(bad: str) -> None:
    with pytest.raises(ValueError):
        counters(bad)
