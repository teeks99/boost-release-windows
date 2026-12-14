# Builds smoke/smoke.cpp through Boost's own CMake packages --
# find_package(Boost CONFIG) -- the way a CMake user of these binaries does.
#
# This is the CMake counterpart of smoke/vs/msvc-<toolset>/BoostSmoke.vcxproj,
# and one project serves every toolset.  Unlike the Visual Studio project it
# is told nothing but where one library directory's CMake packages are: the
# headers, the libraries, the DLLs and the dependencies between libraries all
# come from what b2 wrote into lib<NN>-msvc-<X.Y>/cmake.  That is the part a
# Visual Studio project never exercises, and the part the 1.93.0 binaries
# shipped broken.
#
# `boostwin verify` builds it once per configuration against an unpacked
# release archive.  By hand, from a Developer Command Prompt for the compiler
# and architecture the libraries were built for:
#
#   cmake -S smoke/cmake/BoostSmoke -B build -G "NMake Makefiles"
#         -DCMAKE_BUILD_TYPE=Release
#         -DBoost_DIR=C:/boost_1_93_0/lib64-msvc-14.3/cmake/Boost-1.93.0
#         -DBoost_USE_STATIC_LIBS=ON
#   cmake --build build
#   ctest --test-dir build --output-on-failure
#
# Boost_USE_STATIC_LIBS picks static libraries or DLLs (on Windows Boost's
# packages pick static when it is not set), and Boost_USE_STATIC_RUNTIME=ON
# the libraries built against the static runtime, which this project then
# uses too.

cmake_minimum_required(VERSION 3.21)
project(BoostSmoke LANGUAGES CXX)

set(BOOST_SMOKE_VERSION "" CACHE STRING
    "The Boost version the packages must be, e.g. 1.93.0 (empty: any)")

# The runtime has to match the libraries', and has to be chosen before any
# target exists.
if(Boost_USE_STATIC_RUNTIME)
  set(CMAKE_MSVC_RUNTIME_LIBRARY "MultiThreaded$<$<CONFIG:Debug>:Debug>")
endif()

set(_boost_version)
if(BOOST_SMOKE_VERSION)
  set(_boost_version ${BOOST_SMOKE_VERSION} EXACT)
endif()

# Every compiled library smoke.cpp uses, and nothing else: what each one
# needs in turn (charconv for json, zlib and bzip2 for iostreams, ...) is the
# packages' business.  The header-only ones come with Boost::headers.
set(_boost_components
    atomic chrono context date_time filesystem iostreams json
    program_options random regex serialization thread timer url
    wserialization)
find_package(Boost ${_boost_version} CONFIG REQUIRED
             COMPONENTS ${_boost_components})

add_executable(BoostSmoke ../../smoke.cpp)
foreach(_component IN LISTS _boost_components)
  target_link_libraries(BoostSmoke PRIVATE Boost::${_component})
endforeach()
target_compile_features(BoostSmoke PRIVATE cxx_std_14)
target_compile_definitions(BoostSmoke PRIVATE _CRT_SECURE_NO_WARNINGS)
# BOOST_LIB_DIAGNOSTIC, so the build log shows anything still auto-linked.
if(TARGET Boost::diagnostic_definitions)
  target_link_libraries(BoostSmoke PRIVATE Boost::diagnostic_definitions)
endif()
if(MSVC)
  # The same reasons as in the Visual Studio project: the program needs
  # /bigobj, Boost's version checks want /Zc:__cplusplus, and
  # boost/iostreams/filter/bzip2.hpp warns C4275 every time, harmlessly.
  target_compile_options(BoostSmoke PRIVATE /bigobj /Zc:__cplusplus /wd4275)
endif()

# Boost.Context on Windows on ARM64 is the WinFiber implementation, and
# nothing tells the headers so (README.md): code using it has to define
# BOOST_USE_WINFIB itself, so this does, as a user has to.
if(CMAKE_CXX_COMPILER_ARCHITECTURE_ID MATCHES "^[Aa][Rr][Mm]64")
  target_compile_definitions(BoostSmoke PRIVATE BOOST_USE_WINFIB)
endif()

# A program linked against the DLLs needs them beside it.  Copying them from
# where the packages say they are is also the check that they are there.
if(NOT Boost_USE_STATIC_LIBS)
  add_custom_command(TARGET BoostSmoke POST_BUILD
    COMMAND ${CMAKE_COMMAND} -E copy_if_different
            $<TARGET_RUNTIME_DLLS:BoostSmoke> $<TARGET_FILE_DIR:BoostSmoke>
    COMMAND_EXPAND_LISTS)
endif()

enable_testing()
add_test(NAME BoostSmoke COMMAND BoostSmoke)
