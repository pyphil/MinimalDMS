#!/bin/sh
# Prepares the configuration and starts nginx.

set -e

# The redirect to HTTPS needs the port, unless it is the default one
if [ "${HTTPS_PORT:-443}" = 443 ]; then
    echo 'set $https_port "";' > /etc/nginx/https_port.conf
else
    echo "set \$https_port \":$HTTPS_PORT\";" > /etc/nginx/https_port.conf
fi

# Creates a self-signed certificate if there is none, so that HTTPS works at once.
# Browsers show a warning for it. To use a real certificate replace both files in
# certs/ and run: docker compose restart nginx
cd /etc/nginx/certs

if [ ! -e fullchain.pem ] && [ ! -e privkey.pem ]; then
    umask 077
    openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -subj "/CN=minimaldms" \
        -keyout privkey.pem -out fullchain.pem
fi

exec nginx -g "daemon off;"
