// raw-dec —— PhotoMangementSys 的可选 RAW 解码组件（LibRaw 的最小 CLI 外壳）
//
// 为什么是「独立 exe + 极窄接口」，见 src-tauri/src/raw_codec.rs 头注释：
//   - 崩溃隔离：截断/畸形 RAW 只会让这个进程退出，不会带走主窗口；
//   - 发布粒度：新机身只换这个 exe，不用发整包；
//   - 许可：LibRaw 双许可（LGPL-2.1 / CDDL-1.0），进程边界里怎么链都干净；
//   - 构建：C++ 工具链只服务这一个组件，不进主项目的 cargo build。
//
// 接口（刻意只有一个方向、一种格式）：
//   raw-dec --in <a.ARW> --out <b.ppm> [--bps 8|16]
//   stdout: {"ok":true,"w":6000,"h":4000,"make":"SONY","model":"ILCE-7M4","bps":8}
//   stderr: 单行错误原因；退出码非 0
//   raw-dec --version → 打印 "raw-dec <ver> / LibRaw <ver>"
//
// 输出选 P6 PPM 而不是 TIFF/PNG：两端都不用带编码器（C++ 不引 zlib，
// Rust 主包也不必为 RAW 打开 image 的 tiff feature）。
//
// 注意：不要拿 LibRaw 发行包里的 dcraw_emu 来改 —— 那部分源自 dcraw.c，是 GPL。
// 本文件只调 LibRaw 库的 C API，库本身双许可，不带 GPL 部分。
//
// ## 1.0.1 修的是什么：中文/日文路径
//
// 1.0 走 `main(int, char**)` + `libraw_open_file()` + `fopen()`，全是窄字符。
// Windows 上 argv 与 CRT 文件 API 都按 ANSI 代码页解释，用户的相册目录
// （`D:\照片\2026\…`）直接 `打开失败(-100009): Input/output error` —— 这是
// 「装了却解不出图」的第一大来源，而中文用户几乎必踩。
//
// 现在：Windows 用 `GetCommandLineW` + `CommandLineToArgvW` 拿 UTF-16 参数，
// 输入走 `libraw_open_wfile`，输出走 `_wfopen`；非 Windows 仍走窄字符（那边
// 本来就是 UTF-8 文件名，不存在这个问题）。

#include <libraw/libraw.h>

#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
#include <vector>

#if defined(_WIN32)
#include <windows.h>
#include <shellapi.h>
#endif

struct Args {
    std::string in;
    std::string out;
#if defined(_WIN32)
    std::wstring in_w;
    std::wstring out_w;
#endif
    int bps = 8;
    bool version = false;
};

static void print_usage() {
    std::fprintf(stderr,
                 "usage: raw-dec --in <raw> --out <ppm> [--bps 8|16]\n"
                 "       raw-dec --version\n");
}

#if defined(_WIN32)
/// UTF-16 → UTF-8（只用于 JSON / 日志，不喂给文件 API）
static std::string wide_to_utf8(const std::wstring& w) {
    if (w.empty()) return std::string();
    int need = ::WideCharToMultiByte(CP_UTF8, 0, w.c_str(), static_cast<int>(w.size()),
                                     nullptr, 0, nullptr, nullptr);
    std::string s(static_cast<size_t>(need), '\0');
    ::WideCharToMultiByte(CP_UTF8, 0, w.c_str(), static_cast<int>(w.size()),
                          s.data(), need, nullptr, nullptr);
    return s;
}

/// UTF-8 → UTF-16（参数从 UTF-8 转回宽字符，喂给 libraw_open_wfile / _wfopen）
static std::wstring utf8_to_wide(const std::string& s) {
    if (s.empty()) return std::wstring();
    int need = ::MultiByteToWideChar(CP_UTF8, 0, s.c_str(), static_cast<int>(s.size()),
                                     nullptr, 0);
    std::wstring w(static_cast<size_t>(need), L'\0');
    ::MultiByteToWideChar(CP_UTF8, 0, s.c_str(), static_cast<int>(s.size()),
                          w.data(), need);
    return w;
}
#endif

/// 解析参数（tokens 不含 argv[0]）
static bool parse_args(const std::vector<std::string>& tokens, Args& a) {
    bool have_in = false;
    bool have_out = false;
    for (size_t i = 0; i < tokens.size(); ++i) {
        const std::string& k = tokens[i];
        if (k == "--in" || k == "--out") {
            if (i + 1 >= tokens.size()) return false;
            const std::string& val = tokens[++i];
            if (k == "--in") {
                a.in = val;
#if defined(_WIN32)
                a.in_w = utf8_to_wide(val);
#endif
                have_in = true;
            } else {
                a.out = val;
#if defined(_WIN32)
                a.out_w = utf8_to_wide(val);
#endif
                have_out = true;
            }
        } else if (k == "--bps") {
            if (i + 1 >= tokens.size()) return false;
            a.bps = std::atoi(tokens[++i].c_str());
            if (a.bps != 8 && a.bps != 16) return false;
        } else if (k == "--version" || k == "-v") {
            a.version = true;
        } else {
            return false;
        }
    }
    return a.version || (have_in && have_out);
}

// JSON 字符串转义（相机型号里偶有引号/反斜杠，别让 UI 收到坏 JSON）
static std::string esc(const char* s) {
    if (!s) return "";
    std::string out;
    for (const char* p = s; *p; ++p) {
        switch (*p) {
            case '"': out += "\\\""; break;
            case '\\': out += "\\\\"; break;
            case '\n': out += "\\n"; break;
            case '\r': out += "\\r"; break;
            case '\t': out += "\\t"; break;
            default: out += *p;
        }
    }
    return out;
}

/// 打开输出文件：Windows 用宽字符，避免中文目录下建不出文件
static FILE* open_out(const Args& a) {
#if defined(_WIN32)
    return _wfopen(a.out_w.c_str(), L"wb");
#else
    return std::fopen(a.out.c_str(), "wb");
#endif
}

static int write_ppm(const Args& a, const libraw_processed_image_t* img) {
    FILE* f = open_out(a);
    if (!f) {
#if defined(_WIN32)
        std::fprintf(stderr, "无法创建输出文件: %s\n", wide_to_utf8(a.out_w).c_str());
#else
        std::fprintf(stderr, "无法创建输出文件: %s\n", a.out.c_str());
#endif
        return 1;
    }
    const unsigned maxval = (img->bits == 16) ? 65535u : 255u;
    std::fprintf(f, "P6\n%u %u\n%u\n", img->width, img->height, maxval);

    const unsigned channels = img->colors >= 3 ? 3u : 1u;
    const size_t px = static_cast<size_t>(img->width) * img->height;
    if (img->bits == 16) {
        // LibRaw 的 16bit 数据按样本存于 ushort；PPM 约定大端
        const unsigned short* d = reinterpret_cast<const unsigned short*>(img->data);
        for (size_t i = 0; i < px; ++i) {
            for (unsigned c = 0; c < 3; ++c) {
                unsigned short v = (c < channels) ? d[i * channels + c] : d[i * channels];
                unsigned char hi = static_cast<unsigned char>(v >> 8);
                unsigned char lo = static_cast<unsigned char>(v & 0xff);
                std::fputc(hi, f);
                std::fputc(lo, f);
            }
        }
    } else {
        const unsigned char* d = img->data;
        for (size_t i = 0; i < px; ++i) {
            for (unsigned c = 0; c < 3; ++c) {
                std::fputc(static_cast<char>((c < channels) ? d[i * channels + c] : d[i * channels]), f);
            }
        }
    }
    std::fclose(f);
    return 0;
}

int main(int argc, char** argv) {
    std::vector<std::string> tokens;
#if defined(_WIN32)
    int wargc = 0;
    wchar_t** wargv = ::CommandLineToArgvW(::GetCommandLineW(), &wargc);
    if (!wargv) {
        std::fprintf(stderr, "解析命令行失败\n");
        return 2;
    }
    for (int i = 1; i < wargc; ++i) tokens.push_back(wide_to_utf8(wargv[i]));
    ::LocalFree(wargv);
    (void)argc;
    (void)argv;
#else
    for (int i = 1; i < argc; ++i) tokens.push_back(argv[i]);
#endif

    Args a;
    if (!parse_args(tokens, a)) {
        print_usage();
        return 2;
    }
    if (a.version) {
        std::printf("raw-dec 1.0.1 / LibRaw %s\n", libraw_version());
        return 0;
    }

    libraw_data_t* raw = libraw_init(0);
    if (!raw) {
        std::fprintf(stderr, "libraw_init 失败\n");
        return 3;
    }

#if defined(_WIN32)
    int rc = libraw_open_wfile(raw, a.in_w.c_str());
#else
    int rc = libraw_open_file(raw, a.in.c_str());
#endif
    if (rc != LIBRAW_SUCCESS) {
#if defined(_WIN32)
        std::fprintf(stderr, "打开失败(%d): %s\n", rc, libraw_strerror(rc));
        std::fprintf(stderr, "路径: %s\n", wide_to_utf8(a.in_w).c_str());
#else
        std::fprintf(stderr, "打开失败(%d): %s\n", rc, libraw_strerror(rc));
#endif
        libraw_close(raw);
        return 4;
    }
    rc = libraw_unpack(raw);
    if (rc != LIBRAW_SUCCESS) {
        std::fprintf(stderr, "解包失败(%d): %s\n", rc, libraw_strerror(rc));
        libraw_close(raw);
        return 5;
    }

    // 输出口径：相机白平衡 + sRGB + AHD 去马赛克 + 默认高光处理。
    // 「看起来像相机直出」是这一层唯一目标；风格与影调归主程序的调色链路。
    raw->params.output_bps = a.bps;
    raw->params.output_color = 1;   // 1 = sRGB
    raw->params.use_camera_wb = 1;  // 用拍摄时白平衡（not auto）
    raw->params.user_qual = 3;      // AHD
    raw->params.no_auto_bright = 0; // 允许自动提亮，避免欠曝 RAW 出来一片灰
    raw->params.highlight = 0;      // 高光裁切（不做重建，重建交给上层）
    // 不在这里转正：朝向统一由 Rust 侧按 EXIF 处理（`exif_orient`），
    // 否则「库转了 + 我们又转一次」会出现只在竖拍照片上复现的倒图。
    raw->params.user_flip = 0;

    rc = libraw_dcraw_process(raw);
    if (rc != LIBRAW_SUCCESS) {
        std::fprintf(stderr, "渲染失败(%d): %s\n", rc, libraw_strerror(rc));
        libraw_close(raw);
        return 6;
    }

    int mrc = LIBRAW_SUCCESS;
    libraw_processed_image_t* img = libraw_dcraw_make_mem_image(raw, &mrc);
    if (!img) {
        std::fprintf(stderr, "取像素失败(%d)\n", mrc);
        libraw_close(raw);
        return 7;
    }

    int werr = write_ppm(a, img);
    std::printf(
        "{\"ok\":true,\"w\":%u,\"h\":%u,\"bps\":%u,\"make\":\"%s\",\"model\":\"%s\"}\n",
        img->width,
        img->height,
        img->bits,
        esc(raw->idata.make).c_str(),
        esc(raw->idata.model).c_str());

    libraw_dcraw_clear_mem(img);
    libraw_close(raw);
    return werr;
}
