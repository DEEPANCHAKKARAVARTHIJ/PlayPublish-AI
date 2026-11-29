# Build only from an administrator-provisioned image pinned by immutable sha256 digest.
# This Dockerfile installs no SDK packages and accepts no Android SDK licenses.
ARG ANDROID_TOOLCHAIN_IMAGE
FROM ${ANDROID_TOOLCHAIN_IMAGE}
ARG TOOLCHAIN_LOCK_SHA256

ENV ANDROID_SDK_ROOT=/opt/android-sdk \
    ANDROID_HOME=/opt/android-sdk \
    GRADLE_OPTS="-Dorg.gradle.daemon=false -Dorg.gradle.parallel=false"

COPY --chown=10001:10001 toolchain.lock /opt/playpublish/toolchain.lock
COPY --chown=10001:10001 healthcheck.sh /opt/playpublish/healthcheck.sh
RUN test "$(sha256sum /opt/playpublish/toolchain.lock | cut -d' ' -f1)" = "$TOOLCHAIN_LOCK_SHA256" && \
    chmod 0555 /opt/playpublish/healthcheck.sh && /opt/playpublish/healthcheck.sh
LABEL org.playpublish.toolchain-lock-sha256="$TOOLCHAIN_LOCK_SHA256"

USER 10001:10001
WORKDIR /workspace
HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=2 CMD /opt/playpublish/healthcheck.sh
