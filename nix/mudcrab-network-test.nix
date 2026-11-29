{ pkgs, lib }:
let
  image = pkgs.dockerTools.buildImage {
    name = "mudcrab-probe";
    tag = "test";
    copyToRoot = pkgs.buildEnv {
      name = "mudcrab-probe-root";
      paths = [ pkgs.busybox pkgs.curl ];
      pathsToLink = [ "/bin" ];
    };
    config = { Cmd = [ "/bin/sh" ]; };
  };
in pkgs.testers.runNixOSTest {
  name = "mudcrab-network-boundary";
  nodes = {
    runner = { lib, pkgs, ... }: {
      imports = [ ../containers/mudcrab_runner.nix ];
      # This VM-only override is not present in the production module.
      assertions = lib.mkForce [];
      services.mudcrabRunner = {
        enable = true;
        uplink = "eth1";
        prInstances = 3;
        extraBlockedPublic = [ "203.0.113.7/32" ];
      };
      virtualisation.vlans = [ 1 2 ];
      virtualisation.memorySize = 4096;
      virtualisation.docker.enable = true;
      networking.firewall.enable = false;
      networking.useDHCP = false;
      networking.interfaces.eth1.ipv4.addresses = [{ address = "192.0.2.1"; prefixLength = 24; }];
      networking.interfaces.eth2.ipv4.addresses = [{ address = "192.168.50.1"; prefixLength = 24; }];
      networking.interfaces.lo.ipv4.addresses = [{ address = "100.64.0.1"; prefixLength = 32; }];
      boot.kernel.sysctl."net.ipv4.ip_forward" = 1;
      environment.systemPackages = with pkgs; [ podman slirp4netns passt curl iptables iproute2 ];
    };
    internet = { pkgs, ... }: {
      virtualisation.vlans = [ 1 ];
      networking.useDHCP = false;
      networking.interfaces.eth1.ipv4.addresses = [{ address = "192.0.2.2"; prefixLength = 24; }];
      networking.firewall.allowedTCPPorts = [ 80 ];
      networking.firewall.allowedUDPPorts = [ 53 ];
      services.nginx.enable = true;
      services.nginx.virtualHosts."_".root = pkgs.writeTextDir "index.html" "mudcrab internet test";
      services.dnsmasq = {
        enable = true;
        settings = { interface = "eth1"; address = [ "/probe.example/192.0.2.2" ]; };
      };
    };
    lan = { ... }: {
      virtualisation.vlans = [ 2 ];
      networking.useDHCP = false;
      networking.interfaces.eth1.ipv4.addresses = [{ address = "192.168.50.2"; prefixLength = 24; }];
    };
  };
  testScript = ''
    start_all()
    internet.wait_for_unit("nginx.service")
    internet.wait_for_unit("dnsmasq.service")
    runner.wait_for_unit("multi-user.target")
    lan.wait_for_unit("multi-user.target")
    for instance in ["main", "pr1", "pr2", "pr3"]:
        runner.succeed(f"systemctl start mudcrab-probe@{instance}.service")
        runner.succeed(f"systemd-run --wait --pipe --quiet -p User=mudcrab-{instance} -p NetworkNamespacePath=/run/netns/mc-{instance} -p Environment=XDG_RUNTIME_DIR=/run/mudcrab-{instance} ${pkgs.podman}/bin/podman --cgroup-manager=cgroupfs load -i ${image}")
        for network in ["host", "slirp4netns", "pasta"]:
            prefix = f"systemd-run --wait --pipe --quiet -p User=mudcrab-{instance} -p NetworkNamespacePath=/run/netns/mc-{instance} -p Environment=XDG_RUNTIME_DIR=/run/mudcrab-{instance} ${pkgs.podman}/bin/podman --cgroup-manager=cgroupfs run --rm --network={network} mudcrab-probe:test"
            runner.succeed(f"{prefix} /bin/curl --connect-timeout 3 --fail http://192.0.2.2/")
            runner.succeed(f"{prefix} /bin/busybox nslookup probe.example 192.0.2.2")
            for target in ["192.0.2.1:22", "192.0.2.1:53", "192.168.50.1", "192.168.50.2", "100.64.0.1", "169.254.169.254", "10.231.1.2", "203.0.113.7", "[fd7a:115c:a1e0::1]"]:
                runner.fail(f"{prefix} /bin/curl --connect-timeout 2 --max-time 3 --fail http://{target}/")
    runner.succeed("systemctl restart docker.service")
    runner.succeed("systemctl restart firewall.service || true")
    runner.succeed("iptables -t raw -F PREROUTING")
    runner.succeed("systemctl stop mudcrab-probe@main.service")
    runner.fail("systemctl start mudcrab-probe@main.service")
  '';
}
