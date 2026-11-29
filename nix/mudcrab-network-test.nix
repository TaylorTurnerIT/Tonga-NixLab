{ pkgs, lib }:
let
  responder = pkgs.writeShellScript "mudcrab-http-response" ''
    printf 'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok'
  '';
  image = pkgs.dockerTools.buildImage {
    name = "mudcrab-probe";
    tag = "test";
    copyToRoot = pkgs.buildEnv {
      name = "mudcrab-probe-root";
      paths = [ pkgs.busybox pkgs.curl pkgs.iproute2 ];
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
      networking.firewall.allowedTCPPorts = [ 22 53 80 ];
      networking.useDHCP = false;
      networking.interfaces.eth1.ipv4.addresses = [{ address = "192.0.2.1"; prefixLength = 24; }];
      networking.interfaces.eth2.ipv4.addresses = [{ address = "192.168.50.1"; prefixLength = 24; }];
      networking.interfaces.lo.ipv4.addresses = [{ address = "100.64.0.1"; prefixLength = 32; }];
      boot.kernel.sysctl."net.ipv4.ip_forward" = 1;
      environment.systemPackages = with pkgs; [ podman slirp4netns passt curl iptables iproute2 socat ];
    };
    internet = { pkgs, ... }: {
      virtualisation.vlans = [ 1 ];
      networking.useDHCP = false;
      networking.interfaces.eth1.ipv4.addresses = [{ address = "192.0.2.2"; prefixLength = 24; }];
      networking.firewall.allowedTCPPorts = [ 80 ];
      networking.firewall.allowedUDPPorts = [ 53 ];
      environment.systemPackages = [ pkgs.curl ];
      services.nginx.enable = true;
      services.nginx.virtualHosts."_".root = pkgs.writeTextDir "index.html" "mudcrab internet test";
      services.dnsmasq = {
        enable = true;
        settings = { interface = "eth1"; address = [ "/probe.example/192.0.2.2" ]; };
      };
    };
    lan = { pkgs, ... }: {
      virtualisation.vlans = [ 2 ];
      networking.useDHCP = false;
      networking.interfaces.eth1.ipv4.addresses = [{ address = "192.168.50.2"; prefixLength = 24; }];
      networking.firewall.allowedTCPPorts = [ 80 ];
      environment.systemPackages = [ pkgs.socat ];
    };
  };
  testScript = ''
    start_all()
    internet.wait_for_unit("nginx.service")
    internet.wait_for_unit("dnsmasq.service")
    runner.wait_for_unit("multi-user.target")
    lan.wait_for_unit("multi-user.target")
    runner.succeed("systemctl stop sshd.service || true")
    runner.succeed("printf secret > /run/mudcrab-test-key; chmod 0400 /run/mudcrab-test-key")
    for port in [22, 53, 80]:
        runner.succeed(f"socat TCP-LISTEN:{port},reuseaddr,fork EXEC:${responder} >/dev/null 2>&1 &")
    lan.succeed("socat TCP-LISTEN:80,reuseaddr,fork EXEC:${responder} >/dev/null 2>&1 &")
    runner.succeed("curl --fail http://192.168.50.2/")
    internet.succeed("curl --fail http://192.0.2.1:22/")
    instances = ["main", "pr1", "pr2", "pr3"]
    for instance in instances:
        runner.succeed(f"systemctl start mudcrab-probe@{instance}.service")
        runner.succeed(f"systemd-run --wait --pipe --quiet -p User=mudcrab-{instance} -p NetworkNamespacePath=/run/netns/mc-{instance} -p Environment=XDG_RUNTIME_DIR=/run/mudcrab-{instance} -p Environment=PATH=/run/wrappers/bin:/run/current-system/sw/bin ${pkgs.podman}/bin/podman --cgroup-manager=cgroupfs load -i ${image}")
    def exercise():
      for instance in instances:
        for network in ["host", "slirp4netns", "pasta"]:
            prefix = f"systemd-run --wait --pipe --quiet -p User=mudcrab-{instance} -p NetworkNamespacePath=/run/netns/mc-{instance} -p Environment=XDG_RUNTIME_DIR=/run/mudcrab-{instance} -p Environment=PATH=/run/wrappers/bin:/run/current-system/sw/bin ${pkgs.podman}/bin/podman --cgroup-manager=cgroupfs run --rm --network={network} mudcrab-probe:test"
            runner.succeed(f"{prefix} /bin/curl --connect-timeout 3 --fail http://192.0.2.2/")
            runner.succeed(f"{prefix} /bin/busybox nslookup probe.example 192.0.2.2")
            runner.succeed(f"{prefix} /bin/sh -c 'test ! -r /run/mudcrab-test-key && test -z \"$(ip -6 -o addr show scope global)\"'")
            other = "10.231.2.2" if instance == "main" else "10.231.1.2"
            gateway = {"main": "10.231.1.1", "pr1": "10.231.2.1", "pr2": "10.231.3.1", "pr3": "10.231.4.1"}[instance]
            for target in ["192.0.2.1:22", "192.0.2.1:53", "192.168.50.1", "192.168.50.2", "100.64.0.1", "169.254.169.254", other, gateway, "203.0.113.7", "[fd7a:115c:a1e0::1]"]:
                runner.fail(f"{prefix} /bin/curl --connect-timeout 2 --max-time 3 --fail http://{target}/")
    exercise()
    runner.succeed("systemctl restart docker.service")
    exercise()
    runner.succeed("systemctl restart firewall.service")
    exercise()
    runner.succeed("iptables -t raw -F PREROUTING")
    exercise()
    runner.succeed("systemctl stop mudcrab-probe@main.service")
    runner.fail("systemctl start mudcrab-probe@main.service")
  '';
}
