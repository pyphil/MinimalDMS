FROM python:3.12-slim-trixie

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1

# Text recognition, preview images, translations and the login with Kerberos
# (see LDAP_KERBEROS_REALM in .env.example)
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        tesseract-ocr tesseract-ocr-deu poppler-utils gettext \
        krb5-user ldap-utils libsasl2-modules-gssapi-mit \
    && rm -rf /var/lib/apt/lists/*

RUN useradd --uid 1000 --create-home app

WORKDIR /app

# Separate step, so that changes of the code don't install all packages again
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
# The compiled translations are not in git
RUN find locale -name '*.po' -execdir msgfmt -o django.mo {} \; \
    && chmod +x entrypoint.sh

EXPOSE 8000
ENTRYPOINT ["/app/entrypoint.sh"]
# One process, because the text recognition and SQLite don't need more. The
# threads answer requests at the same time.
CMD ["gunicorn", "minimalDMS.wsgi", "--bind=0.0.0.0:8000", "--workers=1", "--threads=8", \
     "--timeout=120", "--graceful-timeout=60", "--worker-tmp-dir=/dev/shm", \
     "--no-control-socket", "--access-logfile=-"]
