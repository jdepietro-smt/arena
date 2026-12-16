#!/usr/bin/env bash
# Makes ArenaHub sign people in with Arena Portal accounts. Run as root on the ArenaHub server:
#   cd /opt/arena; git pull; bash use-portal.sh <portal address> <pairing code>
#   e.g.  bash use-portal.sh 178.156.246.225 abcd-efgh-jkmn
# Get the pairing code in the Portal: Admin > Account and security > Apps that use these accounts.
# After this, people sign in to ArenaHub with their Portal username and password; their ArenaHub role comes from
# their ArenaHub permissions in the Portal. Local ArenaHub accounts only work while the Portal cannot be reached.
#   bash use-portal.sh off     goes back to local ArenaHub accounts only.
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="$DIR/.env"
[ "$(id -u)" = 0 ] || { echo "run as root"; exit 1; }
[ -f "$ENV_FILE" ] || { echo "$ENV_FILE not found - is ArenaHub installed here?"; exit 1; }

drop() { sed -i '/^PORTAL_URL=/d;/^PORTAL_APP_KEY=/d' "$ENV_FILE"; }

if [ "${1:-}" = "off" ]; then
  drop; systemctl restart arena
  echo "ArenaHub uses its own accounts again."
  exit 0
fi

HOST="${1:-}"; CODE="${2:-}"
[ -n "$HOST" ] && [ -n "$CODE" ] || { echo "usage: bash use-portal.sh <portal address> <pairing code>"; exit 1; }
HOST="${HOST#https://}"; HOST="${HOST#http://}"; HOST="${HOST%%/*}"
URL="https://$HOST"

echo "Pairing with the Portal at $URL ..."
RESP="$(curl -sS --max-time 15 -X POST -H 'Content-Type: application/json' \
  --data "{\"code\":\"$CODE\"}" -w '\n%{http_code}' "$URL/portal/api/apps/pair" || true)"
STATUS="${RESP##*$'\n'}"; BODY="${RESP%$'\n'*}"
if [ "$STATUS" != "200" ]; then
  echo "The Portal refused: HTTP ${STATUS:-none} $BODY"
  echo "Check the address, and make a new pairing code if this one was used or is over an hour old."
  exit 1
fi
KEY="$(printf '%s' "$BODY" | python3 -c 'import json,sys; print(json.load(sys.stdin)["key"])')"
NAME="$(printf '%s' "$BODY" | python3 -c 'import json,sys; print(json.load(sys.stdin)["name"])')"

drop
printf 'PORTAL_URL=%s\nPORTAL_APP_KEY=%s\n' "$URL" "$KEY" >> "$ENV_FILE"
chmod 600 "$ENV_FILE"
systemctl restart arena
sleep 2
systemctl is-active --quiet arena || { journalctl -u arena -n 20 --no-pager; echo "arena failed to start"; exit 1; }
# Portal passwords must not cross the network in the clear: serve ArenaHub over HTTPS on port 8443 too, with this
# server's own certificate (the Let's Encrypt one the Comms installer set up), if it has one.
IP="$(curl -4fsS --max-time 8 https://api.ipify.org 2>/dev/null || hostname -I | awk '{print $1}')"
LE="/etc/letsencrypt/live/$IP"
HTTPS_URL=""
if [ -f "$LE/fullchain.pem" ] && command -v nginx >/dev/null; then
  cat > /etc/nginx/sites-available/arenahub-https <<NGINX
# Managed by arena/use-portal.sh: ArenaHub over HTTPS (it also still answers on :8001)
server {
    listen 8443 ssl;
    ssl_certificate $LE/fullchain.pem;
    ssl_certificate_key $LE/privkey.pem;
    client_max_body_size 50m;
    location / {
        proxy_pass http://127.0.0.1:8001;
        proxy_http_version 1.1;
        proxy_set_header Host \$host;
        proxy_set_header X-Forwarded-For \$remote_addr;
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header Upgrade \$http_upgrade;
        proxy_set_header Connection \$http_connection;
        proxy_read_timeout 3600s;
        proxy_buffering off;
    }
}
NGINX
  ln -sf /etc/nginx/sites-available/arenahub-https /etc/nginx/sites-enabled/arenahub-https
  if nginx -t 2>/dev/null; then
    if systemctl is-active --quiet nginx; then systemctl reload nginx; else nginx -s reload 2>/dev/null || true; fi
    HTTPS_URL="https://$IP:8443"
    if command -v ufw >/dev/null && ufw status | grep -q "Status: active"; then ufw allow 8443/tcp >/dev/null; echo "ufw: opened 8443/tcp"; fi
  else
    rm -f /etc/nginx/sites-enabled/arenahub-https
    echo "(could not add HTTPS for ArenaHub; nginx refused the change, so it was left out)"
  fi
fi

echo
echo "  Paired as \"$NAME\". ArenaHub now signs people in with Portal accounts."
if [ -n "$HTTPS_URL" ]; then
  echo "  Open ArenaHub at $HTTPS_URL (open TCP 8443 in this server's Hetzner firewall)."
  echo "  Signing in at the plain http://$IP:8001 address would send Portal passwords unencrypted."
fi
echo "  Give people ArenaHub permissions in the Portal (Admin > Account and security > Permissions)."
