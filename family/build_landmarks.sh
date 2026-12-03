#!/bin/sh
# Build the local reader against the pinned AprilTag release. No device access.
set -eu
folder=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
build=$(mktemp -d "${TMPDIR:-/tmp}/beni-landmarks.XXXXXXXX")
trap 'rm -rf "$build"' EXIT
archive="$build/apriltag.tar.gz"
if [ "$#" -eq 1 ]; then
  cp -- "$1" "$archive"
else
  curl --fail --location --silent --show-error --max-time 30 \
    https://codeload.github.com/AprilRobotics/apriltag/tar.gz/refs/tags/v3.4.5 -o "$archive"
fi
printf '%s  %s\n' 3749f48220db78c29c375a373861f4e1f4138e5dbae3c298584e96cfcc556515 "$archive" |
  shasum -a 256 --check --status
tar -xf "$archive" -C "$build"
source="$build/apriltag-3.4.5"
cmake -S "$source" -B "$build/cmake" -DBUILD_SHARED_LIBS=OFF -DBUILD_EXAMPLES=OFF \
  -DBUILD_TESTING=OFF -DBUILD_PYTHON_WRAPPER=OFF -DCMAKE_BUILD_TYPE=Release
cmake --build "$build/cmake" --parallel 4
cc -O2 -Wall -Wextra -I "$source" "$folder/landmarks.c" "$build/cmake/libapriltag.a" -o "$build/landmarks"
mkdir -p "$folder/bin"
install -m 755 "$build/landmarks" "$folder/bin/landmarks"
