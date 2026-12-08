#!/usr/bin/env bash
# Rebuild ../flashloader.o and ../flashloader.ld from openmv_rt_bootloader, without a commit to
# it: the pinned upstream commit, bl_omv_hooks.patch applied in a throwaway copy, built with
# this directory's Makefile.
#
#   ./build.sh [UPSTREAM]   UPSTREAM: a clone or URL of openmv_rt_bootloader
#                           (default: https://github.com/openmv/openmv_rt_bootloader)
#   CROSS=<prefix>          the toolchain (default: the SDK's, ~/openmv-sdk-1.6.0/gcc/bin/
#                           arm-none-eabi-, the one the shipped object was built with)
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
OUT="$(dirname "$HERE")"
UPSTREAM="${1:-https://github.com/openmv/openmv_rt_bootloader}"
COMMIT=1775034f564041771156c372dcafa46646615384
CROSS="${CROSS:-$HOME/openmv-sdk-1.6.0/gcc/bin/arm-none-eabi-}"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
git clone -q "$UPSTREAM" "$TMP/src"
git -C "$TMP/src" -c advice.detachedHead=false checkout -q "$COMMIT"
git -C "$TMP/src" apply "$HERE/bl_omv_hooks.patch"
FL="$TMP/src/evkbmimxrt1060_flashloader"
make -s -C "$FL" -f "$HERE/Makefile" CROSS="$CROSS" BUILD="$TMP/build" -j"$(nproc)" reloc
"${CROSS}objcopy" --strip-debug "$TMP/build/flashloader-reloc.o" "$OUT/flashloader.o"
{
  echo "/* openmv-ota: openmv_rt_bootloader's middleware/mcu-boot/MIMXRT1062_ram_flashloader.ld, but"
  echo " * for MCUXpresso's libcr_newlib_none.a in the GROUP (its no-semihosting stubs: a GNU toolchain"
  echo " * has none, and libnosys gives the same). Links flashloader.o with the project's"
  echo " * boot_verify.o (openmv_ota.build.sbl). */"
  grep -v '^  libcr_newlib_none.a$' "$FL/middleware/mcu-boot/MIMXRT1062_ram_flashloader.ld"
} > "$OUT/flashloader.ld"
echo "built $OUT/flashloader.o and flashloader.ld from $COMMIT + bl_omv_hooks.patch"
