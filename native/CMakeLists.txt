cmake_minimum_required(VERSION 3.24)
project(hooman_voice_native LANGUAGES CXX)

add_executable(gpu-probe gpu_probe.cpp)
target_compile_features(gpu-probe PRIVATE cxx_std_17)
target_compile_definitions(gpu-probe PRIVATE WIN32_LEAN_AND_MEAN NOMINMAX VK_NO_PROTOTYPES)
# Use the SDK headers, but do not link the Vulkan loader: systems without it return [].
find_path(VULKAN_HEADERS_DIR NAMES vulkan/vulkan.h
    PATHS "$ENV{VULKAN_SDK}/Include" NO_DEFAULT_PATH REQUIRED)
target_include_directories(gpu-probe PRIVATE "${VULKAN_HEADERS_DIR}")
set_property(TARGET gpu-probe PROPERTY MSVC_RUNTIME_LIBRARY "MultiThreaded$<$<CONFIG:Debug>:Debug>")
