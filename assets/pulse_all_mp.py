#!/usr/bin/env python3
"""Backlight pulse on all attached iPod Nanos, one independent process per Nano,
with auto-recovery.

Cycle per Nano: cfg 2 for ON_S ("on" = backlight flash), then cfg 0 for OFF_S.

Recovery rules (per worker, per port):
  - The worker holds a usbfs claim on its hub port only while the Nano is present,
    so kernel drivers (snd-usb-audio/usbhid) can't bind while it's in config 2.
  - If the Nano drops off the bus, the claim is released at once, so when it
    re-enumerates the kernel configures it normally (config 1 + usb-storage) and the
    Nano doesn't bail out for being unconfigured.
  - When it reappears: wait for the kernel to configure it, get a fresh handle,
    re-claim the port, detach usb-storage and go straight config 1 -> config 2
    (never via config 0). That is the next "on".
  - "Present" means the port's sysfs devnum exists AND matches the device we hold.
  - A Nano that starts in config 1 also goes straight to config 2 first.
Workers start STAGGER_S apart (by port order).

iPod Touches get a different treatment, picked per port at startup by USB product ID:
port power pulsing via uhubctl, the same scheme as toggle_ports.py. The port is
switched off at the start, then pulsed on for 1s on a 14s period with a unique random
offset per Touch port, and never less than 10s off between pulses. At the end (or on
error) the port is turned back on, again only after it has been off for 10s.
Touches are only pulsed on external hubs, never on the Pi's built-in VL805 hub (its
ports are ganged, so switching one would cut all of them) or a root hub.
Any other Apple device is listed and left alone.

Usage: pulse_all_mp.py [--list] [--daemon] [DURATION_S=240] [ON_S=0.5] [OFF_S=3] [END=2] [STAGGER_S=0.1] [REAPPEAR_S=90]
  --list    show what each port would get (Nano / Touch / skipped) and exit without touching anything
  --daemon  run forever (DURATION_S is ignored) and keep rescanning: an iPod that appears on any
            port and stays for SETTLE_S gets its own worker; a Nano gets WARM_S in config 2 before
            its first config 0. A Nano worker that gives up (Nano gone > REAPPEAR_S) frees its port
            so the port is adopted again later. A Touch port stays a Touch port until restart.
            SIGTERM/Ctrl-C: Nanos end in config END, Touch ports are powered back on (after the 10s gap).
            Meant for the systemd user unit ~/.config/systemd/user/ipod-pulse.service.
"""
import os, sys, time, math, random, signal, fcntl, struct, multiprocessing as mp
import usb.core

LIST_ONLY = "--list" in sys.argv  # print the per-port classification and exit
DAEMON = "--daemon" in sys.argv   # run forever, adopt iPods as they appear
# keep sys.argv intact: spawned workers re-parse it, so they must see --daemon too
ARGS = [a for a in sys.argv if a not in ("--list", "--daemon")]
DURATION = float(ARGS[1]) if len(ARGS) > 1 else 240
if DAEMON:
    DURATION = math.inf
ON_S = float(ARGS[2]) if len(ARGS) > 2 else 0.5
OFF_S = float(ARGS[3]) if len(ARGS) > 3 else 3
END = int(ARGS[4]) if len(ARGS) > 4 else 2
STAGGER = float(ARGS[5]) if len(ARGS) > 5 else 0.1
REAPPEAR = float(ARGS[6]) if len(ARGS) > 6 else 90
END_GRACE = 45  # max extra wait after DURATION for a Nano that is mid-reconnect
SCAN_S = 2      # daemon: rescan interval
SETTLE_S = 20   # daemon: an iPod must sit on a port this long (same PID) before it is adopted
WARM_S = 60     # daemon: a newly adopted Nano holds config 2 this long before the first config 0
LOG_EVERY = 100 if DAEMON else 10  # progress line every N cycles
NANO = {0x1263: "Nano 4G", 0x1265: "Nano 5G"}
TOUCH = {0x1291: "Touch 1G", 0x1293: "Touch 2G", 0x1299: "Touch 3G", 0x129E: "Touch 4G", 0x12AA: "Touch 5G"}
T_PERIOD, T_PULSE, T_GAP = 14.0, 1.0, 10.0  # Touch power pulse: same as toggle_ports.py
from toggle_ports import set_port, port_is_on, EXCLUDE_IDS  # uhubctl -f helpers
CLAIM, RELEASE = 0x80045518, 0x80045519
SYS = "/sys/bus/usb/devices/"

class Stop(Exception):
    """Raised in a worker by SIGTERM/SIGINT: wind down cleanly."""

def _stop(*_):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)  # a second signal must not break the cleanup
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    raise Stop()

def stoppable():
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

def port_of(d): return "%d-%s" % (d.bus, ".".join(map(str, d.port_numbers)))

def read(port, attr):
    try:
        return open(SYS + port + "/" + attr).read().strip()
    except OSError:
        return None

def cfg(port):
    if read(port, "devnum") is None:
        return "GONE"
    return read(port, "bConfigurationValue") or "none"

def find(port, devnum):
    """Fresh pyusb handle for the device currently on `port` with address `devnum`."""
    for d in usb.core.find(find_all=True, idVendor=0x05AC):
        if d.idProduct in NANO and port_of(d) == port and d.address == int(devnum):
            return d
    return None

def detach_all(d):
    try:
        c = d.get_active_configuration()
    except usb.core.USBError:
        return  # unconfigured
    for intf in c:
        try:
            if d.is_kernel_driver_active(intf.bInterfaceNumber):
                d.detach_kernel_driver(intf.bInterfaceNumber)
        except usb.core.USBError:
            pass

def worker(port, t0, start_at, q, warm=0):
    stoppable()
    def log(msg):
        q.put("T+%6.2fs  %-10s %s" % (time.time() - t0, port, msg))
    st = {"port": port, "kind": "nano", "cycles": 0, "drops": 0, "recoveries": 0, "errors": 0, "status": "ok"}
    if "." in port:                       # on a hub: "1-1.3.4.2" -> hub "1-1.3.4", port 2
        parent, num = port.rsplit(".", 1)
    else:                                 # on a root port: "1-3" -> root hub "usb1", port 3
        bus, num = port.split("-")
        parent = "usb" + bus
    num = int(num)
    end = t0 + DURATION
    hub = {"fd": None}
    dev = {"d": None, "devnum": None}

    def claim():
        if hub["fd"] is None:
            node = "/dev/bus/usb/%03d/%03d" % (int(read(parent, "busnum")), int(read(parent, "devnum")))
            fd = os.open(node, os.O_RDWR)
            fcntl.ioctl(fd, CLAIM, struct.pack("I", num))
            hub["fd"] = fd

    def release():
        if hub["fd"] is not None:
            try:
                fcntl.ioctl(hub["fd"], RELEASE, struct.pack("I", num))
            except OSError:
                pass
            os.close(hub["fd"])
            hub["fd"] = None

    def present():
        n = read(port, "devnum")
        return n is not None and n == dev["devnum"]

    def acquire(deadline):
        """Wait for a Nano on the port, let the kernel configure it, take a fresh handle."""
        while time.time() < deadline:
            n = read(port, "devnum")
            pid = read(port, "idProduct")
            if n is not None and pid is not None and int(pid, 16) not in NANO:
                return False  # something else (e.g. a Touch) is on the port now: hand it back
            if n is not None and read(port, "idVendor") == "05ac":
                # give the kernel up to 5s to configure it (normally config 1 + usb-storage)
                t = time.time()
                while time.time() - t < 5 and read(port, "devnum") == n and not read(port, "bConfigurationValue"):
                    time.sleep(0.1)
                if read(port, "devnum") != n:
                    continue  # vanished again; keep waiting
                d = None
                t = time.time()
                while d is None and time.time() - t < 3 and read(port, "devnum") == n:
                    d = find(port, n)
                    if d is None:
                        time.sleep(0.2)
                if d is not None:
                    dev["d"], dev["devnum"] = d, n
                    return True
            time.sleep(0.25)
        return False

    def setc(v):
        detach_all(dev["d"])  # usb-storage when coming from config 1
        try:
            dev["d"].set_configuration(v)
            return True
        except Exception as e:
            st["errors"] += 1
            if present():
                log("set cfg %d error: %r" % (v, e))
            return False

    def on_drop():
        st["drops"] += 1
        release()  # let the kernel configure it normally when it comes back
        log("dropped off the bus (drop #%d); port released, waiting up to %ds" % (st["drops"], REAPPEAR))
        if not acquire(min(time.time() + REAPPEAR, end + END_GRACE)):
            return False
        claim()
        st["recoveries"] += 1
        log("reappeared (dev %s, cfg %s) -> straight to cfg 2" % (dev["devnum"], cfg(port)))
        return True

    try:
        time.sleep(max(0, t0 + start_at - time.time()))
        if not acquire(time.time() + 10):
            raise RuntimeError("no Nano on port at start")
        claim()
        log("start (cfg %s) -> straight to cfg 2" % cfg(port))
        if warm:
            if setc(2):
                log("warm-up: holding cfg 2 for %ds" % warm)
            t = time.time()
            while time.time() - t < warm and present():
                time.sleep(0.5)
        while time.time() < end:
            # ---- on ----
            if not present():
                if not on_drop():
                    st["status"] = "GAVE UP: no Nano back on the port within %ds" % REAPPEAR
                    log(st["status"])
                    return
                if time.time() >= end:
                    break
            on_at = time.time()
            if not setc(2):
                time.sleep(0.5)  # likely dropping; the presence check handles it
                continue
            time.sleep(max(0, on_at + ON_S - time.time()))
            # ---- off ----
            if present():
                setc(0)
            st["cycles"] += 1
            if st["cycles"] % LOG_EVERY == 0:
                log("%d cycles" % st["cycles"])
            off_until = time.time() + OFF_S
            while time.time() < off_until and present():
                time.sleep(0.1)
            if random.random() < 0.5:  # independent 50% chance per cycle
                time.sleep(0.3)        # one-time extra delay before the next cycle
        if END:
            if not present() and not on_drop():
                st["status"] += " (absent at end)"
            elif setc(END):
                log("end -> cfg %d" % END)
    except Stop:
        st["status"] = "stopped"
        if END and present() and setc(END):
            log("stopped -> cfg %d" % END)
    except Exception as e:
        st["status"] = "FAILED: %r" % (e,)
        log(st["status"])
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        release()
        q.put(st)

def power_port(port):
    """(hub, port) for uhubctl if this port's power may be switched, else (None, reason)."""
    if "." not in port:
        return None, "on a root hub port"
    hub, num = port.rsplit(".", 1)
    if "%s:%s" % (read(hub, "idVendor"), read(hub, "idProduct")) in EXCLUDE_IDS:
        return None, "on the Pi's built-in hub (ganged power)"
    return (hub, int(num)), None

def touch_worker(port, t0, start_at, offset, q):
    """Power-pulse one Touch port: off, then 1s on every 14s (unique offset), >=10s off between."""
    stoppable()
    def log(msg):
        q.put("T+%6.2fs  %-10s %s" % (time.time() - t0, port, msg))
    st = {"port": port, "kind": "touch", "cycles": 0, "drops": 0, "recoveries": 0, "errors": 0, "status": "ok"}
    (hub, num), _ = power_port(port)
    end = t0 + DURATION
    last_off = None  # time the port was last switched off; None = never touched
    try:
        time.sleep(max(0, t0 + start_at - time.time()))
        if not set_port(hub, num, False):
            raise RuntimeError("uhubctl could not switch the port off")
        last_off = time.time()
        log("start: port off; 1s pulse every %.0fs, offset %.3fs" % (T_PERIOD, offset))
        first = t0 + T_GAP + offset
        # adopted late (daemon): skip slots already in the past so the 14s rhythm holds
        n = max(0, math.ceil((last_off + T_GAP - first) / T_PERIOD))
        while True:
            # own schedule, never sooner than T_GAP after the last pulse ended
            start = max(first + n * T_PERIOD, last_off + T_GAP)
            if start >= end:
                break
            time.sleep(max(0, start - time.time()))
            n += 1
            ok_on = set_port(hub, num, True)
            time.sleep(T_PULSE)
            ok_off = set_port(hub, num, False)
            last_off = time.time()
            st["cycles"] += 1
            if not (ok_on and ok_off):
                st["errors"] += 1
                log("pulse %d FAILED (on=%s off=%s)" % (n, ok_on, ok_off))
            elif n % LOG_EVERY == 0:
                log("%d pulses" % n)
    except Stop:
        st["status"] = "stopped"
    except Exception as e:
        st["status"] = "FAILED: %r" % (e,)
        log(st["status"])
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        if last_off is not None:  # we switched it off: honour the 10s gap, then power back on
            time.sleep(max(0, last_off + T_GAP - time.time()))
            if set_port(hub, num, True):
                log("end -> port power back on")
            else:
                st["status"] += " (could not turn port back on!)"
        q.put(st)

def summary_line(r):
    if r["kind"] == "touch":
        (hub, num), _ = power_port(r["port"])
        return "  %-10s touch pulses=%3d errors=%d  %s  final power=%s" % (
            r["port"], r["cycles"], r["errors"], r["status"],
            {True: "on", False: "OFF", None: "?"}[port_is_on(hub, num)])
    return "  %-10s cycles=%3d drops=%2d recovered=%2d errors=%d  %s  final cfg=%s" % (
        r["port"], r["cycles"], r["drops"], r["recoveries"], r["errors"], r["status"], cfg(r["port"]))

def scan_sysfs():
    """{port: (kind, pid)} for every Apple iPod we handle that is on the bus right now."""
    found = {}
    for name in os.listdir(SYS):
        if ":" in name or name.startswith("usb") or read(name, "idVendor") != "05ac":
            continue
        pid = read(name, "idProduct")
        if pid is None:
            continue
        pid = int(pid, 16)
        if pid in NANO:
            found[name] = ("nano", pid)
        elif pid in TOUCH and power_port(name)[0]:
            found[name] = ("touch", pid)
    return found

def daemon():
    """Run forever; adopt each iPod once it has sat on its port for SETTLE_S."""
    ctx = mp.get_context("spawn")
    q = ctx.Queue()
    t0 = time.time()
    stopping = {"v": False}
    def on_signal(*_):
        stopping["v"] = True
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    active = {}   # port -> {"proc", "kind", "offset"}
    seen = {}     # port -> (pid, first seen)
    final = []    # results from workers that stopped on the same signal as us
    print("daemon: scan every %ds, adopt after %ds steady, Nano warm-up %ds, on %.1fs / off %.1fs, "
          "end cfg %d, reappear wait %ds" % (SCAN_S, SETTLE_S, WARM_S, ON_S, OFF_S, END, REAPPEAR), flush=True)
    def ts():
        return "T+%6.2fs " % (time.time() - t0)
    next_scan = 0
    while not stopping["v"]:
        # drain worker messages
        try:
            item = q.get(timeout=0.5)
        except Exception:
            item = None
        while item is not None:
            if isinstance(item, dict):
                print(ts() + " worker finished:" + summary_line(item), flush=True)
                if stopping["v"]:
                    final.append(item)  # finished on a signal that reached it directly (Ctrl-C)
                active.pop(item["port"], None)
                seen.pop(item["port"], None)
            else:
                print(item, flush=True)
            try:
                item = q.get_nowait()
            except Exception:
                item = None
        # workers that died without reporting
        for port, a in list(active.items()):
            if not a["proc"].is_alive() and a["proc"].exitcode is not None:
                a["proc"].join(0)
                print(ts() + " %-10s worker exited (code %s) without a summary; port freed" % (port, a["proc"].exitcode), flush=True)
                active.pop(port); seen.pop(port, None)
        if time.time() < next_scan:
            continue
        next_scan = time.time() + SCAN_S
        now = time.time()
        found = scan_sysfs()
        for port in list(seen):
            if port not in found or found[port][1] != seen[port][0]:
                seen.pop(port)
        new = []
        for port, (kind, pid) in sorted(found.items()):
            if port in active:
                continue
            if port not in seen:
                seen[port] = (pid, now)
                name = NANO.get(pid) or TOUCH.get(pid)
                print(ts() + " %-10s %s appeared; adopting in %ds if it stays" % (port, name, SETTLE_S), flush=True)
            elif now - seen[port][1] >= SETTLE_S:
                new.append((port, kind))
        for i, (port, kind) in enumerate(new):
            start_at = time.time() - t0 + 1.5 + i * STAGGER  # spawned workers take a moment to import
            if kind == "touch":
                used = {a["offset"] for a in active.values() if a["kind"] == "touch"}
                offset = random.choice([ms / 1000 for ms in range(int(T_PERIOD * 1000)) if ms / 1000 not in used])
                proc = ctx.Process(target=touch_worker, args=(port, t0, start_at, offset, q))
            else:
                offset = None
                proc = ctx.Process(target=worker, args=(port, t0, start_at, q, WARM_S))
            proc.start()
            active[port] = {"proc": proc, "kind": kind, "offset": offset}
            print(ts() + " %-10s adopted as %s (worker pid %d)" % (port, kind, proc.pid), flush=True)
    # ---- shutdown ----
    print(ts() + " stopping %d workers (Touch ports power back on after their 10s gap)" % len(active), flush=True)
    for a in active.values():
        if a["proc"].is_alive():
            a["proc"].terminate()  # SIGTERM -> Stop inside the worker
    results = final
    n_wait = len(final) + len(active)
    deadline = time.time() + 30
    while len(results) < n_wait and time.time() < deadline:
        try:
            item = q.get(timeout=1)
        except Exception:
            if not any(a["proc"].is_alive() for a in active.values()):
                break
            continue
        if isinstance(item, dict):
            results.append(item)
        else:
            print(item, flush=True)
    for a in active.values():
        a["proc"].join(5)
    print("\nSUMMARY (stopped)")
    for r in sorted(results, key=lambda r: r["port"]):
        print(summary_line(r), flush=True)

if __name__ == "__main__":
    if DAEMON and not LIST_ONLY:
        daemon()
        sys.exit(0)
    kinds = {}  # port -> "nano" | "touch"
    for d in usb.core.find(find_all=True, idVendor=0x05AC):
        p = port_of(d)
        if d.idProduct in NANO:
            kinds[p] = "nano"
            print("%-10s %-8s -> config 2/0 backlight pulse" % (p, NANO[d.idProduct]), flush=True)
        elif d.idProduct in TOUCH:
            ok, why = power_port(p)
            if ok:
                kinds[p] = "touch"
                print("%-10s %-8s -> port power pulse (hub %s port %d)" % (p, TOUCH[d.idProduct], ok[0], ok[1]), flush=True)
            else:
                print("%-10s %-8s -> SKIPPED: %s" % (p, TOUCH[d.idProduct], why), flush=True)
        else:
            print("%-10s 05ac:%04x -> SKIPPED: unknown Apple device" % (p, d.idProduct), flush=True)
    ports = sorted(kinds)
    nanos = [p for p in ports if kinds[p] == "nano"]
    touches = [p for p in ports if kinds[p] == "touch"]
    print("Nanos:", ", ".join("%s(cfg %s)" % (p, cfg(p)) for p in nanos), flush=True)
    print("Touches:", ", ".join(touches) or "none", flush=True)
    print("run: %s, on %.1fs / off %.1fs, end cfg %d, reappear wait %ds" % ("forever (daemon)" if DAEMON else "%ds" % DURATION, ON_S, OFF_S, END, REAPPEAR), flush=True)
    if LIST_ONLY:
        sys.exit(0)
    # "spawn", not fork: a forked child inherits libusb's state but not its hotplug
    # thread, so its device list never updates and re-enumerated Nanos are invisible.
    ctx = mp.get_context("spawn")
    t0 = time.time() + 1.5  # spawned workers take a moment to import
    q = ctx.Queue()
    # unique random offset (ms) inside the 14s period for each Touch port
    offsets = dict(zip(touches, (ms / 1000 for ms in random.sample(range(int(T_PERIOD * 1000)), len(touches)))))
    procs = [ctx.Process(target=touch_worker, args=(p, t0, i * STAGGER, offsets[p], q)) if kinds[p] == "touch"
             else ctx.Process(target=worker, args=(p, t0, i * STAGGER, q))
             for i, p in enumerate(ports)]
    for pr in procs:
        pr.start()
    results = []
    while len(results) < len(procs):
        item = q.get()
        if isinstance(item, dict):
            results.append(item)
        else:
            print(item, flush=True)
    for pr in procs:
        pr.join()
    print("\nSUMMARY")
    for r in sorted(results, key=lambda r: r["port"]):
        if r["kind"] == "touch":
            (hub, num), _ = power_port(r["port"])
            print("  %-10s touch pulses=%3d errors=%d  %s  final power=%s" % (
                r["port"], r["cycles"], r["errors"], r["status"],
                {True: "on", False: "OFF", None: "?"}[port_is_on(hub, num)]))
        else:
            print("  %-10s cycles=%3d drops=%2d recovered=%2d errors=%d  %s  final cfg=%s" % (
                r["port"], r["cycles"], r["drops"], r["recoveries"], r["errors"], r["status"], cfg(r["port"])))