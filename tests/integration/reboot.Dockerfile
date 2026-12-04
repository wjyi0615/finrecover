FROM finrecover-integration:local
USER root
RUN apt-get update && apt-get install -y --no-install-recommends \
    linux-image-cloud-amd64 initramfs-tools busybox kmod mount \
    && update-initramfs -u -k all \
    && chmod 0755 /app/tests/design/boot_trial.py
