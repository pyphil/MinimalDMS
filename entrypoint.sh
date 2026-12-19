#!/bin/sh
# Runs as root at every start of the container, before the web server starts.

# Stop if a step fails, so that the app never runs with a half-prepared database.
set -e

cd /home/app/webapp

# Folders for the database and the documents
mkdir -p db media/inbox media/data

# Create or update the database tables, existing data is kept
python3 manage.py migrate --noinput

# Copy CSS and JavaScript of the admin to static/
python3 manage.py collectstatic --noinput

# Create the first administrator from DJANGO_SUPERUSER_* in .env. Nothing
# happens if there already is an administrator.
python3 manage.py create_first_admin

# This script runs as root, but the web server as "app" has to write these
chown -R app:app db media || echo "Could not change the owner of db and media"
