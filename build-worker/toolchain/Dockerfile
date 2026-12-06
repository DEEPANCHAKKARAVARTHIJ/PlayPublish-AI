# Android toolchain base images for PlayPublish AI, built only in CI from pinned sources.
#
# The developer accepted the Android SDK license terms for this provisioning (Phase 12).
# Every download is pinned: the JDK base by registry digest, the command-line tools by the
# SHA-1 published in Google's SDK repository index, bundletool by SHA-256, and the SDK
# packages by sdkmanager's own checksum verification against that index.
#
#   toolchain       -> ANDROID_TOOLCHAIN_IMAGE (wrapped by build-worker/Dockerfile)
#   validator-base  -> ANDROID_VALIDATOR_BASE  (wrapped by artifact-validator/Dockerfile)
FROM eclipse-temurin:21-jdk-jammy@sha256:d8f38a1b0dd10ea48bfdd161614157d29ef6154ca86371446dcd54cadcda8faf AS sdk

ARG CMDLINE_TOOLS_ZIP=commandlinetools-linux-17093898_latest.zip
ARG CMDLINE_TOOLS_SHA1=004febf4fc1c08a429c3a8bb9811ce5b48c69652
ARG BUNDLETOOL_VERSION=1.18.3
ARG BUNDLETOOL_SHA256=a099cfa1543f55593bc2ed16a70a7c67fe54b1747bb7301f37fdfd6d91028e29
ENV ANDROID_SDK_ROOT=/opt/android-sdk \
    ANDROID_HOME=/opt/android-sdk

RUN apt-get update \
    && apt-get install -y --no-install-recommends unzip ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*
RUN set -eux; \
    curl -fsSL -o /tmp/cmdline-tools.zip "https://dl.google.com/android/repository/${CMDLINE_TOOLS_ZIP}"; \
    echo "${CMDLINE_TOOLS_SHA1}  /tmp/cmdline-tools.zip" | sha1sum -c -; \
    mkdir -p "$ANDROID_SDK_ROOT/cmdline-tools"; \
    unzip -q /tmp/cmdline-tools.zip -d /tmp/cmdline; \
    mv /tmp/cmdline/cmdline-tools "$ANDROID_SDK_ROOT/cmdline-tools/latest"; \
    rm -rf /tmp/cmdline /tmp/cmdline-tools.zip
RUN set -eux; \
    yes | "$ANDROID_SDK_ROOT/cmdline-tools/latest/bin/sdkmanager" --licenses > /dev/null; \
    "$ANDROID_SDK_ROOT/cmdline-tools/latest/bin/sdkmanager" --install \
        "platforms;android-36" "build-tools;36.0.0" "platform-tools"; \
    rm -rf /root/.android/cache
RUN set -eux; \
    curl -fsSL -o /opt/bundletool.jar \
        "https://github.com/google/bundletool/releases/download/${BUNDLETOOL_VERSION}/bundletool-all-${BUNDLETOOL_VERSION}.jar"; \
    echo "${BUNDLETOOL_SHA256}  /opt/bundletool.jar" | sha256sum -c -; \
    printf '#!/bin/sh\nexec java -jar /opt/bundletool.jar "$@"\n' > /usr/local/bin/bundletool; \
    chmod 0555 /usr/local/bin/bundletool
ENV PATH="/opt/android-sdk/cmdline-tools/latest/bin:/opt/android-sdk/build-tools/36.0.0:/opt/android-sdk/platform-tools:${PATH}"
RUN groupadd --gid 10001 build && useradd --uid 10001 --gid 10001 --create-home build \
    && chmod -R a+rX "$ANDROID_SDK_ROOT"

FROM sdk AS toolchain
# The wrapper (build-worker/Dockerfile) switches to UID 10001.
LABEL org.playpublish.role="android-toolchain"

FROM sdk AS validator-base
# Independent validator: the same pinned SDK tools plus Python for the validation script.
RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 \
    && rm -rf /var/lib/apt/lists/*
# The wrapper (artifact-validator/Dockerfile) switches to UID 10001.
LABEL org.playpublish.role="android-validator-base"
