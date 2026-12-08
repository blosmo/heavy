#!/usr/bin/python3
"""Test-only TCP relay 127.0.0.1:LPORT -> HOST:22, used to simulate a mini dropping mid-job.
touch FREEZE -> stop relaying but keep sockets open (silent blackhole, like Wi-Fi/Tailscale dying)
touch STOP   -> close every socket and exit (abrupt drop)."""
import socket, threading, sys, os, time, select
lport, host, d = int(sys.argv[1]), sys.argv[2], sys.argv[3]
FREEZE, STOP = os.path.join(d, "FREEZE"), os.path.join(d, "STOP")
socks = []
def relay(a, b):
    try:
        while not os.path.exists(STOP):
            if os.path.exists(FREEZE):
                time.sleep(0.2); continue
            r, _, _ = select.select([a], [], [], 0.2)
            if r:
                data = a.recv(65536)
                if not data:
                    break
                b.sendall(data)
    except Exception:
        pass
    for s in (a, b):
        try: s.close()
        except Exception: pass
srv = socket.socket(); srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind(("127.0.0.1", lport)); srv.listen(16); srv.settimeout(0.5)
while not os.path.exists(STOP):
    try:
        c, _ = srv.accept()
    except socket.timeout:
        continue
    if os.path.exists(FREEZE):
        socks.append(c); continue          # accept and blackhole new connections too
    u = socket.create_connection((host, 22), timeout=5)
    socks += [c, u]
    threading.Thread(target=relay, args=(c, u), daemon=True).start()
    threading.Thread(target=relay, args=(u, c), daemon=True).start()
for s in socks:
    try: s.close()
    except Exception: pass
