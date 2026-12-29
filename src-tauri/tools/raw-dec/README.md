# raw-dec · RAW 解码组件（可选，约 2MB）

主程序的**可选**组件：把相机 RAW 去马赛克成 8bit sRGB，供放大/导出/调色前级使用。
不装也能看图 —— 相册走 `raw_probe` 抽相机内嵌的 JPEG 预览（常驻 0 体积）。

## 为什么单独一个仓库目录、单独一个发布通道

- **崩溃隔离**：LibRaw 是 C++ 解析器，坏文件可能段错误。独立进程崩了只是这次解码失败，
  不会带走整个窗口（`thumbnail.rs` 的栈溢出事故 BUG-2026-1023-009 是前车之鉴）。
- **换季不用发整包**：新机身支持通常只是换个 LibRaw 版本 → 只重发本组件。
- **许可干净**：LibRaw 双许可（LGPL-2.1 / CDDL-1.0），独立进程内链接，主包不必论证可重链接。

## 构建（Windows x64）

**推荐：交叉构建（Linux/macOS，一条命令，产物是单文件）**

```bash
LLVM_MINGW=/path/to/llvm-mingw-*-ucrt-ubuntu-22.04-x86_64 ./build.sh
```

脚本会下载 zlib + LibRaw 源码 → 用 llvm-mingw 的 `x86_64-w64-mingw32-clang++`
`-static` 编成**单文件 exe**（LibRaw + zlib 全进二进制，只依赖系统 UCRT），
strip 后约 **1.5 MB**，并打印依赖检查与 sha256。

**备选：MSVC**

```powershell
# 需要：VS 2022 (MSVC) + PowerShell 5+
.\build.ps1
```

注意 build.ps1 走的是 DLL 版 LibRaw（`raw-dec.exe` + `libraw.dll` 两个文件）；
实际发布以 build.sh 的单文件版为准（`model_dl.rs` 的 `RAW_CODEC` 只登记一个文件）。

## 发布

```bash
gh release create rawcodec-1.0 dist/rawcodec/raw-dec.exe \
  --repo howforever2000/PhotoMangementSys --title "RAW 解码组件 1.0" --notes "LibRaw 0.22.3 静态单文件"
```

然后把 `build.sh` 打印的 **字节数与 sha256** 回填到
`src-tauri/src/model_dl.rs` 的 `RAW_CODEC`（`pin: None` → `Some(HfPin { … })`），
否则只能挡「错误页/半包」，挡不住「同尺寸损坏」。

## 命令行契约（主程序按这个调，别改）

```
raw-dec --in <file> --out <file.ppm> [--bps 8|16]
raw-dec --version
```

- 成功：退出码 0，stdout 打一行 JSON（`{"make":…,"model":…,"width":…,"height":…}`），像素写进 PPM（P6）。
- 失败：退出码非 0，**stderr 给用户可读的中文原因**（主程序原样转给 UI）。
- 朝向：固定 `user_flip=0` 输出**未转正**像素，转正由 Rust 侧 `exif_orient` 统一做。
  两边都转会得到「只在竖拍照片上复现」的倒图。

## 限制

- Nikon HE / HE\*（Z8/Z9/Z6III）LibRaw 官方只支持 standard compression，解不了。
- 只出 8bit sRGB（`output_bps=8`、`output_color=1`），不做 16bit 线性工作流。
