# NetOps Backend Kurulumu
# ======================
# 1. Gerekli paketleri kur:
#    pip install ansible-core flask
#    sudo apt install openssh-client   # veya yum install openssh-clients
# 2. Gerekli Ansible collection'larını kur:
#    ansible-galaxy collection install cisco.nxos juniper.junos
#    ansible-galaxy collection install fortinet.fortimanager f5networks.f5_modules
# 3. SSH anahtarını hazırla (backend ilk çalıştırmada otomatik oluşturur)
# 4. Start:
#    python3 backend.py
# 5. Tarayıcıda aç: http://localhost:5000

# 3. SSH anahtarı (ilk çalıştırmada otomatik oluşturulur): data/ssh_key.pem
# 4. Start:
#    python3 backend.py
# 5. Tarayıcıda aç: http://localhost:5000

# Opsiyonel: systemd servisi olarak çalıştırmak için:
#   /etc/systemd/system/netops.service
#   [Unit]
#   Description=NetOps Web Backend
#   After=network.target
#   [Service]
#   Type=simple
#   User=nobody
#   WorkingDirectory=/path/to/netops
#   ExecStart=/usr/bin/python3 backend.py
#   [Install]
#   WantedBy=multi-user.target
