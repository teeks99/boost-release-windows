"""Building the smoke programs through Boost's own CMake packages.

``smoke/cmake/`` holds a CMake project beside each Visual Studio smoke
project: ``BoostSmoke`` builds and runs smoke/smoke.cpp, ``BoostSmokePython``
builds and imports smoke/python_ext.cpp.  The Visual Studio projects are
handed the include and library directories.  These are handed nothing but
``Boost_DIR``, and find everything else through the packages b2 wrote into
the library directory -- the headers, the libraries, the DLLs and the
dependencies between libraries -- which is how a CMake user consumes these
binaries.  The 1.93.0 packages sent ``find_package(Boost)`` looking for the
headers in a directory that only existed on the build machine.

The packages only work in a release's layout, with the library directory
beside ``boost/``, and a stage directory is not one.  So these run from
``boostwin verify``, against an unpacked archive, rather than from
``boostwin test``.

The generator is NMake Makefiles, run inside the configuration's own MSVC
environment, so the compiler is exactly the one the libraries were built
with, chosen the same way, and there is no Visual Studio generator or
toolset name to map it onto.
"""
import re
import shutil
import subprocess
from pathlib import Path

from . import inventory
from .util import log, rmtree

PROGRAM = "BoostSmoke"
PYTHON = "BoostSmokePython"

# Boost_VERBOSE has every package report the library file it picked.
_SELECTED = re.compile(r"\[x\]\s+(\S+)")


def project_dir(config, name):
    return config.root / "smoke" / "cmake" / name


def find_cmake(toolchain):
    """The cmake.exe to use: the copy this Visual Studio ships, else PATH.

    Visual Studio's own copy is the one its CMake integration uses, and it
    is new enough to know that Visual Studio's compilers.
    """
    vs_path = toolchain.info.get("vs_path")
    if vs_path:
        bundled = (Path(vs_path) / "Common7" / "IDE" / "CommonExtensions"
                   / "Microsoft" / "CMake" / "CMake" / "bin" / "cmake.exe")
        if bundled.exists():
            return bundled
    found = shutil.which("cmake", path=toolchain.env.get("PATH"))
    return Path(found) if found else None


def boost_package_dir(lib_dir):
    """``<lib_dir>/cmake/Boost-<version>``: where ``Boost_DIR`` points."""
    matches = sorted((Path(lib_dir) / "cmake").glob("Boost-*/BoostConfig.cmake"))
    return matches[0].parent if len(matches) == 1 else None


def package_version(package_dir):
    """``.../Boost-1.93.0`` -> ``1.93.0``."""
    return Path(package_dir).name.partition("-")[2]


def _switch(value):
    return "ON" if value else "OFF"


def configure_arguments(build_config, project, build_dir, package_dir,
                        cl=None, extra=()):
    """The ``cmake`` command line for one project and configuration.

    Only this configuration's own variant is allowed to match: everything
    that picks one is set, debug and release included, so a passing build
    cannot have come from another configuration's files.
    """
    debug = build_config.variant == "debug"
    arguments = [
        "-S", str(project), "-B", str(build_dir),
        "-G", "NMake Makefiles",
        "-DCMAKE_BUILD_TYPE=" + ("Debug" if debug else "Release"),
        "-DBoost_DIR=" + Path(package_dir).as_posix(),
        "-DBOOST_SMOKE_VERSION=" + package_version(package_dir),
        "-DBoost_USE_STATIC_LIBS=" + _switch(build_config.link == "static"),
        "-DBoost_USE_STATIC_RUNTIME="
        + _switch(build_config.runtime_link == "static"),
        "-DBoost_USE_DEBUG_LIBS=" + _switch(debug),
        "-DBoost_USE_RELEASE_LIBS=" + _switch(not debug),
        # Has every package say which library file it picked.
        "-DBoost_VERBOSE=ON",
    ]
    if cl:
        arguments.append("-DCMAKE_CXX_COMPILER=" + Path(cl).as_posix())
    return arguments + list(extra)


def python_arguments(python_root):
    """Pin FindPython3 to the interpreter Boost.Python was built against.

    The runner has Pythons of its own, in the registry and on PATH.
    """
    python_root = Path(python_root)
    return [
        "-DPython3_EXECUTABLE=" + (python_root / "python.exe").as_posix(),
        "-DPython3_ROOT_DIR=" + python_root.as_posix(),
        "-DPython3_FIND_REGISTRY=NEVER",
        "-DPython3_FIND_STRATEGY=LOCATION",
    ]


def selected_libraries(output):
    """The library files the packages picked, from Boost_VERBOSE's output."""
    return sorted(set(_SELECTED.findall(output)))


def foreign_libraries(build_config, names):
    """Picked files that are not this configuration's variant."""
    want = (inventory.expected_toolset_tag(build_config),
            inventory.expected_option_tags(build_config),
            inventory.expected_arch_tag(build_config))
    foreign = []
    for name in names:
        parsed = inventory.parse_library_name(name)
        if parsed is None or (parsed["toolset_tag"], parsed["option_tags"],
                              parsed["arch_tag"]) != want:
            foreign.append(name)
    return foreign


class _Session(object):
    """One project's configure, build and test, logged to one file."""

    def __init__(self, cmake, env, log_path):
        self.cmake = Path(cmake)
        self.env = env
        self.log_path = Path(log_path)
        self.text = []

    @property
    def ctest(self):
        return self.cmake.with_name("ctest" + self.cmake.suffix)

    def run(self, command, cwd=None):
        completed = subprocess.run(
            [str(part) for part in command], cwd=str(cwd) if cwd else None,
            env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        output = completed.stdout.decode("utf-8", errors="replace")
        print(output, flush=True)
        self.text.append("=== {} ===\n{}".format(
            subprocess.list2cmdline([str(part) for part in command]), output))
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self.log_path.write_text("\n".join(self.text), encoding="utf-8")
        return completed.returncode, output

    def version(self):
        code, output = self.run([self.cmake, "--version"])
        first = output.strip().splitlines()[0] if output.strip() else ""
        return first if code == 0 else "an unknown CMake"


def _prerequisites(name, toolchain, lib_dir):
    """``(cmake, package dir, failure)``; failure is a result dict or None."""
    cmake = find_cmake(toolchain)
    if cmake is None:
        return None, None, {
            "name": name, "ok": False,
            "detail": "no cmake.exe in Visual Studio at {} or on PATH".format(
                toolchain.info.get("vs_path", "?"))}
    package_dir = boost_package_dir(lib_dir)
    if package_dir is None:
        return cmake, None, {
            "name": name, "ok": False,
            "detail": "{} does not hold exactly one cmake/Boost-*/"
                      "BoostConfig.cmake".format(lib_dir)}
    return cmake, package_dir, None


def _configure_and_build(session, build_config, project, build_dir,
                         package_dir, toolchain, extra=()):
    """``(stage that failed or None, picked libraries)``."""
    rmtree(build_dir)
    code, output = session.run([session.cmake] + configure_arguments(
        build_config, project, build_dir, package_dir, cl=toolchain.cl,
        extra=extra))
    picked = selected_libraries(output)
    if code != 0:
        return "configure", picked
    code, _output = session.run([session.cmake, "--build", build_dir])
    if code != 0:
        return "build", picked
    return None, picked


def _ctest(session, build_dir):
    code, _output = session.run(
        [session.ctest, "--output-on-failure", "--no-tests=error",
         "--timeout", "600"], cwd=build_dir)
    return code == 0


def check_program(config, build_config, toolchain, lib_dir, work_dir,
                  log_dir):
    """Build smoke.cpp through the packages, then run it under ctest.

    Returns ``(cmake_result, run_result)``; ``run_result`` is None when
    nothing was built to run.
    """
    cmake, package_dir, failure = _prerequisites("cmake", toolchain, lib_dir)
    if failure:
        return failure, None
    session = _Session(cmake, toolchain.env, Path(log_dir) / "cmake.log")
    version = session.version()
    failed, picked = _configure_and_build(
        session, build_config, project_dir(config, PROGRAM),
        Path(work_dir) / PROGRAM, package_dir, toolchain)
    result = {"name": "cmake", "ok": False, "libraries": picked,
              "cmake": version}
    if failed == "configure":
        result["detail"] = ("find_package(Boost) failed with the packages in "
                            "{}; see cmake.log".format(package_dir))
        return result, None
    foreign = foreign_libraries(build_config, picked)
    if foreign:
        result["detail"] = "the packages picked another configuration's files"
        result["problems"] = foreign
        return result, None
    if failed == "build":
        result["detail"] = "the build failed; see cmake.log"
        return result, None
    result["ok"] = True
    result["detail"] = "{} libraries from the packages, {}".format(
        len(picked), version)
    log(result["detail"])
    ran = _ctest(session, Path(work_dir) / PROGRAM)
    return result, {
        "name": "cmake-run", "ok": ran,
        "detail": "ran under ctest" if ran
        else "the smoke program failed under ctest; see cmake.log"}


def check_python(config, build_config, toolchain, lib_dir, work_dir, log_dir,
                 python_root):
    """Build the Boost.Python module through the packages, and import it."""
    if not (Path(python_root) / "python.exe").exists():
        return {"name": "cmake-python", "ok": True, "skipped": True,
                "detail": "no interpreter at {}".format(
                    Path(python_root) / "python.exe")}
    cmake, package_dir, failure = _prerequisites("cmake-python", toolchain,
                                                 lib_dir)
    if failure:
        return failure
    session = _Session(cmake, toolchain.env,
                       Path(log_dir) / "cmake-python.log")
    build_dir = Path(work_dir) / PYTHON
    failed, picked = _configure_and_build(
        session, build_config, project_dir(config, PYTHON), build_dir,
        package_dir, toolchain, extra=python_arguments(python_root))
    result = {"name": "cmake-python", "ok": False, "libraries": picked}
    if failed:
        result["detail"] = "the {} step failed; see cmake-python.log".format(
            failed)
        return result
    if not _ctest(session, build_dir):
        result["detail"] = ("the extension built but did not import; see "
                            "cmake-python.log")
        return result
    result["ok"] = True
    result["detail"] = "built and imported successfully"
    return result
