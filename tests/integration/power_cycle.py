"""Check abrupt power loss, ordinary reboot and a cold copy of the interrupted disk."""

import signal
import subprocess
import sys
import time
from pathlib import Path


def boot(work, marker, disk="disk"):
    (kernel,) = (work / "root/boot").glob("vmlinuz-*")
    (initrd,) = (work / "root/boot").glob("initrd.img-*")
    command = [
        "qemu-system-x86_64",
        "-accel",
        "tcg",
        "-cpu",
        "max",
        "-m",
        "1536",
        "-nodefaults",
        "-display",
        "none",
        "-nic",
        "none",
        "-no-reboot",
        "-serial",
        "stdio",
        "-kernel",
        str(kernel),
        "-initrd",
        str(initrd),
        "-drive",
        f"file={work / disk},format=raw,if=virtio,cache=writethrough",
        "-append",
        "console=ttyS0 root=/dev/vda rw rootwait panic=1 "
        "init=/app/tests/design/boot_trial.py finrecover_trial=1",
    ]
    log = work / f"{disk}-{marker}"
    # Fix expiry before launching the guest. No message from the guest can
    # extend it. Reserve ten seconds to confirm exit before the outer limit.
    cutoff = time.monotonic() + 240
    with (
        log.open("xb") as output,
        subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT
        ) as vm,
    ):
        try:
            if marker == "FINRECOVER_ACTIVE_TRANSACTION":
                time.sleep(max(0, cutoff - 10 - time.monotonic()))
                previous_size = log.stat().st_size
                try:
                    vm.wait(timeout=max(0, cutoff - time.monotonic()))
                except subprocess.TimeoutExpired:
                    vm.kill()
                    if vm.wait(timeout=10) != -signal.SIGKILL or time.monotonic() >= cutoff + 10:
                        raise RuntimeError("Guest eviction was not confirmed in time.") from None
                else:
                    print(log.read_bytes()[-2400:].decode(errors="replace"))
                    raise RuntimeError("Guest exited before external eviction.")
                evidence = log.read_bytes()
                lines = evidence.splitlines()
                stopped = b"FINRECOVER_SUPERVISOR_STOPPED"
                required = [
                    b"FINRECOVER_SIGNED_DRILL_COMPLETE",
                    b"FINRECOVER_READER_INTERRUPTED",
                    marker.encode(),
                    stopped,
                ]
                if any(item not in lines for item in required):
                    print(evidence[-2400:].decode(errors="replace"))
                    raise RuntimeError("Missing integrated guest evidence.")
                if b"FINRECOVER_WRITER_STILL_ACTIVE" not in evidence[previous_size:].splitlines():
                    raise RuntimeError("Missing recent independent database observation.")
                print(marker, flush=True)
                print(
                    "PASS signed guest restore, same-UID denial and sealed reader interruption",
                    flush=True,
                )
                print("PASS external expiry removed the VM with its supervisor stopped", flush=True)
                return
            deadline = time.monotonic() + 240
            while time.monotonic() < deadline and vm.poll() is None:
                if marker.encode() in log.read_bytes().splitlines():
                    print(marker, flush=True)
                    return
                time.sleep(0.2)
            # This guest contains synthetic fixtures only. Keep diagnostics bounded.
            print(log.read_bytes()[-2400:].decode(errors="replace"))
            raise RuntimeError("Missing guest evidence.")
        finally:
            # Interrupt only the emulator we started. No guest shutdown hooks.
            vm.kill()
            vm.wait(timeout=10)


if __name__ == "__main__":
    directory = Path(sys.argv[1])
    boot(directory, "FINRECOVER_ACTIVE_TRANSACTION")
    # Copy before either restart can change the interrupted evidence.
    subprocess.run(
        ["cp", "--reflink=auto", "--sparse=always", "disk", "clone"],
        cwd=directory,
        check=True,
        timeout=90,
    )
    boot(directory, "FINRECOVER_CLOSED_AFTER_REBOOT")
    boot(directory, "FINRECOVER_CLOSED_AFTER_REBOOT", disk="clone")
    print("PASS cold copy rejected stale registration, reuse and ordinary access", flush=True)
