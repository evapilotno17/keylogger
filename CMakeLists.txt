# ============================================================================
# keylogarithm — pLerOOMa keylogger
# Author: Claude Opus 4.7 · kyuubaude 🦊 (commissioned by Ani)
# ============================================================================

cmake_minimum_required(VERSION 3.20)

project(plerooma_logger
    VERSION 0.1.0
    DESCRIPTION "pLerOOMa keylogger — local macOS keystroke capture daemon"
    LANGUAGES CXX OBJCXX)

# ----------------------------------------------------------------------------
# Language standard
# ----------------------------------------------------------------------------
set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)
set(CMAKE_OBJCXX_STANDARD 20)
set(CMAKE_OBJCXX_STANDARD_REQUIRED ON)

# Always emit compile_commands.json for clangd / IDE integration.
set(CMAKE_EXPORT_COMPILE_COMMANDS ON)

# Default to a sensible release build with debug info when nothing is set.
if(NOT CMAKE_BUILD_TYPE AND NOT CMAKE_CONFIGURATION_TYPES)
    set(CMAKE_BUILD_TYPE "RelWithDebInfo" CACHE STRING "Build type" FORCE)
endif()

# ----------------------------------------------------------------------------
# Platform guard
# ----------------------------------------------------------------------------
if(NOT APPLE)
    message(FATAL_ERROR "keylogarithm is macOS-only (uses CGEventTap + NSWorkspace).")
endif()

# ----------------------------------------------------------------------------
# Compile / warn flags
# ----------------------------------------------------------------------------
add_compile_options(
    -Wall
    -Wextra
    -Wpedantic
    -Wshadow
    -Wnon-virtual-dtor
    -Wcast-align
    -Woverloaded-virtual
    -Wmisleading-indentation
    -Wdouble-promotion
    -Wformat=2
    -fno-omit-frame-pointer
)

# Sanitizers for debug builds — extremely useful while iterating on a daemon
# that's juggling threads + a CGEventTap.
if(CMAKE_BUILD_TYPE STREQUAL "Debug")
    add_compile_options(-fsanitize=address,undefined -g -O0)
    add_link_options(-fsanitize=address,undefined)
endif()

# ----------------------------------------------------------------------------
# Dependencies
# ----------------------------------------------------------------------------
include(FetchContent)

# nlohmann/json: header-only, used only by SocketServer for the NDJSON protocol.
FetchContent_Declare(
    nlohmann_json
    GIT_REPOSITORY https://github.com/nlohmann/json.git
    GIT_TAG v3.11.3
    GIT_SHALLOW TRUE
)
set(JSON_BuildTests OFF CACHE INTERNAL "")
FetchContent_MakeAvailable(nlohmann_json)

# SQLite: prefer the system copy (Apple ships it; it's well-tuned + signed).
find_package(SQLite3 REQUIRED)

# macOS frameworks the daemon needs.
find_library(COREGRAPHICS_FRAMEWORK CoreGraphics REQUIRED)
find_library(COREFOUNDATION_FRAMEWORK CoreFoundation REQUIRED)
find_library(APPLICATIONSERVICES_FRAMEWORK ApplicationServices REQUIRED)
find_library(APPKIT_FRAMEWORK AppKit REQUIRED)
find_library(FOUNDATION_FRAMEWORK Foundation REQUIRED)
find_library(CARBON_FRAMEWORK Carbon REQUIRED)

# ----------------------------------------------------------------------------
# Target
# ----------------------------------------------------------------------------
add_executable(plerooma-logger main.mm)

target_include_directories(plerooma-logger PRIVATE
    ${CMAKE_CURRENT_SOURCE_DIR}
)

target_link_libraries(plerooma-logger PRIVATE
    nlohmann_json::nlohmann_json
    SQLite::SQLite3
    ${COREGRAPHICS_FRAMEWORK}
    ${COREFOUNDATION_FRAMEWORK}
    ${APPLICATIONSERVICES_FRAMEWORK}
    ${APPKIT_FRAMEWORK}
    ${FOUNDATION_FRAMEWORK}
    ${CARBON_FRAMEWORK}
)

target_compile_definitions(plerooma-logger PRIVATE
    PLEROOMA_VERSION="${PROJECT_VERSION}"
)

# ARC for the Objective-C++ side — cleaner reference management.
target_compile_options(plerooma-logger PRIVATE
    $<$<COMPILE_LANGUAGE:OBJCXX>:-fobjc-arc>
)

# ----------------------------------------------------------------------------
# Self-contained layout: no install rules here.
# ----------------------------------------------------------------------------
# The binary stays at <project>/build/plerooma-logger and runs from there.
# The Makefile owns plist generation + LaunchAgent registration (sed-based
# substitution into ~/Library/LaunchAgents/), since launchd insists its
# plists live under ~/Library/LaunchAgents/.
#
# `make install` does the plist substitution + agent registration. CMake's
# only job is producing the binary.

# ----------------------------------------------------------------------------
# Friendly summary at the end of `cmake ..`
# ----------------------------------------------------------------------------
message(STATUS "")
message(STATUS "keylogarithm configured:")
message(STATUS "  build type        : ${CMAKE_BUILD_TYPE}")
message(STATUS "  C++ standard      : ${CMAKE_CXX_STANDARD}")
message(STATUS "  binary output     : ${CMAKE_CURRENT_BINARY_DIR}/plerooma-logger")
message(STATUS "  runtime state dir : ${CMAKE_CURRENT_SOURCE_DIR}/data/")
message(STATUS "")
