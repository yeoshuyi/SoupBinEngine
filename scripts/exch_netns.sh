#!/usr/bin/env bash
# Set up or tear down the network namespace the exchange daemon runs in.
#
#   exch_netns.sh up IFACE [--tap] [--ns NAME] [--addr CIDR] [--group ADDR]
#   exch_netns.sh down [--ns NAME]
#
# up moves IFACE (ens16f0 or a veth end) into the namespace, or with --tap creates IFACE there as a
# persistent TAP device, for the card model's cable (the daemon hands its file descriptor to the
# console). Either way IFACE gets the exchange's address and a route for the feed's multicast
# group. IPv6 is switched off, so nothing but the lab's traffic goes out, and rx-all must be off:
# a kernel that took bad-FCS frames would execute an order the card poisoned. up refuses the
# interface that carries the default route. down deletes the namespace, which hands a physical
# interface back to the root namespace and deletes a veth pair or a TAP; it refuses while
# anything still runs in there.
#
# Run it as root. The defaults are the lab profile's: namespace exch, 10.10.0.1/24, 239.1.1.1.
set -Eeuo pipefail # -E: the ERR trap below covers failures inside functions too

ns=exch
addr=10.10.0.1/24
group=239.1.1.1
tap=""

usage() {
	sed -n '4,5p' "$0" | sed 's/^# *//' >&2
	exit 2
}

[[ $# -ge 1 ]] || usage
cmd=$1
shift
iface=""
if [[ $cmd == up ]]; then
	[[ $# -ge 1 ]] || usage
	iface=$1
	shift
fi
while [[ $# -gt 0 ]]; do
	case $1 in
	--tap)
		tap=1
		shift
		continue
		;;
	--ns) ns=$2 ;;
	--addr) addr=$2 ;;
	--group) group=$2 ;;
	*) usage ;;
	esac
	shift 2
done
[[ $EUID -eq 0 ]] || {
	echo "exch_netns: run as root" >&2
	exit 1
}

in_ns() { ip netns exec "$ns" "$@"; }

rx_all_off() {
	# Not every driver has the feature (a veth or a TAP has none): then the kernel never takes
	# bad-FCS frames on it anyway.
	command -v ethtool >/dev/null || return 0
	local state
	state=$(in_ns ethtool -k "$iface" 2>/dev/null | awk '$1 == "rx-all:" {print $2}') || true
	[[ -z $state ]] && return 0
	[[ $state == off ]] || in_ns ethtool -K "$iface" rx-all off
	state=$(in_ns ethtool -k "$iface" | awk '$1 == "rx-all:" {print $2}')
	[[ $state == off ]] || {
		echo "exch_netns: rx-all is still $state on $iface" >&2
		return 1
	}
}

case $cmd in
up)
	if [[ -z $tap ]]; then
		ip link show "$iface" >/dev/null
		routes=$(ip route show default)
		if grep -Fqw "dev $iface" <<<"$routes"; then
			echo "exch_netns: $iface carries the default route; not moving it" >&2
			exit 1
		fi
	fi
	ip netns add "$ns"
	trap 'ip netns del "$ns"' ERR # leave nothing half set up; a TAP in there goes with it
	if [[ -n $tap ]]; then
		ip -n "$ns" tuntap add dev "$iface" mode tap
	else
		ip link set "$iface" netns "$ns"
	fi
	in_ns sysctl -qw net.ipv6.conf.all.disable_ipv6=1 net.ipv6.conf.default.disable_ipv6=1
	in_ns sysctl -qw "net.ipv6.conf.$iface.disable_ipv6=1"
	ip -n "$ns" link set lo up
	ip -n "$ns" addr add "$addr" dev "$iface"
	ip -n "$ns" link set "$iface" up
	ip -n "$ns" route add "$group/32" dev "$iface"
	rx_all_off
	trap - ERR
	echo "exch_netns: $iface in $ns at $addr, feed $group"
	;;
down)
	# a namespace with processes in it outlives its name, and keeps the interface with it
	if [[ -n $(ip netns pids "$ns") ]]; then
		echo "exch_netns: stop what runs in $ns first (pids $(ip netns pids "$ns" | xargs))" >&2
		exit 1
	fi
	ip netns del "$ns"
	echo "exch_netns: $ns removed"
	;;
*) usage ;;
esac
