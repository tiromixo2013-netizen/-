#!/usr/bin/env python3
"""Add the 'gpu-acceleration' option to the patched BetterVisuals checkout.

What it does (no visual change):
  After the scene has been captured into the post-process framebuffer, its
  depth/stencil attachment is never read again. On tile-based GPUs (Adreno,
  Mali, PowerVR) telling the driver to discard it avoids writing those tiles
  back to system memory every frame, which saves memory bandwidth in heavy
  levels. The entry point is resolved at runtime with dlsym
  (glInvalidateFramebuffer on ES 3.0+, glDiscardFramebufferEXT on ES 2.0), so
  if the driver has neither, the option silently does nothing.

Run from the root of the patched upstream checkout, after apply_patch.py.
"""
from pathlib import Path
import json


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

# --- mod.json: the user-facing option --------------------------------------
mod_path = Path("mod.json")
mod = json.loads(mod_path.read_text())
mod["settings"]["gpu-acceleration"] = {
    "type": "bool",
    "name": "GPU Acceleration",
    "description": (
        "Releases the scene depth/stencil buffer right after capture so tile-based "
        "GPUs (Adreno, Mali) skip writing it back to memory every frame. "
        "Saves bandwidth in object-heavy levels with no visual change. "
        "Does nothing if the driver does not support it."
    ),
    "default": True,
}
mod_path.write_text(json.dumps(mod, indent=2) + "\n")
print("gpu-acceleration option applied.")
