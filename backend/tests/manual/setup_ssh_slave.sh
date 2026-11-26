#!/bin/bash
# Turns THIS machine into a throw-away Linux "slave" (sshd on 127.0.0.1:2222, user labslave,
# key login, sudo that REQUIRES a password — like a real lab PC). Run as root. Test machines only.
set -e
apt-get install -y openssh-server sudo openssh-client
id labslave 2>/dev/null || useradd -m -s /bin/bash labslave
echo 'labslave:SlavePass#1' | chpasswd
echo 'labslave ALL=(ALL) ALL' > /etc/sudoers.d/labslave && chmod 440 /etc/sudoers.d/labslave
mkdir -p /run/sshd /tmp/sl && ssh-keygen -A >/dev/null 2>&1
[ -f /tmp/sl/id ] || ssh-keygen -q -t ed25519 -N '' -f /tmp/sl/id
install -d -m 700 -o labslave -g labslave /home/labslave/.ssh
install -m 600 -o labslave -g labslave /tmp/sl/id.pub /home/labslave/.ssh/authorized_keys
cat > /tmp/sl/sshd_config <<'CFG'
Port 2222
ListenAddress 127.0.0.1
HostKey /etc/ssh/ssh_host_ed25519_key
PasswordAuthentication no
PubkeyAuthentication yes
UsePAM no
PidFile /tmp/sl/sshd.pid
Subsystem sftp /usr/lib/openssh/sftp-server
CFG
/usr/sbin/sshd -f /tmp/sl/sshd_config
echo "slave up. Then:  cd backend && python3 tests/manual/ssh_slave_e2e.py   (paths inside expect /tmp/slave/inv.ini -> copy ssh_slave_inventory.ini there)"
