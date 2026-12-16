"""Turning per-configuration staged directories into release artifacts.

This step never needs a compiler, so it runs on any machine: on a build VM it
reads the ``stage`` directory the local builds wrote, and in CI it reads the
directory the build jobs' artifacts were downloaded into.  Once the archives
are written, :mod:`boostwin.audit` checks them against what went into them.
"""
import json
import shutil
import zipfile
from pathlib import Path

from . import audit
from .paths import SECOND_PASS_LOG
from .util import (Timer, fail, format_size, log, merge_tree, rmtree, run,
                   sha256)

LIB_DIR_GLOB = "lib*-msvc-*"


def find_stage_dirs(stages_root):
    """Locate every staged ``libNN-msvc-X.Y`` directory under ``stages_root``.

    Searched rather than assumed, because the layout differs between a local
    build tree and a directory of downloaded CI artifacts.
    """
    stages_root = Path(stages_root)
    if not stages_root.is_dir():
        fail("no staged output at {}".format(stages_root))
    found = []
    for depth in ("", "*/", "*/*/"):
        found += [p for p in stages_root.glob(depth + LIB_DIR_GLOB)
                  if p.is_dir()]
    unique = {}
    for path in found:
        unique.setdefault(str(path), path)
    return sorted(unique.values(), key=lambda p: (p.name, str(p)))


def find_meta(stages_root, filename):
    stages_root = Path(stages_root)
    return sorted(stages_root.glob("**/meta/" + filename))


def load_json_meta(stages_root, filename):
    records = []
    for path in find_meta(stages_root, filename):
        try:
            records.append(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError) as error:
            log("warning: could not read {}: {}".format(path, error))
    return records


def _config_id_for(meta_dir, by_id):
    """Work out which configuration a meta directory belongs to.

    The directory name is the artifact name in CI and the configuration id
    locally, so prefer what the configuration wrote about itself.
    """
    for name in ("toolchain.json", "build.json", "test.json"):
        path = meta_dir / name
        if path.exists():
            try:
                recorded = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if recorded.get("config") in by_id:
                return recorded["config"]
    directory = meta_dir.parent.name
    matches = [key for key in by_id if key in directory]
    if matches:
        return max(matches, key=len)
    return directory


def describe_lib_dirs(lib_dirs):
    """Split ``lib64-msvc-14.3`` names back into toolsets and architectures."""
    toolsets = []
    archs = []
    for name in lib_dirs:
        arch, _, toolset = name.partition("-msvc-")
        arch = arch[len("lib"):]
        if toolset and toolset not in toolsets:
            toolsets.append(toolset)
        if arch and arch not in archs:
            archs.append(arch)
    return sorted(toolsets), sorted(archs)


def full_archive_name(config, lib_dirs):
    """Name the everything archive after what is actually inside it.

    A complete build is ``...-bin-msvc-all.7z`` and says no more than that:
    ``all`` already means every compiler and every architecture, so listing
    them only dates the name the next time one is added.

    A build of part of the matrix -- one compiler while trying something
    out, or a rerun of the configurations that failed -- must not produce a
    file called ``msvc-all`` that only holds one library directory, so that
    one does spell out what is inside.
    """
    toolsets, archs = describe_lib_dirs(lib_dirs)
    complete = (toolsets == sorted(t.name for t in config.toolsets)
                and archs == sorted(config.arch_keys))
    if complete:
        return "{}-bin-msvc-all.7z".format(config.release.release_name)
    return "{}-bin-msvc-partial-{}-{}.7z".format(
        config.release.release_name, "-".join(toolsets), "-".join(archs))


def zip_name(config, lib_dir):
    """``lib64-msvc-14.3`` -> ``boost_1_93_0-bin-msvc-14.3-64.zip``."""
    arch, _, toolset = lib_dir.partition("-msvc-")
    arch = arch[len("lib"):]
    return "{}-bin-msvc-{}-{}.zip".format(
        config.release.release_name, toolset, arch)


def missing_lib_dirs(config, lib_dirs):
    """Library directories the full matrix would have produced but did not."""
    expected = []
    for build_config in config.matrix():
        if build_config.lib_dir not in expected:
            expected.append(build_config.lib_dir)
    return [name for name in expected if name not in lib_dirs]


def merge_into_source(workspace, stages_root):
    """Copy every staged library directory into the Boost source tree."""
    source = workspace.source
    if not source.is_dir():
        fail("the Boost source tree is missing at {}; run 'prepare' first"
             .format(source))
    merged = {}
    for stage_dir in find_stage_dirs(stages_root):
        target = source / stage_dir.name
        merge_tree(stage_dir, target)
        merged.setdefault(stage_dir.name, 0)
        merged[stage_dir.name] += 1
    if not merged:
        fail("no {} directories found under {}".format(
            LIB_DIR_GLOB, stages_root))
    for name in sorted(merged):
        count = len(list((source / name).iterdir()))
        log("merged {} configuration(s) into {} ({} files)".format(
            merged[name], name, count))
    return sorted(merged)


def dependency_versions(config, toolchains):
    """Build DEPENDENCY_VERSIONS.txt from what the builds actually used."""
    release = config.release
    lines = [
        "Boost {} ({})".format(release.dotted_version, release.release_name),
        "Source: {}".format(release.source_url),
        "",
        "Python: {} (used for Boost.Python)".format(config.deps.python),
        "zlib: {}".format(config.deps.zlib),
        "bzip2: {}".format(config.deps.bzip2),
        "",
        "Compilers:",
    ]
    seen = {}
    for record in toolchains:
        key = record.get("toolset", "?")
        if key in seen:
            continue
        seen[key] = record
    for key in sorted(seen):
        record = seen[key]
        lines.append(
            "  msvc-{} - {} - MSVC {} - {} {} - Windows SDK {}".format(
                key,
                record.get("vs_display", ""),
                record.get("msvc_toolset", "?"),
                record.get("vs_product", "?"),
                record.get("vs_version", "?"),
                record.get("windows_sdk", "?") or "(default)"))
    lines.append("")
    return "\n".join(lines)


def write_dependency_versions(workspace, stages_root, lib_dirs):
    config = workspace.config
    toolchains = load_json_meta(stages_root, "toolchain.json")
    text = dependency_versions(config, toolchains)
    root_file = workspace.source / "DEPENDENCY_VERSIONS.txt"
    root_file.write_text(text, encoding="utf-8")
    for name in lib_dirs:
        shutil.copy(root_file, workspace.source / name / "DEPENDENCY_VERSIONS.txt")
    (workspace.out / "DEPENDENCY_VERSIONS.txt").write_text(text, encoding="utf-8")
    log("wrote DEPENDENCY_VERSIONS.txt for {} library directories"
        .format(len(lib_dirs)))
    return text


def collect_logs(workspace, stages_root):
    """Concatenate each configuration's b2 log into one file per architecture."""
    config = workspace.config
    by_id = {build_config.id: build_config for build_config in config.matrix()}
    by_arch = {}
    for path in find_meta(stages_root, "build.log"):
        config_id = _config_id_for(path.parent, by_id)
        build_config = by_id.get(config_id)
        arch = build_config.arch.key if build_config else "unknown"
        by_arch.setdefault(arch, []).append((config_id, path))

    written = []
    for arch, entries in sorted(by_arch.items()):
        target = workspace.out / "{}-{}bitlog.txt".format(
            config.release.release_name, arch)
        with open(target, "w", encoding="utf-8", errors="replace") as out:
            for config_id, path in sorted(entries):
                out.write("\n{}\n=== {} ===\n{}\n".format(
                    "=" * 78, config_id, "=" * 78))
                out.write(path.read_text(encoding="utf-8", errors="replace"))
                # Only there when b2 failed: what it made of a second try.
                second = path.with_name(SECOND_PASS_LOG)
                if second.exists():
                    out.write("\n{}\n=== {}, second pass ===\n{}\n".format(
                        "=" * 78, config_id, "=" * 78))
                    out.write(second.read_text(encoding="utf-8",
                                               errors="replace"))
        log("wrote {} ({})".format(target.name,
                                   format_size(target.stat().st_size)))
        written.append(target)
    return written


def _inventory_libraries(record):
    for check in record.get("checks", ()):
        if check.get("name") == "inventory":
            return set(check.get("libraries", ()))
    return set()


def unexpected_libraries(config, build_config):
    """Libraries ``build.toml`` says this configuration should not have.

    Boost.Python is absent from the static-runtime variants, and
    Boost.Coroutine and Boost.Fiber from arm64.  Both are declared in
    ``[smoke].conditional_libs``, so neither is evidence that something
    stopped building -- while a library nobody declared going missing from
    one configuration still is.
    """
    substitutions = {"python_tag": config.deps.python_tag}
    names = set()
    for entry in config.smoke.conditional_libs:
        if not entry.applies_to(build_config):
            names.update(name.format(**substitutions) for name in entry.libs)
    return names


def _compare_group(label, configs, excluded):
    """Report libraries present in some members of a group but not others."""
    problems = []
    union = set()
    for libraries in configs.values():
        union |= libraries
    for config_id, libraries in sorted(configs.items()):
        missing = union - libraries - excluded.get(config_id, frozenset())
        if missing:
            problems.append("{} ({}): missing {}".format(
                config_id, label, ", ".join(sorted(missing))))
    return problems


def check_consistency(workspace, stages_root):
    """Configurations that should match each other had better match.

    Two groupings catch two different failures: comparing the variants of one
    compiler and architecture catches a library that stopped building for,
    say, the static-runtime debug build, and comparing the same variant across
    compilers catches one that stopped building for a single toolset.
    """
    config = workspace.config
    known = {build_config.id: build_config
             for build_config in config.matrix()}
    tests = load_json_meta(stages_root, "test.json")
    by_target = {}
    by_variant = {}
    excluded = {}
    for record in tests:
        config_id = record.get("config")
        libraries = _inventory_libraries(record)
        target = "msvc-{} {}".format(record.get("toolset"), record.get("arch"))
        variant = "{} {} {}".format(record.get("variant"), record.get("link"),
                                    record.get("runtime_link"))
        by_target.setdefault(target, {})[config_id] = libraries
        by_variant.setdefault(variant, {})[config_id] = libraries
        build_config = known.get(config_id)
        if build_config is not None:
            excluded[config_id] = unexpected_libraries(config, build_config)

    problems = []
    for label, configs in sorted(by_target.items()):
        problems += _compare_group(label, configs, excluded)
    for label, configs in sorted(by_variant.items()):
        problems += _compare_group(label, configs, excluded)

    for problem in sorted(set(problems)):
        log("warning: inconsistent libraries -- " + problem)
    return problems


def load_results(stages_root):
    """``(tests, builds)``: every recorded test.json and build.json, by id."""
    tests = {record.get("config"): record
             for record in load_json_meta(stages_root, "test.json")}
    builds = {record.get("config"): record
              for record in load_json_meta(stages_root, "build.json")}
    return tests, builds


def _archive_section(archives):
    """The rows result_matrix.txt gives the archives :mod:`audit` checked."""
    width = max(len("archive"), max(len(a["archive"]) for a in archives))
    header = "{:<{w}} {:>7}  {:<6}".format("archive", "files", "check",
                                          w=width)
    lines = ["", header, "-" * len(header)]
    for result in archives:
        # The padding after FAIL matters: release.yaml looks for " FAIL ".
        lines.append("{:<{w}} {:>7}  {:<6}".format(
            result["archive"], result["files"],
            "X" if result["ok"] else "FAIL", w=width))
    lines += [
        "",
        "check      every file is the one it was made from (name, size and "
        "CRC), the",
        "           .7z unpacks, and every CMake package finds its headers, "
        "libraries",
        "           and DLLs inside the release; see boostwin/audit.py",
        "",
    ]
    problems = [(result["archive"], problem) for result in archives
                for problem in result["problems"]]
    if problems:
        lines.append("Problems found in the archives:")
        lines += ["  {}: {}".format(name, problem)
                  for name, problem in problems]
        lines.append("")
    return lines


def result_matrix(workspace, stages_root=None, archives=(), results=None):
    """Regenerate result_matrix.txt from the smoke test results.

    Every configuration in the matrix gets a row, built or not, and so does
    every archive in ``archives`` (:func:`boostwin.audit.check_archives`).
    .github/workflows/release.yaml refuses to publish a build with a ``?`` or
    a ``FAIL`` in either.  ``results`` is what :func:`load_results` read,
    for when the stage directories are gone by the time this is written.
    """
    config = workspace.config
    tests, builds = (results if results is not None
                     else load_results(stages_root))

    header = "{:<10} {:<5} {:<8} {:<7} {:<13} {:<6} {:<10} {:<8} {:<4} {:<7}".format(
        "toolset", "arch", "variant", "link", "runtime-link", "build",
        "inventory", "compile", "run", "python")
    lines = ["", header, "-" * len(header)]
    for build_config in config.matrix():
        record = tests.get(build_config.id)
        build_record = builds.get(build_config.id)

        def mark(name):
            if record is None:
                return "?"
            for check in record.get("checks", ()):
                if check.get("name") == name:
                    if check.get("skipped"):
                        return "-"
                    return "X" if check.get("ok") else "FAIL"
            return "-"

        second_pass = (build_record or {}).get("second_pass") or {}
        if build_record is None:
            build_mark = "?"
        elif build_record.get("b2_exit_code") == 0:
            build_mark = "X"
        elif second_pass.get("b2_exit_code") == 0:
            build_mark = "retry"
        else:
            build_mark = "warn"

        lines.append(
            "{:<10} {:<5} {:<8} {:<7} {:<13} {:<6} {:<10} {:<8} {:<4} {:<7}".format(
                "msvc-" + build_config.toolset.name,
                build_config.arch.key,
                build_config.variant,
                build_config.link,
                build_config.runtime_link,
                build_mark,
                mark("inventory"),
                mark("compile"),
                mark("run"),
                mark("python")))

    lines += [
        "",
        "build      b2 finished with exit code 0 ('retry' means only on a "
        "second pass, which tries just what failed; 'warn' means some "
        "targets failed both times -- see the build log)",
        "inventory  every staged file is named for this configuration and no "
        "required library is missing",
        "compile    the smoke program compiled and every auto-linked name "
        "resolved to a staged file",
        "run        the smoke program ran and all of its checks passed",
        "python     a Boost.Python extension module built and imported "
        "('-' where that does not apply)",
        "",
    ]
    if archives:
        lines += _archive_section(archives)
    text = "\n".join(lines)
    (workspace.out / "result_matrix.txt").write_text(text, encoding="utf-8")
    return text


def make_zip(workspace, directory, target):
    """Zip ``directory`` so it unpacks as ``<directory name>/...``."""
    directory = Path(directory)
    target = Path(target)
    if target.exists():
        target.unlink()
    sevenzip = workspace.sevenzip
    if sevenzip:
        run([sevenzip, "a", "-tzip", "-mx=5", "-mmt=on", "-bso0", "-bsp0",
             str(target), directory.name],
            cwd=directory.parent)
    else:
        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED,
                             compresslevel=6) as archive:
            for path in sorted(directory.rglob("*")):
                if path.is_file():
                    archive.write(path, path.relative_to(directory.parent))
    log("wrote {} ({})".format(target.name, format_size(target.stat().st_size)))
    return target


def make_7z(workspace, directory, target, extra_args=()):
    sevenzip = workspace.sevenzip
    if not sevenzip:
        log("warning: no 7-Zip binary available, skipping {}".format(
            Path(target).name))
        return None
    directory = Path(directory)
    target = Path(target)
    if target.exists():
        target.unlink()
    run([sevenzip, "a", "-bso0", "-bsp0", *extra_args, str(target),
         directory.name],
        cwd=directory.parent)
    log("wrote {} ({})".format(target.name, format_size(target.stat().st_size)))
    return target


def write_checksums(workspace):
    files = sorted(p for p in workspace.out.iterdir()
                   if p.is_file() and p.name != "SHA256SUMS")
    lines = ["{}  {}".format(sha256(path), path.name) for path in files]
    target = workspace.out / "SHA256SUMS"
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    log("wrote SHA256SUMS for {} files".format(len(files)))
    return target


def package(workspace, stages_root=None, per_config=True, full=True,
            checksums=True, discard_stages=False):
    """Produce every release artifact from the staged build output.

    Returns :func:`boostwin.audit.check_archives`' verdict on every archive
    written, which result_matrix.txt also records.
    """
    config = workspace.config
    stages_root = Path(stages_root) if stages_root else workspace.stages
    workspace.out.mkdir(parents=True, exist_ok=True)

    with Timer("package"):
        conflicts = audit.merge_conflicts(find_stage_dirs(stages_root))
        lib_dirs = merge_into_source(workspace, stages_root)
        absent = missing_lib_dirs(config, lib_dirs)
        if absent:
            log("warning: this is a partial build -- nothing was staged for "
                + ", ".join(absent))
            log("warning: the archives are named accordingly and are not a "
                "complete release")
        write_dependency_versions(workspace, stages_root, lib_dirs)
        collect_logs(workspace, stages_root)
        check_consistency(workspace, stages_root)
        # Read now: result_matrix.txt is written once the archives have
        # been checked, and the stage directories may be gone by then.
        results = load_results(stages_root)

        if discard_stages:
            # Everything worth keeping has been merged or summarised by now,
            # and on a CI runner this is the difference between fitting on
            # disk and not.
            log("discarding staged copies under {}".format(stages_root))
            rmtree(stages_root)

        archives = []
        if per_config:
            for name in lib_dirs:
                target = make_zip(workspace, workspace.source / name,
                                  workspace.out / zip_name(config, name))
                archives.append((target, workspace.source / name))

        if full:
            target = make_7z(workspace, workspace.source,
                             workspace.out / full_archive_name(config, lib_dirs))
            if target is not None:
                archives.append((target, workspace.source))

        checked = audit.check_archives(archives, sevenzip=workspace.sevenzip,
                                       conflicts=conflicts)
        print(result_matrix(workspace, archives=checked, results=results))

        if checksums:
            write_checksums(workspace)

    log("artifacts in {}".format(workspace.out))
    for path in sorted(workspace.out.iterdir()):
        log("  {:<55} {}".format(path.name, format_size(path.stat().st_size)))
    failed = [result["archive"] for result in checked if not result["ok"]]
    if failed:
        log("{} archive(s) failed their checks: {}".format(
            len(failed), ", ".join(failed)))
    return checked
