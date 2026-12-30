#!/usr/bin/env bash
# raw-dec 交叉构建（Linux/macOS 上产出 Windows x64 单文件 exe）
#
# 为什么不用 MSVC（build.ps1 那条路）：主项目是 `cargo build`，为了一个 2MB 组件
# 在每台开发机/CI 上装 VS C++ 工具链不划算；交叉编译一条命令就能出同样的东西。
#
# 产物：dist/rawcodec/raw-dec.exe —— **单文件静态链**（LibRaw + zlib 全进 exe，
# 只依赖系统 UCRT），因此不需要 libraw-*.dll，也不用管工作目录。
#
# 需要：
#   - llvm-mingw（下载后解压即可，自带 clang/libc++/lld/windres）
#     https://github.com/mstorsjo/llvm-mingw/releases  → llvm-mingw-*-ucrt-ubuntu-22.04-x86_64.tar.xz
#   - LibRaw 源码（默认 0.22.3）与 zlib 源码（默认 1.3.1），脚本会自动下载
#
# 用法：
#   LLVM_MINGW=/path/to/llvm-mingw-20261215-ucrt-ubuntu-22.04-x86_64 ./build.sh
#
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
WORK="${WORK:-$HERE/.build}"
LIBRAW_VER="${LIBRAW_VER:-0.22.3}"
ZLIB_VER="${ZLIB_VER:-1.3.1}"
OUT="$HERE/dist/rawcodec"

: "${LLVM_MINGW:?请设置 LLVM_MINGW 指向解压后的 llvm-mingw 目录}"
export PATH="$LLVM_MINGW/bin:$PATH"
CXX="x86_64-w64-mingw32-clang++"
AR="x86_64-w64-mingw32-ar"
STRIP="x86_64-w64-mingw32-strip"

mkdir -p "$WORK" "$OUT"

# ---- 1. zlib（LibRaw 解 DNG deflate 需要；交叉环境下不能用宿主 zlib）----
if [ ! -f "$WORK/zlib-$ZLIB_VER/libz.a" ]; then
  echo "==> zlib $ZLIB_VER"
  curl -sL "https://github.com/madler/zlib/releases/download/v$ZLIB_VER/zlib-$ZLIB_VER.tar.gz" \
    | tar xz -C "$WORK"
  ( cd "$WORK/zlib-$ZLIB_VER" && $CXX -O2 -c adler32.c compress.c crc32.c deflate.c \
      gzclose.c gzlib.c gzread.c gzwrite.c infback.c inffast.c inflate.c inftrees.c \
      trees.c uncompr.c zutil.c && $AR rcs libz.a *.o )
fi

# ---- 2. LibRaw 静态库（关掉 jpeg/lcms/openmp：少依赖 = 单文件可能）----
if [ ! -f "$WORK/LibRaw-$LIBRAW_VER/lib/.libs/libraw.a" ]; then
  echo "==> LibRaw $LIBRAW_VER"
  curl -sL "https://www.libraw.org/data/LibRaw-$LIBRAW_VER.tar.gz" | tar xz -C "$WORK"
  ( cd "$WORK/LibRaw-$LIBRAW_VER" && ./configure --host=x86_64-w64-mingw32 \
      CC=x86_64-w64-mingw32-clang CXX=x86_64-w64-mingw32-clang++ \
      CPPFLAGS="-I$WORK/zlib-$ZLIB_VER" LIBS="$WORK/zlib-$ZLIB_VER/libz.a" \
      --disable-shared --disable-examples --disable-jpeg --disable-lcms --disable-openmp \
      >/dev/null && make -j"$(nproc)" >/dev/null )
fi

# ---- 3. 编译外壳 ----
echo "==> raw-dec"
$CXX -std=c++17 -O2 -static -I "$WORK/LibRaw-$LIBRAW_VER" "$HERE/main.cpp" \
  "$WORK/LibRaw-$LIBRAW_VER/lib/.libs/libraw.a" "$WORK/zlib-$ZLIB_VER/libz.a" \
  -lws2_32 -lshell32 -o "$OUT/raw-dec.exe"
$STRIP "$OUT/raw-dec.exe"

# ---- 4. 自检：不得依赖任何第三方 DLL ----
echo "==> 依赖检查（应只有 api-ms-win-crt-* / KERNEL32 / WS2_32）"
x86_64-w64-mingw32-objdump -p "$OUT/raw-dec.exe" | grep "DLL Name" | sort -u

SIZE=$(stat -c%s "$OUT/raw-dec.exe")
echo "==> 产物：$OUT/raw-dec.exe  $SIZE 字节"
sha256sum "$OUT/raw-dec.exe"
cat <<'TIP'

下一步（发布）：
  gh release create rawcodec-1.0 dist/rawcodec/raw-dec.exe \
    --repo howforever2000/PhotoMangementSys --title "RAW 解码组件 1.0"
然后把上面的 **字节数与 sha256** 回填到 src-tauri/src/model_dl.rs 的 RAW_CODEC
（expect_min 同时是精确长度，pin.sha256 用于完整性校验）。
TIP
