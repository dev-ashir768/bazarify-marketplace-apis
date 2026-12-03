FROM nginx:1.27-alpine
# openssl: create a temporary self-signed certificate on first boot so nginx can start (and serve
# the Let's Encrypt HTTP challenge) before the real certificate exists.
RUN apk add --no-cache openssl
COPY templates/ /etc/nginx/templates/
COPY 40-ssl-bootstrap.sh /docker-entrypoint.d/40-ssl-bootstrap.sh
RUN chmod +x /docker-entrypoint.d/40-ssl-bootstrap.sh && rm -f /etc/nginx/conf.d/default.conf
