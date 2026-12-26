#!/usr/bin/env python3
"""Raspberry Pi Home Lab Control Center (power-ON-only). Port 3000, stdlib only.

Allowed actions (everything else is not implemented on purpose):
  * energize Antela smart plug ON                  (plug)
  * energize smart plug + chassis power ON         (host)
  * esxcli system maintenanceMode set -e false     (exit maintenance mode)
  * vim-cmd vmsvc/power.on <id>                    (VM power on)
There is NO power off / reset / shutdown / suspend code path anywhere.
"""
import base64, hmac, json, os, queue, re, subprocess, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
CFG = {}
for l in open(os.path.join(HERE, "config.env")):
    if "=" in l and not l.startswith("#"):
        k, v = l.rstrip("\n").split("=", 1); CFG[k] = v
IP, USER, PW = CFG["IRMC_IP"], CFG["IRMC_USER"], CFG["IRMC_PASS"]
E_IP, E_USER, E_PW = CFG["ESXI_IP"], CFG["ESXI_USER"], CFG["ESXI_PASS"]
LAB_POWER = os.path.expanduser("~/lab_power.py")
ASKPASS = os.path.join(HERE, "askpass.sh")
TASKLOG = os.path.join(HERE, "tasks.log")
METRICS_FILE = os.path.join(HERE, "metrics.jsonl")
METRICS_WINDOW = 12 * 3600
COOLDOWN = 60
last_on = 0

# ----------------------------------------------------------------- helpers
def run(cmd, env=None, timeout=15, inp=None):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env, input=inp)
        return r.returncode, (r.stdout + r.stderr).strip()
    except Exception as e:
        return 99, str(e)

def ipmi(*args):
    env = dict(os.environ, IPMI_PASSWORD=PW)  # keep password out of ps
    return run(["ipmitool", "-I", "lanplus", "-H", IP, "-U", USER, "-E", *args], env)

def esxi(script, timeout=30):
    """Run a /bin/sh script on the ESXi host over SSH (password via SSH_ASKPASS, never on cmdline)."""
    env = dict(os.environ, ESXI_PASS=E_PW, SSH_ASKPASS=ASKPASS, SSH_ASKPASS_REQUIRE="force",
               DISPLAY=os.environ.get("DISPLAY", "none:0"))
    cmd = ["ssh", "-o", "PreferredAuthentications=password,keyboard-interactive",
           "-o", "PubkeyAuthentication=no", "-o", "NumberOfPasswordPrompts=1",
           "-o", "ConnectTimeout=5", "-o", "StrictHostKeyChecking=yes", "-o", "LogLevel=ERROR",
           "%s@%s" % (E_USER, E_IP), "sh -s"]
    return run(cmd, env=env, timeout=timeout, inp=script + "\n")

def host_power():
    rc, out = ipmi("chassis", "power", "status")
    if rc != 0:
        return "unreachable"
    return "on" if "is on" in out else "off" if "is off" in out else "unknown"

def plug_status():
    rc, out = run(["python3", LAB_POWER, "big", "status"])
    return out.splitlines()[-1] if out else "n/a"

def plug_details():
    raw = plug_status()
    info = {"name": "ANTELA-BIG-UPS", "ip": "192.168.1.227", "state": "UNKNOWN", "voltage": "n/a", "power": "n/a", "raw": raw}
    m = re.search(r"State:\s*(ON|OFF)\s*\|\s*Voltage:\s*([0-9.]+V)\s*\|\s*Power:\s*([0-9.]+W)", raw)
    if m:
        info["state"], info["voltage"], info["power"] = m.group(1), m.group(2), m.group(3)
    return info

def fmt(ts):
    return time.strftime("%d/%m/%Y %H:%M:%S", time.localtime(ts)) if ts else ""

def sections(out):
    secs, cur = {}, None
    for line in out.splitlines():
        line = line.rstrip("\r")
        if line.startswith("##"):
            cur = line[2:].strip(); secs[cur] = []
        elif cur is not None:
            secs[cur].append(line)
    return secs

# ----------------------------------------------------------------- task engine
tasks, tasks_lock, tq, tid = [], threading.Lock(), queue.Queue(), [0]
cache, cache_lock = {}, threading.Lock()

def submit(name, target, initiator, fn):
    with tasks_lock:
        for t in tasks:
            if t["name"] == name and t["target"] == target and t["status"] in ("queued", "running"):
                return None  # identical task already pending
        tid[0] += 1
        t = {"id": tid[0], "name": name, "target": target, "initiator": initiator, "queued": time.time(),
             "started": None, "completed": None, "status": "queued", "detail": ""}
        tasks.append(t)
        del tasks[:-100]
    tq.put((t, fn))
    return t["id"]

def worker():
    while True:
        t, fn = tq.get()
        t["started"], t["status"] = time.time(), "running"
        try:
            ok, msg = fn()
        except Exception as e:
            ok, msg = False, "internal error: %s" % e
        t["detail"], t["completed"] = str(msg)[:400], time.time()
        t["status"] = "completed" if ok else "failed"
        with cache_lock:
            cache.clear()
        try:
            with open(TASKLOG, "a") as f:
                f.write(json.dumps(t) + "\n")
            os.chmod(TASKLOG, 0o600)
        except Exception:
            pass

def task_list():
    with tasks_lock:
        out = [dict(t, queued=fmt(t["queued"]), started=fmt(t["started"]), completed=fmt(t["completed"]))
               for t in reversed(tasks)]
    busy = sum(1 for t in out if t["status"] in ("queued", "running"))
    return {"tasks": out[:40], "busy": busy}

def cached(key, ttl, fn):
    with cache_lock:
        c = cache.get(key)
        if c and time.time() - c[0] < ttl:
            return c[1]
    val = fn()
    with cache_lock:
        cache[key] = (time.time(), val)
    return val

# ----------------------------------------------------------------- host (iRMC)
def sensors():
    rc, out = ipmi("sdr", "list")
    temps, power, fans = [], [], []
    if rc != 0 or not out:
        return {"temps": temps, "power": power, "fans": fans}
    seen = set()
    for l in out.splitlines():
        parts = [p.strip() for p in l.split("|")]
        if len(parts) < 3:
            continue
        name, val, st = parts[0], parts[1], parts[2]
        if val.startswith("0x") or val in ("Not Readable", "disabled") or "error ratio" in name or name == "SEL Level":
            continue
        if (name, val) in seen:
            continue
        seen.add((name, val))
        item = {"name": name, "val": val.replace("degrees C", "°C"), "st": st}
        if name.startswith("FAN") or "RPM" in val:
            fans.append(item)
        elif "Volts" in val or "Watts" in val or any(k in name for k in ("BATT", "STBY", "MAIN", "1.05V", "1.2V", "Power")):
            power.append(item)
        else:
            temps.append(item)
    return {"temps": temps, "power": power, "fans": fans}

def status():
    hp = host_power()
    pi = plug_details()
    d = {"power": hp, "plug": pi["raw"], "plug_info": pi, "time": time.strftime("%a %d %b %Y %H:%M:%S %Z"),
         "at": fmt(time.time()), "irmc_sensors": {"temps": [], "power": [], "fans": []}}
    if hp in ("on", "off", "unknown"):
        d["irmc_sensors"] = sensors()
    return d

def do_plug_power_on():
    pi = plug_details()
    if pi["state"] == "ON":
        return False, "Antela plug already ON - nothing done"
    rc, out = run(["python3", LAB_POWER, "big", "on"])
    time.sleep(2)
    after = plug_status()
    return rc == 0 and "State: ON" in after, (out + " | " + after).strip(" |")

def do_host_power_on():
    global last_on
    if time.time() - last_on < COOLDOWN:
        return False, "Cooldown active, wait %ds" % (COOLDOWN - (time.time() - last_on))
    if "State: ON" not in plug_status():
        run(["python3", LAB_POWER, "big", "on"])
        time.sleep(10)  # let UPS/iRMC boot
    hp = host_power()
    if hp == "on":
        return False, "Host already ON - nothing done"
    if hp != "off":
        return False, "iRMC state is '%s' (not ready yet?) - try again shortly" % hp
    rc, out = ipmi("chassis", "power", "on")
    last_on = time.time()
    return rc == 0, out

# ----------------------------------------------------------------- ESXi health
HEALTH_SCRIPT = r"""
echo '##HOST'; hostname; echo '##VER'; esxcli system version get
echo '##MM'; esxcli system maintenanceMode get
echo '##SUM'; vim-cmd hostsvc/hostsummary | grep -E 'memorySize|cpuMhz|numCpuCores|numCpuThreads|cpuModel|connectionState|inMaintenanceMode|overallCpuUsage|overallMemoryUsage|uptime|overallStatus'
echo '##FS'; esxcli storage filesystem list
echo '##DISK'; esxcli storage core device list | grep -E '^[a-z]|^   (Display Name|Model|Status|Is SSD|Size):'
echo '##NIC'; esxcli network nic list
echo '##NETSTATS'; esxcli network nic stats get -n vmnic0 | grep -E 'Bytes received|Bytes sent'
echo '##SDR'; esxcli hardware ipmi sdr list
echo '##END'
"""

def gv(text, key, last=False):
    m = re.findall(r'\b%s = (".*?"|[^,\s]+)' % key, text)
    return m[-1 if last else 0].strip('"') if m else None

def num(x, default=0.0):
    try: return float(x)
    except Exception: return default

def friendly_sensor(desc):
    return re.sub(r"^.*? \d+ (?=\S)", "", desc, count=1)

def health():
    rc, out = esxi(HEALTH_SCRIPT, timeout=40)
    if rc != 0 or "##END" not in out:
        msg = out.splitlines()[-1] if out else "no response"
        return {"reachable": False, "error": "SSH to ESXi failed: " + msg,
                "checks": [{"name": "ESXi SSH reachable", "level": "fail", "detail": msg}],
                "overall": "fail", "at": fmt(time.time())}
    s = sections(out)
    sm = "\n".join(s.get("SUM", []))
    ver = {k.strip(): v.strip() for k, v in (l.split(":", 1) for l in s.get("VER", []) if ":" in l)}
    mm = (s.get("MM") or ["?"])[0].strip()
    cores, mhz = num(gv(sm, "numCpuCores")), num(gv(sm, "cpuMhz"))
    cpu_used, cpu_total = num(gv(sm, "overallCpuUsage")), cores * mhz
    mem_total = num(gv(sm, "memorySize")) / 1048576
    mem_used = num(gv(sm, "overallMemoryUsage"))
    up = int(num(gv(sm, "uptime")))
    d = {"reachable": True, "hostname": (s.get("HOST") or ["?"])[0].strip(),
         "version": "%s %s (build %s)" % (ver.get("Product", "ESXi"), ver.get("Version", "?"), ver.get("Build", "?").replace("Releasebuild-", "")),
         "maintenance": mm, "connection": gv(sm, "connectionState"), "overall_status": gv(sm, "overallStatus", True),
         "uptime": "%dd %02dh %02dm" % (up // 86400, up % 86400 // 3600, up % 3600 // 60),
         "cpu_model": gv(sm, "cpuModel"), "cores": int(cores), "threads": int(num(gv(sm, "numCpuThreads"))),
         "cpu_used_mhz": cpu_used, "cpu_total_mhz": cpu_total,
         "cpu_pct": round(100 * cpu_used / cpu_total, 1) if cpu_total else 0,
         "mem_used_mb": mem_used, "mem_total_mb": round(mem_total),
         "mem_pct": round(100 * mem_used / mem_total, 1) if mem_total else 0,
         "at": fmt(time.time())}
    # datastores
    ds = []
    for l in s.get("FS", [])[2:]:
        p = l.split()
        if len(p) < 7: continue
        size, free = num(p[-2]), num(p[-1])
        ds.append({"name": " ".join(p[1:-5]), "type": p[-3], "mounted": p[-4], "size_gb": round(size / 1e9, 1),
                   "free_gb": round(free / 1e9, 1), "used_pct": round(100 * (size - free) / size, 1) if size else 0})
    d["datastores"] = ds
    # disks
    disks, cur = [], None
    for l in s.get("DISK", []):
        if l and not l.startswith(" "):
            cur = {"id": l.strip(), "name": "", "model": "", "status": "", "ssd": "", "size": ""}; disks.append(cur)
        elif cur and ":" in l:
            k, v = l.strip().split(":", 1); v = v.strip()
            if k == "Display Name": cur["name"] = re.sub(r"\s*\(.*\)$", "", v)
            elif k == "Model": cur["model"] = v
            elif k == "Status": cur["status"] = v
            elif k == "Is SSD": cur["ssd"] = v
            elif k == "Size": cur["size"] = v
    d["disks"] = disks
    # nics
    nics = []
    for l in s.get("NIC", [])[2:]:
        p = l.split(None, 9)
        if len(p) >= 9:
            nics.append({"name": p[0], "driver": p[2], "admin": p[3], "link": p[4], "speed": p[5], "mac": p[7],
                         "desc": p[9] if len(p) > 9 else ""})
    d["nics"] = nics
    # sensors
    sens = []
    for l in s.get("SDR", [])[2:]:
        p = re.split(r"\s{2,}", l.strip())
        if len(p) < 7: continue
        unit = p[4]
        if unit not in ("degrees C", "RPM", "Volts"): continue
        try: val = float(p[3])
        except ValueError: continue
        sens.append({"name": friendly_sensor(p[1]), "value": val, "unit": {"degrees C": "°C"}.get(unit, unit)})
    d["sensors"] = sens
    # verdict
    ck = []
    def add(name, level, detail): ck.append({"name": name, "level": level, "detail": detail})
    add("ESXi SSH / management reachable", "ok", "responded in time")
    add("Host connection state", "ok" if d["connection"] == "connected" else "fail", str(d["connection"]))
    add("Maintenance mode", "ok" if mm == "Disabled" else "warn",
        "Disabled - VMs can be powered on" if mm == "Disabled" else "ENABLED - VMs cannot be powered on")
    if d["overall_status"] in ("red", "yellow"):
        add("Overall system status", "fail" if d["overall_status"] == "red" else "warn", d["overall_status"])
    add("CPU usage", "ok" if d["cpu_pct"] < 85 else "warn", "%.1f%%" % d["cpu_pct"])
    add("Memory usage", "ok" if d["mem_pct"] < 90 else "warn", "%.1f%%" % d["mem_pct"])
    for x in ds:
        if x["type"] in ("VMFS-6", "VMFS-5"):
            lvl = "ok" if x["used_pct"] < 85 else "warn" if x["used_pct"] < 95 else "fail"
            add("Datastore " + x["name"], lvl, "%.1f%% used, %.0f GB free" % (x["used_pct"], x["free_gb"]))
    for x in disks:
        add("Disk " + (x["model"] or x["name"] or x["id"]), "ok" if x["status"] == "on" else "fail", "status: " + x["status"])
    for n in nics:
        if n["link"] == "Up": add("NIC " + n["name"], "ok", "link up %s Mbps" % n["speed"])
        else: add("NIC " + n["name"], "info" if any(x["link"] == "Up" for x in nics) else "fail",
                  "link %s (admin %s)%s" % (n["link"], n["admin"], " - no cable / unused" if any(x["link"] == "Up" for x in nics) else ""))
    temps = [x for x in sens if x["unit"] == "°C"]
    if temps:
        hot = max(temps, key=lambda x: x["value"])
        add("Hottest sensor", "ok" if hot["value"] < 85 else "warn" if hot["value"] < 95 else "fail",
            "%s %.0f °C" % (hot["name"], hot["value"]))
    fans = [x for x in sens if x["unit"] == "RPM"]
    stopped = [x["name"] for x in fans if x["value"] <= 0]
    if fans: add("Fans", "fail" if stopped else "ok", ("stopped: " + ", ".join(stopped)) if stopped else "%d fans spinning" % len(fans))
    d["checks"] = ck
    d["overall"] = "fail" if any(c["level"] == "fail" for c in ck) else "warn" if any(c["level"] == "warn" for c in ck) else "ok"
    ns = "\n".join(s.get("NETSTATS", []))
    rx_m, tx_m = re.search(r"Bytes received:\s*(\d+)", ns), re.search(r"Bytes sent:\s*(\d+)", ns)
    ds_map = {x["name"]: x["used_pct"] for x in ds if x["type"] in ("VMFS-6", "VMFS-5")}
    record_metric(d["cpu_pct"], round(mem_used / 1024, 2), round(mem_total / 1024, 2), ds_map,
                  int(rx_m.group(1)) if rx_m else None, int(tx_m.group(1)) if tx_m else None)
    return d

# ----------------------------------------------------------------- 12h ESXi metrics
metrics_lock = threading.Lock()
metrics_hist = []
last_net = {"ts": 0, "rx": None, "tx": None}

def load_metrics():
    if not os.path.exists(METRICS_FILE):
        return
    cutoff = time.time() - METRICS_WINDOW
    with metrics_lock:
        for l in open(METRICS_FILE):
            try:
                p = json.loads(l)
                if p.get("ts", 0) >= cutoff:
                    metrics_hist.append(p)
            except Exception:
                pass

def record_metric(cpu, mem_used, mem_total, ds_map, rx_bytes=None, tx_bytes=None):
    now = time.time()
    rx_kbps, tx_kbps = 0.0, 0.0
    with metrics_lock:
        if rx_bytes is not None and tx_bytes is not None:
            dt = now - last_net["ts"]
            if last_net["rx"] is not None and 2 <= dt <= 600:
                if rx_bytes >= last_net["rx"]:
                    rx_kbps = round((rx_bytes - last_net["rx"]) / dt / 1024, 2)
                if tx_bytes >= last_net["tx"]:
                    tx_kbps = round((tx_bytes - last_net["tx"]) / dt / 1024, 2)
            last_net.update({"ts": now, "rx": rx_bytes, "tx": tx_bytes})
        if metrics_hist and now - metrics_hist[-1]["ts"] < 20:
            return
        pt = {"ts": round(now, 1), "cpu": cpu, "mem_used": mem_used, "mem_total": mem_total,
              "rx_kbps": rx_kbps, "tx_kbps": tx_kbps, "ds": ds_map}
        metrics_hist.append(pt)
        cutoff = now - METRICS_WINDOW
        while metrics_hist and metrics_hist[0]["ts"] < cutoff:
            metrics_hist.pop(0)
        try:
            with open(METRICS_FILE, "w") as f:
                for x in metrics_hist:
                    f.write(json.dumps(x) + "\n")
        except Exception:
            pass

SAMPLE_SCRIPT = r"""
echo '##SUM'; vim-cmd hostsvc/hostsummary | grep -E 'memorySize|cpuMhz|numCpuCores|overallCpuUsage|overallMemoryUsage'
echo '##FS'; esxcli storage filesystem list | grep VMFS
echo '##NET'; esxcli network nic stats get -n vmnic0 | grep -E 'Bytes received|Bytes sent'
echo '##END'
"""

def sample_once():
    rc, out = esxi(SAMPLE_SCRIPT, timeout=20)
    if rc != 0 or "##END" not in out:
        return
    s = sections(out)
    sm = "\n".join(s.get("SUM", []))
    cores, mhz = num(gv(sm, "numCpuCores")), num(gv(sm, "cpuMhz"))
    cpu_used, cpu_total = num(gv(sm, "overallCpuUsage")), cores * mhz
    mem_total = num(gv(sm, "memorySize")) / 1073741824
    mem_used = num(gv(sm, "overallMemoryUsage")) / 1024
    ds_map = {}
    for l in s.get("FS", []):
        p = l.split()
        if len(p) >= 7:
            sz, fr = num(p[-2]), num(p[-1])
            ds_map[" ".join(p[1:-5])] = round(100 * (sz - fr) / sz, 1) if sz else 0
    ns = "\n".join(s.get("NET", []))
    rx_m, tx_m = re.search(r"Bytes received:\s*(\d+)", ns), re.search(r"Bytes sent:\s*(\d+)", ns)
    record_metric(round(100 * cpu_used / cpu_total, 1) if cpu_total else 0,
                  round(mem_used, 2), round(mem_total, 2), ds_map,
                  int(rx_m.group(1)) if rx_m else None, int(tx_m.group(1)) if tx_m else None)

def metrics_sampler():
    load_metrics()
    while True:
        try:
            sample_once()
        except Exception:
            pass
        time.sleep(60)

def get_metrics():
    now = time.time()
    cutoff = now - METRICS_WINDOW
    with metrics_lock:
        pts = [p for p in metrics_hist if p["ts"] >= cutoff]
    return {"window_hours": 12, "now": round(now, 1), "points": pts}

# ----------------------------------------------------------------- ESXi VMs
VM_SCRIPT = r"""
vim-cmd vmsvc/getallvms
echo '##STATES'
for i in $(vim-cmd vmsvc/getallvms | awk 'NR>1 && $1+0>0 {print $1}'); do echo "$i|$(vim-cmd vmsvc/power.getstate $i | tail -1)"; done
echo '##END'
"""
VM_RE = re.compile(r"^(\d+)\s+(.+?)\s+\[([^\]]*)\]\s*(\S.*?\.vmx)\s+(\S+)\s+(\S+)")

def vm_list():
    rc, out = esxi(VM_SCRIPT, timeout=40)
    if rc != 0 or "##END" not in out:
        return {"reachable": False, "error": "SSH to ESXi failed: " + (out.splitlines()[-1] if out else "no response"), "vms": []}
    head, _, rest = out.partition("##STATES")
    states = {}
    for l in rest.splitlines():
        if "|" in l and not l.startswith("##"):
            i, st = l.strip().split("|", 1); states[i] = st
    vms = []
    for l in head.splitlines():
        m = VM_RE.match(l)
        if not m: continue
        i, name, ds, vmx, guest, ver = m.groups()
        vms.append({"id": i, "name": name, "datastore": ds, "guest": guest, "version": ver,
                    "state": states.get(i, "Unknown"), "system": name.startswith("vCLS")})
    vms.sort(key=lambda v: v["name"].lower())
    return {"reachable": True, "vms": vms, "at": fmt(time.time())}

def do_exit_maintenance():
    rc, out = esxi("""
m=$(esxcli system maintenanceMode get)
if [ "$m" = "Disabled" ]; then echo "Already out of maintenance mode - nothing done"; exit 0; fi
esxcli system maintenanceMode set -e false
sleep 2
m=$(esxcli system maintenanceMode get); echo "Maintenance mode now: $m"
[ "$m" = "Disabled" ]
""")
    return rc == 0, " ".join(out.split())

def do_vm_power_on(vid, name):
    assert vid.isdigit()
    rc, out = esxi("""
if [ "$(esxcli system maintenanceMode get)" = "Enabled" ]; then echo "ESXi is in maintenance mode - exit maintenance mode first"; exit 3; fi
st=$(vim-cmd vmsvc/power.getstate %(i)s | tail -1)
if [ "$st" = "Powered on" ]; then echo "Already powered on - nothing done"; exit 4; fi
if [ "$st" != "Powered off" ] && [ "$st" != "Suspended" ]; then echo "Unexpected state: $st"; exit 5; fi
vim-cmd vmsvc/power.on %(i)s
n=0; while [ $n -lt 10 ]; do st=$(vim-cmd vmsvc/power.getstate %(i)s | tail -1); [ "$st" = "Powered on" ] && break; n=$((n+1)); sleep 1; done
echo "State: $st"
[ "$st" = "Powered on" ]
""" % {"i": vid}, timeout=90)
    return rc == 0, " ".join(out.split())

# ----------------------------------------------------------------- HTTP
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def authed(self):
        h = self.headers.get("Authorization", "")
        if h.startswith("Basic "):
            try:
                u, p = base64.b64decode(h[6:]).decode().split(":", 1)
                if hmac.compare_digest(u, CFG["WEB_USER"]) & hmac.compare_digest(p, CFG["WEB_PASS"]):
                    self.user = u
                    return True
            except Exception:
                pass
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="Raspberry Pi Home Lab Control Center"')
        self.end_headers()
        return False
    def send(self, code, body, ct="application/json"):
        if not isinstance(body, str): body = json.dumps(body)
        b = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ct); self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store"); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        if not self.authed(): return
        p = self.path.split("?")[0]
        if p == "/api/status": self.send(200, status())
        elif p == "/api/tasks": self.send(200, task_list())
        elif p == "/api/esxi/health": self.send(200, cached("health", 10, health))
        elif p == "/api/esxi/metrics": self.send(200, get_metrics())
        elif p == "/api/esxi/vms": self.send(200, cached("vms", 5, vm_list))
        elif p in ("/", "/index.html"): self.send(200, open(os.path.join(HERE, "index.html")).read(), "text/html; charset=utf-8")
        else: self.send(404, "not found", "text/plain")
    def body(self):
        try:
            n = min(int(self.headers.get("Content-Length", 0)), 4096)
            return json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return {}
    def do_POST(self):
        if not self.authed(): return
        c, u = self.headers.get("X-Confirm"), self.user
        if self.path == "/api/poweron" and c == "POWER-ON":
            t = submit("Power On Host (iRMC)", "PRIMERGY TX2550 M4", u, do_host_power_on)
            self.send(200, {"ok": t is not None, "msg": "Task queued" if t else "Already pending"})
        elif self.path == "/api/plug/poweron" and c == "PLUG-POWER-ON":
            t = submit("Power On Antela Plug", "ANTELA-BIG-UPS (192.168.1.227)", u, do_plug_power_on)
            self.send(200, {"ok": t is not None, "msg": "Task queued" if t else "Already pending"})
        elif self.path == "/api/esxi/exit-maintenance" and c == "EXIT-MAINTENANCE":
            t = submit("Exit Maintenance Mode", "ESXi " + E_IP, u, do_exit_maintenance)
            self.send(200, {"ok": t is not None, "msg": "Task queued" if t else "Already pending"})
        elif self.path == "/api/vm/poweron" and c == "VM-POWER-ON":
            ids = [str(i) for i in self.body().get("ids", []) if str(i).isdigit()][:20]
            cur = vm_list()
            if not cur["reachable"]:
                return self.send(200, {"ok": False, "msg": cur["error"], "results": []})
            byid = {v["id"]: v for v in cur["vms"]}
            res = []
            for i in ids:
                v = byid.get(i)
                if not v: res.append("%s: unknown VM id" % i); continue
                if v["state"] not in ("Powered off", "Suspended"): res.append("%s: skipped (%s)" % (v["name"], v["state"])); continue
                t = submit("Power On VM", v["name"], u, lambda i=i, n=v["name"]: do_vm_power_on(i, n))
                res.append("%s: %s" % (v["name"], "queued" if t else "already pending"))
            with cache_lock: cache.clear()
            self.send(200, {"ok": True, "msg": "; ".join(res) or "nothing selected", "results": res})
        else: self.send(403, "forbidden", "text/plain")

if __name__ == "__main__":
    threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=metrics_sampler, daemon=True).start()
    ThreadingHTTPServer((CFG.get("BIND", "0.0.0.0"), int(os.environ.get("LAB_PORT") or CFG.get("PORT", 3000))), H).serve_forever()
