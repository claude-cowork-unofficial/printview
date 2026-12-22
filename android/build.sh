#!/usr/bin/env bash
# App id is dev.printview.app (since 2.35). Older ids (dev.printwatch, dev.printview) were signed with keys that are lost.
# KEEP printview.keystore (password: printview). Every update must be signed with it.
# Builds PrintWatch.apk with the plain Android build tools (no Gradle, no Google downloads).
# Debian/Ubuntu: sudo apt install aapt apksigner zipalign dalvik-exchange android-sdk-platform-23 default-jdk
set -euo pipefail
cd "$(dirname "$0")"
JAR=/usr/lib/android-sdk/platforms/android-23/android.jar
OUT=build
rm -rf "$OUT"; mkdir -p "$OUT/gen" "$OUT/obj" "$OUT/assets"

# The 3D viewer is shared with the web link: lift it out of camview/page.html
{ cat assets-src/viewer3d.head.html
  sed -n '/^\/\/ VIEWER3D-BEGIN/,/^\/\/ VIEWER3D-END/p' ../camview/page.html
  cat assets-src/viewer3d.tail.html; } > "$OUT/assets/viewer3d.html"
grep -q "window.PV3D" "$OUT/assets/viewer3d.html" || { echo "viewer not found in page.html"; exit 1; }

aapt package -f -m -J "$OUT/gen" -M AndroidManifest.xml -S res -I "$JAR"
javac -nowarn -Xlint:-options -source 8 -target 8 -encoding UTF-8 -bootclasspath "$JAR" \
      -d "$OUT/obj" $(find src "$OUT/gen" -name '*.java')
dalvik-exchange --dex --output="$OUT/classes.dex" "$OUT/obj"
# Private builds only, never committed, left out with PUBLIC=1: this home's pairing code and Pi address
if [[ -z "${PUBLIC:-}" ]]; then
  [[ -f pairing.local ]] && cp pairing.local "$OUT/assets/pairing.txt"
  [[ -f home.local ]] && cp home.local "$OUT/assets/home.txt"
fi
aapt package -f -M AndroidManifest.xml -S res -A "$OUT/assets" -I "$JAR" --rename-manifest-package dev.printview.app -F "$OUT/unsigned.apk"
(cd "$OUT" && aapt add unsigned.apk classes.dex)
zipalign -f 4 "$OUT/unsigned.apk" "$OUT/aligned.apk"

# Your own signing key. Keep printwatch.keystore: updates must be signed with the same key.
if [[ ! -f printview.keystore ]]; then
  keytool -genkeypair -keystore printview.keystore -storetype pkcs12 -storepass printview -keypass printview \
          -alias printview -keyalg RSA -keysize 3072 -validity 18250 -dname "CN=PrintView"
fi
apksigner sign --ks printview.keystore --ks-pass pass:printview --ks-key-alias printview \
               --out PrintWatch.apk "$OUT/aligned.apk"
apksigner verify --print-certs PrintWatch.apk | head -3
ls -la PrintWatch.apk
