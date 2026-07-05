#!/usr/bin/env python3
"""Monitor KNX web + panel de estado de Raspberry Pi.

Un unico proceso sirve una web (por defecto en :8080) con:
  - Panel de estado: Raspberry, Red local, Internet, Raspberry Connect, KNX
    (opcionalmente tambien en LEDs GPIO, ver status_leds.py).
  - Monitor de telegramas KNX en vivo (modo "monitor") con filtro y traduccion
    de direcciones de grupo (subiendo el .knxproj).
  - Datos del sistema (temp, CPU, RAM, disco, uptime, IPs, IP externa).
  - Escaneo de red (arp-scan) y botones de utilidad (forzar deteccion, guardar
    telegramas CSV, reiniciar).

La fuente de telegramas es un BACKEND intercambiable:
  - "kberry": kBerry BAOS 838 por serie (kdriveExpress, propietario, no incluido).
  - "ip":     interfaz KNX IP por KNXnet/IP tunneling (Python puro, portable).

Config: config.json junto al script (o ruta en argv[1] / env KNXMON_CONFIG).
"""
import subprocess, threading, queue, time, re, json, struct, sys, os, io, csv, zipfile, shutil, copy
import urllib.request
import xml.etree.ElementTree as ET
from urllib.parse import urlparse, parse_qs
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import status_leds as sl  # noqa: E402

# ---------------- config ----------------
def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f: return json.load(f)
    except Exception: return default

CONFIG_PATH = (sys.argv[1] if len(sys.argv) > 1 else
               os.environ.get("KNXMON_CONFIG", os.path.join(HERE, "config.json")))
CONFIG = load_json(CONFIG_PATH, {})
INTERFACE_CFG = CONFIG.get("interface", {})
HTTP_PORT = int(CONFIG.get("http_port", 8080))
DATA_DIR = CONFIG.get("data_dir") or (os.path.dirname(CONFIG_PATH) if os.path.dirname(CONFIG_PATH) else HERE)
GA_PATH = os.path.join(DATA_DIR, "knx_ga.json")
PROJ_PATH = os.path.join(DATA_DIR, "knx_proyecto.knxproj")
CSV_MAX = int(CONFIG.get("csv_max", 5000))
LEDS_ENABLED = bool(CONFIG.get("status", {}).get("leds", True))

def log(m): print(m, flush=True)

# ---------------- estado global ----------------
mode = "leds"                 # "leds" | "monitor"
mode_lock = threading.Lock()
last_tele = 0.0
bus_ok = False
status = {"raspberry": True, "local_network": False, "internet": False,
          "dns": False, "raspberry_connect": False, "knx": False,
          "mode": mode, "telegrams": 0}
status_lock = threading.Lock()

clients = set(); clock = threading.Lock(); recent = []
csv_log = []
GA_MAP = {}

def set_bus(ok):
    global bus_ok
    bus_ok = bool(ok)

def load_ga_map():
    global GA_MAP
    try:
        with open(GA_PATH, encoding="utf-8") as f:
            GA_MAP = {str(k): str(v) for k, v in json.load(f).items()}
    except Exception:
        GA_MAP = {}
    return len(GA_MAP)

# ---------------- decodificacion de telegramas (cEMI) ----------------
def ia(a): return "%d.%d.%d" % ((a >> 12) & 0xf, (a >> 8) & 0xf, a & 0xff)
def ga(a): return "%d/%d/%d" % ((a >> 11) & 0x1f, (a >> 8) & 0x7, a & 0xff)

def dpt9(b):
    v = (b[0] << 8) | b[1]; e = (v >> 11) & 0xf; m = v & 0x7ff
    if v & 0x8000: m -= 2048
    return round((1 << e) * m * 0.01, 2)

def decval(data, short):
    if short: return str(data[0])
    n = len(data)
    try:
        if n == 2: return "%.2f (~DPT9)" % dpt9(data)
        if n == 4: return "%.3f (~DPT14)" % struct.unpack(">f", bytes(data))[0]
        if n == 1: return str(data[0])
    except Exception: pass
    return ""

def parse(b):
    # b = cEMI (L_Data.ind 0x29). Soporta additional info (b[1]=len) -> offset.
    if len(b) < 2 or b[0] != 0x29: return None
    off = 2 + b[1]
    if len(b) < off + 9: return None
    ctrl2 = b[off + 1]; src = (b[off + 2] << 8) | b[off + 3]; dst = (b[off + 4] << 8) | b[off + 5]
    grp = bool(ctrl2 & 0x80); npdu = b[off + 6]
    apci = ((b[off + 7] & 0x03) << 8) | b[off + 8]
    t = {0x000: "Read", 0x040: "Resp", 0x080: "Write"}.get(apci & 0x3c0, "0x%03x" % apci)
    if npdu <= 1: data = [b[off + 8] & 0x3f]; short = True
    else: data = list(b[off + 9:off + 9 + npdu - 1]); short = False
    dst_s = ga(dst) if grp else ia(dst)
    return {"t": time.strftime("%H:%M:%S"), "src": ia(src), "dst": dst_s,
            "name": GA_MAP.get(dst_s, "") if grp else "", "type": t,
            "hex": "".join("%02X" % x for x in data), "val": decval(data, short)}

def push(rec):
    recent.append(rec); del recent[:-200]
    csv_log.append(rec); del csv_log[:-CSV_MAX]
    d = json.dumps(rec)
    with clock:
        for q in list(clients):
            try: q.put_nowait(d)
            except Exception: pass

def on_cemi(raw):
    global last_tele
    r = parse(raw)
    if not r: return
    last_tele = time.time()
    with mode_lock: showing = (mode == "monitor")
    if showing: push(r)

# ---------------- CSV / proyecto / reboot ----------------
def build_csv():
    buf = io.StringIO(); w = csv.writer(buf, delimiter=";")
    w.writerow(["Hora", "Origen", "GA", "Nombre", "Tipo", "Valor", "Hex"])
    for r in csv_log:
        w.writerow([r["t"], r["src"], r["dst"], r.get("name", ""), r["type"], r["val"], r["hex"]])
    return buf.getvalue().encode("utf-8-sig")

def parse_knxproj(path, password=None):
    pw = password.encode() if password else None
    m = {}
    try:
        with zipfile.ZipFile(path) as z:
            names = [n for n in z.namelist() if n.endswith(".xml") and "/P-" in n and "/0.xml" in n]
            if not names:
                names = [n for n in z.namelist() if n.endswith(".xml")]
            for n in names:
                try: data = z.read(n, pwd=pw)
                except Exception: continue
                try: root = ET.fromstring(data)
                except Exception: continue
                for el in root.iter():
                    if not el.tag.endswith("GroupAddress"): continue
                    name = el.get("Name"); addr = el.get("Address")
                    if name is None or addr is None: continue
                    try: a = int(addr)
                    except ValueError: continue
                    m["%d/%d/%d" % ((a >> 11) & 0x1f, (a >> 8) & 0x7, a & 0xff)] = name
    except RuntimeError as e:
        return 0, "protegido: se requiere contrasena (%s)" % e
    except zipfile.BadZipFile:
        return 0, "el fichero no es un .knxproj valido (zip)"
    except Exception as e:
        return 0, "error: %s" % e
    if not m:
        return 0, "no se encontraron direcciones de grupo (proyecto cifrado?)"
    with open(GA_PATH, "w", encoding="utf-8") as f:
        json.dump(m, f, ensure_ascii=False)
    load_ga_map()
    return len(m), "OK"

def do_reboot():
    time.sleep(1)
    try: subprocess.Popen(["/usr/bin/systemctl", "reboot"])
    except Exception as e: log("reboot: %s" % e)

# ---------------- info del sistema ----------------
ext_ip = "?"

def ext_ip_loop():
    global ext_ip
    urls = ["https://api.ipify.org", "https://ifconfig.me/ip", "https://icanhazip.com"]
    while True:
        for u in urls:
            try:
                with urllib.request.urlopen(u, timeout=5) as r:
                    ip = r.read().decode().strip()
                    if ip: ext_ip = ip; break
            except Exception: continue
        time.sleep(300)

def _read(p, d=""):
    try:
        with open(p) as f: return f.read().strip()
    except Exception: return d

def local_ips():
    out = []
    try:
        r = subprocess.run(["ip", "-o", "-4", "addr", "show", "scope", "global"],
                           capture_output=True, text=True, timeout=4).stdout
        for line in r.splitlines():
            parts = line.split()
            if len(parts) >= 4: out.append({"if": parts[1], "ip": parts[3].split("/")[0]})
    except Exception: pass
    return out

def sysinfo():
    t = _read("/sys/class/thermal/thermal_zone0/temp")
    temp = round(int(t) / 1000, 1) if t.isdigit() else None
    f = _read("/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq")
    fmax = _read("/sys/devices/system/cpu/cpu0/cpufreq/scaling_max_freq")
    la = _read("/proc/loadavg").split()
    mem = {}
    for line in _read("/proc/meminfo").splitlines():
        k, _, v = line.partition(":"); vs = v.strip().split()
        if vs and vs[0].isdigit(): mem[k] = int(vs[0])
    mtot = mem.get("MemTotal", 0); mav = mem.get("MemAvailable", 0)
    try:
        st = os.statvfs("/"); dtot = st.f_blocks * st.f_frsize; dfree = st.f_bavail * st.f_frsize
    except Exception:
        dtot = dfree = 0
    up = _read("/proc/uptime").split()
    return {
        "model": _read("/sys/firmware/devicetree/base/model").replace("\x00", "").strip() or "PC",
        "host": _read("/proc/sys/kernel/hostname"),
        "temp": temp,
        "freq": int(int(f) / 1000) if f.isdigit() else None,
        "freq_max": int(int(fmax) / 1000) if fmax.isdigit() else None,
        "load1": la[0] if la else None, "ncpu": os.cpu_count(),
        "mem_total_mb": round(mtot / 1024), "mem_used_mb": round((mtot - mav) / 1024),
        "mem_pct": round((mtot - mav) / mtot * 100) if mtot else None,
        "disk_total_gb": round(dtot / 1e9, 1), "disk_free_gb": round(dfree / 1e9, 1),
        "disk_pct": round((dtot - dfree) / dtot * 100) if dtot else None,
        "uptime": int(float(up[0])) if up else 0, "ips": local_ips(), "ext_ip": ext_ip,
    }

def run_arp_scan():
    exe = shutil.which("arp-scan") or "/usr/sbin/arp-scan"
    cmd = [exe, "--localnet", "--ouifile=/usr/share/arp-scan/ieee-oui.txt"]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=40).stdout
    except Exception as e:
        return {"rows": [], "error": str(e)}
    rows = []; rx = re.compile(r'^(\d+\.\d+\.\d+\.\d+)\s+([0-9a-fA-F:]{17})\s*(.*)$')
    for line in out.splitlines():
        m = rx.match(line)
        if m: rows.append({"ip": m.group(1), "mac": m.group(2), "vendor": m.group(3).strip()})
    rows.sort(key=lambda r: tuple(int(x) for x in r["ip"].split(".")))
    return {"rows": rows, "error": ""}

# ---------------- supervisor: sondas + LEDs ----------------
def supervisor():
    global status
    sl_cfg = copy.deepcopy(sl.DEFAULT_CONFIG)
    sl.deep_update(sl_cfg, CONFIG.get("status", {}))
    leds = sl.create_leds(sl_cfg, dry_run=not LEDS_ENABLED)
    timeout = float(sl_cfg["internet_timeout_seconds"])
    check_interval = float(sl_cfg["check_interval_seconds"])
    blink_interval = float(sl_cfg["blink_interval_seconds"])
    next_check = 0.0; next_blink = 0.0; blink = False
    st = sl.Status()
    try:
        while True:
            now = time.monotonic()
            if now >= next_check:
                local_probe = str(sl_cfg.get("local_probe_host") or sl.read_default_gateway())
                ln = sl.ping_ok(local_probe, timeout) if local_probe else False
                inet = sl.tcp_ok(str(sl_cfg["internet_probe_host"]), int(sl_cfg["internet_probe_port"]), timeout)
                dns = sl.dns_ok(str(sl_cfg.get("dns_probe_name", "")), timeout) if inet else False
                conn = sl.raspberry_connect_ok(sl_cfg)
                with mode_lock: m = mode
                st = sl.Status(raspberry=True, local_network=ln, internet=inet,
                               dns=dns, raspberry_connect=conn, knx=bus_ok)
                with status_lock:
                    status.update({"raspberry": True, "local_network": ln, "internet": inet,
                                   "dns": dns, "raspberry_connect": conn, "knx": bus_ok,
                                   "mode": m, "telegrams": len(recent)})
                next_check = now + check_interval
            if now >= next_blink:
                blink = not blink; next_blink = now + blink_interval
            led_st = sl.Status(raspberry=st.raspberry, local_network=st.local_network,
                               internet=st.internet, dns=st.dns,
                               raspberry_connect=st.raspberry_connect, knx=bus_ok)
            sl.apply_leds(leds, led_st, blink)
            time.sleep(0.1)
    finally:
        sl.close_leds(leds)

def set_mode(new):
    global mode
    if new not in ("leds", "monitor"): return
    with mode_lock:
        mode = new

# ---------------- web ----------------
PAGE = r"""<!doctype html><html><head><meta charset=utf-8><title>Monitor KNX</title>
<meta name=viewport content="width=device-width,initial-scale=1">
<style>
body{font-family:sans-serif;margin:0;background:#111;color:#eee}
h2{padding:10px 12px;margin:0;background:#222;font-size:17px}
h2 small{color:#8ab4f8;font-weight:normal;font-size:13px}
#panel{display:flex;flex-wrap:wrap;gap:8px;padding:12px;background:#181818;align-items:center}
.chip{display:flex;align-items:center;gap:7px;background:#222;border-radius:20px;padding:7px 14px;font-size:14px}
.dot{width:12px;height:12px;border-radius:50%;background:#666}
.ok{background:#2ecc40;box-shadow:0 0 6px #2ecc40}.bad{background:#ff4136;box-shadow:0 0 6px #ff4136}
#modebox{margin-left:auto;display:flex;align-items:center;gap:10px}
#modelbl{font-size:14px;font-weight:bold}
button{font-size:14px;padding:8px 14px;border:0;border-radius:8px;cursor:pointer;color:#fff}
.toMon{background:#0074d9}.toLed{background:#b10dc9}.act{background:#39ab46}.warn{background:#ff851b}.dang{background:#e7362a}
#sys{display:flex;flex-wrap:wrap;gap:8px;padding:8px 12px;background:#181818;border-top:1px solid #262626}
.mt{background:#222;border-radius:8px;padding:6px 12px;font-size:13px;min-width:90px}
.mt b{display:block;color:#8ab4f8;font-size:11px;text-transform:uppercase;letter-spacing:.4px;margin-bottom:2px}
#bar{display:flex;flex-wrap:wrap;gap:8px;padding:10px 12px;background:#151515;align-items:center;border-top:1px solid #262626}
#bar input{font-size:13px;padding:6px;border-radius:6px;border:1px solid #444;background:#222;color:#eee}
#bar a{color:#fff;text-decoration:none}
#filtbar{display:flex;gap:8px;align-items:center;padding:8px 12px;background:#151515;border-top:1px solid #262626}
#filtbar input{flex:1;font-size:14px;padding:8px;border-radius:6px;border:1px solid #444;background:#222;color:#eee}
#fcount{color:#999;font-size:13px;white-space:nowrap}
table{width:100%;border-collapse:collapse;font-family:monospace;font-size:14px}
td,th{padding:4px 8px;border-bottom:1px solid #333}
th{position:sticky;top:0;background:#222;text-align:left}
#hint{padding:6px 12px;color:#999;font-size:13px}
.gamsg{font-size:13px;color:#9fdca6}
#scanbox{display:none;padding:0 12px 12px}#scanbox table{margin-top:6px}
</style></head><body>
<h2>Monitor KNX &mdash; <small id=src></small></h2>
<div id=panel>
 <div class=chip><span id=d_rasp class=dot></span>Equipo</div>
 <div class=chip><span id=d_lan class=dot></span>Red local</div>
 <div class=chip><span id=d_net class=dot></span>Internet</div>
 <div class=chip><span id=d_con class=dot></span>Raspberry Connect</div>
 <div class=chip><span id=d_knx class=dot></span>KNX</div>
 <div id=modebox><span id=modelbl>&hellip;</span><button id=btn onclick=toggle()>&hellip;</button></div>
</div>
<div id=sys></div>
<div id=bar>
 <button class=toMon onclick=scan()>Escanear red</button>
 <button id=brk class=warn onclick=recheck()>Forzar detecci&oacute;n KNX</button>
 <a href="/download"><button class=act>Guardar telegramas (CSV)</button></a>
 <span style="width:1px;height:22px;background:#333"></span>
 <input type=file id=pf accept=".knxproj">
 <input type=password id=pw placeholder="contrase&ntilde;a (si tiene)" size=16>
 <button class=act onclick=upload()>Cargar proyecto</button>
 <span id=gamsg class=gamsg></span>
 <button class=dang style="margin-left:auto" onclick=reboot()>Reiniciar</button>
</div>
<div id=hint></div>
<div id=scanbox><b id=scanhdr></b><table><thead><tr><th>IP</th><th>MAC</th><th>Fabricante</th></tr></thead><tbody id=scant></tbody></table></div>
<div id=filtbar>
 <input id=filter placeholder="Filtrar por GA, nombre u origen (varios separados por espacio)...">
 <button class=warn onclick=clearFilter()>Limpiar</button><span id=fcount></span>
</div>
<table><thead><tr><th>Hora</th><th>Origen</th><th>GA destino</th><th>Nombre</th><th>Tipo</th><th>Valor</th><th>Hex</th></tr></thead><tbody id=t></tbody></table>
<script>
var t=document.getElementById('t'),curMode='leds';
function esc(s){return (s||'').replace(/[<>&]/g,function(c){return {'<':'&lt;','>':'&gt;','&':'&amp;'}[c];});}
function setDot(id,v){document.getElementById(id).className='dot '+(v?'ok':'bad');}
function refresh(){fetch('/status').then(r=>r.json()).then(function(s){
 curMode=s.mode;document.getElementById('src').textContent=s.source||'';
 setDot('d_rasp',s.raspberry);setDot('d_lan',s.local_network);
 setDot('d_net',s.internet&&s.dns);setDot('d_con',s.raspberry_connect);setDot('d_knx',s.knx);
 var lbl=document.getElementById('modelbl'),btn=document.getElementById('btn'),h=document.getElementById('hint');
 if(s.mode=='monitor'){lbl.textContent='Modo: MONITOR DE GRUPOS';btn.textContent='Ocultar telegramas (modo LEDs)';btn.className='toLed';
   h.textContent='Mostrando telegramas del bus en vivo ('+s.telegrams+' guardados, '+s.ga+' GA con nombre). El indicador KNX refleja si hay bus.';}
 else{lbl.textContent='Modo: estado';btn.textContent='Ver telegramas (monitor de grupos)';btn.className='toMon';
   h.textContent='Estado del sistema. El indicador KNX refleja si se detecta bus ('+s.ga+' GA con nombre cargadas).';}
});}
function toggle(){var to=curMode=='monitor'?'leds':'monitor';fetch('/mode?set='+to,{method:'POST'}).then(()=>setTimeout(refresh,400));}
function recheck(){var b=document.getElementById('brk');b.textContent='Comprobando...';
 fetch('/recheck',{method:'POST'}).then(()=>setTimeout(function(){refresh();b.innerHTML='Forzar detecci&oacute;n KNX';},7000));}
function reboot(){if(confirm('Reiniciar el equipo? Se perdera el acceso ~1 minuto.'))fetch('/reboot',{method:'POST'}).then(()=>alert('Reiniciando...'));}
function upload(){var f=document.getElementById('pf').files[0];if(!f){alert('Elige un fichero .knxproj');return;}
 var pw=document.getElementById('pw').value,g=document.getElementById('gamsg');g.textContent='Cargando proyecto...';
 fetch('/upload?pw='+encodeURIComponent(pw),{method:'POST',body:f}).then(r=>r.json()).then(function(x){
  g.textContent=x.ok?('OK '+x.n+' direcciones cargadas'):('Error: '+x.msg);g.style.color=x.ok?'#9fdca6':'#ff9c93';});}
function upt(s){var d=Math.floor(s/86400),h=Math.floor(s%86400/3600),m=Math.floor(s%3600/60);return (d?d+'d ':'')+(h?h+'h ':'')+m+'m';}
function mt(l,v){return '<div class=mt><b>'+l+'</b>'+v+'</div>';}
function loadSys(){fetch('/sysinfo').then(r=>r.json()).then(function(s){
 var ips=(s.ips||[]).map(function(x){return x['if']+' '+x.ip;}).join(' &middot; ')||'-';
 document.getElementById('sys').innerHTML=mt('Equipo',esc(s.model||'')+'<br>'+esc(s.host||''))
  +mt('Temp CPU',(s.temp!=null?s.temp+' &deg;C':'-'))
  +mt('CPU',(s.freq!=null?s.freq:'?')+'/'+(s.freq_max!=null?s.freq_max:'?')+' MHz<br>carga '+(s.load1||'?')+' ('+s.ncpu+' nucl.)')
  +mt('Memoria',(s.mem_pct!=null?s.mem_pct+'%':'-')+'<br>'+s.mem_used_mb+'/'+s.mem_total_mb+' MB')
  +mt('Disco',(s.disk_pct!=null?s.disk_pct+'%':'-')+'<br>'+s.disk_free_gb+' GB libres')
  +mt('Uptime',upt(s.uptime))+mt('IP local',esc(ips))+mt('IP externa',esc(s.ext_ip||'?'));});}
function scan(){var sb=document.getElementById('scanbox'),hd=document.getElementById('scanhdr'),tb=document.getElementById('scant');
 sb.style.display='block';hd.textContent='Escaneando red local...';tb.innerHTML='';
 fetch('/scan',{method:'POST'}).then(r=>r.json()).then(function(x){
  if(x.error){hd.textContent='Error: '+x.error;return;}
  hd.textContent=x.rows.length+' dispositivos en la red';
  tb.innerHTML=x.rows.map(function(d){return '<tr><td>'+d.ip+'</td><td>'+d.mac+'</td><td>'+esc(d.vendor)+'</td></tr>';}).join('');
 }).catch(function(e){hd.textContent='Error: '+e;});}
var filt=[];
function rowMatch(k){return filt.length===0||filt.some(function(x){return k.indexOf(x)>=0;});}
function applyFilter(){var rows=t.rows,vis=0;for(var i=0;i<rows.length;i++){var ok=rowMatch(rows[i].dataset.k||'');
  rows[i].style.display=ok?'':'none';if(ok)vis++;}
 document.getElementById('fcount').textContent=vis+' / '+rows.length+(filt.length?' (filtrado)':'');}
document.getElementById('filter').addEventListener('input',function(e){
 filt=e.target.value.toLowerCase().split(/[\s,]+/).filter(function(x){return x;});applyFilter();});
function clearFilter(){var f=document.getElementById('filter');f.value='';filt=[];applyFilter();f.focus();}
var es=new EventSource('/events');es.onmessage=function(e){var d=JSON.parse(e.data);var r=document.createElement('tr');
 r.innerHTML='<td>'+d.t+'</td><td>'+d.src+'</td><td>'+d.dst+'</td><td>'+esc(d.name)+'</td><td>'+d.type+'</td><td>'+d.val+'</td><td>'+d.hex+'</td>';
 r.dataset.k=((d.dst||'')+' '+(d.name||'')+' '+(d.src||'')+' '+(d.type||'')+' '+(d.val||'')).toLowerCase();
 r.style.display=rowMatch(r.dataset.k)?'':'none';
 t.insertBefore(r,t.firstChild);while(t.rows.length>300)t.deleteRow(300);applyFilter();};
refresh();setInterval(refresh,2000);loadSys();setInterval(loadSys,5000);
</script></body></html>"""

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def _json(self, obj, code=200):
        b = json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

    def do_POST(self): self.do_GET()

    def do_GET(self):
        u = urlparse(self.path); path = u.path
        if path == "/status":
            with status_lock: d = dict(status)
            with mode_lock: d["mode"] = mode
            d["ga"] = len(GA_MAP); d["source"] = SOURCE_DESC
            self._json(d); return
        if path == "/mode":
            q = parse_qs(u.query); set_mode((q.get("set") or [""])[0])
            with mode_lock: cur = mode
            self._json({"ok": True, "mode": cur}); return
        if path == "/sysinfo":
            self._json(sysinfo()); return
        if path == "/scan":
            self._json(run_arp_scan()); return
        if path == "/recheck":
            try: BACKEND.recheck()
            except Exception: pass
            self._json({"ok": True}); return
        if path == "/reboot":
            threading.Thread(target=do_reboot, daemon=True).start()
            self._json({"ok": True}); return
        if path == "/download":
            body = build_csv()
            self.send_response(200); self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition", 'attachment; filename="telegramas_knx.csv"')
            self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body); return
        if path == "/upload":
            q = parse_qs(u.query); pw = (q.get("pw") or [""])[0] or None
            try:
                ln = int(self.headers.get("Content-Length", 0) or 0)
                raw = self.rfile.read(ln) if ln else b""
                with open(PROJ_PATH, "wb") as f: f.write(raw)
                n, msg = parse_knxproj(PROJ_PATH, pw)
                self._json({"ok": n > 0, "n": n, "msg": msg})
            except Exception as e:
                self._json({"ok": False, "n": 0, "msg": str(e)})
            return
        if path.startswith("/events"):
            self.send_response(200); self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache"); self.end_headers()
            q = queue.Queue(maxsize=2000)
            with clock: clients.add(q)
            try:
                for r in recent[-60:]:
                    self.wfile.write(b"data: " + json.dumps(r).encode() + b"\n\n")
                self.wfile.flush()
                while True:
                    try: d = q.get(timeout=15)
                    except queue.Empty:
                        self.wfile.write(b": ka\n\n"); self.wfile.flush(); continue
                    self.wfile.write(b"data: " + d.encode() + b"\n\n"); self.wfile.flush()
            except Exception: pass
            finally:
                with clock: clients.discard(q)
            return
        body = PAGE.encode("utf-8")
        self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)

def make_backend():
    import backend as bk        # backend.py define la fuente de telegramas (IP o kBerry)
    return bk.Backend(INTERFACE_CFG, on_cemi, set_bus, get_mode=lambda: mode, log=log)

if __name__ == "__main__":
    load_ga_map()
    BACKEND = make_backend()
    SOURCE_DESC = BACKEND.describe()
    BACKEND.start()
    threading.Thread(target=supervisor, daemon=True).start()
    threading.Thread(target=ext_ip_loop, daemon=True).start()
    log("Monitor KNX en http://0.0.0.0:%d/  (backend: %s)" % (HTTP_PORT, SOURCE_DESC))
    ThreadingHTTPServer(("0.0.0.0", HTTP_PORT), H).serve_forever()
