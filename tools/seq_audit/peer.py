"""TCP peer counters from the paired header and value lines in Linux procfs."""

NAMES = {"TcpExtTCPOFOQueue", "TcpExtTCPOFODrop", "TcpEstabResets", "TcpExtTCPAbortOnData"}


def counters(text: str) -> dict[str, int]:
    """Parse the concatenated /proc/net/netstat and /proc/net/snmp in either order."""
    result = {}
    for prefix in ("TcpExt", "Tcp"):
        rows = [line.split()[1:] for line in text.splitlines() if line.startswith(prefix + ":")]
        if len(rows) != 2:
            raise ValueError(f"expected a {prefix} header and values")
        for key, value in zip(*rows, strict=True):
            if prefix + key in NAMES:
                result[prefix + key] = int(value)
    if missing := NAMES - result.keys():
        raise ValueError(f"missing TCP counters {sorted(missing)}")
    return result
