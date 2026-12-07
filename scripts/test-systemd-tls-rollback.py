#!/usr/bin/env python3
"""Test rollback and failed key cleanup ONLY in a disposable systemd machine."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import stat
import subprocess
import time


def run(*args, check=True):
    result = subprocess.run(args, capture_output=True, text=True)
    if check and result.returncode:
        raise RuntimeError(f"{args}:\n{result.stdout}{result.stderr}")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--disposable-systemd-machine", action="store_true", required=True)
    parser.add_argument("--installer", type=Path, required=True)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    if os.geteuid() != 0 or Path("/proc/1/comm").read_text().strip() != "systemd":
        raise RuntimeError("Requires root and systemd as PID 1 in a disposable machine")
    names = ("3x-ui-exporter.service", "3x-ui-exporter-tls-sync.service", "3x-ui-exporter-tls-sync.timer")
    units = tuple(Path("/etc/systemd/system") / name for name in names)
    config = Path("/etc/3x-ui-exporter.env")
    binary = Path("/usr/local/bin/3x-ui-exporter")
    runtime = Path("/run/3x-ui-exporter-tls")
    if any(path.exists() or path.is_symlink() for path in (*units, config, binary, runtime)):
        raise RuntimeError("Refusing to overwrite an existing installation")
    report = {"systemd": run("systemctl", "--version").stdout.splitlines()[0], "checks": []}

    def null_state():
        device = Path("/dev/null").stat()
        assert stat.S_ISCHR(device.st_mode)
        return (stat.S_IMODE(device.st_mode), device.st_uid, device.st_gid, device.st_rdev)

    original_null_state = null_state()
    report["dev_null_mode_before"] = oct(original_null_state[0])

    def passed(message):
        report["checks"].append(message)
        args.report.write_text(json.dumps(report, indent=2) + "\n")
        print("PASS " + message, flush=True)

    def shell(code, check=True):
        return run("bash", "-c", 'source "$1"; ' + code, "test", str(args.installer), check=check)

    def prop(unit, name):
        return run("systemctl", "show", unit, "--property=" + name, "--value").stdout.strip()

    source = Path("/root/rollback-tls-test")
    source.mkdir(mode=0o700)
    for name in ("a", "b"):
        run("openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
            "-nodes", "-days", "1", "-subj", "/CN=rollback-" + name,
            "-keyout", str(source / (name + ".key")), "-out", str(source / (name + ".crt")))
        (source / (name + ".key")).chmod(0o600)

    def write_config(name):
        config.write_text(f"TLS_CERT_SOURCE={source}/{name}.crt\nTLS_KEY_SOURCE={source}/{name}.key\n"
                          "WEB_TLS_CERT_FILE=/run/credentials/3x-ui-exporter.service/tls-cert\n"
                          "WEB_TLS_KEY_FILE=/run/credentials/3x-ui-exporter.service/tls-key\n"
                          "XUI_URL=http://127.0.0.1:1\nXUI_API_TOKEN=fictional-test-token\n"
                          "LISTEN_ADDRESS=127.0.0.1:19108\n")
        config.chmod(0o600)

    def peer_is(name):
        expected = ssl.PEM_cert_to_DER_cert((source / (name + ".crt")).read_text())
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        for attempt in range(100):
            try:
                with socket.create_connection(("127.0.0.1", 19108), timeout=2) as raw:
                    with context.wrap_socket(raw, server_hostname="localhost") as connection:
                        assert connection.getpeercert(binary_form=True) == expected
                        return
            except ConnectionRefusedError:
                time.sleep(0.1)
        raise AssertionError("HTTPS listener did not become ready")

    binary.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(args.binary, binary)
    binary.chmod(0o755)
    old_binary_hash = hashlib.sha256(binary.read_bytes()).hexdigest()
    candidate = source / "candidate"
    candidate.write_bytes(binary.read_bytes() + b"test update candidate\n")
    candidate.chmod(0o755)
    write_config("a")
    shell("create_or_update_systemd")
    run("systemctl", "start", names[0])
    peer_is("a")
    for name in names[:2]:
        assert prop(name, "ProtectSystem") == "strict"
        assert prop(name, "ProtectHome") == "yes"
        assert prop(name, "NoNewPrivileges") == "yes"
    assert prop(names[0], "DynamicUser") == "yes"

    # Only release download and the final self-test are injected. Every unit
    # generation, service start/stop, snapshot, and rollback uses real systemd.
    fail_update = ('download_and_install_binary() { install -m 755 /root/rollback-tls-test/candidate "$BIN_PATH"; }; '
                   'verify_service_and_metrics() { echo INJECTED_SELF_TEST_FAILURE; return 1; }; do_update v-test')
    previous = {path: path.read_bytes() for path in units}
    write_config("b")
    result = shell(fail_update, check=False)
    assert result.returncode != 0
    assert all(path.read_bytes() == data for path, data in previous.items())
    assert hashlib.sha256(binary.read_bytes()).hexdigest() == old_binary_hash
    peer_is("a")
    assert prop(names[2], "ActiveState") == "active"
    assert not list(units[0].parent.glob(".3x-ui-exporter-backup.*"))
    passed("Failed update restores all three units byte-for-byte, old binary, original source paths and working TLS")

    # A real systemctl mask is a symlink to /dev/null. A masked optional timer
    # must survive generation and a failed update without affecting the device.
    run("systemctl", "stop", names[2])
    original_timer = source / "original.timer"
    units[2].rename(original_timer)
    run("systemctl", "mask", names[2])
    result = shell(fail_update, check=False)
    assert result.returncode != 0 and "INJECTED_SELF_TEST_FAILURE" in result.stdout
    assert units[2].is_symlink() and os.readlink(units[2]) == "/dev/null"
    assert prop(names[2], "LoadState") == "masked"
    assert prop(names[2], "ActiveState") == "inactive"
    assert all(path.read_bytes() == previous[path] for path in units[:2])
    assert hashlib.sha256(binary.read_bytes()).hexdigest() == old_binary_hash
    assert null_state() == original_null_state
    peer_is("a")
    passed("Failed update preserves real timer mask and restores service/helper, binary and TLS; /dev/null unchanged")

    # Required-service masks cause an early refusal, retaining the running PID
    # and configuration rather than stopping an already-running masked unit.
    for index in (0, 1):
        name, path = names[index], units[index]
        saved = source / (name + ".original")
        path.rename(saved)
        run("systemctl", "mask", name)
        pid = prop(names[0], "MainPID")
        unchanged_config = config.read_bytes()
        result = shell(fail_update, check=False)
        assert result.returncode != 0 and "is masked" in result.stderr
        assert "INJECTED_SELF_TEST_FAILURE" not in result.stdout
        assert path.is_symlink() and os.readlink(path) == "/dev/null"
        assert config.read_bytes() == unchanged_config
        assert hashlib.sha256(binary.read_bytes()).hexdigest() == old_binary_hash
        assert prop(names[0], "MainPID") == pid
        assert null_state() == original_null_state
        peer_is("a")
        run("systemctl", "unmask", name)
        saved.rename(path)
        run("systemctl", "daemon-reload")
        passed(f"Masked {name} refuses update before changes; running PID, mask and /dev/null preserved")

    # Exercise restoration of masks for every managed unit, even though normal
    # updates reject required-service masks before reaching this transaction.
    run("systemctl", "stop", names[0])
    for index in (0, 1):
        units[index].rename(source / (names[index] + ".original"))
        run("systemctl", "mask", names[index])
    shell('backup_systemd_units; '
          'rm "$SYSTEMD_PATH" "$(dirname "$SYSTEMD_PATH")/$TLS_SYNC_SERVICE" "$(dirname "$SYSTEMD_PATH")/$TLS_SYNC_TIMER"; '
          'create_or_update_systemd; rollback_update')
    for name, path in zip(names, units):
        assert path.is_symlink() and os.readlink(path) == "/dev/null"
        assert prop(name, "LoadState") == "masked"
    assert prop(names[0], "ActiveState") == "inactive"
    assert null_state() == original_null_state
    passed("Actual transaction restores all three original masks as symlinks and avoids restarting masked service; /dev/null unchanged")
    run("systemctl", "unmask", *names)
    for index in (0, 1):
        (source / (names[index] + ".original")).rename(units[index])
    original_timer.rename(units[2])
    run("systemctl", "daemon-reload")
    run("systemctl", "start", names[0])
    peer_is("a")

    run("systemctl", "stop", names[2])
    units[2].write_bytes(b"")
    run("systemctl", "daemon-reload")
    assert prop(names[2], "LoadState") == "masked"
    result = shell(fail_update, check=False)
    assert result.returncode != 0 and "INJECTED_SELF_TEST_FAILURE" in result.stdout
    assert units[2].is_file() and not units[2].is_symlink() and units[2].stat().st_size == 0
    assert prop(names[2], "LoadState") == "masked"
    assert null_state() == original_null_state
    peer_is("a")
    passed("Empty-file timer mask is retained through actual failed update and rollback; /dev/null unchanged")
    units[2].write_bytes(previous[units[2]])
    run("systemctl", "daemon-reload")

    run("systemctl", "stop", names[0])
    shell("remove_tls_sync")
    units[0].write_text(f"""[Unit]
Description=Legacy test exporter
[Service]
DynamicUser=yes
EnvironmentFile={config}
LoadCredential=tls-cert:{source}/a.crt
LoadCredential=tls-key:{source}/a.key
ExecStart={binary} --web.tls-cert-file=%d/tls-cert --web.tls-key-file=%d/tls-key
ProtectHome=true
ProtectSystem=strict
PrivateTmp=true
NoNewPrivileges=true
""")
    run("systemctl", "daemon-reload")
    run("systemctl", "start", names[0])
    peer_is("a")
    legacy = units[0].read_bytes()
    result = shell(fail_update, check=False)
    assert result.returncode != 0
    assert units[0].read_bytes() == legacy
    assert not units[1].exists() and not units[2].exists() and not runtime.exists()
    assert hashlib.sha256(binary.read_bytes()).hexdigest() == old_binary_hash
    peer_is("a")
    assert prop(names[2], "ActiveState") == "inactive"
    passed("First-migration rollback restores legacy credential-based service and removes new helpers, timer and runtime keys")

    run("systemctl", "stop", names[0])
    write_config("a")
    shell("create_or_update_systemd")
    run("systemctl", "start", names[0])
    peer_is("a")
    key_bytes = (runtime / "key").read_bytes()
    # Force a genuine filesystem cleanup error, without mocking systemctl.
    # Only the disposable machine's test-key directory is mounted read-only.
    run("mount", "--bind", str(runtime), str(runtime))
    try:
        run("mount", "-o", "remount,bind,ro", str(runtime))
        result = shell("do_uninstall 1", check=False)
        assert result.returncode != 0, result.stdout + result.stderr
        assert "preserved" in result.stderr
        assert all(path.exists() for path in units)
        assert config.exists() and binary.exists()
        assert (runtime / "key").read_bytes() == key_bytes
        assert prop(names[2], "ActiveState") == "inactive"
        passed("Real read-only mount makes key cleanup fail; uninstall reports failure and preserves all units, binary, config and keys for retry")
    finally:
        run("umount", str(runtime))
    shell("do_uninstall 1")
    assert not any(path.exists() for path in (*units, config, binary, runtime))
    passed("After removing the filesystem fault, retry removes runtime keys and the entire test installation")
    assert null_state() == original_null_state
    report["dev_null_mode_after"] = oct(null_state()[0])
    args.report.write_text(json.dumps(report, indent=2) + "\n")


if __name__ == "__main__":
    main()
