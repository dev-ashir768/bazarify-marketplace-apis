#!/bin/sh
# One-time on the VPS, after DNS for $API_DOMAIN points at it and the stack is up:
#
#   sh docker/init-letsencrypt.sh
#
# Replaces nginx's temporary self-signed certificate with a real Let's Encrypt one. Renewal is
# automatic afterwards (certbot service every 12h + nginx reloads every 12h).
# By running this you accept the Let's Encrypt Subscriber Agreement for your domain.
set -eu
cd "$(dirname "$0")/.."

# shellcheck disable=SC1090
[ -f "${ENV_FILE:-.env}" ] && . "${ENV_FILE:-.env}"
: "${API_DOMAIN:?set API_DOMAIN in .env}"
: "${LETSENCRYPT_EMAIL:?set LETSENCRYPT_EMAIL in .env (expiry notices)}"
staging_flag=""
[ "${LETSENCRYPT_STAGING:-0}" = "1" ] && staging_flag="--staging"  # test without rate limits

echo "Removing temporary certificate for $API_DOMAIN..."
docker compose exec -T nginx sh -c "rm -rf /etc/letsencrypt/live/$API_DOMAIN /etc/letsencrypt/archive/$API_DOMAIN /etc/letsencrypt/renewal/$API_DOMAIN.conf"

echo "Requesting certificate..."
docker compose run --rm --entrypoint certbot certbot certonly --webroot -w /var/www/certbot \
    -d "$API_DOMAIN" --email "$LETSENCRYPT_EMAIL" --agree-tos --no-eff-email --non-interactive $staging_flag

docker compose exec -T nginx nginx -s reload
echo "Done: https://$API_DOMAIN"
