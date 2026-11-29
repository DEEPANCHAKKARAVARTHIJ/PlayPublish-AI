# Separate trusted image, built only on an administrator-provisioned base pinned by digest.
ARG ANDROID_VALIDATOR_BASE
FROM ${ANDROID_VALIDATOR_BASE}

COPY validate_artifact.py /usr/local/bin/playpublish-validate
RUN chmod 0555 /usr/local/bin/playpublish-validate && \
    command -v python3 && command -v bundletool && command -v apksigner && \
    command -v zipalign && command -v apkanalyzer && command -v jarsigner && command -v keytool

USER 10001:10001
WORKDIR /tmp
ENTRYPOINT ["/usr/local/bin/playpublish-validate"]
