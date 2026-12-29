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

#include <libraw/libraw.h>

#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>

#if defined(_WIN32)
#define AK_EXPORT __declspec(dllexport)
#else
#define AK_EXPORT
#endif

struct Args {
    std::string in;
    std::string out;
    int bps = 8;
    bool version = false;
};

static void print_usage() {
    std::fprintf(stderr,
                 "usage: raw-dec --in <raw> --out <ppm> [--bps 8|16]\n"
                 "       raw-dec --version\n");
}

static bool parse_args(int argc, char** argv, Args& a) {
    for (int i = 1; i < argc; ++i) {
        std::string k = argv[i];
        auto next = [&](std::string& dst) -> bool {
            if (i + 1 >= argc) return false;
            dst = argv[++i];
            return true;
        };
        if (k == "--in") {
            if (!next(a.in)) return false;
        } else if (k == "--out") {
            if (!next(a.out)) return false;
        } else if (k == "--bps") {
            std::string v;
            if (!next(v)) return false;
            a.bps = std::atoi(v.c_str());
            if (a.bps != 8 && a.bps != 16) return false;
        } else if (k == "--version" || k == "-v") {
            a.version = true;
        } else {
            return false;
        }
    }
    return a.version || (!a.in.empty() && !a.out.empty());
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

static int write_ppm(const char* path, const libraw_processed_image_t* img) {
    FILE* f = std::fopen(path, "wb");
    if (!f) {
        std::fprintf(stderr, "无法创建输出文件: %s\n", path);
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
    Args a;
    if (!parse_args(argc, argv, a)) {
        print_usage();
        return 2;
    }
    if (a.version) {
        std::printf("raw-dec 1.0 / LibRaw %s\n", libraw_version());
        return 0;
    }

    libraw_data_t* raw = libraw_init(0);
    if (!raw) {
        std::fprintf(stderr, "libraw_init 失败\n");
        return 3;
    }

    int rc = libraw_open_file(raw, a.in.c_str());
    if (rc != LIBRAW_SUCCESS) {
        std::fprintf(stderr, "打开失败(%d): %s\n", rc, libraw_strerror(rc));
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

    int werr = write_ppm(a.out.c_str(), img);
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
