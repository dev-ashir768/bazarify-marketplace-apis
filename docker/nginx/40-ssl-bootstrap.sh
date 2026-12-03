#!/bin/sh
# Runs before nginx starts (official image entrypoint hook).
#  1. No certificate yet for $API_DOMAIN -> create a short-lived self-signed one so nginx can start.
#     docker/init-letsencrypt.sh then replaces it with a real Let's Encrypt certificate.
#  2. Reload nginx every 12h so renewed certificates (certbot service) are picked up.
set -eu

: "${API_DOMAIN:?API_DOMAIN must be set (e.g. api.bazarify.app)}"
live="/etc/letsencrypt/live/$API_DOMAIN"

if [ ! -f "$live/fullchain.pem" ]; then
    echo "ssl-bootstrap: no certificate for $API_DOMAIN yet, creating a temporary self-signed one"
    mkdir -p "$live"
    openssl req -x509 -nodes -newkey rsa:2048 -days 3 \
        -keyout "$live/privkey.pem" -out "$live/fullchain.pem" -subj "/CN=$API_DOMAIN" 2>/dev/null
fi

(while :; do sleep 43200; nginx -s reload; done) &
