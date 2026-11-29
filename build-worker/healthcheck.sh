#!/bin/sh
set -eu
. /opt/playpublish/toolchain.lock
test "$(java -version 2>&1 | sed -n '1s/.*version \"\([0-9]*\).*/\1/p')" = "$jdk_major"
test -x "$ANDROID_SDK_ROOT/build-tools/$build_tools/zipalign"
test -d "$ANDROID_SDK_ROOT/platforms/android-$android_platform"
command -v bundletool >/dev/null 2>&1
bundletool version 2>&1 | grep -F "$bundletool" >/dev/null
