# knx-web-monitor-kberry

Monitor KNX con interfaz web y panel de estado para una Raspberry Pi con el módulo
**Weinzierl kBerry (KNX BAOS 838)** conectado directamente al bus KNX por serie.

> ¿No tienes kBerry sino una **interfaz / router KNX IP**? Usa la variante hermana
> **knx-web-monitor-ip** (100% Python, sin dependencias propietarias).

## Qué ofrece

Un único proceso sirve una web en `:8080` con:

- **Panel de estado**: Equipo, Red local, Internet, Raspberry Connect y **KNX**
  (opcionalmente también en LEDs GPIO de la Raspberry).
- **Monitor de telegramas KNX en vivo** con **filtro** y **traducción de
  direcciones de grupo** (subiendo el `.knxproj` del proyecto ETS).
- **Datos del sistema**: temperatura, CPU, memoria, disco, uptime, IPs e IP externa.
- **Escaneo de red** (`arp-scan`) y utilidades: forzar detección de bus, guardar
  telegramas en CSV, reiniciar el equipo.

## ⚠️ Dependencia propietaria (kdriveExpress)

Este monitor lee el bus lanzando el binario **`rpi-monitor`** (kdrive en modo
BusMonitor). La **librería kdriveExpress y ese binario son propiedad de Weinzierl
Engineering GmbH y NO se incluyen en este repositorio**. Debes:

1. Obtener el **SDK kdriveExpress** de Weinzierl.
2. Compilar un pequeño monitor en modo BusMonitor sobre el puerto serie del kBerry
   (`/dev/ttyAMA0`, FT1.2), que imprima los paquetes con el *PacketTrace* de kdrive.
3. Apuntar `interface.monitor_bin` a ese binario en `config.json`.

`backend.py` documenta exactamente qué salida espera (líneas `PacketTrace] Rx`
seguidas del volcado hex del cEMI, y los eventos `Access Port Opened` / `Open
failed` para detectar el bus).

Detección de bus: el 838 solo delata el corte **al abrir**, así que el backend
reabre periódicamente para re-sondear, con cierre limpio (envía Enter al binario,
que sale por `getchar()` → `kdrive_ap_close`).

## Configuración

Copia `config.example.json` a `config.json` y ajusta la ruta del binario:

```json
"interface": { "monitor_bin": "/home/pi/kdrive-monitor/rpi-monitor",
               "workdir": "/home/pi/kdrive-monitor" }
```

## Instalación

```bash
sudo mkdir -p /opt/knx-web-monitor
sudo cp knx_web_monitor.py backend.py status_leds.py /opt/knx-web-monitor/
cp config.example.json /opt/knx-web-monitor/config.json     # edítalo
python3 /opt/knx-web-monitor/knx_web_monitor.py /opt/knx-web-monitor/config.json
```

Abrir `http://<ip>:8080/`.

### Servicio systemd

```bash
sudo cp systemd/knx-web-monitor.service /etc/systemd/system/
sudo systemctl enable --now knx-web-monitor
```

Con LEDs GPIO el servicio debe correr como `root` (o usuario del grupo `gpio`).
El usuario del kBerry debe estar en el grupo `dialout` y el UART habilitado
(`enable_uart=1`, `dtoverlay=disable-bt`, sin consola serie).

### Acceso directo en el escritorio (Raspberry Pi OS)

```bash
cp desktop/monitor_web.desktop ~/Desktop/
chmod +x ~/Desktop/monitor_web.desktop
gio set ~/Desktop/monitor_web.desktop metadata::trusted true
```

## Requisitos

- Python 3 (solo librería estándar).
- SDK **kdriveExpress** de Weinzierl (no incluido) + binario `rpi-monitor`.
- `arp-scan` para el escaneo de red (opcional).
- `gpiozero` solo si se usan los LEDs GPIO.

## Licencia

MIT para este código (ver `LICENSE`). kdriveExpress/`rpi-monitor` son propiedad de
Weinzierl y no están cubiertos por esta licencia.
