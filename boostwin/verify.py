"""Smoke testing the release archives, unpacked the way a user unpacks them.

``boostwin test`` runs against a configuration's stage directory, before
anything has been packaged.  ``boostwin verify`` starts from the finished
archives instead: it unpacks the Boost source release the build started from,
unpacks one per-compiler zip into its top directory -- what README.md tells
a user to do -- and builds the smoke programs against the result, through
the checked-in Visual Studio projects (:mod:`boostwin.smoke`) and through
Boost's own CMake packages (:mod:`boostwin.cmake_smoke`).

Everything happens under ``<build root>/verify/msvc-<toolset>-<arch>/``, in
a directory with a space in its name, and away from where the libraries were
built: the 1.93.0 binaries' CMake packages pointed at a directory that
happened to exist on the build machine, and a check run where it exists
cannot see that.
"""
import json
from pathlib import Path

from . import cmake_smoke, msvc, package, smoke
from .util import Timer, extract, fail, log, rmtree

# What README.md tells a user to do, somewhere a user might do it.
UNPACKED = "unpacked by a user"

COLUMNS = ("compile", "run", "python", "cmake", "cmake-run", "cmake-python")


def pair_name(build_config):
    """``msvc-14.3-64``: one per-compiler zip, and one verify job."""
    return "msvc-{}-{}".format(build_config.toolset.name, build_config.arch.key)


def verify_dir(workspace, build_config):
    return workspace.root / "verify" / pair_name(build_config)


def results_dir(workspace, build_config):
    return verify_dir(workspace, build_config) / "results"


def jobs(configs):
    """One CI job per per-compiler zip, each with the configurations in it.

    The runner is the one the configurations built on, which is the one
    with their compiler.
    """
    targets = {}
    for build_config in configs:
        name = pair_name(build_config)
        entry = targets.setdefault(name, {
            "name": name,
            "runner": build_config.runner,
            "toolset": build_config.toolset.name,
            "arch": build_config.arch.key,
            "ids": [],
        })
        entry["ids"].append(build_config.id)
    for entry in targets.values():
        entry["ids"] = ",".join(entry["ids"])
    return list(targets.values())


def unpack(workspace, build_config, archives_dir):
    """Unpack the source release, then this compiler's zip into it.

    Returns ``(zip, Boost root, library directory)``.
    """
    config = workspace.config
    release = config.release
    if release.is_git:
        fail("verify unpacks the source release the build started from, and "
             "a build from git does not have one")
    archive = Path(archives_dir) / package.zip_name(config, build_config.lib_dir)
    if not archive.is_file():
        fail("{} is not there; verify checks the archives `package` "
             "writes".format(archive))
    source_archive = workspace.downloads / release.source_file
    if not source_archive.is_file():
        fail("source archive missing: {} (run 'fetch' first)".format(
            source_archive))

    target = verify_dir(workspace, build_config) / UNPACKED
    rmtree(target)
    target.mkdir(parents=True)
    with Timer("unpack {} and {}".format(source_archive.name, archive.name)):
        extract(source_archive, target, sevenzip=workspace.sevenzip)
        boost_root = target / release.source_archive_output
        if not boost_root.is_dir():
            fail("expected {} inside {}".format(boost_root.name,
                                                source_archive.name))
        extract(archive, boost_root)
    lib_dir = boost_root / build_config.lib_dir
    if not lib_dir.is_dir():
        fail("{} did not unpack to {}".format(archive.name, lib_dir))
    return archive, boost_root, lib_dir


def verify_configuration(workspace, build_config, archive, boost_root,
                         lib_dir):
    """Every smoke check for one configuration, against the unpacked release.

    Writes ``results/<config id>/verify.json`` beside the logs.
    """
    config = workspace.config
    out = results_dir(workspace, build_config) / build_config.id
    rmtree(out)
    out.mkdir(parents=True)
    work = verify_dir(workspace, build_config) / "cmake" / build_config.short_id
    python = smoke.python_extension_applies(config, build_config)
    checks = []
    with Timer("verify " + build_config.id):
        try:
            toolchain = msvc.prepare(workspace, build_config,
                                     install_missing=True)
        except SystemExit as error:
            checks.append({"name": "compile", "ok": False,
                           "detail": "no compiler: {}".format(error)})
        else:
            compile_result, run_result = smoke.check_compile_and_run(
                workspace, build_config, toolchain, include_dir=boost_root,
                lib_dir=lib_dir, log_dir=out)
            checks.append(compile_result)
            if run_result is not None:
                checks.append(run_result)
            if python:
                checks.append(smoke.check_python_extension(
                    workspace, build_config, toolchain, include_dir=boost_root,
                    lib_dir=lib_dir, log_dir=out))
            cmake_result, cmake_run = cmake_smoke.check_program(
                config, build_config, toolchain, lib_dir, work, out)
            checks.append(cmake_result)
            if cmake_run is not None:
                checks.append(cmake_run)
            if python:
                checks.append(cmake_smoke.check_python(
                    config, build_config, toolchain, lib_dir, work, out,
                    workspace.python_root(build_config.arch)))

    summary = {
        "config": build_config.id,
        "toolset": build_config.toolset.name,
        "arch": build_config.arch.key,
        "variant": build_config.variant,
        "link": build_config.link,
        "runtime_link": build_config.runtime_link,
        "archive": archive.name,
        "ok": all(check["ok"] for check in checks),
        "checks": checks,
    }
    (out / "verify.json").write_text(json.dumps(summary, indent=2),
                                     encoding="utf-8")
    for check in checks:
        log("  {:<13} {}  {}".format(
            check["name"],
            "skip" if check.get("skipped") else
            ("ok" if check["ok"] else "FAIL"),
            check.get("detail", "")))
    return summary


def mark(summary, name):
    for check in summary.get("checks", ()):
        if check.get("name") == name:
            if check.get("skipped"):
                return "-"
            return "X" if check.get("ok") else "FAIL"
    return "-"


def verify_matrix(summaries):
    """The same layout as result_matrix.txt, one row per configuration."""
    header = "{:<10} {:<5} {:<8} {:<7} {:<13} ".format(
        "toolset", "arch", "variant", "link", "runtime-link") + " ".join(
            "{:<12}".format(name) for name in COLUMNS)
    lines = ["", header, "-" * len(header)]
    for summary in summaries:
        lines.append("{:<10} {:<5} {:<8} {:<7} {:<13} ".format(
            "msvc-" + summary["toolset"], summary["arch"], summary["variant"],
            summary["link"], summary["runtime_link"]) + " ".join(
                "{:<12}".format(mark(summary, name)) for name in COLUMNS))
    lines += [
        "",
        "compile, run, python   the Visual Studio smoke projects, as in "
        "result_matrix.txt",
        "cmake                  smoke.cpp built through find_package(Boost), "
        "from nothing but Boost_DIR",
        "cmake-run              that program ran under ctest",
        "cmake-python           the Boost.Python module built through the "
        "packages and imported",
        "",
    ]
    return "\n".join(lines)


def verify(workspace, configs, archives_dir=None):
    """Smoke test ``configs`` from the release archives; returns the summaries."""
    archives_dir = Path(archives_dir) if archives_dir else workspace.out
    groups = {}
    for build_config in configs:
        groups.setdefault(pair_name(build_config), []).append(build_config)

    summaries = []
    for name, group in groups.items():
        archive, boost_root, lib_dir = unpack(workspace, group[0],
                                              archives_dir)
        mine = [verify_configuration(workspace, build_config, archive,
                                     boost_root, lib_dir)
                for build_config in group]
        text = verify_matrix(mine)
        print(text)
        target = results_dir(workspace, group[0]) / "verify_matrix.txt"
        target.write_text(text, encoding="utf-8")
        summaries += mine
    return summaries
