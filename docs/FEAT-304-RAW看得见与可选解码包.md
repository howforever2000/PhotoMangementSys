# FEAT-304 · RAW 照片「看得见」+ 可选解码包（创意工坊可装）

> 状态：已实现（L0 + L1 代码全部落地，二进制资产待 Windows 机器跑 `tools/raw-dec/build.ps1` 产出）
> 关联：`docs/创意工坊链路与分层-设计定稿.md` 第八节（**不推翻**：仍不做 16bit 线性工作流）、FEAT-163（当年定「RAW 不考虑」）、FEAT-168（创意工坊三层 IA）

## 1. 问题与结论

用户的问题不是「支持 RAW」，而是两句话：

1. 相册里 `.ARW / .CR3 / .NEF` **得看得见、筛得到**（现在扫描直接不收，或者收了显示白块）；
2. **不能为了这个把软件做重**——不想为了看个预览多几十兆常驻体积。

于是把「支持 RAW」拆成两件互不牵连的事，这也是本次唯一的架构决定：

| 层 | 做什么 | 体积 | 是否默认 |
|---|---|---|---|
| **L0 读箱子** | 从 RAW 容器里抽出**相机自己写进去的 JPEG 预览** | **+0**（纯 Rust 解析，无依赖） | 内置 |
| **L1 解得出** | 真去马赛克出像素（LibRaw 独立子进程） | 约 **1.5MB**（单文件静态 exe），装在 `vcr-models/rawcodec/` | 可选，创意工坊里点一下装 |

拆包轴是「看得见 / 解得出」，**不是「索尼 / 佳能 / 尼康」**：LibRaw 是单体库，三家的解码器在同一份代码里，按厂商拆既不省体积，又把发布矩阵乘 3。

不做的：厂商官方 SDK（许可与体积都不划算）、rawspeed（只解 Bayer，不做去马赛克/色彩/缩略图，当不了渲染引擎）、16bit 线性工作流（第八节的红线，本次不动）。

## 2. L0：读箱子（`src-tauri/src/raw_probe.rs`）

RAW 文件本质是「一坨传感器数据 + 几张厂商塞进去的 JPEG 预览」。绝大多数机型都存了 1600×1080 以上的预览图 —— 拿它当相册图，**画质够看、耗时是毫秒级、不需要任何解码库**。

解析路径（按机型真实布局，不是按厂商名分支）：

- **TIFF 家族**（ARW / NEF / CR2 / DNG / PEF / SRW / RW2 / ORF / RAF 内部 TIFF）：IFD0 → SubIFD → IFD1 链上找 `JPEGInterchangeFormat(0x0201)+Length(0x0202)`；
- **CR3**（ISO-BMFF，Canon 新格式）：`moov/trak/mdia/minf/stbl` 里读 `stsd`（entry type）+ `stsz` + `stco/co64` + `stsc` 还原样本偏移；
- **兜底**：结构解析失败就在全文件扫 `FFD8…FFD9`，取最大的一张。损坏/截断文件返回 `Err` 而不是 panic（有单测钉住）。

两个在真机样本上踩到的坑，都写进了代码注释：

1. **传感器尺寸不能只读 IFD0**：实测 SONY ILCE-7RM2（42MP）的 IFD0 没有 `ImageWidth/Length`，尺寸在 SubIFD 里。只读 IFD0 会退化成「预览尺寸」→ 内存闸门按 1600×1080 估算、规格显示也错。现在沿 IFD 链取**面积最大**的那对（实测返回 `8000×5320` 正确）。
2. **CR3 的 `stbl` 常用 `co64`**（64 位偏移）而不是 `stco`，只实现 `stco` 会在部分机型上「结构解析成功但抽不出图」。

接线（都只改一处，四条链路同时受益）：

- `media_kind.rs`：`RAW_EXTS` 并入 `STILL_IMAGE_EXTS` —— 这是**全项目唯一真相点**，分类与解码共用同一份名单（否则会出现「收进来了、解码不认识」这种只在个别机型复现的 bug）；
- `imgio.rs::open_memory`：最前面加 RAW 分支（与 HEIC 同一处分流），抽预览 → `image::load_from_memory`；
- `preview.rs::needs_preview` + `photoSrc.ts::NEEDS_PREVIEW`：RAW 必须走后端预览缓存，Chromium 直接喂 `.ARW` 是白屏；
- `exif_orient.rs`：ARW/NEF 本身是 TIFF，容器可读；**CR3 的 EXIF 只在预览 JPEG 的 APP1 里**，所以 RAW 兜底读预览的 orientation。

实测（真样本 `ilce-7rm2 12-bit-compressed.ARW`，43MB）：抽预览 **6ms**，得 `tiff-ifd1 1616×1080`，1.5MB 内嵌预览正常解码。

## 3. L1：可选解码包（`src-tauri/src/raw_codec.rs` + `src-tauri/tools/raw-dec/`）

**为什么是独立子进程，而不是静态链接或 DLL 直调：**

- **崩溃半径**：LibRaw 是 C++ 解析器，历史上多次吃 CVE。静态链接意味着「一张损坏的 RAW 能带走整个窗口」——`thumbnail.rs` 那次栈溢出（BUG-2026-1023-009）已经证明这条路不能走第二遍。子进程崩了只算这一次解码失败。
- **发布粒度**：新机身每年一批，LibRaw 一年两三个版本。换 exe 即支持新机，**不用发整包**。
- **许可**：LibRaw 双许可（LGPL-2.1 / CDDL-1.0），独立进程里怎么链都干净。
- **构建**：主项目 `cargo build` 没必要为 2MB 组件拉 MSVC/C++ 工具链——组件在自己的脚本里编。

实现要点：

- 产物是**单文件静态 exe**：LibRaw 0.22.3 + zlib 全静态链（关掉 jpeg/lcms/openmp），
  只依赖系统 UCRT —— 没有 `libraw-*.dll` 就少一类「找不到 DLL / 工作目录不对」的现场问题；
- `raw_codec.rs`：`status()/installed()`、`decode_full(path,max_edge)`——子进程 + **20s 超时强杀** + `DECODE_GATE` 串行互斥（RAW 内存峰值是 JPEG 的 3~6 倍，不能和 `GEN_GATE` 混算）+ `MAX_PIXELS=120M` 预检 + 临时 PPM；
- 传输格式用 **P6 PPM**：两端都不用带编码器（C++ 侧手写 8 字节头，Rust 侧手写解析），也不必给主包开 `image/tiff` feature；
- `tools/raw-dec/main.cpp`：LibRaw C API，`output_bps=8`、`output_color=1`、`use_camera_wb=1`、`user_qual=3`、`highlight=0`、**`user_flip=0`**（朝向统一由 Rust 侧按 EXIF 转，否则「库转了 + 我们又转一次」只在竖拍上翻车）；
- 下载走既有 `model_dl`：`DlSpec name="local-raw-codec"`（`local-` 前缀 = 创意工坊分区），多镜像/进度事件/取消/原子落位全部复用。

**什么时候用得上真解码**：内嵌预览普遍只有 1~2MP，所以只要「要的边 > 内嵌预览长边」且装了包，`preview.rs` 就走真解码；否则一律用预览（42MP 一张约 4s，不该为了看缩略图付这个账）。预览按 `max_edge` 分档缓存，慢的只慢第一次。

## 4. 前端：安装入口在创意工坊

- `components/workshop/ai/RawCodecCard.vue`：单独一张卡（单按钮、单个体积、进度条、已装显示版本 + 打开组件目录）。不塞进公共模型列表的原因：那个列表有「一键补全」，会把 ESRGAN 69MB、人像解析 93MB 等一起拉，用户想装 2MB 的 RAW 包不该被连带。
- `utils/modelCatalog.ts::OPTIONAL_PACKS`：列表里照常显示（带「可选」标签），但**不参与「缺失 N 项」统计** —— 不装也能看图，不该让每个工坊用户常驻一个红点。

## 5. 边界与已知限制

- v1 只出 **8bit sRGB**，不进 16bit 线性链路（与第八节一致）；RAW 的「导出」目前等于**复制原文件**（导出是字节拷贝，不重编码）。
- **Nikon HE / HE\***（Z8/Z9/Z6III 等）官方 LibRaw 只支持 standard compression，解不了；这类文件仍能看图（L0 预览）。
- 内嵌预览不是「编辑级画质」：要放大 / 调色前级接真像素，得装 L1。
- 二进制已发布：Release tag **`rawcodec-1.0`** 的单资产 `raw-dec.exe`（1,513,984 字节，
  sha256 `4c66b8d0…7b46e7a`），`model_dl.rs` 已 pin 死长度与哈希。
  **Windows 侧尚未实机跑过**（发布机为 Linux 交叉编译 + Linux 版同源代码解真实 ARW 验证）。

## 6. 验证记录

| 验证 | 结果 |
|---|---|
| `raw_probe` 单测（TIFF 小端/大端、合成 CR3、兜底扫描、损坏文件、orientation、扩展名分类） | 7/7 通过 |
| `media_kind` 单测（含 `raw_counted_as_image`） | 9/9 通过 |
| 真样本 SONY ARW 43MB 抽预览 | 6ms，1616×1080，`dims=8000×5320` |
| 真样本 Canon CR3 28MB（EOS M50）抽预览 | 得 6000×4000 预览（走兜底扫描路径） |
| `raw-dec` 在 Linux 用 LibRaw 0.21.4 源码静态库实跑 | 4s 出 7968×5320 8bit PPM，JSON 正常 |
| Windows exe 交叉构建 + 发布 | 1,513,984 字节；imports 只有 UCRT/KERNEL32/WS2_32；公开下载回读 sha256 一致 |
| Windows 实机跑 exe / `vue-tsc` | **未执行**（无 Windows 环境 / 无 node_modules） |
