#!/usr/bin/env bash
# Build the Trino plugin of Apache Ranger 2.4.0 for the checks (run.sh, its Ranger phase): no
# binary of it is published, so it is built from the sources of the release (plugin-trino and
# its shim, against Trino 377) in a Maven container, the other Ranger modules taken from Maven
# Central; then laid out as Ranger's own distribution lays it out: the shim and the class
# loader in the plugin's directory with the libraries the shim needs (the list of Ranger's
# assembly, distro/src/main/assembly/plugin-trino.xml), the plugin and its dependencies in
# ranger-trino-plugin-impl/ (without Trino's SPI, which Trino provides).
#
#   integration/trace/ranger/build-v24.sh DIR      # then RANGER24_PLUGIN=DIR/plugin-ranger
#
# DIR keeps the sources and Maven's cache, so that a second build is fast; the plugin directory
# must not exist yet.
set -euo pipefail
D="${1:?a directory for the sources, the Maven cache and the plugin}"
P="$D/plugin-ranger"
[ ! -e "$P" ] || { echo "$P exists: remove it first" >&2; exit 1; }
mkdir -p "$D"
[ -d "$D/src" ] || git clone -q --depth 1 --branch release-ranger-2.4.0 \
  https://github.com/apache/ranger.git "$D/src"
skip="-DskipTests -Drat.skip=true -Dcheckstyle.skip=true -Dpmd.skip=true -Dspotbugs.skip=true -Denforcer.skip=true"
docker run --rm -m 2g -v "$D/src:/src" -v "$D/m2:/root/.m2" -w /src \
  maven:3.9-eclipse-temurin-11 bash -c "
    set -e
    mvn -B -q $skip -N install
    mvn -B -q $skip -pl plugin-trino,ranger-trino-plugin-shim package
    mvn -B -q -pl plugin-trino dependency:copy-dependencies -DincludeScope=runtime \
      -DexcludeArtifactIds=trino-spi -DoutputDirectory=/src/plugin-trino/target/deps
    mvn -B -q -pl ranger-trino-plugin-shim dependency:copy-dependencies -DincludeScope=runtime \
      -DexcludeArtifactIds=trino-spi -DoutputDirectory=/src/ranger-trino-plugin-shim/target/deps
  " >"$D/build.log" 2>&1
mkdir -p "$P/ranger-trino-plugin-impl"
cp "$D/src/ranger-trino-plugin-shim/target/ranger-trino-plugin-shim-2.4.0.jar" "$P/"
cp "$D/m2/repository/org/apache/ranger/ranger-plugin-classloader/2.4.0/ranger-plugin-classloader-2.4.0.jar" "$P/"
shim="$D/src/ranger-trino-plugin-shim/target/deps"
for lib in guice guava aopalliance bootstrap log log-manager configuration validation-api \
    javax.inject bval-jsr slf4j-api slf4j-simple javax.annotation-api jackson-core; do
  cp "$shim/$lib"-[0-9]*.jar "$P/"
done
cp "$D/src/plugin-trino/target/ranger-trino-plugin-2.4.0.jar" "$P/ranger-trino-plugin-impl/"
cp "$D/src/plugin-trino/target/deps/"*.jar "$P/ranger-trino-plugin-impl/"
echo "$P: $(ls "$P/ranger-trino-plugin-impl" | wc -l | tr -d ' ') jars in ranger-trino-plugin-impl"
