#!/usr/bin/env bash
# Root-only setup for a single runner network namespace. Called by systemd.
set -euo pipefail

action=${1:?action required}
instance=${2:?instance required}
number=${3:?subnet number required}
uplink=${4:?uplink required}
uid=${5:?uid required}
subid=${6:?subid required}
shift 6
[[ $instance =~ ^(main|pr[1-3])$ && $number =~ ^[0-9]+$ && $number -ge 1 && $number -le 4 && $uplink =~ ^[a-zA-Z0-9_.:-]+$ && $uid =~ ^[0-9]+$ && $subid =~ ^[0-9]+$ ]] || exit 2
subid_end=$((subid + 65535))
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
    iptables -w -I OUTPUT 1 -m owner --uid-owner "$uid" ! -o lo -j DROP
    touch "$state/owner-uid"
    iptables -w -I OUTPUT 1 -m owner --uid-owner "$subid-$subid_end" ! -o lo -j DROP
    touch "$state/owner-subid"
    ip6tables -w -I OUTPUT 1 -m owner --uid-owner "$uid" ! -o lo -j DROP
    touch "$state/owner6-uid"
    ip6tables -w -I OUTPUT 1 -m owner --uid-owner "$subid-$subid_end" ! -o lo -j DROP
    touch "$state/owner6-subid"
    iptables -w -I FORWARD 1 -i "$host_if" -o "$uplink" -j ACCEPT
    touch "$state/forward-out"
    iptables -w -I FORWARD 1 -o "$host_if" -i "$uplink" -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
    touch "$state/forward-return"
    iptables -w -t nat -A POSTROUTING -s "$subnet.0/30" -o "$uplink" -j MASQUERADE
    touch "$state/nat"
    # This is the final operation: partial setup never gives jobs internet access.
    ip netns exec "$ns" ip route add default via "$subnet.1" dev "$peer_if"
    ;;
  verify)
    [[ -f $state/netns && -f $state/chain && -f $state/veth ]] || exit 1
    for cidr in "${blocked[@]}"; do
      ip netns exec "$ns" iptables -w -C OUTPUT -d "$cidr" -j DROP
      ip netns exec "$ns" iptables -w -C FORWARD -d "$cidr" -j DROP
      iptables -w -t raw -C "$chain" -d "$cidr" -j DROP
    done
    ip netns exec "$ns" iptables -w -C OUTPUT -o lo -j ACCEPT
    ip netns exec "$ns" iptables -w -C OUTPUT -j ACCEPT
    ip netns exec "$ns" iptables -w -C FORWARD -j ACCEPT
    # Require the exact number of rules and a final unconditional accept.
    # Together with -C checks, this rejects inserted rules and early accepts.
    out=$(ip netns exec "$ns" iptables -w -S OUTPUT)
    forward=$(ip netns exec "$ns" iptables -w -S FORWARD)
    [[ $(printf '%s\n' "$out" | wc -l) -eq $((${#blocked[@]} + 3)) && $(printf '%s\n' "$out" | tail -n 1) == '-A OUTPUT -j ACCEPT' ]]
    [[ $(printf '%s\n' "$forward" | wc -l) -eq $((${#blocked[@]} + 2)) && $(printf '%s\n' "$forward" | tail -n 1) == '-A FORWARD -j ACCEPT' ]]
    [[ $(printf '%s\n' "$out" | head -n 1) == '-P OUTPUT DROP' && $(printf '%s\n' "$forward" | head -n 1) == '-P FORWARD DROP' ]]
    for chain6 in INPUT OUTPUT FORWARD; do
      [[ $(ip netns exec "$ns" ip6tables -w -S "$chain6") == "-P $chain6 DROP" ]]
    done
    iptables -w -t raw -C PREROUTING -i "$host_if" -j "$chain"
    iptables -w -t raw -C "$chain" -m addrtype --dst-type LOCAL -j DROP
    raw=$(iptables -w -t raw -S "$chain")
    [[ $(printf '%s\n' "$raw" | wc -l) -eq $((${#blocked[@]} + 2)) ]]
    # No rule may precede this instance's raw jump except another instance's
    # drop-only Mudcrab chain. Otherwise a prior ACCEPT could bypass the deny.
    iptables -w -t raw -S PREROUTING | awk -v target="$chain" -v iface="$host_if" '
      NR == 1 { next }
      $0 ~ ("-i " iface " -j " target "$") { found=1; exit }
      $0 !~ / -j MC[1-4]$/ { exit 1 }
      END { if (!found) exit 1 }
    '
    for prior in $(iptables -w -t raw -S PREROUTING | awk -v target="$chain" -v iface="$host_if" '
      NR == 1 { next }
      $0 ~ ("-i " iface " -j " target "$") { exit }
      { print $NF }
    '); do
      iptables -w -t raw -S "$prior" | awk 'NR > 1 && $0 !~ / -j DROP$/ { exit 1 }'
    done
    ip6tables -w -t raw -C PREROUTING -i "$host_if" -j DROP
    ip6tables -w -t raw -S PREROUTING | awk -v iface="$host_if" '
      NR == 1 { next }
      $0 ~ ("-i " iface " -j DROP$") { found=1; exit }
      $0 !~ / -j DROP$/ { exit 1 }
      END { if (!found) exit 1 }
    '
    iptables -w -C FORWARD -i "$host_if" -o "$uplink" -j ACCEPT
    iptables -w -C FORWARD -o "$host_if" -i "$uplink" -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
    iptables -w -t nat -C POSTROUTING -s "$subnet.0/30" -o "$uplink" -j MASQUERADE
    for version in iptables ip6tables; do
      "$version" -w -C OUTPUT -m owner --uid-owner "$uid" ! -o lo -j DROP
      "$version" -w -C OUTPUT -m owner --uid-owner "$subid-$subid_end" ! -o lo -j DROP
      for owner in "$uid" "$subid-$subid_end"; do
        "$version" -w -S OUTPUT | awk -v owner="$owner" '
          NR == 1 { next }
          index($0, "--uid-owner " owner " ") && / -j DROP$/ { found=1; exit }
          $0 !~ / -j DROP$/ { exit 1 }
          END { if (!found) exit 1 }
        '
      done
    done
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
    if [[ -f $state/owner-uid ]]; then iptables -w -D OUTPUT -m owner --uid-owner "$uid" ! -o lo -j DROP || true; fi
    if [[ -f $state/owner-subid ]]; then iptables -w -D OUTPUT -m owner --uid-owner "$subid-$subid_end" ! -o lo -j DROP || true; fi
    if [[ -f $state/owner6-uid ]]; then ip6tables -w -D OUTPUT -m owner --uid-owner "$uid" ! -o lo -j DROP || true; fi
    if [[ -f $state/owner6-subid ]]; then ip6tables -w -D OUTPUT -m owner --uid-owner "$subid-$subid_end" ! -o lo -j DROP || true; fi
    if [[ -f $state/chain ]]; then
      iptables -w -t raw -F "$chain" || true
      iptables -w -t raw -X "$chain" || true
    fi
    if [[ -f $state/veth ]]; then ip link del "$host_if" || true; fi
    if [[ -f $state/netns ]]; then ip netns del "$ns" || true; fi
    rm -f "$state/"{chain,veth,netns,raw4,raw6,forward-out,forward-return,nat,owner-uid,owner-subid,owner6-uid,owner6-subid}
    rmdir "$state"
    ;;
  *) exit 2 ;;
esac
