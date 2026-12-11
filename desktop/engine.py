"""
Silent PC - invia l'audio del PC al tablet e comanda l'app Silent da qui.

Cosa fa:
- Trova da solo il tablet sulla rete (nessun IP da scrivere). Se vuoi, l'IP si puo' ancora inserire a mano.
- Invia l'audio (UDP, PCM 16 bit mono 16 kHz, porta 5005). Se il PC e' muto manda silenzio,
  cosi' il tablet sa che sei collegato.
- Canale di controllo (UDP, porta 5006): soglia, ritardo di ripartenza, "pausa solo se sta
  suonando qualcosa", "tasto unico play/pausa", Prova pausa / Prova play, avvia / ferma.
  Quello che cambi sul PC si vede sul tablet e viceversa.
- Aggiornamento automatico (OTA) dell'exe dalle release GitHub.

Per usarlo come script:  pip install pyaudiowpatch numpy   poi   python Silent.py
"""
import base64
import ctypes
import ctypes.wintypes
import hashlib
import json
import os
import queue
import re
import socket
import datetime
import struct
import subprocess
import sys
import threading
import tempfile
import time
import urllib.request
import zlib

import numpy as np

try:
    import pyaudiowpatch as pyaudio
except ImportError:  # messaggio chiaro invece di un errore criptico
    pyaudio = None

try:
    from build_info import BUILD
except Exception:
    BUILD = 0

PORT = 5005          # audio verso il tablet
CTRL_PORT = 5006     # controllo e scoperta del tablet
OUT_RATE = 16000
PACKET_SAMPLES = 512
CONFIG = os.path.join(os.path.expanduser("~"), ".silent_pc_sender.json")
REPO = "mdo-video/Silent"
API_LATEST = "https://api.github.com/repos/%s/releases/latest" % REPO
EXE_ASSET = "Silent-PC.exe"

DEFAULT_LABEL = "Audio del PC - uscita predefinita (consigliato)"

BG = "#11151D"
CARD = "#1C2330"
TRACK = "#2D3645"
TRACK2 = "#414D60"
BTN2 = "#303B4C"       # Material-inspired tonal surface
DIS_FILL = "#141A2A"   # tasti disattivati: sfondo scuro
DIS_FG = "#77839B"     # disabled foreground
WHITE = "#FFFFFF"
GREY = "#A0ADC2"
LIGHT = "#C0CADB"
ORANGE = "#FF9F43"
GREEN = "#2ED573"
COLORS = {"grey": GREY, "green": GREEN, "orange": ORANGE}


# ------------------------------------------------------------------ icona

def make_icon_png(size):
    """Logo di Silent (pausa arancione su fondo scuro) come PNG RGBA, senza librerie esterne."""
    ss = 4
    n = size * ss
    yy, xx = np.mgrid[0:n, 0:n]
    u = (xx + 0.5) / n * 108.0
    v = (yy + 0.5) / n * 108.0

    def rr(x1, y1, x2, y2, r):
        qx = np.abs(u - (x1 + x2) / 2) - ((x2 - x1) / 2 - r)
        qy = np.abs(v - (y1 + y2) / 2) - ((y2 - y1) / 2 - r)
        d = np.hypot(np.maximum(qx, 0), np.maximum(qy, 0)) + np.minimum(np.maximum(qx, qy), 0) - r
        return (d <= 0).astype(np.float32)

    tile = rr(2, 2, 106, 106, 24)
    bars = np.maximum(rr(33, 27, 51, 81, 4), rr(57, 27, 75, 81, 4)) * tile
    bg = np.array([0x0F, 0x14, 0x20], dtype=np.float32)
    fg = np.array([0xFF, 0x9F, 0x43], dtype=np.float32)
    rgb = bg[None, None, :] * (tile - bars)[:, :, None] + fg[None, None, :] * bars[:, :, None]
    pre = np.concatenate((rgb, (tile * 255.0)[:, :, None]), axis=2)
    pre = pre.reshape(size, ss, size, ss, 4).mean(axis=(1, 3))
    a = pre[:, :, 3]
    out = np.zeros((size, size, 4), dtype=np.uint8)
    nz = a > 0
    for c in range(3):
        ch = np.zeros_like(a)
        ch[nz] = pre[:, :, c][nz] / (a[nz] / 255.0)
        out[:, :, c] = np.clip(ch, 0, 255).astype(np.uint8)
    out[:, :, 3] = np.clip(a, 0, 255).astype(np.uint8)
    return out


def png_bytes(rgba):
    size = rgba.shape[0]
    raw = b"".join(b"\x00" + rgba[y].tobytes() for y in range(size))

    def chunk(tag, data):
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9))
            + chunk(b"IEND", b""))


def dib_bytes(rgba):
    """Immagine BMP (DIB 32 bit con maschera) per le icone .ico piccole."""
    size = rgba.shape[0]
    bgra = rgba[:, :, [2, 1, 0, 3]][::-1]
    header = struct.pack("<IiiHHIIiiII", 40, size, size * 2, 1, 32, 0, 0, 0, 0, 0, 0)
    row = ((size + 31) // 32) * 4
    return header + bgra.tobytes() + bytes(row * size)


def write_ico(path):
    entries = []
    for s in (16, 24, 32, 48, 64, 128, 256):
        rgba = make_icon_png(s)
        entries.append((s, png_bytes(rgba) if s >= 128 else dib_bytes(rgba)))
    head = struct.pack("<HHH", 0, 1, len(entries))
    offset = 6 + 16 * len(entries)
    dirs, blobs = b"", b""
    for s, data in entries:
        dirs += struct.pack("<BBBBHHII", 0 if s >= 256 else s, 0 if s >= 256 else s, 0, 0, 1, 32, len(data), offset)
        blobs += data
        offset += len(data)
    with open(path, "wb") as f:
        f.write(head + dirs + blobs)


def resource_path(name):
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, name)


# ------------------------------------------------------------------ configurazione

def load_config():
    try:
        with open(CONFIG, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_config(cfg):
    try:
        with open(CONFIG, "w", encoding="utf-8") as f:
            json.dump(cfg, f)
    except Exception:
        pass


# ------------------------------------------------------------------ rete

IPV4 = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")


def resolve_host(text):
    """Accetta un IP o un nome di rete e restituisce l'IP, oppure None."""
    try:
        return socket.gethostbyname(text)
    except Exception:
        return None


def local_ips():
    ips = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except Exception:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ips.add(s.getsockname()[0])
        s.close()
    except Exception:
        pass
    return [i for i in ips if not i.startswith("127.") and not i.startswith("169.254.")]


def broadcast_targets():
    out = ["255.255.255.255"]
    for ip in local_ips():
        p = ip.split(".")
        if len(p) == 4:
            out.append(".".join(p[:3] + ["255"]))
    return list(dict.fromkeys(out))


class Control:
    """Canale di controllo col tablet: scoperta automatica, stato in tempo reale, comandi."""

    def __init__(self):
        self.sock = None
        self.running = False
        self.lock = threading.Lock()
        self.seen = {}       # ip -> {name, build, t}
        self.statuses = {}   # ip -> (dict, t)
        self.reports = {}    # ip -> (dict, t)
        self.manual = None   # IP scelto a mano; None = automatico
        self.pin = ""        # PIN di abbinamento col tablet (vuoto = nessuno)
        self.last_ip = None
        self.hostname = socket.gethostname()

    def start(self):
        if self.running:
            return
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        for opt in (socket.SO_REUSEADDR, socket.SO_BROADCAST):
            try:
                s.setsockopt(socket.SOL_SOCKET, opt, 1)
            except Exception:
                pass
        try:  # Windows: non dare errore quando un pacchetto UDP trova la porta chiusa
            s.ioctl(socket.SIO_UDP_CONNRESET, False)
        except Exception:
            pass
        s.settimeout(0.3)
        try:
            s.bind(("", CTRL_PORT))
        except OSError:
            s.bind(("", 0))
        self.sock = s
        self.running = True
        threading.Thread(target=self._recv, daemon=True).start()
        threading.Thread(target=self._hello, daemon=True).start()

    def close(self):
        if not self.running:
            return
        self.send({"cmd": "bye"})
        self.running = False
        try:
            self.sock.close()
        except Exception:
            pass

    def _send_raw(self, data, ip):
        try:
            self.sock.sendto(data, (ip, CTRL_PORT))
        except Exception:
            pass

    def send(self, cmd):
        ip = self.target_ip()
        if ip and self.sock is not None:
            if self.pin:
                cmd = dict(cmd, pin=self.pin)
            self._send_raw(json.dumps(cmd).encode("utf-8"), ip)

    def _recv(self):
        while self.running:
            try:
                data, addr = self.sock.recvfrom(4096)
            except socket.timeout:
                continue
            except ConnectionResetError:
                continue
            except OSError:
                if not self.running:
                    break
                time.sleep(0.2)
                continue
            try:
                j = json.loads(data.decode("utf-8", "ignore"))
            except Exception:
                continue
            if not isinstance(j, dict) or j.get("type") not in ("beacon", "status", "report"):
                continue
            ip, now = addr[0], time.monotonic()
            if j.get("type") == "report":
                with self.lock:
                    self.reports[ip] = (j, now)
                continue
            try:
                build = int(j.get("build", 0) or 0)
            except Exception:
                build = 0
            with self.lock:
                self.seen[ip] = {"name": str(j.get("name", "Tablet")), "build": build, "t": now,
                                 "lock": bool(j.get("lock"))}
                if j.get("type") == "status":
                    self.statuses[ip] = (j, now)

    def _hello(self):
        while self.running:
            hello = {"cmd": "hello", "name": self.hostname, "build": BUILD}
            if self.pin:
                hello["pin"] = self.pin
            msg = json.dumps(hello).encode("utf-8")
            ip = self.target_ip()
            targets = [ip] if ip else []
            if self.status() is None and not self.manual:
                targets += broadcast_targets()  # ricerca: chiamo tutta la rete
            for t in targets:
                self._send_raw(msg, t)
            time.sleep(1.0)

    def target_ip(self):
        if self.manual:
            return self.manual
        now = time.monotonic()
        with self.lock:
            fresh = [(v["t"], ip) for ip, v in self.seen.items() if now - v["t"] < 8.0]
        if fresh:
            if self.last_ip in [ip for _, ip in fresh]:
                return self.last_ip
            self.last_ip = max(fresh)[1]
        return self.last_ip

    def status(self, max_age=2.5):
        ip = self.target_ip()
        if not ip:
            return None
        with self.lock:
            item = self.statuses.get(ip)
        if item and time.monotonic() - item[1] <= max_age:
            return item[0]
        return None

    def report(self):
        """Ultimo registro del lavoro ricevuto dal tablet: (dict, istante) oppure None."""
        ip = self.target_ip()
        with self.lock:
            return self.reports.get(ip) if ip else None

    def is_locked(self):
        """True se il tablet e' protetto da PIN e non ci risponde (PIN mancante o sbagliato)."""
        ip = self.target_ip()
        if not ip or self.status() is not None:
            return False
        with self.lock:
            v = self.seen.get(ip)
        return bool(v and v.get("lock") and time.monotonic() - v["t"] < 8.0)

    def tablet_name(self):
        ip = self.target_ip()
        with self.lock:
            v = self.seen.get(ip)
        return v["name"] if v else "Tablet"


# ------------------------------------------------------------------ audio

def list_devices(p):
    """Ritorna ([(etichetta, info_dispositivo)], indice_predefinito).

    Il primo elemento ha info None: significa "segui l'uscita predefinita di Windows".
    """
    devices = []
    try:
        wasapi = p.get_host_api_info_by_type(pyaudio.paWASAPI)
    except Exception:
        return devices, 0
    devices.append((DEFAULT_LABEL, None))
    for lb in p.get_loopback_device_info_generator():
        devices.append(("Audio del PC - " + lb["name"].replace(" [Loopback]", ""), lb))
    for i in range(p.get_device_count()):
        d = p.get_device_info_by_index(i)
        if (d["hostApi"] == wasapi["index"] and d["maxInputChannels"] > 0
                and not d.get("isLoopbackDevice", False)):
            devices.append(("Microfono - " + d["name"], d))
    return devices, 0


class StreamResampler:
    """Ricampionamento in streaming (media su finestre frazionarie), senza salti tra i blocchi."""

    def __init__(self, in_rate, out_rate):
        self.ratio = in_rate / float(out_rate)
        self.buf = np.zeros(0, dtype=np.float64)
        self.pos = 0.0

    def process(self, x):
        self.buf = np.concatenate((self.buf, x.astype(np.float64)))
        n_out = int((len(self.buf) - self.pos) // self.ratio)
        if n_out <= 0:
            return np.zeros(0, dtype=np.float32)
        edges = self.pos + np.arange(n_out + 1) * self.ratio
        csum = np.concatenate(([0.0], np.cumsum(self.buf)))
        ci = np.interp(edges, np.arange(len(csum)), csum)
        out = np.diff(ci) / self.ratio
        end = edges[-1]
        drop = int(end)
        self.buf = self.buf[drop:]
        self.pos = end - drop
        return out.astype(np.float32)


class Sender:
    """Cattura l'audio e lo spedisce in UDP al tablet."""

    def __init__(self):
        self.p = None
        self.stream = None
        self.sock = None
        self.q = queue.Queue(maxsize=256)
        self.thread = None
        self.running = False
        self.level = 0
        self.error = ""
        self.audio_msg = ""
        self.device = None
        self.follow_default = False
        self.current_index = None
        self.channels = 2
        self.rate = 48000
        self.resampler = None
        self.target = None

    def start(self, device, ip):
        self.error = ""
        self.audio_msg = ""
        self.device = device
        self.follow_default = device is None
        self.target = (ip, PORT)
        self.q = queue.Queue(maxsize=256)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            self.sock.ioctl(socket.SIO_UDP_CONNRESET, False)
        except Exception:
            pass
        self._open_stream()  # se fallisce, l'eccezione arriva alla finestra
        self.running = True
        self.thread = threading.Thread(target=self._send_loop, daemon=True)
        self.thread.start()

    def set_target(self, ip):
        if self.running and ip and (not self.target or self.target[0] != ip):
            self.target = (ip, PORT)

    def stop(self):
        self.running = False
        if self.thread is not None:
            self.thread.join(timeout=1.5)
        self._close_stream()
        try:
            if self.sock is not None:
                self.sock.close()
        except Exception:
            pass
        self.sock = self.thread = None
        self.level = 0
        self.audio_msg = ""

    def _callback(self, in_data, frame_count, time_info, status):
        try:
            self.q.put_nowait(in_data)
        except queue.Full:
            pass  # meglio perdere un blocco che accumulare ritardo
        return (None, pyaudio.paContinue)

    def _open_stream(self):
        self._close_stream()
        p = pyaudio.PyAudio()
        try:
            dev = self.device if self.device is not None else p.get_default_wasapi_loopback()
            channels = max(1, int(dev["maxInputChannels"]))
            rate = int(dev["defaultSampleRate"])
            stream = p.open(format=pyaudio.paInt16, channels=channels, rate=rate,
                            frames_per_buffer=1024, input=True,
                            input_device_index=int(dev["index"]),
                            stream_callback=self._callback)
        except Exception:
            p.terminate()
            raise
        self.p = p
        self.stream = stream
        self.channels = channels
        self.rate = rate
        self.current_index = int(dev["index"])
        self.resampler = StreamResampler(rate, OUT_RATE)

    def _close_stream(self):
        try:
            if self.stream is not None:
                self.stream.stop_stream()
                self.stream.close()
        except Exception:
            pass
        try:
            if self.p is not None:
                self.p.terminate()
        except Exception:
            pass
        self.stream = None
        self.p = None

    def _default_index(self):
        p = pyaudio.PyAudio()
        try:
            return int(p.get_default_wasapi_loopback()["index"])
        except Exception:
            return None
        finally:
            p.terminate()

    def _health_check(self):
        """Riapre lo stream se si e' fermato o se l'uscita predefinita di Windows e' cambiata."""
        try:
            reopen = False
            if self.stream is None or not self.stream.is_active():
                reopen = True
            elif self.follow_default:
                idx = self._default_index()
                if idx is not None and idx != self.current_index:
                    reopen = True
            if reopen:
                self.audio_msg = "Riconnessione audio..."
                self._open_stream()
                self.audio_msg = ""
        except Exception as e:
            self.audio_msg = "Audio non disponibile, riprovo (%s)" % e

    def _to_mono(self, data):
        a = np.frombuffer(data, dtype=np.int16)
        if self.channels > 1:
            a = a[: len(a) - len(a) % self.channels].reshape(-1, self.channels)
            return a.astype(np.float32).mean(axis=1)
        return a.astype(np.float32)

    def _send_loop(self):
        buf = np.zeros(0, dtype=np.int16)
        silence = bytes(PACKET_SAMPLES * 2)
        last_check = time.monotonic()
        while self.running:
            now = time.monotonic()
            if now - last_check >= 2.0:
                last_check = now
                self._health_check()
            try:
                data = self.q.get(timeout=0.1)
            except queue.Empty:
                # Il loopback di Windows non produce dati quando non c'e' audio:
                # mando silenzio per far sapere a Silent che sono collegato.
                self.level = 0
                self._send(silence)
                continue
            mono = self._to_mono(data)
            if len(mono) == 0 or self.resampler is None:
                continue
            out = np.clip(self.resampler.process(mono), -32768, 32767).astype(np.int16)
            buf = np.concatenate((buf, out))
            while len(buf) >= PACKET_SAMPLES:
                chunk, buf = buf[:PACKET_SAMPLES], buf[PACKET_SAMPLES:]
                rms = float(np.sqrt(np.mean(chunk.astype(np.float32) ** 2)))
                db = -100.0 if rms < 1.0 else 20.0 * np.log10(rms / 32768.0)
                self.level = int(min(100, max(0, (db + 70.0) / 70.0 * 100.0)))
                self._send(chunk.astype("<i2").tobytes())

    def _send(self, payload):
        try:
            self.sock.sendto(payload, self.target)
            self.error = ""
        except Exception as e:  # rete assente o IP errato
            self.error = str(e)


# ------------------------------------------------------------------ aggiornamenti (OTA)

def is_frozen():
    return bool(getattr(sys, "frozen", False))


def check_update():
    """Ritorna (build_online, url_exe_o_None, sha256_o_None). Solleva eccezione se la rete non risponde."""
    req = urllib.request.Request(API_LATEST, headers={
        "User-Agent": "Silent-PC", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        j = json.loads(r.read().decode("utf-8"))
    digits = "".join(c for c in str(j.get("tag_name", "")) if c.isdigit())
    build = int(digits) if digits else 0
    url = None
    sha = None
    for a in j.get("assets", []):
        if a.get("name") == EXE_ASSET:
            url = a.get("browser_download_url")
            # GitHub pubblica l'hash dell'asset nel campo "digest" (es. "sha256:abc...")
            d = str(a.get("digest") or "").lower()
            if d.startswith("sha256:") and len(d) == 71:
                sha = d[7:]
    return build, url, sha


def file_sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(65536)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def download_file(url, dest, progress):
    req = urllib.request.Request(url, headers={"User-Agent": "Silent-PC"})
    with urllib.request.urlopen(req, timeout=30) as r, open(dest, "wb") as f:
        total = int(r.headers.get("Content-Length", "0") or 0)
        got = 0
        while True:
            b = r.read(65536)
            if not b:
                break
            f.write(b)
            got += len(b)
            if total:
                progress(int(got * 100 / total))


def apply_update(new_path):
    """Sostituisce l'exe in uso con quello scaricato e lo riavvia (tramite un .bat)."""
    exe = sys.executable
    bat = os.path.join(os.path.dirname(new_path), "silent_update.bat")
    script = (
        "@echo off\r\n"
        "set PYINSTALLER_RESET_ENVIRONMENT=1\r\n"
        "set n=0\r\n"
        ":wait\r\n"
        "ping 127.0.0.1 -n 2 >nul\r\n"
        "move /y \"%s\" \"%s\" >nul 2>&1\r\n"
        "if not errorlevel 1 goto done\r\n"
        "set /a n+=1\r\n"
        "if %%n%% lss 40 goto wait\r\n"
        "goto end\r\n"
        ":done\r\n"
        "start \"\" \"%s\"\r\n"
        ":end\r\n"
        "del \"%%~f0\"\r\n"
    ) % (new_path, exe, exe)
    with open(bat, "w", encoding="mbcs", errors="replace") as f:
        f.write(script)
    env = dict(os.environ)
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    env.pop("_MEIPASS2", None)
    cmd = os.environ.get("ComSpec") or os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "cmd.exe")
    subprocess.Popen([cmd, "/d", "/c", bat], env=env, cwd=os.path.dirname(bat), close_fds=True,
                     creationflags=0x00000008 | 0x08000000)  # DETACHED_PROCESS | CREATE_NO_WINDOW


# ------------------------------------------------------------------ tray e avvio con Windows

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "SilentPC"


def startup_command():
    """Comando da lanciare all'accesso a Windows (parte direttamente nella tray)."""
    if is_frozen():
        return '"%s" --tray' % sys.executable
    py = sys.executable
    pyw = os.path.join(os.path.dirname(py), "pythonw.exe")
    if os.path.exists(pyw):
        py = pyw
    return '"%s" "%s" --tray' % (py, os.path.abspath(sys.argv[0]))


def startup_enabled():
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, RUN_NAME)
        return True
    except Exception:
        return False


def set_startup(on):
    """Attiva/disattiva l'avvio con Windows. Ritorna True se riuscito."""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
            if on:
                winreg.SetValueEx(k, RUN_NAME, 0, winreg.REG_SZ, startup_command())
            else:
                try:
                    winreg.DeleteValue(k, RUN_NAME)
                except FileNotFoundError:
                    pass
        return True
    except Exception:
        return False


class TrayIcon:
    """Icona nell'area di notifica di Windows, solo con ctypes (nessuna dipendenza in piu').

    Gira in un thread suo, con una finestra nascosta che riceve i clic. Non tocca mai Tk:
    manda gli eventi ("show", "toggle", "quit") a on_event, che li mette in coda.
    """
    WM_TRAY = 0x0400 + 20
    WM_STOP = 0x0400 + 21

    def __init__(self, tip, ico_path, on_event, toggle_label):
        self.tip, self.ico_path = tip, ico_path
        self.on_event, self.toggle_label = on_event, toggle_label
        self.hwnd = None
        self.ok = False
        self.ready = threading.Event()
        self.user32 = None
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self.thread.start()
        self.ready.wait(3.0)
        return self.ok

    def stop(self):
        try:
            if self.ok and self.hwnd:
                self.user32.PostMessageW(self.hwnd, self.WM_STOP, 0, 0)
                self.thread.join(1.0)
        except Exception:
            pass

    def _run(self):
        try:
            self._loop()
        except Exception:
            self.ok = False
        finally:
            self.ready.set()

    def _loop(self):
        from ctypes import wintypes as wt
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.user32 = user32
        LRESULT = ctypes.c_ssize_t
        WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

        class WNDCLASSW(ctypes.Structure):
            _fields_ = [("style", wt.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                        ("cbWndExtra", ctypes.c_int), ("hInstance", wt.HINSTANCE), ("hIcon", wt.HICON),
                        ("hCursor", wt.HANDLE), ("hbrBackground", wt.HBRUSH),
                        ("lpszMenuName", wt.LPCWSTR), ("lpszClassName", wt.LPCWSTR)]

        class NOTIFYICONDATAW(ctypes.Structure):
            _fields_ = [("cbSize", wt.DWORD), ("hWnd", wt.HWND), ("uID", wt.UINT), ("uFlags", wt.UINT),
                        ("uCallbackMessage", wt.UINT), ("hIcon", wt.HICON), ("szTip", wt.WCHAR * 128),
                        ("dwState", wt.DWORD), ("dwStateMask", wt.DWORD), ("szInfo", wt.WCHAR * 256),
                        ("uVersion", wt.UINT), ("szInfoTitle", wt.WCHAR * 64), ("dwInfoFlags", wt.DWORD),
                        ("guidItem", ctypes.c_byte * 16), ("hBalloonIcon", wt.HICON)]

        class MSG(ctypes.Structure):
            _fields_ = [("hwnd", wt.HWND), ("message", wt.UINT), ("wParam", wt.WPARAM),
                        ("lParam", wt.LPARAM), ("time", wt.DWORD), ("pt", wt.POINT)]

        user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
        user32.DefWindowProcW.restype = LRESULT
        user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
        user32.RegisterClassW.restype = wt.ATOM
        user32.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, ctypes.c_int,
                                           ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.HWND, wt.HMENU,
                                           wt.HINSTANCE, wt.LPVOID]
        user32.CreateWindowExW.restype = wt.HWND
        user32.GetMessageW.argtypes = [ctypes.POINTER(MSG), wt.HWND, wt.UINT, wt.UINT]
        user32.GetMessageW.restype = wt.BOOL
        user32.TranslateMessage.argtypes = [ctypes.POINTER(MSG)]
        user32.DispatchMessageW.argtypes = [ctypes.POINTER(MSG)]
        user32.DispatchMessageW.restype = LRESULT
        user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
        user32.PostQuitMessage.argtypes = [ctypes.c_int]
        user32.DestroyWindow.argtypes = [wt.HWND]
        user32.RegisterWindowMessageW.argtypes = [wt.LPCWSTR]
        user32.RegisterWindowMessageW.restype = wt.UINT
        user32.LoadImageW.argtypes = [wt.HINSTANCE, wt.LPCWSTR, wt.UINT, ctypes.c_int, ctypes.c_int, wt.UINT]
        user32.LoadImageW.restype = wt.HANDLE
        user32.LoadIconW.argtypes = [wt.HINSTANCE, ctypes.c_void_p]
        user32.LoadIconW.restype = wt.HICON
        user32.GetSystemMetrics.argtypes = [ctypes.c_int]
        user32.CreatePopupMenu.restype = wt.HMENU
        user32.AppendMenuW.argtypes = [wt.HMENU, wt.UINT, ctypes.c_size_t, wt.LPCWSTR]
        user32.TrackPopupMenu.argtypes = [wt.HMENU, wt.UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                          wt.HWND, ctypes.c_void_p]
        user32.DestroyMenu.argtypes = [wt.HMENU]
        user32.GetCursorPos.argtypes = [ctypes.POINTER(wt.POINT)]
        user32.SetForegroundWindow.argtypes = [wt.HWND]
        shell32.Shell_NotifyIconW.argtypes = [wt.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
        shell32.Shell_NotifyIconW.restype = wt.BOOL
        kernel32.GetModuleHandleW.argtypes = [wt.LPCWSTR]
        kernel32.GetModuleHandleW.restype = wt.HINSTANCE

        hicon = None
        try:
            size = user32.GetSystemMetrics(49)  # SM_CXSMICON
            if os.path.exists(self.ico_path):
                hicon = user32.LoadImageW(None, self.ico_path, 1, size, size, 0x10)  # IMAGE_ICON, LR_LOADFROMFILE
        except Exception:
            hicon = None
        if not hicon:
            hicon = user32.LoadIconW(None, 32512)  # icona di sistema

        nid = NOTIFYICONDATAW()
        taskbar_created = user32.RegisterWindowMessageW("TaskbarCreated")

        def add_icon():
            nid.cbSize = ctypes.sizeof(nid)
            nid.hWnd = self.hwnd
            nid.uID = 1
            nid.uFlags = 0x1 | 0x2 | 0x4  # NIF_MESSAGE | NIF_ICON | NIF_TIP
            nid.uCallbackMessage = self.WM_TRAY
            nid.hIcon = hicon
            nid.szTip = self.tip
            shell32.Shell_NotifyIconW(0, ctypes.byref(nid))  # NIM_ADD

        def show_menu(hwnd):
            menu = user32.CreatePopupMenu()
            user32.AppendMenuW(menu, 0, 1, "Apri Silent")
            user32.AppendMenuW(menu, 0, 2, self.toggle_label())
            user32.AppendMenuW(menu, 0x800, 0, None)  # MF_SEPARATOR
            user32.AppendMenuW(menu, 0, 3, "Esci")
            pt = wt.POINT()
            user32.GetCursorPos(ctypes.byref(pt))
            user32.SetForegroundWindow(hwnd)
            cmd = user32.TrackPopupMenu(menu, 0x0100 | 0x0002, pt.x, pt.y, 0, hwnd, None)  # RETURNCMD | RIGHTBUTTON
            user32.PostMessageW(hwnd, 0, 0, 0)
            user32.DestroyMenu(menu)
            if cmd == 1:
                self.on_event("show")
            elif cmd == 2:
                self.on_event("toggle")
            elif cmd == 3:
                self.on_event("quit")

        def wndproc(hwnd, msg, wparam, lparam):
            try:
                if msg == self.WM_TRAY:
                    ev = lparam & 0xFFFF
                    if ev in (0x0202, 0x0203):      # clic o doppio clic sinistro
                        self.on_event("show")
                    elif ev == 0x0205:              # rilascio del tasto destro
                        show_menu(hwnd)
                    return 0
                if msg == taskbar_created:          # Esplora risorse e' ripartito: rimetto l'icona
                    add_icon()
                    return 0
                if msg == self.WM_STOP:
                    shell32.Shell_NotifyIconW(2, ctypes.byref(nid))  # NIM_DELETE
                    user32.DestroyWindow(hwnd)
                    return 0
                if msg == 0x0002:                   # WM_DESTROY
                    user32.PostQuitMessage(0)
                    return 0
            except Exception:
                pass
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        self._wndproc = WNDPROC(wndproc)  # tengo il riferimento: se Python lo scarta, Windows crolla
        hinst = kernel32.GetModuleHandleW(None)
        wc = WNDCLASSW()
        wc.lpfnWndProc = self._wndproc
        wc.hInstance = hinst
        wc.lpszClassName = "SilentPCTrayWindow"
        if not user32.RegisterClassW(ctypes.byref(wc)):
            return
        self.hwnd = user32.CreateWindowExW(0, "SilentPCTrayWindow", "Silent", 0, 0, 0, 0, 0,
                                           None, None, hinst, None)
        if not self.hwnd:
            return
        add_icon()
        self.ok = True
        self.ready.set()
        msg = MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        self.ok = False


# ------------------------------------------------------------------ grafica

def fmt_dur(sec):
    sec = int(sec)
    total_min = sec // 60
    h, m = total_min // 60, total_min % 60
    if h > 0:
        return "%dh %dm" % (h, m)
    if total_min > 0:
        return "%dm" % m
    return "%ds" % sec


def pct_work(w, p):
    tot = w + p
    return 0 if tot <= 0 else int(w * 100 / tot)


DAYS_IT = ["Lun", "Mar", "Mer", "Gio", "Ven", "Sab", "Dom"]


def day_label(iso, i):
    if i == 0:
        return "Oggi"
    try:
        d = datetime.date.fromisoformat(iso)
        return "%s %02d/%02d" % (DAYS_IT[d.weekday()], d.day, d.month)
    except Exception:
        return iso


def report_text(days):
    """Stesso testo del report dell'app Android."""
    if not days:
        return "Nessun dato"
    w, p = days[0][1], days[0][2]
    lines = ["Silent - report di oggi",
             "Lavoro: %s" % fmt_dur(w),
             "Riproduzione (non lavoro): %s" % fmt_dur(p),
             "Quota di lavoro: %d%%" % pct_work(w, p), "", "Ultimi 7 giorni:"]
    for i, (iso, dw, dp) in enumerate(days[:7]):
        label = day_label(iso, i)
        if dw + dp == 0:
            lines.append("%s: nessun dato" % label)
        else:
            lines.append("%s: lavoro %s · play %s (%d%%)" % (label, fmt_dur(dw), fmt_dur(dp), pct_work(dw, dp)))
    return "\n".join(lines)


