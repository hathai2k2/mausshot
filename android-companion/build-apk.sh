#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
REAL_HOME="$(getent passwd "$(id -un)" 2>/dev/null | cut -d: -f6 || echo "$HOME")"
SDK_DIR="${ANDROID_HOME:-}"
if [ -z "$SDK_DIR" ] || [ ! -d "$SDK_DIR" ]; then
  if [ -d "$HOME/Android/Sdk" ]; then
    SDK_DIR="$HOME/Android/Sdk"
  elif [ -d "$REAL_HOME/Android/Sdk" ]; then
    SDK_DIR="$REAL_HOME/Android/Sdk"
  fi
fi
BUILD_TOOLS="${BUILD_TOOLS:-$(ls -1d "$SDK_DIR/build-tools"/* 2>/dev/null | sort -V | tail -n1)}"
PLATFORM_JAR="${PLATFORM_JAR:-$SDK_DIR/platforms/android-34/android.jar}"
if [ ! -f "$PLATFORM_JAR" ]; then
  PLATFORM_JAR="$(ls -1 "$SDK_DIR/platforms"/android-*/android.jar 2>/dev/null | sort -V | tail -n1)"
fi

JAVA_BIN="$(command -v java || echo /snap/android-studio/current/jbr/bin/java)"
JAVAC_BIN="$(command -v javac || echo /snap/android-studio/current/jbr/bin/javac)"
KEYTOOL_BIN="$(command -v keytool || echo /snap/android-studio/current/jbr/bin/keytool)"
export JAVA_HOME="$(cd "$(dirname "$JAVA_BIN")/.." && pwd)"
export PATH="$JAVA_HOME/bin:$PATH"

AAPT2="$BUILD_TOOLS/aapt2"
D8="$BUILD_TOOLS/d8"
ZIPALIGN="$BUILD_TOOLS/zipalign"
APKSIGNER="$BUILD_TOOLS/apksigner"

KEYSTORE="$SCRIPT_DIR/mausmirror-release.jks"
if [ ! -f "$KEYSTORE" ]; then
  "$KEYTOOL_BIN" -genkeypair \
    -v \
    -keystore "$KEYSTORE" \
    -storepass mausmirror150 \
    -keypass mausmirror150 \
    -alias mausmirror \
    -keyalg RSA \
    -keysize 2048 \
    -validity 10000 \
    -dname "CN=MausMirror, OU=MausShot, O=hathai2k2, L=VN, S=VN, C=VN" >/dev/null 2>&1
fi

build_flavor() {
  local flavor="$1"       # lite | full
  local manifest="$2"
  local extra_src="$3"
  local extra_res="$4"
  local out_apk="$5"

  local bdir="$SCRIPT_DIR/build/$flavor"
  rm -rf "$bdir"
  mkdir -p "$bdir/res-merged" "$bdir/gen" "$bdir/classes" "$bdir/dex"

  cp -r "$SCRIPT_DIR/res"/* "$bdir/res-merged/"
  if [ -n "$extra_res" ] && [ -d "$extra_res" ]; then
    cp -r "$extra_res"/* "$bdir/res-merged/"
  fi

  "$AAPT2" compile --dir "$bdir/res-merged" -o "$bdir/res.zip"
  "$AAPT2" link \
    -I "$PLATFORM_JAR" \
    --manifest "$manifest" \
    --java "$bdir/gen" \
    --auto-add-overlay \
    -o "$bdir/unaligned.apk" \
    "$bdir/res.zip"

  local java_files
  java_files="$(find "$SCRIPT_DIR/src" "$extra_src" "$bdir/gen" -name "*.java")"
  "$JAVAC_BIN" \
    --release 11 \
    -classpath "$PLATFORM_JAR" \
    -d "$bdir/classes" \
    $java_files

  local class_files
  class_files="$(find "$bdir/classes" -name "*.class")"
  "$D8" \
    --min-api 26 \
    --lib "$PLATFORM_JAR" \
    --output "$bdir/dex" \
    $class_files

  (
    cd "$bdir/dex"
    zip -q -u "$bdir/unaligned.apk" classes.dex
  )

  "$ZIPALIGN" -f -p 4 "$bdir/unaligned.apk" "$bdir/aligned.apk"

  "$APKSIGNER" sign \
    --ks "$KEYSTORE" \
    --ks-pass pass:mausmirror150 \
    --key-pass pass:mausmirror150 \
    --ks-key-alias mausmirror \
    --out "$out_apk" \
    "$bdir/aligned.apk"

  rm -f "$out_apk.idsig"
  echo "Built [$flavor]: $out_apk ($(stat -c%s "$out_apk") bytes)"
}

build_flavor "lite" "$SCRIPT_DIR/AndroidManifest-lite.xml" "$SCRIPT_DIR/src-lite" "" "$ROOT_DIR/mausmirror-lite.apk"
build_flavor "full" "$SCRIPT_DIR/AndroidManifest.xml" "$SCRIPT_DIR/src-full" "$SCRIPT_DIR/res-full" "$ROOT_DIR/mausmirror-companion.apk"

rm -rf "$SCRIPT_DIR/build"
ls -lh "$ROOT_DIR/mausmirror-lite.apk" "$ROOT_DIR/mausmirror-companion.apk"
