# Builds smoke/python_ext.cpp into a Boost.Python extension module through
# Boost's own CMake packages, then imports it with the interpreter it was
# built for.  The CMake counterpart of
# smoke/vs/msvc-<toolset>/BoostSmokePython.vcxproj; see
# smoke/cmake/BoostSmoke/CMakeLists.txt for how both are driven.
#
# Only meaningful against the DLLs and the shared runtime.  Point
# Python3_EXECUTABLE at the interpreter the libraries were built against:
#
#   cmake -S smoke/cmake/BoostSmokePython -B build -G "NMake Makefiles"
#         -DCMAKE_BUILD_TYPE=Release
#         -DBoost_DIR=C:/boost_1_93_0/lib64-msvc-14.3/cmake/Boost-1.93.0
#         -DBoost_USE_STATIC_LIBS=OFF
#         -DPython3_EXECUTABLE=C:/Python314/python.exe
#   cmake --build build
#   ctest --test-dir build --output-on-failure

cmake_minimum_required(VERSION 3.21)
project(BoostSmokePython LANGUAGES CXX)

set(BOOST_SMOKE_VERSION "" CACHE STRING
    "The Boost version the packages must be, e.g. 1.93.0 (empty: any)")

if(Boost_USE_STATIC_RUNTIME)
  set(CMAKE_MSVC_RUNTIME_LIBRARY "MultiThreaded$<$<CONFIG:Debug>:Debug>")
endif()

set(_boost_version)
if(BOOST_SMOKE_VERSION)
  set(_boost_version ${BOOST_SMOKE_VERSION} EXACT)
endif()

find_package(Python3 REQUIRED COMPONENTS Interpreter Development.Module)

# Boost.Python's component carries the interpreter's version, e.g. python314:
# asking for that one is what makes the packages check the library was built
# for this interpreter.
set(_boost_python python${Python3_VERSION_MAJOR}${Python3_VERSION_MINOR})
find_package(Boost ${_boost_version} CONFIG REQUIRED
             COMPONENTS ${_boost_python})

# The module's file name is the one BOOST_PYTHON_MODULE declares.
Python3_add_library(boost_smoke_ext MODULE ../../python_ext.cpp)
target_link_libraries(boost_smoke_ext PRIVATE Boost::${_boost_python})
target_compile_features(boost_smoke_ext PRIVATE cxx_std_14)
target_compile_definitions(boost_smoke_ext PRIVATE _CRT_SECURE_NO_WARNINGS)
# pyconfig.h also asks the linker for python3XY.lib by name, which it then
# has to find on its search path.
if(Python3_LIBRARY_DIRS)
  target_link_directories(boost_smoke_ext PRIVATE ${Python3_LIBRARY_DIRS})
endif()
if(MSVC)
  target_compile_options(boost_smoke_ext PRIVATE /bigobj /Zc:__cplusplus)
endif()

# Importing it is the test.  Python does not use PATH to find an extension
# module's DLLs, so python_ext_test.py is handed the directory boost_python's
# DLL is in -- the one the packages give, which is the point.
enable_testing()
add_test(NAME boost_smoke_ext
  COMMAND "${Python3_EXECUTABLE}"
          "${CMAKE_CURRENT_SOURCE_DIR}/../../python_ext_test.py"
          "$<TARGET_FILE_DIR:boost_smoke_ext>"
          "$<TARGET_FILE_DIR:Boost::python>")
