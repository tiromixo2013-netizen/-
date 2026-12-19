// GpuTextureCompression.cpp
// Part of the "gpu-acceleration" option (Android only).
//
// Large RGBA8888 textures (the 512x512+ sprite sheets) are re-encoded to
// ASTC 4x4 LDR right after cocos2d uploads them. ASTC LDR is part of OpenGL ES
// 3.2 (and exposed through GL_KHR_texture_compression_astc_ldr on earlier
// drivers), and the GPU samples it directly, so it uses 4x less VRAM and
// texture bandwidth than RGBA8888 (8 bits per pixel instead of 32).
//
// Encoding is done by Arm's astcenc on the CPU. Results are cached on disk so
// the encoding cost is paid only the first time a texture is seen.
#ifdef GEODE_IS_ANDROID

#include <Geode/Geode.hpp>
#include <Geode/modify/CCTexture2D.hpp>
#include <astcenc.h>

#include <algorithm>
#include <atomic>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <mutex>
#include <string_view>
#include <thread>
#include <vector>

using namespace geode::prelude;

namespace {

    constexpr GLenum kCompressedRgbaAstc4x4 = 0x93B0; // GL_COMPRESSED_RGBA_ASTC_4x4_KHR
    constexpr unsigned kBlockDim = 4;
    constexpr unsigned kMinSide = 512; // skip small/dynamic textures (labels, effects)
    constexpr std::uint64_t kCacheVersion = 1;

    bool astcSupported() {
        static bool const supported = [] {
            auto const* version = reinterpret_cast<char const*>(glGetString(GL_VERSION));
            int major = 0;
            int minor = 0;
            if (version && std::sscanf(version, "OpenGL ES %d.%d", &major, &minor) == 2 &&
                (major > 3 || (major == 3 && minor >= 2))) {
                return true; // ASTC LDR is core in OpenGL ES 3.2
            }
            auto const* ext = reinterpret_cast<char const*>(glGetString(GL_EXTENSIONS));
            return ext && std::string_view(ext).find("GL_KHR_texture_compression_astc_ldr") !=
                              std::string_view::npos;
        }();
        return supported;
    }

    std::uint64_t hashPixels(void const* data, std::size_t bytes) {
        auto const* p = static_cast<std::uint8_t const*>(data);
        std::uint64_t h = 1469598103934665603ull ^ kCacheVersion;
        std::size_t const words = bytes / 8;
        for (std::size_t i = 0; i < words; ++i) {
            std::uint64_t v;
            std::memcpy(&v, p + i * 8, 8);
            h ^= v;
            h *= 1099511628211ull;
            h ^= h >> 29;
        }
        for (std::size_t i = words * 8; i < bytes; ++i) {
            h ^= p[i];
            h *= 1099511628211ull;
        }
        return h;
    }

    class AstcEncoder {
    public:
        static AstcEncoder& get() {
            static AstcEncoder instance;
            return instance;
        }

        bool encode(std::uint8_t const* rgba, unsigned width, unsigned height,
                    std::vector<std::uint8_t>& out) {
            std::lock_guard lock(m_mutex);
            if (!ensureContext()) {
                return false;
            }

            out.resize(compressedSize(width, height));

            astcenc_image image{};
            image.dim_x = width;
            image.dim_y = height;
            image.dim_z = 1;
            image.data_type = ASTCENC_TYPE_U8;
            void* slice = const_cast<std::uint8_t*>(rgba);
            image.data = &slice;

            astcenc_swizzle swizzle{ASTCENC_SWZ_R, ASTCENC_SWZ_G, ASTCENC_SWZ_B, ASTCENC_SWZ_A};

            std::atomic<bool> ok = true;
            auto work = [&](unsigned threadIndex) {
                auto const status = astcenc_compress_image(
                    m_context, &image, &swizzle, out.data(), out.size(), threadIndex
                );
                if (status != ASTCENC_SUCCESS) {
                    ok = false;
                }
            };

            std::vector<std::thread> workers;
            for (unsigned i = 1; i < m_threads; ++i) {
                workers.emplace_back(work, i);
            }
            work(0);
            for (auto& worker : workers) {
                worker.join();
            }
            astcenc_compress_reset(m_context);
            return ok;
        }

        static std::size_t compressedSize(unsigned width, unsigned height) {
            return static_cast<std::size_t>((width + kBlockDim - 1) / kBlockDim) *
                   ((height + kBlockDim - 1) / kBlockDim) * 16;
        }

    private:
        bool ensureContext() {
            if (m_context) {
                return true;
            }
            if (m_failed) {
                return false;
            }
            astcenc_config config{};
            if (astcenc_config_init(
                    ASTCENC_PRF_LDR, kBlockDim, kBlockDim, 1, ASTCENC_PRE_FAST, 0, &config
                ) != ASTCENC_SUCCESS) {
                m_failed = true;
                return false;
            }
            m_threads = std::clamp(std::thread::hardware_concurrency(), 1u, 4u);
            if (astcenc_context_alloc(&config, m_threads, &m_context) != ASTCENC_SUCCESS) {
                m_context = nullptr;
                m_failed = true;
                return false;
            }
            return true;
        }

        std::mutex m_mutex;
        astcenc_context* m_context = nullptr;
        unsigned m_threads = 1;
        bool m_failed = false;
    };

    bool loadCache(std::filesystem::path const& file, std::size_t expected,
                   std::vector<std::uint8_t>& out) {
        std::ifstream in(file, std::ios::binary | std::ios::ate);
        if (!in || static_cast<std::size_t>(in.tellg()) != expected) {
            return false;
        }
        out.resize(expected);
        in.seekg(0);
        in.read(reinterpret_cast<char*>(out.data()), static_cast<std::streamsize>(expected));
        return static_cast<bool>(in);
    }

    void storeCache(std::filesystem::path const& file, std::vector<std::uint8_t> const& data) {
        std::ofstream out(file, std::ios::binary | std::ios::trunc);
        if (out) {
            out.write(reinterpret_cast<char const*>(data.data()),
                      static_cast<std::streamsize>(data.size()));
        }
    }

    // Replaces level 0 of the texture `name` (already uploaded as RGBA8888)
    // with its ASTC 4x4 encoding. Leaves the texture untouched on any failure.
    void compressToAstc(GLuint name, void const* rgba, unsigned width, unsigned height) {
        std::size_t const rawBytes = static_cast<std::size_t>(width) * height * 4;
        std::size_t const compressedBytes = AstcEncoder::compressedSize(width, height);

        std::error_code ec;
        auto const dir = Mod::get()->getSaveDir() / "astc-cache";
        std::filesystem::create_directories(dir, ec);
        auto const file =
            dir / fmt::format("{:016x}_{}x{}.astc", hashPixels(rgba, rawBytes), width, height);

        std::vector<std::uint8_t> encoded;
        if (!loadCache(file, compressedBytes, encoded)) {
            if (!AstcEncoder::get().encode(static_cast<std::uint8_t const*>(rgba), width, height, encoded)) {
                return;
            }
            storeCache(file, encoded);
        }

        GLint previousTexture = 0;
        glGetIntegerv(GL_TEXTURE_BINDING_2D, &previousTexture);
        while (glGetError() != GL_NO_ERROR) {
        }

        glBindTexture(GL_TEXTURE_2D, name);
        glCompressedTexImage2D(
            GL_TEXTURE_2D, 0, kCompressedRgbaAstc4x4, static_cast<GLsizei>(width),
            static_cast<GLsizei>(height), 0, static_cast<GLsizei>(encoded.size()), encoded.data()
        );
        auto const error = glGetError();
        glBindTexture(GL_TEXTURE_2D, static_cast<GLuint>(previousTexture));

        if (error != GL_NO_ERROR) {
            log::warn("ASTC upload failed for {}x{} texture (GL error {:#x}); keeping RGBA8888", width, height, error);
        }
    }

} // namespace

#include <Geode/modify/CCTexture2D.hpp>

class $modify(GpuAstcTexture, CCTexture2D) {
    bool initWithData(
        void const* data, CCTexture2DPixelFormat pixelFormat, unsigned int pixelsWide,
        unsigned int pixelsHigh, CCSize const& contentSize
    ) {
        if (!CCTexture2D::initWithData(data, pixelFormat, pixelsWide, pixelsHigh, contentSize)) {
            return false;
        }

        if (data && pixelFormat == kCCTexture2DPixelFormat_RGBA8888 &&
            pixelsWide >= kMinSide && pixelsHigh >= kMinSide && !this->hasMipmaps() &&
            this->getName() != 0 && Mod::get()->getSettingValue<bool>("gpu-acceleration") &&
            astcSupported()) {
            compressToAstc(this->getName(), data, pixelsWide, pixelsHigh);
        }
        return true;
    }
};

#endif // GEODE_IS_ANDROID
