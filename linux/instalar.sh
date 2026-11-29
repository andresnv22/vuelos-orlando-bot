#!/usr/bin/env bash
# Instala el bot de vuelos como servicio systemd en un Ubuntu (el servidor de Oracle).
# Uso: sudo bash linux/instalar.sh
set -euo pipefail

DESTINO=/opt/vuelos-bot
ORIGEN="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

[[ ${EUID} -eq 0 ]] || { echo "Ejecútalo con sudo"; exit 1; }
id ubuntu >/dev/null 2>&1 || { echo "No existe el usuario ubuntu"; exit 1; }

mkdir -p "${DESTINO}"
if [[ "$(readlink -f "${ORIGEN}")" != "$(readlink -f "${DESTINO}")" ]]; then
  rsync -a --exclude '.git' --exclude '.venv' --exclude '__pycache__' --exclude 'capturas' \
        --exclude 'bot.log' --exclude '.env' "${ORIGEN}/" "${DESTINO}/"
fi
chown -R ubuntu:ubuntu "${DESTINO}"

if [[ ! -f "${DESTINO}/.env" ]]; then
  cp "${DESTINO}/linux/.env.example" "${DESTINO}/.env"
  chmod 600 "${DESTINO}/.env"
  chown ubuntu:ubuntu "${DESTINO}/.env"
  echo "Falta configurar ${DESTINO}/.env (correo). El timer no sirve hasta llenarlo."
fi

if [[ ! -x "${DESTINO}/.venv/bin/python" ]]; then
  sudo -u ubuntu python3 -m venv "${DESTINO}/.venv"
fi
sudo -u ubuntu "${DESTINO}/.venv/bin/pip" install -q -U pip
sudo -u ubuntu "${DESTINO}/.venv/bin/pip" install -q -r "${DESTINO}/requirements.txt"
# Chromium puede tardar; si ya está instalado, no hace nada.
sudo -u ubuntu "${DESTINO}/.venv/bin/python" -m playwright install chromium

install -m 644 "${DESTINO}/linux/"*.service "${DESTINO}/linux/"*.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now vuelos-bot.timer vuelos-bot-backup.timer
systemctl --no-pager list-timers 'vuelos-bot*'
