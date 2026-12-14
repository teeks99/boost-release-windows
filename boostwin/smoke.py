"""Building and running the smoke programs against a configuration's output.

Two things are checked, both by driving the checked-in Visual Studio project
for this toolset with msbuild rather than a direct cl.exe invocation --
closer to how someone consuming these binaries from Visual Studio actually
builds against them, and it doubles as a check that the project's own
include/lib paths (via the .props boostwin.vsproj writes) are still correct:

1. compile/run - smoke/vs/msvc-<toolset>/BoostSmoke.vcxproj builds a program
   that uses a dozen Boost libraries, linking purely through Boost's
   auto-linking, and its post-build step runs it;
2. python       - BoostSmokePython.vcxproj builds a Boost.Python extension
   module the same way, and its post-build step imports it.

The third check in a configuration's ``test.json``, inventory, is not here:
it never touches a compiler, so it lives in :mod:`boostwin.inventory`.

Both checks also run against the release archives, unpacked the way a user
unpacks them, from :mod:`boostwin.verify` -- alongside their CMake
counterparts in :mod:`boostwin.cmake_smoke`, which need a release's layout
and so cannot run against a stage directory.
"""
import json
import re
import subprocess
from pathlib import Path

from . import inventory, vsproj
from .util import Timer, log

# libboost_filesystem-vc143-mt-sgd-x64-1_92.lib
#   ^prefix ^stem      ^toolset ^tags   ^arch ^version
AUTOLINK_LINE = re.compile(r"Linking to lib file:\s*(\S+\.lib)")


def classify_autolink(lib_dir, names):
    """Split the libraries auto-linking asked for into Boost and system ones.

    Not every auto-linked library is ours: Boost.Atomic pulls in the Windows
    SDK's synchronization.lib for WaitOnAddress, for instance.  Only the Boost
    ones have to be in the staged directory.
    """
    boost = []
    system = []
    problems = []
    for name in names:
        # BOOST_LIB_DIAGNOSTIC stringizes an already quoted system library
        # name, so it can arrive as "synchronization".lib.
        name = name.replace('"', "")
        if re.match(r"^(lib)?boost_", name):
            boost.append(name)
            if not (Path(lib_dir) / name).exists():
                problems.append(
                    "{} was requested but is not in {}".format(name, lib_dir))
        else:
            system.append(name)
    if not boost:
        problems.append("no Boost libraries were auto-linked; "
                        "BOOST_LIB_DIAGNOSTIC produced nothing")
    return sorted(set(boost)), sorted(set(system)), problems


def _for_configuration(paths, build_config):
    """The library files among ``paths`` that are ``build_config``'s variant.

    A stage directory only holds one configuration, but an unpacked release
    holds all six of a compiler and architecture.  The variant's own spelling
    -- ``lib`` for a static library, none for an import library -- comes
    first, then the other, which is what a static-only library is in a
    shared build.
    """
    want = (inventory.expected_toolset_tag(build_config),
            inventory.expected_option_tags(build_config),
            inventory.expected_arch_tag(build_config))
    matching = []
    for path in paths:
        parsed = inventory.parse_library_name(path.name)
        if parsed and (parsed["toolset_tag"], parsed["option_tags"],
                       parsed["arch_tag"]) == want:
            matching.append((parsed["static_prefix"], path))
    static = build_config.link == "static"
    return ([path for prefix, path in matching if prefix == static]
            + [path for prefix, path in matching if prefix != static])


def extra_link_libraries(lib_dir, stems, build_config=None):
    """Locate the staged file for each library that must be named explicitly.

    A few Boost libraries call into another without auto-linking it -- most
    notably Boost.JSON, whose compiled code calls boost::charconv::to_chars
    while only including charconv's detail config, which carries no autolink
    block.  A shared build hides this inside the DLL; a static one does not.

    Given ``build_config``, only that configuration's files count, which is
    what lets this work on a directory holding several.
    """
    lib_dir = Path(lib_dir)
    resolved = []
    problems = []
    for stem in stems:
        matches = sorted(lib_dir.glob("*boost_{}-*.lib".format(stem)))
        if build_config is not None:
            matches = _for_configuration(matches, build_config)
        if matches:
            resolved.append(matches[0])
        else:
            problems.append(
                "boost_{} has to be linked explicitly but was not staged in "
                "{}".format(stem, lib_dir))
    return resolved, problems


# link.exe when a file on the link line is not there.  Worth picking out:
# when it is one of ours, the build never staged it, and saying only
# "msbuild exited with 1" sends the next person to look at the smoke
# project instead of at the b2 log, where the real failure is.
_MISSING_LIB = re.compile(r"LNK1104: cannot open file '([^']+)'")


def missing_link_libraries(output):
    """Boost libraries msbuild's output says the linker could not open."""
    return sorted({name for name in _MISSING_LIB.findall(output)
                   if re.match(r"^(lib)?boost_", name)})


# The error msbuild reports for a PostBuildEvent (or any other <Exec>-based
# build step) that exited non-zero.  BoostSmoke.vcxproj and
# BoostSmokePython.vcxproj both run the program they just built as their
# post-build step, so this is what tells "it failed to build" apart from
# "it built, but running it failed" without a second process of our own.
_POST_BUILD_FAILED = re.compile(r"\bMSB3073\b")


def _msbuild(workspace, build_config, toolchain, vcxproj, log_name,
             log_dir=None):
    """Run msbuild against ``vcxproj`` for this configuration.

    Verbosity is left at the default (normal) rather than turned down:
    both the BOOST_LIB_DIAGNOSTIC `#pragma message` lines and the smoke
    program's own output, echoed by the post-build step, need to survive
    in what gets captured. Returns ``(captured_output, returncode)``.
    """
    msbuild = vsproj.find_msbuild(toolchain.info["vs_path"])
    configuration = vsproj.configuration_name(build_config)
    platform = vsproj.platform_name(build_config)

    work = Path(log_dir) if log_dir else workspace.work(build_config) / "smoke"
    work.mkdir(parents=True, exist_ok=True)
    # Always Rebuild: the project's IntDir is shared by every link and
    # runtime-link combination of a variant, and an incremental build that
    # skips ClCompile emits no BOOST_LIB_DIAGNOSTIC lines to check.
    command = [str(msbuild), str(vcxproj), "/nologo", "/t:Rebuild",
               "/p:Configuration=" + configuration,
               "/p:Platform=" + platform]
    # The projects ask for WindowsTargetPlatformVersion 10.0, which means
    # "whichever Windows 10 SDK is installed" only from the v160 (Visual
    # Studio 2019) MSBuild targets onwards.  A v141 build goes through the
    # v150 targets instead, which take it literally, look for an SDK
    # directory named 10.0 and stop with MSB8036.  vcvarsall.bat has
    # already resolved a concrete version for this toolchain, so pass that
    # one down -- which also keeps the smoke build on the same SDK the
    # libraries under test were built against, for every toolset.
    windows_sdk = toolchain.info.get("windows_sdk")
    if windows_sdk:
        command.append("/p:WindowsTargetPlatformVersion=" + windows_sdk)
    completed = subprocess.run(
        command, cwd=str(vcxproj.parent), env=toolchain.env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    output = completed.stdout.decode("utf-8", errors="replace")
    print(output, flush=True)
    (work / log_name).write_text(output, encoding="utf-8")
    return output, completed.returncode


def check_compile_and_run(workspace, build_config, toolchain,
                          include_dir=None, lib_dir=None, log_dir=None):
    """Build and run the smoke program through the checked-in VS project.

    Both happen inside one msbuild invocation: BoostSmoke.vcxproj runs the
    program itself, as a post-build step, once it links successfully.
    Nothing here names a library file except the few `extra_link_libs`
    Boost does not auto-link, so a successful build is itself the check
    that library naming and this build variant agree; it is compiled with
    BOOST_LIB_DIAGNOSTIC, so msbuild's own captured output can be scanned
    for every name the compiler asked for.

    The headers and libraries are the source tree and this configuration's
    stage directory unless ``include_dir`` and ``lib_dir`` say otherwise,
    which is how ``boostwin verify`` points it at an unpacked release.

    Returns ``(compile_result, run_result)``; ``run_result`` is ``None``
    when the build never got far enough to run anything.
    """
    config = workspace.config
    if not vsproj.has_project(config, build_config):
        return {"name": "compile", "ok": False,
                "detail": "no Visual Studio project checked in for "
                          "msvc-{}; add one under smoke/vs/".format(
                              build_config.toolset.name)}, None

    lib_dir = Path(lib_dir) if lib_dir else workspace.stage_lib(build_config)
    extra, extra_problems = extra_link_libraries(
        lib_dir, config.smoke.extra_link_libs, build_config)
    if extra_problems:
        for problem in extra_problems:
            log("  link: " + problem)
        return {"name": "compile", "ok": False,
                "detail": "a library that has to be linked explicitly is "
                          "missing",
                "problems": extra_problems}, None

    vsproj.write_props(workspace, build_config, include_dir=include_dir,
                       lib_dir=lib_dir)
    output, returncode = _msbuild(
        workspace, build_config, toolchain,
        vsproj.vcxproj_path(config, build_config.toolset), "compile.log",
        log_dir=log_dir)

    requested = sorted(set(AUTOLINK_LINE.findall(output)))
    post_build_failed = bool(_POST_BUILD_FAILED.search(output))
    if returncode != 0 and not post_build_failed:
        # A Boost library the linker could not open was never staged, so
        # this is the build failing, not the smoke project.  The inventory
        # check says the same thing; saying it here too keeps the result
        # matrix from pointing in the wrong direction.
        unstaged = missing_link_libraries(output)
        result = {
            "name": "compile",
            "ok": False,
            "detail": "msbuild exited with {}".format(returncode),
            "autolink": requested,
        }
        if unstaged:
            result["detail"] = "the build did not stage " + ", ".join(unstaged)
            result["problems"] = [
                "{} was on the link line but is not in {}; see this "
                "configuration's build log".format(name, lib_dir)
                for name in unstaged]
            for problem in result["problems"]:
                log("  link: " + problem)
        return result, None

    boost, system, problems = classify_autolink(lib_dir, requested)
    detail = "{} Boost libraries auto-linked".format(len(boost))
    if system:
        detail += ", plus {} from the SDK".format(len(system))
    if problems:
        for problem in problems:
            log("  autolink: " + problem)
        return {
            "name": "compile",
            "ok": False,
            "detail": "auto-linked names do not match the staged files",
            "problems": problems,
            "autolink": boost,
            "system_libraries": system,
        }, None

    if not vsproj.output_exe(config, build_config).exists():
        return {"name": "compile", "ok": False,
                "detail": "msbuild succeeded but the executable was not "
                          "produced",
                "autolink": boost, "system_libraries": system}, None

    log(detail)
    compile_result = {
        "name": "compile",
        "ok": True,
        "detail": detail,
        "autolink": boost,
        "system_libraries": system,
    }
    run_result = {
        "name": "run",
        "ok": not post_build_failed,
        "detail": "ran as the project's post-build step" if not post_build_failed
        else "the smoke program exited with a non-zero status; see "
             "compile.log",
    }
    return compile_result, run_result


def python_extension_applies(config, build_config):
    """Boost.Python only makes sense against a shared library and runtime.

    Debug is fine: the dependency Python packages carry no debug binaries,
    but Boost.Python's wrap_python.hpp hides ``_DEBUG`` from ``Python.h`` so
    a debug extension still links the release import library, and the
    release interpreter can load it.
    """
    return (config.smoke.python_extension
            and build_config.link == "shared"
            and build_config.runtime_link == "shared")


def check_python_extension(workspace, build_config, toolchain,
                           include_dir=None, lib_dir=None, log_dir=None):
    """Build and import the Boost.Python extension via the checked-in project.

    Both happen inside one msbuild invocation: BoostSmokePython.vcxproj's
    post-build step imports the module with the matching interpreter and
    exercises it, which is the only way to tell that boost_python was
    actually built against the right interpreter -- a library that merely
    exists in the staged directory can still be unusable.  ``include_dir``,
    ``lib_dir`` and ``log_dir`` are as for :func:`check_compile_and_run`.
    """
    config = workspace.config
    python_root = workspace.python_root(build_config.arch)
    if not (python_root / "python.exe").exists():
        return {"name": "python", "ok": True, "skipped": True,
                "detail": "no interpreter at {}".format(
                    python_root / "python.exe")}
    if not vsproj.has_project(config, build_config):
        return {"name": "python", "ok": False,
                "detail": "no Visual Studio project checked in for "
                          "msvc-{}; add one under smoke/vs/".format(
                              build_config.toolset.name)}

    vsproj.write_props(workspace, build_config, include_dir=include_dir,
                       lib_dir=lib_dir)
    output, returncode = _msbuild(
        workspace, build_config, toolchain,
        vsproj.python_vcxproj_path(config, build_config.toolset),
        "python-compile.log", log_dir=log_dir)
    if returncode == 0:
        return {"name": "python", "ok": True,
                "detail": "built and imported successfully"}
    if _POST_BUILD_FAILED.search(output):
        return {"name": "python", "ok": False,
                "detail": "the extension failed to import; see "
                          "python-compile.log"}
    return {"name": "python", "ok": False,
            "detail": "building the extension failed with {}".format(
                returncode)}


def test(workspace, build_config, toolchain):
    """Run every applicable check and write ``meta/test.json``."""
    config = workspace.config
    results = []
    with Timer("test " + build_config.id):
        results.append(inventory.check_inventory(workspace, build_config))

        compile_result, run_result = check_compile_and_run(
            workspace, build_config, toolchain)
        results.append(compile_result)
        if run_result is not None:
            results.append(run_result)

        if python_extension_applies(config, build_config):
            results.append(check_python_extension(
                workspace, build_config, toolchain))

    summary = {
        "config": build_config.id,
        "toolset": build_config.toolset.name,
        "arch": build_config.arch.key,
        "variant": build_config.variant,
        "link": build_config.link,
        "runtime_link": build_config.runtime_link,
        "ok": all(result["ok"] for result in results),
        "checks": results,
    }
    target = workspace.test_json(build_config)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(summary, indent=2), encoding="utf-8")

    for result in results:
        log("  {:<10} {}  {}".format(
            result["name"],
            "skip" if result.get("skipped") else ("ok" if result["ok"] else "FAIL"),
            result.get("detail", "")))
    return summary
