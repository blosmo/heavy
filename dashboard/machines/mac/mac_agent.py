#!/usr/bin/env python3
"""Pushes this Mac's CPU/memory/SSD/network stats to the Machines dashboard every second. Stdlib only."""
import ctypes, json, os, re, subprocess, time

from transport import parse_args, post

args = parse_args()

lib = ctypes.CDLL("/usr/lib/libSystem.dylib")
lib.mach_host_self.restype = ctypes.c_uint
lib.host_processor_info.argtypes = [ctypes.c_uint, ctypes.c_int, ctypes.POINTER(ctypes.c_uint),
                                    ctypes.POINTER(ctypes.POINTER(ctypes.c_uint)), ctypes.POINTER(ctypes.c_uint)]
lib.vm_deallocate.argtypes = [ctypes.c_uint, ctypes.c_size_t, ctypes.c_size_t]
lib.proc_pid_rusage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
HOST = lib.mach_host_self()
TASK = ctypes.c_uint.in_dll(lib, "mach_task_self_").value
RUSAGE = (ctypes.c_uint64 * 24)()  # rusage_info_v2: 16-byte uuid, then u64 fields; diskio read/write at [18],[19]

def run(*a):
    return subprocess.run(list(a), capture_output=True, text=True, encoding="utf-8", errors="replace").stdout

def sysctl(*names):
    return run("/usr/sbin/sysctl", "-n", *names).strip().splitlines()

MODEL = sysctl("machdep.cpu.brand_string")[0]
MEM_TOTAL = int(sysctl("hw.memsize")[0])
try:
    P_CORES, E_CORES = (int(x) for x in sysctl("hw.perflevel0.logicalcpu", "hw.perflevel1.logicalcpu"))
except Exception:
    P_CORES, E_CORES = int(sysctl("hw.ncpu")[0]), 0
CORE_TYPES = "E" * E_CORES + "P" * P_CORES  # Apple Silicon: cpu ids 0..E-1 are efficiency cores (verified via IODeviceTree)
BOOT = int(re.search(r"sec = (\d+)", sysctl("kern.boottime")[0]).group(1))

def core_ticks():
    n = ctypes.c_uint(); info = ctypes.POINTER(ctypes.c_uint)(); cnt = ctypes.c_uint()
    lib.host_processor_info(HOST, 2, ctypes.byref(n), ctypes.byref(info), ctypes.byref(cnt))
    # per cpu: user, system, idle, nice
    out = [(info[i*4] + info[i*4+3], info[i*4+1], info[i*4+2]) for i in range(n.value)]
    lib.vm_deallocate(TASK, ctypes.cast(info, ctypes.c_void_p).value, cnt.value * 4)
    return out

def mem():
    txt = run("/usr/bin/vm_stat")
    ps = int(re.search(r"page size of (\d+)", txt).group(1))
    v = {k.strip(): int(x) for k, x in re.findall(r"^([^:\n]+):\s+(\d+)\.?$", txt, re.M)}
    app = max(0, v.get("Anonymous pages", 0) - v.get("Pages purgeable", 0)) * ps
    wired = v.get("Pages wired down", 0) * ps
    comp = v.get("Pages occupied by compressor", 0) * ps
    lvl, sw = sysctl("kern.memorystatus_vm_pressure_level", "vm.swapusage")
    su = re.search(r"used = ([\d.]+)M", sw); stt = re.search(r"total = ([\d.]+)M", sw)
    used = app + wired + comp
    return {"ram_used": used, "ram_total": MEM_TOTAL,
            "mem_parts": [["App", app], ["Wired", wired], ["Compressed", comp], ["Free", max(0, MEM_TOTAL - used)]],
            "pressure": int(lvl), "swap_used": float(su.group(1)) * 1048576 if su else 0,
            "swap_total": float(stt.group(1)) * 1048576 if stt else 0}

def net():
    rx = tx = 0
    for line in run("/usr/sbin/netstat", "-ibn").splitlines()[1:]:
        p = line.split()
        if len(p) >= 11 and p[0].startswith("en") and p[2].startswith("<Link"):
            rx += int(p[6]); tx += int(p[9])
    return rx, tx

def disk():
    txt = run("/usr/sbin/ioreg", "-c", "IOBlockStorageDriver", "-r", "-w0", "-k", "Statistics")
    return (sum(map(int, re.findall(r'"Bytes \(Read\)"=(\d+)', txt))),
            sum(map(int, re.findall(r'"Bytes \(Write\)"=(\d+)', txt))))

PORTS = {}
for blk in run("/usr/sbin/networksetup", "-listallhardwareports").split("\n\n"):
    m = re.search(r"Hardware Port: (.+)\nDevice: (\S+)", blk)
    if m: PORTS[m.group(2)] = m.group(1)

def links():
    m = re.search(r"interface: (\S+)", run("/sbin/route", "-n", "get", "default"))
    if not m: return []
    name = PORTS.get(m.group(1), m.group(1))
    return ["Wi-Fi" if "Wi-Fi" in name else "Ethernet" if "Ethernet" in name or "Thunderbolt" in name else name]

def pname(comm):
    return os.path.basename(comm) or comm

def diskio(pid):
    return (RUSAGE[18], RUSAGE[19]) if lib.proc_pid_rusage(pid, 2, RUSAGE) == 0 else None

def procs(prev_io, dt):
    rows = []
    for line in run("/bin/ps", "-Ao", "pid=,pcpu=,rss=,comm=").splitlines():
        p = line.split(None, 3)
        if len(p) == 4: rows.append((int(p[0]), float(p[1]), int(p[2]) * 1024, pname(p[3])))
    io, drows = {}, []
    for pid, _, _, nm in rows:
        v = diskio(pid)
        if v is None: continue
        io[pid] = v; o = prev_io.get(pid)
        if o and dt > 0:
            r, w = max(0, v[0] - o[0]) / dt, max(0, v[1] - o[1]) / dt
            if r + w > 0: drows.append([pid, nm, round(r), round(w)])
    return {"cpu": [[p, nm, c] for p, c, _, nm in sorted(rows, key=lambda r: -r[1])[:15]],
            "mem": [[p, nm, m] for p, _, m, nm in sorted(rows, key=lambda r: -r[2])[:15]],
            "disk": sorted(drows, key=lambda r: -(r[2] + r[3]))[:15]}, io

conn, probe = [], None
def check_conn(url):
    """Start a non-blocking internet reachability probe every 5 seconds."""
    global probe
    if probe:
        p, t0 = probe
        if p.poll() is None and time.time() - t0 < 3: return
        if p.poll() is None: p.kill(); p.wait()
        out = (p.stdout.read() or b"").decode().split()
        ok = len(out) == 2 and out[0] != "000"
        conn.append([int(t0), int(ok), round(float(out[1]) * 1000) if ok else None]); del conn[:-60]
        probe = None
    if not conn or time.time() - conn[-1][0] >= 5:
        probe = (subprocess.Popen(["/usr/bin/curl", "-s", "-o", "/dev/null", "-w", "%{http_code} %{time_connect}",
                                   "--connect-timeout", "1", "--max-time", "2", url],
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL), time.time())

pc, pn, pd, pt = core_ticks(), net(), disk(), time.time()
top, io, iot = {"cpu": [], "mem": [], "disk": []}, {}, time.time()
top, io = procs({}, 0)
tick, lk = 0, links()
while True:
    time.sleep(1)
    c, n, d, t = core_ticks(), net(), disk(), time.time()
    dt = t - pt
    cores = []
    for (u1, s1, i1), (u0, s0, i0) in zip(c, pc):
        b, tot = (u1 - u0) + (s1 - s0), (u1 - u0) + (s1 - s0) + (i1 - i0)
        cores.append(round(100 * b / tot, 1) if tot > 0 else 0.0)
    du = sum(a[0] - b[0] for a, b in zip(c, pc)); ds = sum(a[1] - b[1] for a, b in zip(c, pc))
    di = sum(a[2] - b[2] for a, b in zip(c, pc)); tot = max(1, du + ds + di)
    tick += 1
    if tick % 3 == 0:
        t2 = time.time(); top, io = procs(io, t2 - iot); iot = t2
    if tick % 10 == 0: lk = links()
    if not args.test:
        check_conn(args.probe_url)
    st = os.statvfs("/System/Volumes/Data")
    now = {"host": os.uname().nodename, "model": MODEL, "os": "macOS",
           "cpu": round(100 * (du + ds) / tot, 1), "usr": round(100 * du / tot, 1), "sys": round(100 * ds / tot, 1),
           "cores": cores, "core_types": CORE_TYPES, "core_note": f"{E_CORES}E + {P_CORES}P",
           "temp": None, "load": list(os.getloadavg()),
           "ssd_used": (st.f_blocks - st.f_bavail) * st.f_frsize, "ssd_total": st.f_blocks * st.f_frsize,
           "rx": max(0, (n[0] - pn[0]) / dt), "tx": max(0, (n[1] - pn[1]) / dt),
           "rd": max(0, (d[0] - pd[0]) / dt), "wr": max(0, (d[1] - pd[1]) / dt),
           "uptime": time.time() - BOOT, "links": lk, "top": top, "disk_scope": "user", "conn": list(conn)}
    now.update(mem())
    payload = {"id": args.host_id or "--test", "now": now}
    if args.test:
        print(json.dumps(payload)[:1500])
        print("loop", round(time.time() - pt, 3))
        break
    post(payload, args.targets)
    pc, pn, pd, pt = c, n, d, t
