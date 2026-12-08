# rootcoz-mock-servers — generic, self-contained HTTPS mock servers image.
#
# Fixtures and annotations.yaml are baked into the image (never host-mounted), and
# Jenkins testReport.json files are derived at build time so the git tree stays clean.
# TLS key/cert material is generated at container startup by entrypoint.sh:
#   - private key -> /run/mock-servers-tls/key.pem (container-private, 0600)
#   - public cert + CA bundle -> /share/tls/{cert.pem,ca-bundle.crt} (shared volume)
FROM python:3.14-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        openssl curl git krb5-kdc krb5-admin-server krb5-user libgssapi-krb5-2 libkrb5-3 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /app/requirements.txt
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        gcc libc6-dev libkrb5-dev pkg-config \
    && pip install --no-cache-dir -r /app/requirements.txt \
    && apt-get purge -y --auto-remove gcc libc6-dev libkrb5-dev pkg-config \
    && rm -rf /var/lib/apt/lists/*

COPY app.py serve.py derive-testreport.py annotations.yaml entrypoint.sh build-git-repos.sh /app/
COPY tls/build-tls.sh /app/tls/build-tls.sh
COPY krb5/init-kdc.sh /app/krb5/init-kdc.sh
COPY checks /app/checks
COPY fixtures /app/fixtures

RUN chmod +x /app/entrypoint.sh /app/build-git-repos.sh /app/tls/build-tls.sh /app/krb5/init-kdc.sh \
    && python /app/derive-testreport.py /app/fixtures \
    && /app/build-git-repos.sh

CMD ["/app/entrypoint.sh"]
