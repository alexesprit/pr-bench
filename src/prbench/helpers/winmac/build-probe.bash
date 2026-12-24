#!/bin/bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Standalone build interface for the Wine/Metal 4 health probe.
set -euo pipefail
src=$(dirname "$0")
exe=probe.exe
dll=x86_64-windows/prbench.dll
lib=x86_64-unix/prbench.so

clang -arch x86_64 -mmacosx-version-min=26.0 -dynamiclib -fobjc-arc \
    -framework Metal -framework Foundation "$src/probe.m" -o "$lib"
cc=x86_64-w64-mingw32-gcc
"$cc" -O2 -o "$exe" "$src/probe.c"
"$cc" -O2 -DSTUB -shared -o "$dll" "$src/probe.c"

# Mark a PE stub in the format expected by Wine. Adapted from the pinned
# WinMac tools/macos/metal-bridge.sh. See NOTICE and UPSTREAM-NOTICE.
pe_offset=$(od -An -t u4 -j 60 -N 4 "$dll" | tr -d ' ')
if [[ ! $pe_offset =~ ^[0-9]+$ ]] || (( pe_offset < 96 )); then
    echo "invalid probe DLL stub" >&2
    exit 1
fi
{ printf 'Wine builtin DLL'; head -c 16 /dev/zero; } |
    dd of="$dll" bs=1 seek=64 conv=notrunc 2>/dev/null
