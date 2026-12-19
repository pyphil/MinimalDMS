#!/bin/sh
# Creates a self-signed certificate if there is none, so that HTTPS works at once.
# Browsers show a warning for it. To use a real certificate replace both files in
# certs/ and run: docker compose restart nginx
set -e

cd /etc/nginx/certs

if [ ! -e fullchain.pem ] && [ ! -e privkey.pem ]; then
    umask 077
    openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -subj "/CN=minimaldms" \
        -keyout privkey.pem -out fullchain.pem
fi

exec nginx -g "daemon off;"
