#!/bin/bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Populate this checkout's Cargo target only. The stock launchers still
# run their normal freshness checks and own the bridge and Wine prefix.
set -eu
[[ $CARGO_TARGET_DIR == "$PWD/target" && ! -L "$CARGO_TARGET_DIR" ]]
[[ "$(git rev-parse HEAD)" == "$2" ]]
git diff-index --quiet --cached "$2" --
if [[ $1 == native ]]; then
    # build.rs writes to <source>/target/shader-replace even when Cargo's
    # target directory changes. Materialize the same pinned index separately.
    helper_root="$CARGO_TARGET_DIR/native-src"
    mkdir "$helper_root"
    git checkout-index --all --prefix="$helper_root/"
    export GIT_CEILING_DIRECTORIES="$CARGO_TARGET_DIR"
    cd "$helper_root"
    export CARGO_TARGET_DIR="$PWD/target"
    mkdir "$CARGO_TARGET_DIR"
fi
# build.rs watches this directory. Creating it during the build can dirty
# the first release and force another fat link on the launcher's check.
mkdir "$CARGO_TARGET_DIR/shader-replace"
if [[ -z ${WINMAC_HELPER_DXC:-} ]]; then
    if command -v dxc >/dev/null; then
        WINMAC_HELPER_DXC=$(command -v dxc)
    else
        # Match winmac.sh literally. Cargo tracks the spelling of DXC_LIB.
        DXC_LIB="${WINE%/*}/../lib/external/D3DMetal.framework/Versions/A/Resources/libdxcompiler.dylib"
        [[ -f "$DXC_LIB" ]]
        WINMAC_HELPER_DXC="$CARGO_TARGET_DIR/dxc-d3dmetal"
        sh tools/macos/dxc-d3dmetal.sh "$WINMAC_HELPER_DXC"
        export DXC_LIB
    fi
    export WINMAC_HELPER_DXC
fi
if [[ $1 == native ]]; then
    exec cargo build --locked --release -p winmac
fi
exec cargo build --locked --release -p winmac --target x86_64-pc-windows-gnullvm
