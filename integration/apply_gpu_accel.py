#!/usr/bin/env python3
"""Add the 'gpu-acceleration' option to the patched BetterVisuals checkout.

The option bundles two GPU-side savings, neither of which changes the picture
in any visible way and neither of which adds a shader:

  1. Depth/stencil discard (tile-based GPUs).
     After the scene is captured into the post-process framebuffer its
     depth/stencil attachment is never read again, so the driver is told to
     drop it instead of writing it back to memory every frame. The entry
     point (glInvalidateFramebuffer / glDiscardFramebufferEXT) is resolved at
     runtime with dlsym; if neither exists the step is skipped.

  2. ASTC 4x4 texture compression (OpenGL ES 3.2 / KHR_texture_compression_astc_ldr).
     Large RGBA8888 textures are re-encoded to ASTC right after upload
     (src/GpuTextureCompression.cpp, encoder: Arm astcenc), with an on-disk
     cache so each texture is only encoded once.

Run from the root of the patched upstream checkout, after apply_patch.py.
"""
from pathlib import Path
import json
import shutil


def patch(path, old, new):
    p = Path(path)
    text = p.read_text()
    count = text.count(old)
    if count != 1:
        raise SystemExit(f"Expected exactly one patch point in {p}: found {count}: {old[:80]!r}")
    p.write_text(text.replace(old, new, 1))


# --- PostProcessPipeline.hpp: declare the method ---------------------------
patch(
    "src/render/PostProcessPipeline.hpp",
    "        void beginSceneCapture();\n",
    "        void beginSceneCapture();\n        void discardDepthStencil() const;\n",
)

# --- PostProcessPipeline.cpp: include + implementation ---------------------
patch(
    "src/render/PostProcessPipeline.cpp",
    "#include <cassert>\n",
    "#include <cassert>\n#ifdef GEODE_IS_ANDROID\n    #include <dlfcn.h>\n#endif\n",
)

IMPL = r'''    void PostProcessPipeline::discardDepthStencil() const {
#ifdef GEODE_IS_ANDROID
        if (m_framebuffers[0] == 0) {
            return;
        }
        using DiscardFn = void (*)(GLenum, GLsizei, GLenum const*);
        static DiscardFn const discard = []() -> DiscardFn {
            for (auto name : {"glInvalidateFramebuffer", "glDiscardFramebufferEXT"}) {
                if (auto symbol = dlsym(RTLD_DEFAULT, name)) {
                    return reinterpret_cast<DiscardFn>(symbol);
                }
            }
            return nullptr;
        }();
        if (!discard) {
            return;
        }

        GLint previous = 0;
        glGetIntegerv(GL_FRAMEBUFFER_BINDING, &previous);
        glBindFramebuffer(GL_FRAMEBUFFER, m_framebuffers[0]);
        GLenum const attachments[] = {GL_DEPTH_ATTACHMENT, GL_STENCIL_ATTACHMENT};
        discard(GL_FRAMEBUFFER, 2, attachments);
        glBindFramebuffer(GL_FRAMEBUFFER, static_cast<GLuint>(previous));
#endif
    }

'''
patch(
    "src/render/PostProcessPipeline.cpp",
    "    void PostProcessPipeline::bindQuad() const {\n",
    IMPL + "    void PostProcessPipeline::bindQuad() const {\n",
)

# --- main.cpp: flag, setting binding, call site ----------------------------
patch(
    "src/main.cpp",
    "    std::atomic<bool> g_fullSceneEnabled = false;\n",
    "    std::atomic<bool> g_fullSceneEnabled = false;\n    std::atomic<bool> g_gpuAccelEnabled = true;\n",
)
patch(
    "src/main.cpp",
    '    bindBoolSetting("enable-fun", g_funEnabled);\n',
    '    bindBoolSetting("enable-fun", g_funEnabled);\n    bindBoolSetting("gpu-acceleration", g_gpuAccelEnabled);\n',
)
patch(
    "src/main.cpp",
    "            bv::render::GlStateGuard postSceneState;\n",
    "            bv::render::GlStateGuard postSceneState;\n"
    "            if (g_gpuAccelEnabled.load(std::memory_order_relaxed)) {\n"
    "                g_postProcessPipeline.discardDepthStencil();\n"
    "            }\n",
)

# --- ASTC texture compression: source file + astcenc dependency ------------
shutil.copyfile(
    Path(__file__).with_name("GpuTextureCompression.cpp"),
    "src/GpuTextureCompression.cpp",
)

CMAKE_BLOCK = r'''setup_geode_mod(${PROJECT_NAME})

if (ANDROID)
    # Arm astcenc: CPU encoder used to build ASTC textures (gpu-acceleration option).
    set(CMAKE_POSITION_INDEPENDENT_CODE ON)
    CPMAddPackage(
        NAME astcenc
        GITHUB_REPOSITORY ARM-software/astc-encoder
        GIT_TAG 4.8.0
        OPTIONS
            "ASTCENC_CLI OFF"
            "ASTCENC_ISA_NEON ON"
            "ASTCENC_SHAREDLIB OFF"
            "ASTCENC_DECOMPRESSOR OFF"
            "ASTCENC_UNITTEST OFF"
    )
    # astcenc builds with -Werror, and newer Clang (NDK 29) rejects its
    # -ffp-model/-ffp-contract combination. Warnings must not fail this
    # third-party target.
    target_compile_options(astcenc-neon-static PRIVATE -Wno-error -Wno-overriding-option)
    target_include_directories(${PROJECT_NAME} PRIVATE ${astcenc_SOURCE_DIR}/Source)
    target_link_libraries(${PROJECT_NAME} astcenc-neon-static)
endif()
'''
patch("CMakeLists.txt", "setup_geode_mod(${PROJECT_NAME})\n", CMAKE_BLOCK)

# --- mod.json: the user-facing option --------------------------------------
mod_path = Path("mod.json")
mod = json.loads(mod_path.read_text())

# Upstream master may move to a newer Geometry Dash version than the Geode SDK
# this build uses (5.11.2 = GD 2.2081). Pin the GD version so CMake accepts it.
TARGET_GD = "2.2081"
gd = mod.get("gd")
if isinstance(gd, str):
    mod["gd"] = TARGET_GD
elif isinstance(gd, dict):
    for platform in gd:
        gd[platform] = TARGET_GD

# Upstream also asks for a Node IDs release built for the newer GD version
# (>=v1.24.0-beta.1), which does not exist for GD 2.2081 (latest is v1.23.x).
# Without this the mod is refused at startup with "unresolved dependencies".
NODE_IDS = "geode.node-ids"
NODE_IDS_MIN = ">=v1.23.0"
deps = mod.get("dependencies")
if isinstance(deps, dict) and NODE_IDS in deps:
    entry = deps[NODE_IDS]
    if isinstance(entry, dict):
        entry["version"] = NODE_IDS_MIN
    else:
        deps[NODE_IDS] = NODE_IDS_MIN
elif isinstance(deps, list):
    for entry in deps:
        if isinstance(entry, dict) and entry.get("id") == NODE_IDS:
            entry["version"] = NODE_IDS_MIN

mod["settings"]["gpu-acceleration"] = {
    "type": "bool",
    "name": "GPU Acceleration",
    "description": (
        "Compresses large textures to ASTC 4x4 (OpenGL ES 3.2) so the GPU uses 4x less "
        "texture memory and bandwidth, and releases the scene depth/stencil buffer after "
        "capture on tile-based GPUs (Adreno, Mali). The first launch is slower while "
        "textures are encoded; results are cached. Restart the game after changing. "
        "Falls back automatically if the driver lacks ASTC."
    ),
    "default": True,
    "requires-restart": True,
}
mod_path.write_text(json.dumps(mod, indent=2) + "\n")
print("gpu-acceleration option applied (gd pinned to " + TARGET_GD + ", node-ids >= v1.23.0).")
