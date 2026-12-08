#!/usr/bin/env python3
"""Stats.app-style multi-machine dashboard. Runs on the LINUX1, samples it locally, accepts pushes from Macs. Stdlib only."""
import json, os, socket, time, threading, glob
from ipaddress import IPv6Address
from pathlib import Path
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler


def load_config():
    here = Path(__file__).resolve().parent
    path = Path(os.environ.get("MACHINES_CONFIG", here / "site.json"))
    if "MACHINES_CONFIG" not in os.environ and not path.is_file():
        path = here / "site.example.json"
    return json.loads(path.read_text(encoding="utf-8"))


CONFIG = load_config()
LOCAL = CONFIG["local"]
ORDER = CONFIG["hosts"]

HIST = 120
SERIES = ("cpu", "usr", "sys", "ram", "rx", "tx", "rd", "wr")
def blank(): return {"hist": {m: [] for m in SERIES}, "now": {}, "seen": 0}
hosts = {k: blank() for k, _ in ORDER}
lock = threading.Lock()

def record(hid, now):
    h = hosts.setdefault(hid, blank())
    h["now"], h["seen"] = now, time.time()
    hh = h["hist"]
    hh["cpu"].append(now.get("cpu", 0)); hh["usr"].append(now.get("usr", 0)); hh["sys"].append(now.get("sys", 0))
    hh["ram"].append(100 * now["ram_used"] / now["ram_total"])
    for k in ("rx", "tx", "rd", "wr"): hh[k].append(now.get(k, 0))
    for k in hh: del hh[k][:-HIST]

# ---------- local (Linux) sampling ----------
PAGE = os.sysconf("SC_PAGE_SIZE"); CLK = os.sysconf("SC_CLK_TCK")

def cpu_times():
    out = []
    with open("/proc/stat") as f:
        for line in f:
            if not line.startswith("cpu"): break
            v = list(map(int, line.split()[1:]))
            out.append((sum(v[:8]), v[3] + v[4], v[0] + v[1], v[2] + v[5] + v[6]))  # total, idle, user, system
    return out

def meminfo():
    m = {}
    with open("/proc/meminfo") as f:
        for line in f:
            k, v = line.split(":"); m[k] = int(v.split()[0]) * 1024
    return m

def zram_used():
    t = 0
    for p in glob.glob("/sys/block/zram*/mm_stat"):
        try: t += int(open(p).read().split()[2])
        except Exception: pass
    return t

def pressure():
    try:
        for line in open("/proc/pressure/memory"):
            if line.startswith("some"):
                v = float(line.split()[1].split("=")[1])
                return v, (1 if v < 10 else 2 if v < 40 else 4)
    except Exception: pass
    return 0.0, 1

def net():
    rx = tx = 0
    with open("/proc/net/dev") as f:
        for line in f.readlines()[2:]:
            name, data = line.split(":", 1); name = name.strip()
            if name.startswith(("en", "wl", "eth")):
                d = data.split(); rx += int(d[0]); tx += int(d[8])
    return rx, tx

def disk():
    rd = wr = 0
    with open("/proc/diskstats") as f:
        for line in f:
            p = line.split()
            if p[2] == LOCAL["disk"]: rd += int(p[5]) * 512; wr += int(p[9]) * 512
    return rd, wr

def temp():
    for h in glob.glob("/sys/class/hwmon/hwmon*"):
        try:
            if open(h + "/name").read().strip() == LOCAL["temperature_sensor"]: return int(open(h + "/temp1_input").read()) / 1000
        except Exception: pass
    return None

def link():
    out = []
    for n, label in LOCAL["links"].items():
        try:
            if open(f"/sys/class/net/{n}/operstate").read().strip() in ("up", "unknown"):
                out.append(label)
        except Exception: pass
    return out

def procs():
    """pid -> (name, cpu_ticks, rss_bytes)"""
    out = {}
    for d in os.listdir("/proc"):
        if not d.isdigit(): continue
        try:
            s = open(f"/proc/{d}/stat").read()
            name = s[s.index("(") + 1:s.rindex(")")]
            f = s[s.rindex(")") + 2:].split()
            out[int(d)] = (name, int(f[11]) + int(f[12]), int(f[21]) * PAGE)
        except Exception: pass
    return out

def cg_io():
    """Disk I/O per leaf cgroup for the configured disk."""
    out = {}
    for root, dirs, files in os.walk("/sys/fs/cgroup"):
        # deepest cgroups that still have the io controller (user.slice children don't)
        if "io.stat" not in files or any(os.path.exists(f"{root}/{d}/io.stat") for d in dirs): continue
        try:
            for line in open(root + "/io.stat"):
                if line.startswith(LOCAL["disk_number"] + " "):
                    kv = dict(x.split("=") for x in line.split()[1:])
                    out[root] = (int(kv["rbytes"]), int(kv["wbytes"]))
        except Exception: pass
    return out

def cg_name(path):
    n = path.rsplit("/", 1)[-1].replace("\\x2d", "-")
    if n.startswith("docker-"): return "container " + n[7:19]
    if n == "user.slice": return "user sessions"
    for suf in (".service", ".scope", ".mount", ".slice"):
        if n.endswith(suf): return n[:-len(suf)]
    return n

conn = []
def conn_loop():
    while True:
        t0 = time.time(); ok, ms = 0, None
        try:
            socket.create_connection(tuple(CONFIG["probe"]), timeout=1).close(); ok, ms = 1, round((time.time() - t0) * 1000)
        except Exception: pass
        conn.append([int(t0), ok, ms]); del conn[:-60]
        time.sleep(max(0.5, 5 - (time.time() - t0)))

def sampler():
    pc, pn, pd, pt = cpu_times(), net(), disk(), time.time()
    pp, ppt, pio = procs(), time.time(), cg_io(); top = {"cpu": [], "mem": [], "disk": []}
    tick = 0
    while True:
        time.sleep(1); tick += 1
        c, n, d, t = cpu_times(), net(), disk(), time.time()
        dt = t - pt
        def frac(i, j):
            tot = c[i][0] - pc[i][0]; return 0 if tot <= 0 else 100 * (c[i][j] - pc[i][j]) / tot
        cores = [round(100 - frac(i, 1), 1) for i in range(1, len(c))]
        if tick % 2 == 0:
            cp, cpt = procs(), time.time(); pdt = cpt - ppt; rows = []
            for pid, (nm, tk, rss) in cp.items():
                o = pp.get(pid)
                rows.append((pid, nm, 100 * (tk - o[1]) / CLK / pdt if o and o[0] == nm else 0.0, rss))
            cio = cg_io(); drows = []
            for path, (r, w) in cio.items():
                o = pio.get(path)
                if o:
                    dr, dw = max(0, r - o[0]) / pdt, max(0, w - o[1]) / pdt
                    if dr + dw > 0: drows.append(["", cg_name(path), round(dr), round(dw)])
            pio = cio
            top = {
                "cpu": [[p, nm, round(cu, 1)] for p, nm, cu, _ in sorted(rows, key=lambda r: -r[2])[:15]],
                "mem": [[p, nm, rss] for p, nm, _, rss in sorted(rows, key=lambda r: -r[3])[:15]],
                "disk": sorted(drows, key=lambda r: -(r[2] + r[3]))[:15],
            }
            pp, ppt = cp, cpt
        m = meminfo(); total = m["MemTotal"]; used = total - m["MemAvailable"]
        z = zram_used()
        app = m.get("AnonPages", 0) + m.get("Shmem", 0)
        kern = m.get("SUnreclaim", 0) + m.get("KernelStack", 0) + m.get("PageTables", 0)
        cache = max(0, m.get("Cached", 0) + m.get("Buffers", 0) + m.get("SReclaimable", 0) - m.get("Shmem", 0))
        pv, plev = pressure()
        st = os.statvfs("/")
        now = {
            "host": socket.gethostname(), "model": LOCAL["model"], "os": "Linux",
            "cpu": round(100 - frac(0, 1), 1), "usr": round(frac(0, 2), 1), "sys": round(frac(0, 3), 1),
            "cores": cores, "core_types": "P" * len(cores), "core_note": LOCAL["core_note"], "temp": temp(), "load": os.getloadavg(),
            "ram_used": used, "ram_total": total,
            "mem_parts": [["App", app], ["Kernel", kern], ["Compressed", z], ["Cache", cache], ["Free", m["MemFree"]]],
            "pressure": plev, "pressure_note": f"PSI {pv:.1f}%",
            "swap_used": m.get("SwapTotal", 0) - m.get("SwapFree", 0), "swap_total": m.get("SwapTotal", 0),
            "ssd_used": (st.f_blocks - st.f_bfree) * st.f_frsize, "ssd_total": st.f_blocks * st.f_frsize,
            "rx": (n[0] - pn[0]) / dt, "tx": (n[1] - pn[1]) / dt, "rd": (d[0] - pd[0]) / dt, "wr": (d[1] - pd[1]) / dt,
            "uptime": float(open("/proc/uptime").read().split()[0]), "links": link(),
            "top": top, "disk_scope": "cgroup", "conn": list(conn),
        }
        with lock: record(LOCAL["id"], now)
        pc, pn, pd, pt = c, n, d, t

PAGE_PATH = Path(__file__).resolve().with_name("index.html")

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_POST(self):
        try:
            msg = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0)) or 0))
            if msg.get("id") in hosts and msg["id"] != LOCAL["id"]:
                with lock: record(msg["id"], msg["now"])
            self.send_response(204); self.end_headers()
        except Exception:
            self.send_response(400); self.end_headers()
    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/favicon.png", "/favicon.svg"):
            body = (PAGE_PATH.parent.parent / path[1:]).read_bytes()
            ctype = "image/png" if path.endswith(".png") else "image/svg+xml"
        elif path.startswith("/api"):
            t = time.time()
            with lock:
                body = json.dumps({"hosts": [{"id": k, "name": n, "online": t - hosts[k]["seen"] < 6,
                                              "now": hosts[k]["now"], "hist": hosts[k]["hist"]} for k, n in ORDER]}).encode()
            ctype = "application/json"
        else:
            body, ctype = PAGE_PATH.read_bytes(), "text/html; charset=utf-8"
        self.send_response(200); self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store"); self.send_header("Content-Length", str(len(body)))
        self.end_headers(); self.wfile.write(body)

class LinkLocalHTTPServer(ThreadingHTTPServer):
    address_family = socket.AF_INET6


def main():
    port = int(os.environ.get("PORT", CONFIG["port"]))
    server = ThreadingHTTPServer((CONFIG["bind"], port), H)
    if CONFIG["link_local"]:
        link = CONFIG["link_local"]
        if not IPv6Address(link["address"]).is_link_local:
            raise ValueError("Machines IPv6 listener requires a link-local address")
        address = (link["address"], port, 0, socket.if_nametoindex(link["interface"]))
        v6 = LinkLocalHTTPServer(address, H)
        threading.Thread(target=v6.serve_forever, daemon=True).start()
    threading.Thread(target=sampler, daemon=True).start()
    threading.Thread(target=conn_loop, daemon=True).start()
    with server:
        server.serve_forever()


if __name__ == "__main__":
    main()
