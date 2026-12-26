#!/usr/bin/env bash
# Build the Parity Velocity plugin with plain javac against the Velocity jar.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
velocity=${VELOCITY_JAR:-/opt/parity/velocity/velocity.jar}
out=$here/build
rm -rf "$out" && mkdir -p "$out/classes"
javac --release 21 -proc:none -cp "$velocity" -d "$out/classes" $(find "$here/src/main/java" -name '*.java')
cp -r "$here/src/main/resources/." "$out/classes/"
jar --create --file "$out/parity-velocity-0.1.0.jar" -C "$out/classes" .
echo "$out/parity-velocity-0.1.0.jar"
