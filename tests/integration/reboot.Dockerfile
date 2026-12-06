FROM finrecover-integration:local
USER root
RUN apt-get update && apt-get install -y --no-install-recommends \
    linux-image-cloud-amd64 initramfs-tools busybox kmod mount \
    && useradd --system --user-group --no-create-home --shell /usr/sbin/nologin frreader \
    && update-initramfs -u -k all \
    && chmod 0755 /app/tests/design/boot_trial.py
