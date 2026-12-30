# FEAT-305：RAW 的导入开关与「组件包不得顶掉应用版本」

日期：2026-12-30 · 版本：v5.9.0

## 1. 为什么要有开关

FEAT-304 之后 RAW 默认「能看见也能解」，但三类用户的诉求是分开的：

- 相机拍 RAW+JPEG 的人：只想看 JPEG，RAW 进库只会让每个相册张数翻倍、去重与 AI 多跑一遍；
- 只拍了 RAW、暂时不装解码包的人：希望先有缩略图，等要放大再装组件；
- 完全不拍 RAW 的人：目录里偶尔有 `.dng` 扫描件，混进来是噪音。

所以 v5.9.0 把「是否导入 RAW」做成用户开关，而不是再猜一遍默认值。

## 2. 真相点在哪（关键设计）

开关**必须落盘到后端**（`app_data_dir/prefs.json`），不能只放 localStorage。
理由是消费者是后端的三处目录遍历：

| 入口 | 位置 | 作用 |
|---|---|---|
| 相册扫描（EXIF/影调/内容/AI 的共同入口） | `vision::walk_image_paths` | 决定 RAW 是否进库 |
| 相册张数与封面 | `thumbnail::scan_album_dir` | 让「显示 120 张、入库 100 张」不出现 |
| 扫描分组工具 | `test_scan::collect_image_files` | 与相册扫描同口径 |

判定只有一个函数：`app_prefs::skip_raw(path) = !开关 && 是 RAW`。三处都调它，
避免「扫描页尊重了、分组工具没尊重」的口径漂移。

**语义边界**：只影响新导入。关掉后已入库的 RAW 不删、缩略图与预览照常 ——
删数据是用户的显式动作，不该由一个展示开关代劳。

## 3. 组件包顶掉应用版本的问题（同版修）

`update.rs` 原来请求 `/releases/latest`。GitHub 这个接口的语义是「最近发布的
非草稿、非预发布」，于是 `rawcodec-1.0`（12-29 发的正式 Release）直接成了 latest：

- 应用检查更新拿到 tag `rawcodec-1.0`，`is_newer` 解不了非语义化版本 → 判「已是最新」；
- 结果是**所有旧版本用户收不到 5.8 的升级提醒**（不是显示错，是真漏更新）。

修法两层：

1. 立即：`rawcodec-1.0` 标为 Pre-release（`/releases/latest` 回到 v5.8.0），
   组件资产仍可从 `releases/download/rawcodec-1.0/raw-dec.exe` 正常下载；
2. 代码：`api_lookup` 改为拉 `/releases?per_page=30`，只认 `vX.Y.Z` 形状
   （`is_app_tag`）且非草稿非预发布的 tag，按 semver 取最高。
   回退通道（API 限流时走 HTML 302）同样加形状判断，不再拼注定 404 的资产地址。

组件包的长期口径：**一律 prerelease 发布**，tag 用 `rawcodec-x.y.z`；
应用版本继续 `vX.Y.Z` 正式发布。两者互不干扰。

## 4. 交互

创意工坊 → RAW 解码包卡片：新增「导入 RAW 文件」开关（默认开）。

- 关 → `扫描/导入会跳过 RAW，已入库的照片保留`
- 开 → `扫描/导入会收录 RAW（不装解码包则只出内嵌预览）`

写失败会把开关回弹并提示，避免显示一个没生效的状态。

## 5. 组件侧（rawcodec-1.0.1）

1.0 的窄字符路径在中文/日文目录下必然 `打开失败(-100009)`。1.0.1：

- Windows 用 `GetCommandLineW` + `CommandLineToArgvW` 取 UTF-16 参数；
- 输入 `libraw_open_wfile`，输出 `_wfopen`；
- 构建脚本补 `-lshell32`。

验证：`D:\…\中文目录\样本.dng` 能正常出 PPM（同目录 ASCII 路径结果一致）。

## 6. 验证清单（v5.9.0）

- [ ] 装 v5.9.0，创意工坊 RAW 卡开关默认开，切换后 `prefs.json` 落盘
- [ ] 关开关 → 扫描含 RAW 的目录：RAW 不进库，JPEG 正常；相册张数不含 RAW
- [ ] 开开关 + 装解码包 → 中文目录 RAW 能放大、能导出
- [ ] 设置里「检查更新」在 `rawcodec-1.0.1` 为最新发布的情况下仍提示 v5.9.0 为最新
