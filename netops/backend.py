import os, sys, json, time, uuid, csv, difflib, re, threading, queue
from pathlib import Path

# ---- kalıcı ayarlar ----
BASE = Path(os.environ.get("NETOPS_HOME", Path(__file__).resolve().parent))
CONFIG_DIR = BASE / "data"
BACKUP_DIR = CONFIG_DIR / "backups"
REPORT_DIR = CONFIG_DIR / "reports"
ANSIBLE_DIR = CONFIG_DIR / "ansible"
CONFIG_FILE = CONFIG_DIR / "config.json"

for d in (CONFIG_DIR, BACKUP_DIR, REPORT_DIR, ANSIBLE_DIR):
    d.mkdir(parents=True, exist_ok=True)

DEFAULT_CONFIG = {
    "settings": {
        "keep_backups": 5,
        "periodic_interval_minutes": 360,
        "periodic_enabled": False,
        "cli_timeout_seconds": 90,
        "ssh_user": "admin",
        "ssh_port": 22,
        "priv_level": "15",
        "enable_password": "",
        "ansible_verbose": "-v",
        "ssh_key_path": str(CONFIG_DIR / "ssh_key.pem"),
    },
    "devices": {},
    "command_library": [],
    "diff_baseline": {},
    "schedules": {},
    "backup_commands": {
        "cisco_ios": "show running-config",
        "cisco_nxos": "show running-config",
        "juniper_junos": "show configuration | display set",
        "fortinet_fortigate": "show full-configuration",
        "f5_bigip": "list sys config global",
        "dell_netvisor_os10": "show running-config",
    },
    "restore_commands": {
        "cisco_ios": "copy running-config flash:backup.cfg",
        "cisco_nxos": "copy running-config bootflash:backup.cfg",
        "juniper_junos": "load override /tmp/restore.cfg",
        "fortinet_fortigate": "execute backup config /tmp/restore.cfg",
        "f5_bigip": "tmsh load sys config global file /tmp/restore.cfg",
        "dell_netvisor_os10": "copy running-config startup-config",
    },
}

config_lock = threading.Lock()

def load_config():
    """config.json yoksa default ile oluştur, varsa oku (eksik anahtarları default ile doldur)"""
    if not CONFIG_FILE.exists():
        save_config(json.loads(json.dumps(DEFAULT_CONFIG)))
        return json.loads(json.dumps(DEFAULT_CONFIG))
    try:
        loaded = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except Exception:
        return json.loads(json.dumps(DEFAULT_CONFIG))
    # eksik anahtarları tamamla (eski config'ler bozulmasın)
    merged = json.loads(json.dumps(DEFAULT_CONFIG))
    for k, v in loaded.items():
        if k == "settings" and isinstance(v, dict):
            merged["settings"].update(v)
        else:
            merged[k] = v
    return merged

def save_config(cfg):
    CONFIG_FILE.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")

# ---- komut setleri (vendor bazlı ön tanımlı) ----
COMMAND_SETS = {
    "cisco_ios": {
        "temel": ["show version", "show running-config", "show interface status",
                  "show ip route", "show inventory", "show environment temperature"],
        "guvenlik": ["show ip access-lists", "show clock", "show logging | include %LINK"],
        "performans": ["show interfaces | include input rate", "show processes cpu sorted"],
    },
    "juniper_junos": {
        "temel": ["show version", "show configuration | display set", "show system uptime",
                  "show interfaces brief", "show chassis alarm"],
        "guvenlik": ["show configuration security", "show firewall"],
    },
    "fortinet_fortigate": {
        "temel": ["get system status", "show full-configuration", "get system interface",
                  "get router info routing-table all", "get hardware status"],
        "guvenlik": ["show firewall policy", "get vpn tunnel list"],
    },
    "f5_bigip": {
        "temel": ["tmsh show sys version", "list sys config global", "tmsh show net self",
                  "tmsh show sys hardware", "list sys pool all"],
    },
    "dell_netvisor_os10": {
        "temel": ["show version", "show running-config", "show interface brief",
                  "show ip interface brief", "show inventory"],
        "guvenlik": ["show ip access-list", "show logging"],
    },
}

# ---- vendor -> ansible network modul + gather_facts ----
VENDOR_MAP = {
    "cisco_ios":       {"gather_facts": "ansible.builtin.setup", "network_module": None, "backup_cmd": "show running-config"},
    "cisco_nxos":      {"gather_facts": "cisco.nxos.nxos_facts", "network_module": "cisco.nxos.nxos_config", "backup_cmd": "show running-config"},
    "juniper_junos":   {"gather_facts": "juniper.junos.juniper_facts", "network_module": None, "backup_cmd": "show configuration"},
    "fortinet_fortigate": {"gather_facts": "fortinet.fortimanager.fortimanager_facts", "network_module": "fortinet.fortimanager.fortimanager_command", "backup_cmd": "show full-configuration"},
    "f5_bigip":        {"gather_facts": "f5networks.f5_modules.f5bigip_facts", "network_module": "f5networks.f5_modules.f5bigip_config", "backup_cmd": "list sys config global"},
    "dell_netvisor_os10": {"gather_facts": "ansible.builtin.setup", "network_module": None, "backup_cmd": "show running-config"},
}

# ---- cihaz yönetimi ----
def upsert_device(cfg, name, vendor, host, extra=None):
    dev = cfg["devices"].get(name, {})
    dev.update({"name": name, "vendor": vendor, "host": host,
                "enabled": dev.get("enabled", True),
                "ansible_group": dev.get("ansible_group", vendor)})
    if extra:
        dev.update(extra)
    cfg["devices"][name] = dev
    return dev

def remove_device(cfg, name):
    cfg["devices"].pop(name, None)

# ---- yedekler ----
def backup_name(device, ts=None):
    ts = ts or time.strftime("%Y%m%d-%H%M%S")
    safe = device.replace("/", "_").replace(" ", "_")
    return f"{safe}_{ts}.cfg"

def list_backups(device):
    p = BACKUP_DIR / device
    if not p.exists():
        return []
    files = sorted([f.name for f in p.glob("*.cfg")])
    return files

def prune_backups(device, keep):
    files = list_backups(device)
    while len(files) > keep and files:
        victim = files.pop(0)
        (BACKUP_DIR / device / victim).unlink(missing_ok=True)

# ---- diff ----
def diff_files(path_a, path_b):
    try:
        a = Path(path_a).read_text(encoding="utf-8", errors="replace").splitlines()
        b = Path(path_b).read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        return None
    return list(difflib.unified_diff(a, b, lineterm="", fromfile="once", tofile="yeni"))

# ---- basit rapor (son 5 backup özeti) ----
def build_backup_report(device):
    files = list_backups(device)
    return {"device": device, "count": len(files), "backups": files}

# ---- Ansible wrapper ----
import subprocess
import shlex

# Ansible inventory'yi her çağrıda dynamic üret (host injection yok, dosya üzerinden)
def ensure_ssh_key(cfg):
    """Anahtar yoksa oluştur; izinleri 600 yap"""
    key_path = Path(cfg["settings"].get("ssh_key_path", CONFIG_DIR / "ssh_key.pem"))
    key_path.parent.mkdir(parents=True, exist_ok=True)
    if not key_path.exists():
        import subprocess
        subprocess.run(
            ["ssh-keygen", "-t", "rsa", "-b", "2048", "-N", "", "-f", str(key_path)],
            check=False, capture_output=True
        )
    if key_path.exists():
        key_path.chmod(0o600)
    return str(key_path)

def build_inventory(cfg):
    """Her çağrıda cihaz listesine göre inventory üret"""
    ensure_ssh_key(cfg)
    inv_lines = ["[all:vars]"]
    inv_lines.append("ansible_connection=network_cli")
    inv_lines.append(f"ansible_network_os=generic")
    inv_lines.append(f"ansible_user={cfg['settings'].get('ssh_user','admin')}")
    inv_lines.append(f"ansible_port={cfg['settings'].get('ssh_port',22)}")
    inv_lines.append(f"ansible_ssh_private_key_file={cfg['settings'].get('ssh_key_path', CONFIG_DIR / 'ssh_key.pem')}")
    inv_lines.append(f"ansible_ssh_common_args='-o StrictHostKeyChecking=no'")
    inv_lines.append("")
    
    # Vendor bazlı network_os ayarı
    vendor_os = {
        "cisco_ios": "ios",
        "cisco_nxos": "nxos",
        "juniper_junos": "junos",
        "fortinet_fortigate": "fortimanager",
        "f5_bigip": "bigip",
        "dell_netvisor_os10": "os10",
    }
    
    for name, dev in cfg["devices"].items():
        if dev.get("enabled", True):
            inv_lines.append(f"{name} ansible_host={dev['host']}")
            inv_lines.append(f"{name} ansible_network_os={vendor_os.get(dev['vendor'], 'generic')}")
    inv_lines.append("")
    return "\n".join(inv_lines)


def run_ansible_playbook(device, playbook_content):
    """Geçici playbook + inventory ile Ansible çalıştır"""
    cfg = load_config()
    play_name = f"netops_{device}_{uuid.uuid4().hex[:8]}"
    play_file = ANSIBLE_DIR / f"{play_name}.yml"
    inv_file = ANSIBLE_DIR / f"{play_name}.ini"
    play_file.write_text(playbook_content, encoding="utf-8")
    inv_file.write_text(build_inventory(cfg), encoding="utf-8")
    
    cmd = [
        "ansible-playbook",
        str(play_file),
        "-i", str(inv_file),
        cfg["settings"].get("ansible_verbose", "-v")
    ]
    env = os.environ.copy()
    
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=300, env=env)
        play_file.unlink(missing_ok=True)
        inv_file.unlink(missing_ok=True)
        return {
            "success": result.returncode == 0,
            "stdout": result.stdout,
            "stderr": result.stderr,
            "returncode": result.returncode
        }
    except subprocess.TimeoutExpired:
        play_file.unlink(missing_ok=True)
        inv_file.unlink(missing_ok=True)
        return {"success": False, "error": "Zaman aşımı", "returncode": -1}
    except FileNotFoundError:
        play_file.unlink(missing_ok=True)
        inv_file.unlink(missing_ok=True)
        return {"success": False, "error": "ansible-playbook bulunamadı. Kurulum: pip install ansible", "returncode": -1}
    except Exception as e:
        play_file.unlink(missing_ok=True)
        inv_file.unlink(missing_ok=True)
        return {"success": False, "error": str(e), "returncode": -1}

def backup_device(device_name, device_cfg):
    """Tek bir cihazdan config backup al

    1) Ansible ile cihazdan config okunur (command modulu, vendor'a ozel komut)
    2) stdout kaydedilir (run_ansible_playbook stdout'undan parse edilir)
    3) Eski yedekler supurulur
    """
    cfg = load_config()
    dev = cfg["devices"].get(device_name)
    if not dev:
        return {"success": False, "error": "Cihaz bulunamadı"}
    
    backup_file = backup_name(device_name)
    backup_path = BACKUP_DIR / device_name / backup_file
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    
    # Vendor bazlı backup komutu
    backup_cmd = cfg.get("backup_commands", {}).get(dev.get("vendor", "cisco_ios"), "show running-config")
    
    # Jinja degiskenleri icin ayri bir dosyada playbook olustur,
    # cihazdan gelen icerigi localhost'a copy ile yaz
    playbook = f"""
- name: Backup {device_name} config
  hosts: {device_name}
  gather_facts: no
  tasks:
    - name: Read config from device
      ansible.builtin.command: {backup_cmd}
      register: config_output
      changed_when: false

    - name: Save backup locally
      delegate_to: localhost
      run_once: true
      ansible.builtin.copy:
        content: "{{{{ config_output.stdout }}}}" 
        dest: "{backup_path}"
        mode: '0600'
""".strip()
    
    result = run_ansible_playbook(device_name, playbook)
    
    if not result["success"]:
        return {"success": False, "error": result.get("error") or result.get("stderr", "bilinmiyor")}
    
    # Eski yedekleri supur
    keep = cfg["settings"]["keep_backups"]
    prune_backups(device_name, keep)
    
    size = backup_path.stat().st_size if backup_path.exists() else 0
    return {"success": True, "file": backup_file, "path": str(backup_path), "size": size}

# ---- Zamanlayıcı ----
periodic_thread = None
periodic_running = threading.Event()

def periodic_worker():
    """Belirlenen aralıklarla tüm cihazlara backup al"""
    cfg = load_config()
    interval = cfg["settings"]["periodic_interval_minutes"] * 60
    
    while periodic_running.is_set():
        cfg = load_config()
        if not cfg["settings"].get("periodic_enabled", False):
            time.sleep(60)
            continue
        
        devices = [d for d in cfg["devices"].values() if d.get("enabled", True)]
        for dev in devices:
            backup_device(dev["name"], dev)
        
        time.sleep(interval)

def start_periodic():
    global periodic_thread
    if periodic_running.is_set():
        return {"status": "zaten çalışıyor"}
    
    periodic_running.set()
    periodic_thread = threading.Thread(target=periodic_worker, daemon=True)
    periodic_thread.start()
    cfg = load_config()
    return {
        "status": "başlatıldı",
        "interval_minutes": cfg["settings"]["periodic_interval_minutes"]
    }

def stop_periodic():
    periodic_running.clear()
    return {"status": "durduruldu"}

# ---- Komut çalıştırma ----
def run_command(device_name, command):
    """Tek bir komutu çalıştır, çıktıyı düz metin olarak döndür

    Akış: komutu cihazda çalıştır -> stdout'u kontrol makinesine yaz
    -> o dosyayı oku -> döndür. Debug/regex tabanlı kırılgan parse yok.
    """
    out_file = REPORT_DIR / f"cmd_{device_name}_{uuid.uuid4().hex[:8]}.txt"
    out_file.parent.mkdir(parents=True, exist_ok=True)

    playbook = f"""
- name: Run command on {device_name}
  hosts: {device_name}
  gather_facts: no
  tasks:
    - name: Execute {command}
      ansible.builtin.command: {command}
      register: cmd_output
      changed_when: false

    - name: Save output to control node
      delegate_to: localhost
      run_once: true
      ansible.builtin.copy:
        content: "{{{{ cmd_output.stdout }}}}" 
        dest: "{out_file}"
        mode: '0600'
""".strip()

    result = run_ansible_playbook(device_name, playbook)

    if not result["success"]:
        result["stdout"] = ""
        result["error"] = result.get("error") or result.get("stderr", "bilinmiyor")
        return result

    try:
        result["stdout"] = out_file.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        result["stdout"] = ""
        result["error"] = "çıktı dosyası oluşturulamadı"
    finally:
        out_file.unlink(missing_ok=True)

    return result

def run_commands(device_name, commands):
    """Birden fazla komutu sırayla çalıştır"""
    outputs = {}
    for cmd in commands:
        res = run_command(device_name, cmd)
        if res["success"]:
            outputs[cmd] = res["stdout"]
        else:
            outputs[cmd] = f"HATA: {res.get('error', 'bilinmiyor')}"
    return outputs

# ---- Restore ----
def restore_device(device_name, backup_filename):
    """Bir yedek config'i cihaza geri yükle

    Akış: yedek dosyası -> kontrol makinesine kopyala -> cihazda load
    komutu ile uygula. Komut vendor bazlı config.json'dan okunur.
    """
    cfg = load_config()
    dev = cfg["devices"].get(device_name)
    if not dev:
        return {"success": False, "error": "Cihaz bulunamadı"}
    
    backup_path = BACKUP_DIR / device_name / backup_filename
    if not backup_path.exists():
        return {"success": False, "error": "Yedek dosyası bulunamadı"}
    
    vendor = dev.get("vendor", "cisco_ios")
    restore_cmd = cfg["restore_commands"].get(vendor)
    if not restore_cmd:
        return {"success": False, "error": f"Vendor ({vendor}) için restore komutu tanımlı değil"}
    
    # Cihaz üzerindeki geçici hedef dosya (vendor bazlı)
    device_tmp = {
        "cisco_ios": "flash:restore.cfg",
        "cisco_nxos": "bootflash:restore.cfg",
        "juniper_junos": "/tmp/restore.cfg",
        "fortinet_fortigate": "/tmp/restore.cfg",
        "f5_bigip": "/tmp/restore.cfg",
        "dell_netvisor_os10": "/tmp/restore.cfg",
    }.get(vendor, "/tmp/restore.cfg")

    # Yedeği cihazın geçici dizinine kopyala, sonra yükleme komutunu çalıştır
    log_file = REPORT_DIR / f"restore_{device_name}_{uuid.uuid4().hex[:8]}.log"

    playbook = f"""
- name: Restore {device_name} config from {backup_filename}
  hosts: {device_name}
  gather_facts: no
  tasks:
    # 1) Yedeği cihazın geçici dizinine gönder
    - name: Copy backup to device temp location
      ansible.builtin.copy:
        src: "{backup_path}"
        dest: "{device_tmp}"
        mode: '0600'

    # 2) Yükleme komutunu çalıştır
    - name: Apply restore command
      ansible.builtin.command: {restore_cmd}
      register: restore_result
      changed_when: false

    # 3) Sonucu yerel olarak kaydet
    - name: Save restore log
      delegate_to: localhost
      run_once: true
      ansible.builtin.copy:
        content: "{{{{ restore_result.stdout }}}}" 
        dest: "{log_file}"
        mode: '0600'
""".strip()

    result = run_ansible_playbook(device_name, playbook)

    # Log dosyasını oku ve sonucu zenginleştir
    try:
        if log_file.exists():
            result["stdout"] = log_file.read_text(encoding="utf-8", errors="replace")
            log_file.unlink(missing_ok=True)
    except Exception:
        pass

    return result

# ---- Arşiv yönetimi ----
def list_all_backups():
    """Tüm cihazların yedeklerini listele"""
    all_backups = {}
    if BACKUP_DIR.exists():
        for device_dir in BACKUP_DIR.iterdir():
            if device_dir.is_dir():
                device = device_dir.name
                files = sorted([f.name for f in device_dir.glob("*.cfg")])
                all_backups[device] = files
    return all_backups

def delete_backup(device, filename):
    """Bir yedeği sil"""
    backup_path = BACKUP_DIR / device / filename
    if backup_path.exists():
        backup_path.unlink()
        return {"success": True}
    return {"success": False, "error": "Dosya bulunamadı"}

# ---- Web API (standart kütüphane http.server — ek bağımlılık yok) ----
import http.server
import socketserver
import json as _json
from urllib.parse import parse_qs, urlparse, unquote
from pathlib import Path as _Path

STATIC_DIR = _Path(__file__).resolve().parent / "static"

class NetOpsHandler(http.server.BaseHTTPRequestHandler):
    """Minimal REST API + statik dosya sunucusu"""

    def log_message(self, fmt, *args):
        print(f"[netops] {self.address_string()} - {fmt % args}")

    # ---- yardımcılar ----
    def _send_json(self, data, status=200):
        body = _json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path, download=False):
        p = _Path(path)
        if not p.exists():
            self._send_json({"error": "Dosya bulunamadı"}, 404)
            return
        data = p.read_bytes()
        self.send_response(200)
        ctype = "application/octet-stream" if download else "text/html; charset=utf-8"
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        if download:
            self.send_header("Content-Disposition", f'attachment; filename="{p.name}"')
        self.end_headers()
        self.wfile.write(data)

    def _read_body(self):
        length = int(self.headers.get("Content-Length", 0) or 0)
        if not length:
            return {}
        raw = self.rfile.read(length)
        try:
            return _json.loads(raw)
        except Exception:
            return {}

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,DELETE,OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    # ---- rota çözümleme ----
    def do_GET(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")

    def do_DELETE(self):
        self._route("DELETE")

    def _route(self, method):
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        segments = [s for s in path.split("/") if s]

        try:
            # ---- API ----
            if path == "/api/devices":
                self._api_devices(method)
            elif len(segments) == 2 and segments[0] == "api" and segments[1] == "devices":
                self._api_device_item(method, segments[2])
            elif path == "/api/settings":
                self._api_settings(method)
            elif path == "/api/periodic/status":
                self._api_periodic_status(method)
            elif path == "/api/periodic/start":
                self._api_periodic_start(method)
            elif path == "/api/periodic/stop":
                self._api_periodic_stop(method)
            elif path == "/api/commands-library":
                self._api_commands_library(method)
            elif segments[:2] == ["api", "backups"]:
                self._api_backups_list(method, segments[2])
            elif segments[:2] == ["api", "diff"]:
                self._api_diff(method, segments[2], segments[3], segments[4])
            elif segments[:2] == ["api", "backup"]:
                self._api_backup_item(method, segments[2], segments[3] if len(segments) > 3 else None)
            elif segments[:2] == ["api", "command"]:
                self._api_command(method, segments[2])
            elif segments[:2] == ["api", "restore"]:
                self._api_restore(method, segments[2])
            # ---- statik ----
            elif path == "/" or path == "":
                self._send_file(STATIC_DIR / "index.html")
            elif path.startswith("/static/"):
                self._send_file(STATIC_DIR / path[8:])
            else:
                self._send_json({"error": "Bulunamadı"}, 404)
        except Exception as e:
            self._send_json({"error": f"Sunucu hatası: {e}"}, 500)

    # ---- API implementasyonları ----
    def _api_devices(self, method):
        cfg = load_config()
        if method == "GET":
            self._send_json(cfg["devices"])
        elif method == "POST":
            data = self._read_body()
            name, vendor, host = data.get("name"), data.get("vendor"), data.get("host")
            if not name or not vendor or not host:
                self._send_json({"error": "name, vendor, host zorunlu"}, 400)
                return
            with config_lock:
                upsert_device(cfg, name, vendor, host)
                save_config(cfg)
            self._send_json({"success": True})
        else:
            self._send_json({"error": "Yöntem desteklenmiyor"}, 405)

    def _api_device_item(self, method, name):
        cfg = load_config()
        if method == "GET":
            dev = cfg["devices"].get(name)
            if not dev:
                self._send_json({"error": "Cihaz bulunamadı"}, 404)
            else:
                self._send_json(dev)
        elif method == "DELETE":
            with config_lock:
                remove_device(cfg, name)
                save_config(cfg)
            self._send_json({"success": True})
        else:
            self._send_json({"error": "Yöntem desteklenmiyor"}, 405)

    def _api_settings(self, method):
        cfg = load_config()
        if method == "GET":
            self._send_json(cfg["settings"])
        elif method == "POST":
            with config_lock:
                cfg["settings"].update(self._read_body())
                save_config(cfg)
            self._send_json({"success": True})
        else:
            self._send_json({"error": "Yöntem desteklenmiyor"}, 405)

    def _api_periodic_status(self, method):
        cfg = load_config()
        self._send_json({
            "enabled": cfg["settings"].get("periodic_enabled", False),
            "interval_minutes": cfg["settings"].get("periodic_interval_minutes", 360)
        })

    def _api_periodic_start(self, method):
        with config_lock:
            cfg = load_config()
            cfg["settings"]["periodic_enabled"] = True
            save_config(cfg)
        self._send_json(start_periodic())

    def _api_periodic_stop(self, method):
        with config_lock:
            cfg = load_config()
            cfg["settings"]["periodic_enabled"] = False
            save_config(cfg)
        self._send_json(stop_periodic())

    def _api_commands_library(self, method):
        cfg = load_config()
        if method == "GET":
            self._send_json(cfg["command_library"])
        elif method == "POST":
            with config_lock:
                cfg["command_library"].append(self._read_body())
                save_config(cfg)
            self._send_json({"success": True})
        else:
            self._send_json({"error": "Yöntem desteklenmiyor"}, 405)

    def _api_backups_list(self, method, device):
        if method != "GET":
            self._send_json({"error": "Yöntem desteklenmiyor"}, 405)
            return
        self._send_json(list_backups(device))

    def _api_diff(self, method, device, file_a, file_b):
        if method != "GET":
            self._send_json({"error": "Yöntem desteklenmiyor"}, 405)
            return
        path_a = BACKUP_DIR / device / file_a
        path_b = BACKUP_DIR / device / file_b
        result = diff_files(path_a, path_b)
        if result is None:
            self._send_json({"error": "Dosya bulunamadı"}, 404)
        else:
            self._send_json({"diff": result})

    def _api_backup_item(self, method, device, filename=None):
        cfg = load_config()
        if method == "GET" and filename:
            # indirme
            path = BACKUP_DIR / device / filename
            self._send_file(path, download=True)
        elif method == "POST" and not filename:
            result = backup_device(device, {})
            self._send_json(result)
        elif method == "DELETE" and filename:
            result = delete_backup(device, filename)
            self._send_json(result)
        else:
            self._send_json({"error": "Geçersiz istek"}, 400)

    def _api_command(self, method, device):
        if method != "POST":
            self._send_json({"error": "Yöntem desteklenmiyor"}, 405)
            return
        data = self._read_body()
        command = data.get("command")
        if not command:
            self._send_json({"error": "command zorunlu"}, 400)
            return
        self._send_json(run_command(device, command))

    def _api_restore(self, method, device):
        if method != "POST":
            self._send_json({"error": "Yöntem desteklenmiyor"}, 405)
            return
        data = self._read_body()
        filename = data.get("filename")
        if not filename:
            self._send_json({"error": "filename zorunlu"}, 400)
            return
        self._send_json(restore_device(device, filename))


def run_server(host="0.0.0.0", port=5000):
    """Sunucuyu başlat"""
    with socketserver.TCPServer((host, port), NetOpsHandler) as httpd:
        httpd.allow_reuse_address = True
        print(f"NetOps sunucusu {host}:{port} adresinde çalışıyor")
        httpd.serve_forever()


# ---- Kurulum kontrolü ----
def check_requirements():
    """Gerekli araçların kurulu olduğunu doğrula"""
    import shutil
    missing = []
    for cmd, pkg in [("ansible-playbook", "ansible-core"), ("ssh-keygen", "openssh-client")]:
        if not shutil.which(cmd):
            missing.append(f"{cmd} ({pkg})")
    return missing

def check_collections():
    """Ansible collection'larının kurulu olup olmadığını kontrol et"""
    import subprocess
    needed = ["cisco.nxos", "juniper.junos", "fortinet.fortimanager", "f5networks.f5_modules"]
    installed = []
    try:
        r = subprocess.run(["ansible-galaxy", "collection", "list"],
                          capture_output=True, text=True, timeout=10)
        for coll in needed:
            if coll in r.stdout:
                installed.append(coll)
    except Exception:
        pass
    return installed


# ---- Başlat ----
if __name__ == "__main__":
    missing = check_requirements()
    if missing:
        print("\n⚠️  Eksik araçlar:")
        for m in missing:
            print(f"   - {m}")
        print("\nKurulum: pip install ansible-core")
        print("        sudo apt install openssh-client\n")

    collections = check_collections()
    if collections:
        print(f"Kurulu collection'lar: {', '.join(collections)}")
    else:
        print("\n⚠️  Hiçbir vendor collection'ı kurulu değil.")
        print("Örnek: ansible-galaxy collection install cisco.nxos juniper.junos")
        print("      ansible-galaxy collection install fortinet.fortimanager f5networks.f5_modules\n")

    print("-" * 60)
    ensure_ssh_key(load_config())
    print("=" * 60)
    print("NetOps Backend")
    print("=" * 60)
    print(f"Config dizini : {CONFIG_DIR}")
    print(f"Yedekler      : {BACKUP_DIR}")
    print(f"Anahtar       : {CONFIG_DIR / 'ssh_key.pem'}")
    print(f"Web arayüzü   : http://localhost:5000")
    print("=" * 60)
    run_server()
