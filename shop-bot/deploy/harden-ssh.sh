#!/usr/bin/env bash
# Run as root on sunimo-vds from an SSH session, with a second session left open. Safe to repeat.
# 1. fail2ban bans addresses that keep guessing passwords.
# 2. Password login is switched off only if no accepted password login is found in the available logs
#    and root has a key. The logs are shorter than 30 days, so read the numbers printed below before you trust them.
# Nothing else is touched: no firewall, no users, no keys.
set -euo pipefail

[ "$(id -u)" = 0 ] || { echo "Нужен root."; exit 1; }
KEYS=/root/.ssh/authorized_keys

count() { grep -c -E "$1" 2>/dev/null || true; }
JOURNAL=$(journalctl -u ssh --no-pager -o short-iso 2>/dev/null || true)
FIRST=$(printf '%s\n' "$JOURNAL" | sed -n '2p' | cut -d' ' -f1)
FAILED=$(printf '%s\n' "$JOURNAL" | count 'Failed password')
PASSWORD_OK=$(printf '%s\n' "$JOURNAL" | count 'Accepted password')
ROTATED=$( (zcat -f /var/log/auth.log* 2>/dev/null || true) | count 'Accepted password')
KEY_COUNT=$(count '^(ssh|ecdsa|sk-)' < "$KEYS"); KEY_COUNT=${KEY_COUNT:-0}
echo "Журнал ssh начинается с: ${FIRST:-неизвестно}"
echo "Неудачных входов по паролю в журнале: $FAILED"
echo "Успешных входов по паролю: журнал $PASSWORD_OK, файлы auth.log $ROTATED"
echo "Ключей у root: $KEY_COUNT"
echo "Последние входы root: "; last -i -n 8 root 2>/dev/null | sed -n 1,8p || true

# --- 1. fail2ban ---
if ! command -v fail2ban-client >/dev/null; then
  DEBIAN_FRONTEND=noninteractive apt-get install -y fail2ban >/dev/null
fi
MINE=${SSH_CLIENT:-}; MINE=${MINE%% *}
[ -n "$MINE" ] || echo "Внимание: адрес твоего подключения неизвестен (нет SSH_CLIENT), он не будет исключён из бана."
JAIL=/etc/fail2ban/jail.d/00-pocket-sshd.local
cat > "$JAIL.new" <<EOF
[sshd]
enabled = true
backend = systemd
maxretry = 4
findtime = 10m
bantime = 1h
bantime.increment = true
bantime.maxtime = 1w
ignoreip = 127.0.0.1/8 ::1 ${MINE}
EOF
if ! cmp -s "$JAIL.new" "$JAIL" 2>/dev/null; then mv "$JAIL.new" "$JAIL"; else rm -f "$JAIL.new"; fi
systemctl enable --now fail2ban >/dev/null
fail2ban-client reload >/dev/null     # reloads the jails without stopping the service
sleep 2
fail2ban-client status sshd | sed -n 1,8p

# --- 2. password login ---
if [ "$PASSWORD_OK" -gt 0 ] || [ "$ROTATED" -gt 0 ]; then
  echo "Вход по паролю НЕ отключаю: в журналах есть успешные входы по паролю. Выясни, кто это, перейди на ключи и запусти скрипт снова."
elif [ "$KEY_COUNT" -lt 1 ]; then
  echo "Вход по паролю НЕ отключаю: у root нет ключей, после отключения войти будет нечем."
else
  # First value wins in sshd, so this file must sort before 50-cloud-init.conf.
  cat > /etc/ssh/sshd_config.d/00-pocket-hardening.conf <<'EOF'
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin prohibit-password
MaxAuthTries 3
LoginGraceTime 20
EOF
  if sshd -t; then
    systemctl reload ssh
    echo "Вход по паролю отключён. Проверь вход по ключу из НОВОГО окна, не закрывая текущее."
    echo "Откат: rm /etc/ssh/sshd_config.d/00-pocket-hardening.conf && systemctl reload ssh"
  else
    rm -f /etc/ssh/sshd_config.d/00-pocket-hardening.conf
    echo "Проверка конфигурации sshd не прошла, изменения убраны."
    exit 1
  fi
fi
sshd -T | grep -E '^(passwordauthentication|permitrootlogin|maxauthtries|logingracetime) '
