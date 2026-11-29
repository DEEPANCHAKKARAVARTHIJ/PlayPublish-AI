# Android worker image

This is a reproducible wrapper around an administrator-provisioned Android toolchain image. Build it with an immutable `ANDROID_TOOLCHAIN_IMAGE` reference containing `@sha256:...`; supply a base image that already contains the versions listed in `toolchain.lock`. The Docker build verifies the JDK, SDK platform, Build Tools and bundletool. It does not download packages or accept licenses.

```powershell
docker build --build-arg ANDROID_TOOLCHAIN_IMAGE=registry.example/android@sha256:<approved-digest> -t playpublish-android-worker:local build-worker
```

Linux uses the same command. Record the approved base image digest and the toolchain lock in deployment configuration. Keep the build worker image separate from the trusted validator image. The API starts it as UID 10001 with a read-only root, bounded tmpfs workspace, CPU/memory/PID limits, no host mounts or Docker socket, and a Gradle cache scoped to the exact application and source commit.

The default worker network is `none`. For dependency fetching, an administrator may create a dedicated Docker network with a deny-by-default egress policy and explicit approved Maven/Google artifact endpoints, then set `BUILD_WORKER_NETWORK=restricted:<network-name>`. Do not use Docker's unrestricted `bridge` network. The API will not create or configure this network automatically.

Never mount signing keys or publishing credentials into this image. Signing happens in the trusted backend boundary after the untrusted build container exits. Use a separate trusted validator image and keep both images pinned by digest. Verify workspace cleanup, orphan recovery, daemon health and artifact storage quota in the deployment before accepting production signing requests.

The repository does not contain the administrator's SDK image, tool binaries, licenses, or a claimed reproducible image digest. To run the actual GitHub Actions acceptance job, define repository variables `ANDROID_FIXTURE_REPOSITORY` (public Android project), `ANDROID_FIXTURE_COMMIT_SHA` (exact 40-character commit), `ANDROID_TOOLCHAIN_IMAGE` (pre-provisioned digest-pinned SDK/JDK/bundletool image) and `ANDROID_VALIDATOR_BASE` (pre-provisioned digest-pinned image containing the validator toolchain). CI builds both wrapper Dockerfiles, then runs real repository acquisition, static analysis, APK/AAB generation, test-only signing, signature/certificate verification, checksum download and persistence checks. The job is skipped when those variables are absent; a skipped run is not a validated build.
