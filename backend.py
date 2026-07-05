#!/usr/bin/env python3
"""Backend kBerry (KNX BAOS 838) por serie, via kdriveExpress.

Lanza el binario externo `rpi-monitor` (kdrive en modo BusMonitor) y parsea su
salida PacketTrace -> cEMI. El binario y la libreria kdriveExpress son
PROPIETARIOS de Weinzierl y NO se incluyen en este repo (ver README).

Deteccion de bus: por la APERTURA de kdrive (`Access Port Opened` = hay bus;
`Open failed` = sin bus). El 838 solo delata el corte AL ABRIR, asi que se
re-sondea reabriendo periodicamente. El cierre para reabrir es LIMPIO: se escribe
"\\n" al stdin del binario (sale por getchar -> kdrive_ap_close), evitando que la
reapertura inmediata falle por sesion BAOS colgada.
"""
import re
import subprocess
import threading
import time

HEXRE = re.compile(r'^[0-9a-fA-F]{4}\s+((?:[0-9A-Fa-f]{2}\s+)+)')


class Backend:
    def __init__(self, cfg, on_cemi, set_bus, get_mode=None, log=print):
        self.bin = cfg.get("monitor_bin", "/home/sp4c10/kdrive-monitor/rpi-monitor")
        self.workdir = cfg.get("workdir", "/home/sp4c10/kdrive-monitor")
        self.reopen_leds = int(cfg.get("reopen_leds", 15))
        self.reopen_mon = int(cfg.get("reopen_monitor", 45))
        self.on_cemi = on_cemi
        self.set_bus = set_bus
        self.get_mode = get_mode or (lambda: "leds")
        self.log = log
        self._proc = None
        self._lock = threading.Lock()
        self._stop = False

    def describe(self):
        return "kBerry BAOS 838 (serie) via kdriveExpress"

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    def recheck(self):
        with self._lock:
            p = self._proc
        if p is not None:
            self._close(p)

    def _close(self, p):
        try:
            p.stdin.write("\n"); p.stdin.flush()
        except Exception:
            try: p.terminate()
            except Exception: pass

    def _run(self):
        while not self._stop:
            reopen = self.reopen_mon if self.get_mode() == "monitor" else self.reopen_leds
            try:
                p = subprocess.Popen(["stdbuf", "-oL", self.bin], cwd=self.workdir,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, bufsize=1, text=True)
                with self._lock:
                    self._proc = p
                timer = threading.Timer(reopen, self._close, args=(p,))
                timer.daemon = True; timer.start()
                wait = False
                for line in p.stdout:
                    if "Access Port Opened" in line:
                        self.set_bus(True)
                    elif "Open failed" in line:
                        self.set_bus(False)
                    if "PacketTrace] Rx" in line:
                        wait = True; continue
                    if wait:
                        wait = False; m = HEXRE.match(line.strip())
                        if m:
                            try:
                                self.on_cemi(bytes(int(x, 16) for x in m.group(1).split()))
                            except Exception:
                                pass
                timer.cancel(); p.wait()
            except Exception as e:
                self.log("kberry: %s" % e)
            with self._lock:
                self._proc = None
            time.sleep(2)
