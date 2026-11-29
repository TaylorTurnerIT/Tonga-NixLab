#!/usr/bin/env bash
# Root-only setup for a single runner network namespace. Called by systemd.
set -euo pipefail

action=${1:?action required}
instance=${2:?instance required}
number=${3:?subnet number required}
uplink=${4:?uplink required}
shift 4
[[ $instance =~ ^(main|pr[1-3])$ && $number =~ ^[0-9]+$ && $number -ge 1 && $number -le 4 && $uplink =~ ^[a-zA-Z0-9_.:-]+$ ]] || exit 2
ns="mc-$instance"
host_if="mch-$instance"
peer_if="mcp-$instance"
subnet="10.231.$number"
chain="MC${number}"
state="/run/mudcrab-netns/$instance"
blocked=(0.0.0.0/8 10.0.0.0/8 100.64.0.0/10 127.0.0.0/8 169.254.0.0/16 172.16.0.0/12 192.168.0.0/16 224.0.0.0/4 240.0.0.0/4 "$@")

case "$action" in
  start)
    mkdir -p -m 0700 /run/mudcrab-netns
    mkdir -m 0700 "$state"
    ip netns add "$ns"
    touch "$state/netns"
    # No default route exists while the namespace filters are built.
    ip netns exec "$ns" sysctl -qw net.ipv6.conf.all.disable_ipv6=1
    ip netns exec "$ns" sysctl -qw net.ipv6.conf.default.disable_ipv6=1
    ip netns exec "$ns" iptables -w -P OUTPUT DROP
    ip netns exec "$ns" iptables -w -P FORWARD DROP
    ip netns exec "$ns" ip6tables -w -P OUTPUT DROP
    ip netns exec "$ns" ip6tables -w -P FORWARD DROP
    ip netns exec "$ns" ip6tables -w -P INPUT DROP
    ip netns exec "$ns" iptables -w -A OUTPUT -o lo -j ACCEPT
    for cidr in "${blocked[@]}"; do
      ip netns exec "$ns" iptables -w -A OUTPUT -d "$cidr" -j DROP
      ip netns exec "$ns" iptables -w -A FORWARD -d "$cidr" -j DROP
    done
    ip netns exec "$ns" iptables -w -A OUTPUT -j ACCEPT
    ip netns exec "$ns" iptables -w -A FORWARD -j ACCEPT
    ip link add "$host_if" type veth peer name "$peer_if"
    touch "$state/veth"
    ip link set "$peer_if" netns "$ns"
    ip addr add "$subnet.1/30" dev "$host_if"
    ip link set "$host_if" up
    ip netns exec "$ns" ip link set lo up
    ip netns exec "$ns" ip addr add "$subnet.2/30" dev "$peer_if"
    ip netns exec "$ns" ip link set "$peer_if" up
    iptables -w -t raw -N "$chain"
    touch "$state/chain"
    for cidr in "${blocked[@]}"; do iptables -w -t raw -A "$chain" -d "$cidr" -j DROP; done
    iptables -w -t raw -A "$chain" -m addrtype --dst-type LOCAL -j DROP
    iptables -w -t raw -I PREROUTING 1 -i "$host_if" -j "$chain"
    touch "$state/raw4"
    ip6tables -w -t raw -I PREROUTING 1 -i "$host_if" -j DROP
    touch "$state/raw6"
    iptables -w -I FORWARD 1 -i "$host_if" -o "$uplink" -j ACCEPT
    touch "$state/forward-out"
    iptables -w -I FORWARD 1 -o "$host_if" -i "$uplink" -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
    touch "$state/forward-return"
    iptables -w -t nat -A POSTROUTING -s "$subnet.0/30" -o "$uplink" -j MASQUERADE
    touch "$state/nat"
    # This is the final operation: partial setup never gives jobs internet access.
    ip netns exec "$ns" ip route add default via "$subnet.1" dev "$peer_if"
    ;;
  stop)
    # Never remove a pre-existing interface, namespace, or chain after setup
    # failed before creating it. The markers are root-owned and ephemeral.
    [[ -d $state ]] || exit 0
    if [[ -f $state/nat ]]; then iptables -w -t nat -D POSTROUTING -s "$subnet.0/30" -o "$uplink" -j MASQUERADE || true; fi
    if [[ -f $state/forward-return ]]; then iptables -w -D FORWARD -o "$host_if" -i "$uplink" -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT || true; fi
    if [[ -f $state/forward-out ]]; then iptables -w -D FORWARD -i "$host_if" -o "$uplink" -j ACCEPT || true; fi
    if [[ -f $state/raw4 ]]; then iptables -w -t raw -D PREROUTING -i "$host_if" -j "$chain" || true; fi
    if [[ -f $state/raw6 ]]; then ip6tables -w -t raw -D PREROUTING -i "$host_if" -j DROP || true; fi
    if [[ -f $state/chain ]]; then
      iptables -w -t raw -F "$chain" || true
      iptables -w -t raw -X "$chain" || true
    fi
    if [[ -f $state/veth ]]; then ip link del "$host_if" || true; fi
    if [[ -f $state/netns ]]; then ip netns del "$ns" || true; fi
    rm -f "$state/chain" "$state/veth" "$state/netns" "$state/raw4" "$state/raw6" "$state/forward-out" "$state/forward-return" "$state/nat"
    rmdir "$state"
    ;;
  *) exit 2 ;;
esac
