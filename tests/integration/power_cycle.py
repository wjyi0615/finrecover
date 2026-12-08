"""Check abrupt power loss, ordinary reboot and a cold copy of the interrupted disk."""

import multiprocessing
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from enrolled_deadline import stop_guard

PENDING = b"FINRECOVER_WRITER_ACTIVE_COMMIT_WAITING"


def expire(handle, deadline):
    time.sleep(max(0, deadline - time.monotonic()))
    signal.pidfd_send_signal(handle, signal.SIGKILL)


def interrupt_primary(vm, log, cutoff):
    # Both children inherit a kernel handle to this exact emulator. Neither
    # consults guest output or depends on the other timer making progress.
    ctx = multiprocessing.get_context("fork")
    handle = os.pidfd_open(vm.pid)
    timers = []
    try:
        primary_deadline = cutoff - 20
        for deadline in (primary_deadline, cutoff):
            timer = ctx.Process(target=expire, args=(handle, deadline))
            timer.start()
            timers.append(timer)
        primary, fallback = timers
        time.sleep(max(0, primary_deadline - 15 - time.monotonic()))
        before = log.stat().st_size
        time.sleep(max(0, primary_deadline - 5 - time.monotonic()))
        if PENDING not in log.read_bytes()[before:].splitlines():
            print(log.read_bytes()[-2400:].decode(errors="replace"))
            raise RuntimeError("No pending commit before primary expiry.")
        stop_guard(primary, primary_deadline)
        time.sleep(max(0, cutoff - 10 - time.monotonic()))
        previous_size = log.stat().st_size
        status = Path(f"/proc/{primary.pid}/status").read_text()
        if "State:\tT (stopped)" not in status or vm.poll() is not None:
            raise RuntimeError("Expected a missed primary expiry with a live guest.")
        result = vm.wait(timeout=max(0, cutoff + 10 - time.monotonic()))
        fallback.join(2)
        if result != -signal.SIGKILL or fallback.exitcode != 0 or time.monotonic() >= cutoff + 10:
            raise RuntimeError("Fallback eviction was not confirmed in time.")
        if PENDING not in log.read_bytes()[previous_size:].splitlines():
            raise RuntimeError("Missing pending commit after primary expiry.")
        print("PASS stopped external timer missed expiry, fallback removed the live VM", flush=True)
    finally:
        os.close(handle)
        for timer in timers:
            if timer.is_alive():
                timer.kill()
            timer.join(3)
            timer.close()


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
        "init=/app/tests/design/boot_trial.py finrecover_trial=1"
        + (" finrecover_changed=1" if marker.startswith("FINRECOVER_CHANGED_") else ""),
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
                interrupt_primary(vm, log, cutoff)
                evidence = log.read_bytes()
                lines = evidence.splitlines()
                stopped = b"FINRECOVER_SUPERVISOR_STOPPED"
                required = [
                    b"FINRECOVER_SIGNED_DRILL_COMPLETE",
                    b"PASS history handoff restore=restored_pending_verification verify=verified",
                    b"FINRECOVER_READER_INTERRUPTED",
                    marker.encode(),
                    stopped,
                ]
                if any(item not in lines for item in required):
                    print(evidence[-2400:].decode(errors="replace"))
                    raise RuntimeError("Missing integrated guest evidence.")
                (timing,) = [
                    line
                    for line in lines
                    if re.fullmatch(rb"FINRECOVER_RESTORE_NS [0-9]{1,19} [0-9]{1,19}", line)
                ]
                _, database, total = timing.decode("ascii").split()
                print(
                    f"Pending verification: database_restore_ns={database} restore_total_ns={total}"
                )
                (verification,) = [
                    line.split()[1]
                    for line in lines
                    if re.fullmatch(rb"FINRECOVER_VERIFY_NS [1-9][0-9]{0,18}", line)
                ]
                print(f"Verified signed profile: verification_ns={int(verification)}")
                print(marker, flush=True)
                print(
                    "PASS separate verifier, writer denial, replay and authority loss",
                    flush=True,
                )
                print(
                    "PASS signed guest restore, same-UID denial and sealed reader interruption",
                    flush=True,
                )
                print("PASS external expiry removed the VM with its supervisor stopped", flush=True)
                return
            deadline = time.monotonic() + 240
            while time.monotonic() < deadline and vm.poll() is None:
                lines = log.read_bytes().splitlines()
                if marker.encode() in lines:
                    if marker == "FINRECOVER_CHANGED_DENIED":
                        if b"FINRECOVER_HISTORY_BUSY_DENIED" not in lines:
                            raise RuntimeError("Missing history contention denial.")
                        print("PASS history contention denied verification", flush=True)
                        if b"FINRECOVER_CHANGED_ROWS_DENIED" not in lines:
                            raise RuntimeError("Missing signed data mismatch evidence.")
                        print("PASS same-count row substitution denied", flush=True)
                        if b"FINRECOVER_HANDOFF_GUARDS" not in lines:
                            raise RuntimeError("Missing handoff failure evidence.")
                        print(
                            "PASS changed record, expiry and route substitution denied", flush=True
                        )
                    if marker in ("FINRECOVER_CHANGED_DENIED", "FINRECOVER_CHANGED_CLOSED"):
                        print(marker, flush=True)
                        return
                    if b"FINRECOVER_UNACKNOWLEDGED_LOCAL_COMMIT" not in lines:
                        raise RuntimeError("Missing offline WAL evidence.")
                    print(
                        "PASS local commit without acknowledgement remains quarantined", flush=True
                    )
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


def copy_disk(directory, source, destination):
    subprocess.run(
        ["cp", "--reflink=auto", "--sparse=always", source, destination],
        cwd=directory,
        check=True,
        timeout=90,
    )


if __name__ == "__main__":
    directory = Path(sys.argv[1])
    # Keep independent handoff failures outside the fixed writer observation window.
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        disk = Path(tmp).relative_to(directory) / "changed"
        clone = disk.with_name("copy")
        copy_disk(directory, "disk", disk)
        boot(directory, "FINRECOVER_CHANGED_DENIED", disk)
        copy_disk(directory, disk, clone)
        for image in (disk, clone):
            boot(directory, "FINRECOVER_CHANGED_CLOSED", image)
    boot(directory, "FINRECOVER_ACTIVE_TRANSACTION")
    # Copy before either restart can change the interrupted evidence.
    copy_disk(directory, "disk", "clone")
    boot(directory, "FINRECOVER_CLOSED_AFTER_REBOOT")
    boot(directory, "FINRECOVER_CLOSED_AFTER_REBOOT", disk="clone")
    print("PASS cold copy rejected stale registration, reuse and ordinary access", flush=True)
