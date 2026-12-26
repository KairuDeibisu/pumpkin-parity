#!/usr/bin/env bash
# Build the Parity Fabric mod with plain javac against the Fabric 26.4.1 template.
# Minecraft 26.x ships unobfuscated, so no remapping or refmap is needed.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
template=${TEMPLATE:-/opt/parity/template}
out=$here/build
rm -rf "$out" && mkdir -p "$out/classes"
cp=$(find "$template/versions" "$template/libraries" -name '*.jar' | tr '\n' ':')
javac --release 25 -proc:none -nowarn -cp "$cp" -d "$out/classes" $(find "$here/src/main/java" -name '*.java')
cp -r "$here/src/main/resources/." "$out/classes/"
jar --create --file "$out/parity-fabric-0.1.1.jar" -C "$out/classes" .
echo "$out/parity-fabric-0.1.1.jar"
