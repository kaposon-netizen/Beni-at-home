#!/bin/sh
set -eu
umask 077
PROJECT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
ANDROID_SDK="${ANDROID_HOME:-/opt/homebrew/share/android-commandlinetools}"
BUILD_TOOLS="$ANDROID_SDK/build-tools/36.0.0"
ANDROID_JAR="$ANDROID_SDK/platforms/android-34/android.jar"
JAVA_HOME="${JAVA_HOME:-/opt/homebrew/opt/openjdk/libexec/openjdk.jdk/Contents/Home}"
export JAVA_HOME
PATH="$JAVA_HOME/bin:$PATH"
export PATH
OUT="$PROJECT_DIR/build"
mkdir -p "$OUT/compiled" "$OUT/generated" "$OUT/classes" "$OUT/dex"
# Public LAN endpoint and certificate pin only. No pairing/robot secrets in APK.
if [ ! -f "$PROJECT_DIR/src/org/beni/home/remote/BuildConfig.java" ]; then
  cat > "$PROJECT_DIR/src/org/beni/home/remote/BuildConfig.java" <<'EOF'
package org.beni.home.remote;
public final class BuildConfig {
  public static final String SERVER_URL="http://127.0.0.1:18770";
  public static final String CERT_SHA256="";
}
EOF
fi
"$BUILD_TOOLS/aapt2" compile --dir "$PROJECT_DIR/res" -o "$OUT/compiled/resources.zip"
"$BUILD_TOOLS/aapt2" link -I "$ANDROID_JAR" --manifest "$PROJECT_DIR/AndroidManifest.xml" --java "$OUT/generated" --min-sdk-version 26 --target-sdk-version 33 -o "$OUT/base-unsigned.apk" "$OUT/compiled/resources.zip"
"$JAVA_HOME/bin/javac" --release 8 -g -classpath "$ANDROID_JAR" -d "$OUT/classes" "$PROJECT_DIR"/src/org/beni/home/remote/*.java "$OUT/generated/org/beni/home/remote/R.java"
mkdir -p "$OUT/test-classes"
"$JAVA_HOME/bin/javac" --release 8 -g -classpath "$OUT/classes" -d "$OUT/test-classes" "$PROJECT_DIR"/tests/*.java
"$JAVA_HOME/bin/java" -ea -classpath "$OUT/classes:$OUT/test-classes" org.beni.home.remote.HardwareKeyTrialCheck
"$JAVA_HOME/bin/java" -ea -classpath "$OUT/classes:$OUT/test-classes" org.beni.home.remote.HardwareKeyCommandsCheck
"$JAVA_HOME/bin/jar" cf "$OUT/classes.jar" -C "$OUT/classes" .
"$BUILD_TOOLS/d8" --lib "$ANDROID_JAR" --min-api 26 --output "$OUT/dex" "$OUT/classes.jar"
cp "$OUT/base-unsigned.apk" "$OUT/with-dex.apk"
(cd "$OUT/dex" && zip -q "$OUT/with-dex.apk" classes.dex)
KEYSTORE="${BENI_REMOTE_KEYSTORE:-$OUT/local-development.keystore}"
PASS_FILE="${BENI_REMOTE_KEYSTORE_PASS_FILE:-${KEYSTORE}.pass}"
if [ ! -f "$PASS_FILE" ]; then
  if [ -f "$KEYSTORE" ]; then
    printf '%s\n' "beni-development" > "$PASS_FILE"
  else
    printf '%s\n' "$(LC_ALL=C head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n')" > "$PASS_FILE"
  fi
  chmod 600 "$PASS_FILE"
fi
if [ ! -f "$KEYSTORE" ]; then
  "$JAVA_HOME/bin/keytool" -genkeypair -noprompt -keystore "$KEYSTORE" -storepass:file "$PASS_FILE" -keypass:file "$PASS_FILE" -alias beni-remote -keyalg RSA -keysize 2048 -validity 3650 -dname "CN=Beni Local Remote"
fi
chmod 600 "$KEYSTORE" "$PASS_FILE"
"$BUILD_TOOLS/zipalign" -f 4 "$OUT/with-dex.apk" "$OUT/aligned.apk"
"$BUILD_TOOLS/apksigner" sign --ks "$KEYSTORE" --ks-pass "file:$PASS_FILE" --out "$OUT/beni-remote.apk" "$OUT/aligned.apk"
"$BUILD_TOOLS/apksigner" verify "$OUT/beni-remote.apk"
shasum -a 256 "$OUT/beni-remote.apk"
