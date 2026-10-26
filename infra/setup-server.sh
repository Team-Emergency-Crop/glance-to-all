#!/usr/bin/env bash
# One-time privileged setup; does not restart Docker or modify other nginx sites.
set -euo pipefail
cd "$(dirname "$0")/.."
if [[ $EUID -ne 0 ]]; then
  echo "Run with sudo: sudo bash $PWD/infra/setup-server.sh" >&2
  exit 1
fi

getent passwd gta_deploy >/dev/null
getent group docker >/dev/null
command -v certbot >/dev/null
nginx -t

site=/etc/nginx/sites-available/glance-to-all
enabled=/etc/nginx/sites-enabled/glance-to-all
backup=$(mktemp)
had_site=false
had_link=false
if [[ -e "$site" ]]; then
  cp -a "$site" "$backup"
  had_site=true
fi
if [[ -L "$enabled" ]]; then
  test "$(readlink -f "$enabled")" = "$site"
  had_link=true
else
  test ! -e "$enabled"
fi
restore() {
  if [[ "$had_site" == true ]]; then cp -a "$backup" "$site"; else rm -f "$site"; fi
  if [[ "$had_link" == false ]]; then rm -f "$enabled"; fi
}
cleanup() {
  status=$?
  if [[ "$status" -ne 0 ]]; then
    restore
    nginx -t && systemctl reload nginx || true
  fi
  rm -f "$backup"
}
trap cleanup EXIT

# A separate HTTP challenge site and certificate leave other sites/certs intact.
if [[ ! -r /etc/letsencrypt/live/gta.cspc.me/fullchain.pem ]]; then
  mkdir -p /var/www/glance-to-all-acme
  cat > "$site" <<'NGINX'
server {
    listen 80;
    server_name gta.cspc.me;
    location ^~ /.well-known/acme-challenge/ {
        root /var/www/glance-to-all-acme;
    }
    location / { return 503; }
}
NGINX
  ln -sfn "$site" "$enabled"
  nginx -t
  systemctl reload nginx
  # Uses the existing Certbot account; does not register a new account or alter its terms.
  certbot certonly --webroot -w /var/www/glance-to-all-acme \
    --cert-name gta.cspc.me -d gta.cspc.me --non-interactive --keep-until-expiring
fi

install -m 644 infra/nginx/gta.cspc.me.conf "$site"
ln -sfn "$site" "$enabled"
nginx -t
systemctl reload nginx

install -d /etc/letsencrypt/renewal-hooks/deploy
cat > /etc/letsencrypt/renewal-hooks/deploy/glance-to-all-nginx <<'HOOK'
#!/bin/sh
if [ "$RENEWED_LINEAGE" = /etc/letsencrypt/live/gta.cspc.me ]; then
    nginx -t && systemctl reload nginx
fi
HOOK
chmod 755 /etc/letsencrypt/renewal-hooks/deploy/glance-to-all-nginx
usermod -aG docker gta_deploy
echo 'nginx configured for gta.cspc.me. Reconnect SSH to activate Docker group access.'
