#!/usr/bin/env python3
"""TLS integration test. Run ONLY as root in a disposable systemd VM.

Uses the generated units with their real one-minute timer/reload intervals.
Installs and removes a test exporter; never run on an existing installation.
"""

import argparse
import grp
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import time


def command(*args, check=True):
    result = subprocess.run(args, text=True, capture_output=True)
    if check and result.returncode:
        raise RuntimeError(f"Command failed: {args}\n{result.stdout}{result.stderr}")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--disposable-systemd-vm", action="store_true", required=True)
    parser.add_argument("--installer", type=Path, required=True)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    assert os.geteuid() == 0
    assert Path("/proc/1/comm").read_text().strip() == "systemd"
    service = "3x-ui-exporter.service"
    sync = "3x-ui-exporter-tls-sync.service"
    timer = "3x-ui-exporter-tls-sync.timer"
    config = Path("/etc/3x-ui-exporter.env")
    binary = Path("/usr/local/bin/3x-ui-exporter")
    runtime = Path("/run/3x-ui-exporter-tls")
    for path in (config, binary, runtime, *(Path("/etc/systemd/system") / unit
                                          for unit in (service, sync, timer))):
        assert not path.exists(), f"Refusing to overwrite {path}"

    report = {"systemd": command("systemctl", "--version").stdout.splitlines()[0],
              "checks": []}
    started = time.monotonic()

    def passed(message):
        entry = {"elapsed_seconds": round(time.monotonic() - started, 1), "check": message}
        report["checks"].append(entry)
        args.report.write_text(json.dumps(report, indent=2) + "\n")
        print(f"PASS [{entry['elapsed_seconds']}s] {message}", flush=True)

    def prop(unit, name):
        return command("systemctl", "show", unit, "--property=" + name, "--value").stdout.strip()

    def wait_for(predicate, description, timeout=160):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(2)
        raise AssertionError("Timed out: " + description)

    source = Path("/root/test certificates%")
    source.mkdir(mode=0o700)
    for index in range(1, 5):
        command("openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt",
                "ec_paramgen_curve:P-256", "-nodes", "-days", "1", "-subj",
                f"/CN=rotation-{index}", "-keyout", str(source / f"key{index}"),
                "-out", str(source / f"cert{index}"))
        (source / f"key{index}").chmod(0o600)

    def point(name, index):
        staged = source / (name + ".next")
        staged.symlink_to(name + str(index))
        os.replace(staged, source / name)

    def expected(index):
        return ssl.PEM_cert_to_DER_cert((source / f"cert{index}").read_text())

    point("cert", 1)
    point("key", 1)
    config.write_text(f"TLS_CERT_SOURCE={source}/cert\nTLS_KEY_SOURCE={source}/key\n"
                      "WEB_TLS_CERT_FILE=/run/credentials/3x-ui-exporter.service/tls-cert\n"
                      "WEB_TLS_KEY_FILE=/run/credentials/3x-ui-exporter.service/tls-key\n"
                      "XUI_URL=http://127.0.0.1:1\nXUI_API_TOKEN=fictional-test-token\n"
                      "LISTEN_ADDRESS=127.0.0.1:19108\n")
    config.chmod(0o600)
    original_config = config.read_bytes()
    binary.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(args.binary, binary)
    binary.chmod(0o755)
    generated = command("bash", "-c", 'source "$1"; create_or_update_systemd',
                        "test-installer", str(args.installer))
    assert config.read_bytes() == original_config
    assert not generated.stderr, generated.stderr
    verified = command("systemd-analyze", "verify", service, sync, timer)
    # The actual panel is deliberately absent in this isolated test machine.
    assert all("x-ui.service" in line for line in verified.stderr.splitlines()), verified.stderr
    command("systemctl", "start", service)
    assert prop(service, "ActiveState") == "active"
    assert prop(timer, "ActiveState") == "active"
    assert prop(sync, "Result") == "success"
    pid = prop(service, "MainPID")
    assert int(pid) > 0
    assert prop(service, "DynamicUser") == "yes"
    assert prop(service, "NRestarts") == "0"
    for unit in (service, sync):
        assert prop(unit, "ProtectHome") == "yes"
        assert prop(unit, "ProtectSystem") == "strict"
        assert prop(unit, "PrivateTmp") == "yes"
        assert prop(unit, "NoNewPrivileges") == "yes"
    assert prop(sync, "PrivateDevices") == "yes"
    passed("Real systemd starts initial credential sync, exporter and timer; old env file preserved")

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE

    def peer():
        with socket.create_connection(("127.0.0.1", 19108), timeout=3) as connection:
            with context.wrap_socket(connection, server_hostname="localhost") as connection:
                certificate = connection.getpeercert(binary_form=True)
                connection.sendall(b"GET /healthz HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
                assert b"200 OK" in connection.recv(4096)
                return certificate

    def unchanged():
        assert prop(service, "ActiveState") == "active"
        assert prop(service, "MainPID") == pid
        assert prop(service, "NRestarts") == "0"
        assert prop(timer, "ActiveState") == "active"

    def ready(index):
        # Type=simple completes the start job before the HTTP listener is ready.
        # Only startup tolerates connection refusal; rotation probes must stay up.
        try:
            return peer() == expected(index)
        except ConnectionRefusedError:
            return False

    wait_for(lambda: ready(1), "initial HTTPS listener", timeout=10)
    gid = grp.getgrnam("xui-exporter-tls").gr_gid
    status = dict(line.split(":", 1) for line in Path(f"/proc/{pid}/status").read_text().splitlines()
                  if ":" in line)
    uid = int(status["Uid"].split()[1])
    primary_gid = int(status["Gid"].split()[1])
    assert uid != 0 and str(gid) in status["Groups"].split()
    assert runtime.stat().st_uid == 0 and runtime.stat().st_gid == gid
    assert runtime.stat().st_mode & 0o777 == 0o750
    for name in ("cert", "key"):
        assert (runtime / name).stat().st_uid == 0
        assert (runtime / name).stat().st_gid == gid
        assert (runtime / name).stat().st_mode & 0o777 == 0o640
    sandbox_test = ["nsenter", "--target", pid, "--mount", "--", "setpriv",
                    f"--reuid={uid}", f"--regid={primary_gid}", f"--groups={gid}", "test"]
    command(*sandbox_test, "-r", str(runtime / "key"))
    assert command(*sandbox_test, "-w", str(runtime / "key"), check=False).returncode != 0
    assert command(*sandbox_test, "-w", str(runtime), check=False).returncode != 0
    assert command(*sandbox_test, "-r", str(source / "key"), check=False).returncode != 0
    passed("TLS/healthz works; actual DynamicUser and sandbox can read only runtime copies")

    point("cert", 2)
    point("key", 2)
    wait_for(lambda: peer() == expected(2), "automatic certificate rotation to pair 2")
    unchanged()
    passed("Timer and fresh LoadCredential snapshots rotate symlinked pair automatically; PID unchanged")

    # Deliberately publish a cert without its matching key, and wait until the
    # exporter has actually attempted/rejected it (not merely before its check).
    point("cert", 3)
    wait_for(lambda: (runtime / "cert").read_bytes() == (source / "cert3").read_bytes(),
             "timer copies mismatched certificate")
    journal = command("journalctl", "-u", service, "--show-cursor", "-n", "0").stdout
    cursor = next(line.removeprefix("-- cursor: ") for line in journal.splitlines()
                  if line.startswith("-- cursor: "))

    def rejected():
        assert peer() == expected(2)
        entries = command("journalctl", "-u", service, "--after-cursor=" + cursor,
                          "--no-pager", "-o", "cat").stdout
        return "failed to reload TLS certificate/key" in entries

    wait_for(rejected, "exporter rejects a mismatched pair")
    unchanged()
    passed("Mismatched pair rejected after real reload attempt; valid certificate and PID retained")

    point("key", 3)
    wait_for(lambda: peer() == expected(3), "automatic recovery to matching pair 3")
    unchanged()
    passed("Matching key restored: timer and exporter recover automatically without restart")

    # Missing credentials must fail only the helper; the timer must retry and
    # the running exporter must continue using its last good pair.
    previous_run = prop(sync, "InvocationID")
    snapshot = {name: hashlib.sha256((runtime / name).read_bytes()).hexdigest()
                for name in ("cert", "key")}
    (source / "key").unlink()
    wait_for(lambda: prop(sync, "InvocationID") != previous_run and
             prop(sync, "ActiveState") == "failed", "timer reports unreadable source")
    unchanged()
    assert peer() == expected(3)
    assert snapshot == {name: hashlib.sha256((runtime / name).read_bytes()).hexdigest()
                        for name in ("cert", "key")}
    passed("Missing source fails helper only; runtime copies, exporter and retry timer survive")

    point("cert", 4)
    point("key", 4)
    wait_for(lambda: peer() == expected(4), "timer retries after failed credential load")
    unchanged()
    assert prop(sync, "Result") == "success"
    passed("Timer retries after failed LoadCredential and rotates to pair 4 automatically")

    command("systemctl", "stop", service)
    assert prop(timer, "ActiveState") == "inactive"
    assert prop(service, "MainPID") == "0"
    command("systemctl", "clean", "--what=runtime", sync)
    assert not runtime.exists()
    command("systemctl", "start", service)
    wait_for(lambda: ready(4), "HTTPS listener after restart", timeout=10)
    assert runtime.exists() and prop(timer, "ActiveState") == "active"
    passed("Stop stops timer; clean runtime is rebuilt by initial sync on next start")

    # Uninstall must also clean retained runtime keys after a failed sync.
    (source / "key").unlink()
    command("systemctl", "start", sync, check=False)
    assert prop(sync, "ActiveState") == "failed"
    command("bash", "-c", 'source "$1"; do_uninstall 1', "test-installer", str(args.installer))
    assert not config.exists() and not binary.exists() and not runtime.exists()
    assert all(not (Path("/etc/systemd/system") / unit).exists() for unit in (service, sync, timer))
    assert prop(timer, "ActiveState") == "inactive"
    passed("Uninstall stops units and removes config, binary, helper units and runtime keys")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        for unit in ("3x-ui-exporter.service", "3x-ui-exporter-tls-sync.service",
                     "3x-ui-exporter-tls-sync.timer"):
            diagnostic = command("journalctl", "-u", unit, "--no-pager", "-n", "30", "-o", "cat",
                                 check=False)
            print(f"--- {unit} ---\n{diagnostic.stdout}", flush=True)
        raise
