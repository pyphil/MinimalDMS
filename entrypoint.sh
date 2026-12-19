#!/bin/sh
# Runs at every start of the container, before the web server starts.

# Stop if a step fails, so that the app never runs with a half-prepared database.
set -e

cd /app

# First part, as root: the folders have to belong to the user "app". Then this
# script starts again as "app".
if [ "$(id -u)" = 0 ]; then
    mkdir -p db media/inbox media/data media/uploads static
    find db media static ! -user app -exec chown app:app {} + \
        || echo "Could not change the owner of db, media and static"
    export HOME=/home/app
    exec setpriv --reuid=app --regid=app --init-groups "$0" "$@"
fi

# Create or update the database tables, existing data is kept
python manage.py migrate --noinput

# Copy CSS and JavaScript of the admin to static/, nginx delivers them
python manage.py collectstatic --noinput --clear

# Create the first administrator from DJANGO_SUPERUSER_* in .env. Nothing
# happens if there already is an administrator.
python manage.py create_first_admin

# Start the web server: CMD of the Dockerfile
exec "$@"
