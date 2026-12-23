#!/usr/bin/env python3
"""Restarts the Pi when the drive it runs from stops answering.

A Pi that boots from a USB drive can lose that drive while it keeps "running": every program hangs, but the
built-in watchdog sees a living system and does nothing. This reads one block straight from the drive every
CHECK_S seconds. No good read for LIMIT_S seconds = immediate restart, which also resets the drive.
Everything it needs is loaded and locked in memory at the start, so it still works with the drive gone.
"""
import ctypes
import mmap
import os
import random
import threading
import time

CHECK_S = 15
LIMIT_S = 60
BLOCK = 4096
good = [0.0]            # when the drive last answered


def root_drive():
    """/dev/... of the whole drive that holds /, and its size in bytes."""
    d = os.stat("/").st_dev
    p = os.path.realpath(f"/sys/dev/block/{os.major(d)}:{os.minor(d)}")
    if os.path.exists(p + "/partition"):
        p = os.path.dirname(p)
    with open(p + "/size") as f:
        return "/dev/" + os.path.basename(p), int(f.read()) * 512


def reader(fd, size, buf, pause):
    blocks = size // BLOCK
    while True:
        try:
            # a different place each time and past every cache (O_DIRECT), so the drive itself has to answer
            if os.preadv(fd, [buf], random.randrange(blocks) * BLOCK) == BLOCK:
                good[0] = time.monotonic()
        except OSError:
            pass
        time.sleep(pause)


def watch(limit, restart, tick=1.0):
    while time.monotonic() - good[0] < limit:
        time.sleep(tick)
    restart()


def main():
    dev, size = root_drive()
    fd = os.open(dev, os.O_RDONLY | os.O_DIRECT)
    trigger = os.open("/proc/sysrq-trigger", os.O_WRONLY)
    kmsg = os.open("/dev/kmsg", os.O_WRONLY)

    def restart():
        os.write(kmsg, b"<2>ssdguard: the drive stopped answering, restarting the Pi")
        try:
            os.write(trigger, b"b")         # restarts at once, without waiting for the drive
        finally:
            libc.reboot(0x01234567)         # the same by the other road

    libc = ctypes.CDLL(None, use_errno=True)
    if libc.mlockall(3) != 0:
        print("could not lock memory", flush=True)
    buf = mmap.mmap(-1, BLOCK)
    for _ in range(3):              # must work here first: a check that never works would restart the Pi for nothing
        if os.preadv(fd, [buf], random.randrange(size // BLOCK) * BLOCK) != BLOCK:
            raise SystemExit("the check doesn't work on this drive, not watching")
    good[0] = time.monotonic()
    print(f"watching {dev}: a check every {CHECK_S} s, restart after {LIMIT_S} s without an answer", flush=True)
    threading.Thread(target=reader, args=(fd, size, buf, CHECK_S), daemon=True).start()
    watch(LIMIT_S, restart)


if __name__ == "__main__":
    main()
