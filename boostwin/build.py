"""Running b2 for exactly one build configuration."""
import json
import multiprocessing

from . import source
from .paths import SECOND_PASS_LOG
from .util import (Timer, fail, format_size, github_annotation, log, run,
                   rmtree)

# How many failed actions an annotation lists before it just counts them.
ANNOTATION_LIMIT = 10


def b2_command(workspace, build_config, jobs=None):
    config = workspace.config
    jobs = jobs or config.build.b2_jobs or multiprocessing.cpu_count()
    stage_lib = workspace.stage_lib(build_config)
    # Forward slashes throughout: Boost.Build treats a backslash as an escape
    # in some contexts, and it accepts posix separators everywhere.
    command = [
        str(workspace.b2),
        "-j{}".format(jobs),
        "--user-config=" + workspace.user_config(build_config).as_posix(),
        "--build-dir=" + workspace.build_dir(build_config).as_posix(),
        "--stage-libdir=" + stage_lib.as_posix(),
        # Where the staged CMake configs look for the headers.  b2's
        # default, the source tree, gave a path that only exists on the 
        # build machine.  A release has the library directory next to 
        # boost/, so name its parent: b2 then writes ../../, and copies 
        # nothing there.
        "--stage-includedir=" + stage_lib.parent.as_posix(),
        # b2 names every intermediate directory after the whole property
        # set -- msvc-14.5/release/address-model-64/architecture-arm/
        # link-static/runtime-link-static/threadapi-win32/threading-multi,
        # 116 characters before the file name.  `architecture` only appears
        # when it is not the default, so an arm64 build runs 32 characters
        # longer than the same x64 one, and with a static runtime that took
        # the longest response file past Windows' 260 character MAX_PATH:
        # lib.exe failed with LNK1104, b2 carried on, and the library was
        # simply absent from the release.  --hash replaces that path with an
        # MD5 of itself, which costs readable bin.v2 directory names and
        # buys back about 80 characters.  The staged output is unaffected --
        # --stage-libdir above says where that goes.
        "--hash",
        "--build-type=" + config.build.build_type,
        "--layout=" + config.build.layout,
        "--debug-configuration",
    ]
    for library in config.build.without + build_config.arch.without:
        command.append("--without-" + library)
    command += build_config.b2_properties
    command += list(config.build.extra_b2_args)
    command.append("stage")
    return command


def staged_files(workspace, build_config):
    lib_dir = workspace.stage_lib(build_config)
    if not lib_dir.is_dir():
        return []
    return sorted(p for p in lib_dir.iterdir() if p.is_file())


def _log_lines(log_file):
    """The lines of a b2 log, without their line endings.

    Split on \\n alone, and everything else stripped: a line b2 ended with
    \\r\\n can reach the log as \\r\\r\\n, when the file it is copied into
    translates the \\n again, and universal newlines would read that as a
    blank line after every line.
    """
    with open(log_file, encoding="utf-8", errors="replace",
              newline="\n") as handle:
        for line in handle:
            yield line.rstrip()


def _b2_status(line, word):
    """The rest of ``line`` if it is b2's own "...<word> <rest>...", else None.

    b2 reports on itself in lines like these: "...updating 814 targets..."
    once it has worked out what is out of date, before it builds any of it,
    then "...failed <action> <targets>..." for each action that fails, and
    at the end "...failed updating 2 targets...", counting them.
    """
    start = "..." + word + " "
    if line.startswith(start) and line.endswith("..."):
        return line[len(start):-3]
    return None


def _below_build_dir(path):
    """What follows bin.v2 in a target's ``path``, or all of it if nothing.

    Under --hash that is libs\\log\\build\\<md5>\\dump.obj: it still names
    the library and the file, and it is the only part that differs from one
    target to the next.
    """
    for separator in ("\\", "/"):
        _, found, rest = path.rpartition("bin.v2" + separator)
        if found:
            return rest
    return path


def failed_actions(log_file):
    """Each action b2 reported failing in ``log_file``, in its order.

    b2's own "...failed <action> <targets>...", less the dots, and with each
    path under bin.v2 cut down to the part after it.
    """
    failed = []
    for line in _log_lines(log_file):
        rest = _b2_status(line, "failed")
        if rest is None:
            continue
        action, _, targets = rest.partition(" ")
        if action == "updating":
            continue  # the count at the end, not an action
        failed.append(" ".join(
            [action] + [_below_build_dir(path) for path in targets.split(" ")]))
    return failed


def second_pass_excerpt(log_file, max_lines=300, max_chars=60000):
    """``(text, left_out)``: the part of a second pass's log worth reading.

    b2 opens with its configuration and only then builds anything, and all a
    second pass has to build is what failed the first time -- so from
    "...updating N targets..." on, the log is those errors and nothing else.
    Without that line b2 stopped before it built anything, and why is at
    the end, so the excerpt is the end instead.  ``left_out`` counts the
    lines cut to stay within ``max_lines`` and ``max_chars``.
    """
    lines = list(_log_lines(log_file))
    start = next((index for index, line in enumerate(lines)
                  if _b2_status(line, "updating") is not None), None)
    if start is None:
        lines.reverse()  # keep the end, not the beginning
    else:
        lines = lines[start:]
    kept = []
    size = 0
    for line in lines:
        size += len(line) + 1
        if len(kept) == max_lines or size > max_chars:
            break
        kept.append(line)
    if start is None:
        kept.reverse()
    return "\n".join(kept), len(lines) - len(kept)


def _report_failure(workspace, build_config, result):
    """Log that b2 failed, and raise it on the Actions run as well.

    A warning when the second pass failed too, listing what did.  A notice
    when the second pass built what the first could not: nothing is missing
    then, but a target that only builds at the second attempt is worth
    knowing about.
    """
    first = result["b2_exit_code"]
    second = result["second_pass"]
    if second["b2_exit_code"] == 0:
        level = "notice"
        title = "b2 failed once for " + build_config.id
        text = ("b2 exited with {}, but a second pass built what had "
                "failed, so nothing is missing".format(first))
        heading = "Failed the first time:"
        listed = result["failed"]
        where = ("The errors are in the Build step's log: search it for "
                 "...failed")
        log_file = workspace.build_log(build_config)
    else:
        level = "warning"
        title = "b2 failed for " + build_config.id
        text = ("b2 exited with {}, and with {} on a second pass, which "
                "only tries what failed".format(first, second["b2_exit_code"]))
        heading = "Still failing:"
        listed = second["failed"]
        where = ("The second pass's output is in the job summary, at the end "
                 "of the Build step's log, and in meta/{} in the stage-{} "
                 "artifact.".format(SECOND_PASS_LOG, build_config.id))
        log_file = workspace.second_pass_log(build_config)
    log("warning: {} (see {})".format(text, log_file))

    lines = [text + "."]
    if listed:
        lines.append(heading)
        lines += listed[:ANNOTATION_LIMIT]
        if len(listed) > ANNOTATION_LIMIT:
            lines.append("...and {} more".format(len(listed) - ANNOTATION_LIMIT))
    lines.append(where)
    github_annotation(level, "\n".join(lines), title=title)


def build(workspace, build_config, toolchain, jobs=None, strict=False,
          clean=None):
    """Build and stage one configuration; returns a result dictionary.

    b2 does not stop at a target it cannot build: it builds everything else,
    skips whatever depended on it and exits non-zero at the end, so a
    failure leaves the stage incomplete rather than empty.  b2 is then run
    again with the same command, before anything is cleaned up, and since
    it only builds what is out of date, that second pass tries exactly what
    failed: it builds it, when the failure was a one-off, and otherwise
    repeats just those errors, into a log of their own.  Either way it is
    reported, and neither is fatal unless ``strict``: whether what is
    missing matters is for the smoke tests to say.
    """
    config = workspace.config
    if not workspace.b2.exists():
        fail("b2 is missing; run 'prepare' first")

    stage_lib = workspace.stage_lib(build_config)
    stage_lib.mkdir(parents=True, exist_ok=True)
    log_file = workspace.build_log(build_config)
    second_log = workspace.second_pass_log(build_config)
    log_file.parent.mkdir(parents=True, exist_ok=True)
    for stale in (log_file, second_log):
        if stale.exists():
            stale.unlink()  # one log per build, not one per attempt

    # b2 drives vcvarsall itself through the <setup> script in
    # user-config.jam, so it gets a clean environment to start from.
    env = source.build_environment(workspace)
    command = b2_command(workspace, build_config, jobs=jobs)

    with Timer("build " + build_config.id) as timer:
        code = run(command, cwd=workspace.source, env=env,
                   log_file=log_file, check=False)
    result = {
        "config": build_config.id,
        "b2_exit_code": code,
        "failed": failed_actions(log_file) if code != 0 else [],
        "seconds": round(timer.elapsed, 1),
        "second_pass": None,
    }

    if code != 0:
        log("b2 exited with {}; running it again, which only tries what "
            "failed, into {}".format(code, second_log))
        with Timer("build {} (second pass)".format(build_config.id)) as again:
            second_code = run(command, cwd=workspace.source, env=env,
                              log_file=second_log, check=False)
        result["second_pass"] = {
            "b2_exit_code": second_code,
            "failed": failed_actions(second_log) if second_code != 0 else [],
            "seconds": round(again.elapsed, 1),
        }

    files = staged_files(workspace, build_config)
    total = sum(path.stat().st_size for path in files)
    log("staged {} files ({}) in {}".format(
        len(files), format_size(total), stage_lib))
    result["staged_files"] = len(files)
    result["staged_bytes"] = total
    (workspace.meta(build_config) / "build.json").write_text(
        json.dumps(result, indent=2), encoding="utf-8")

    if code != 0:
        _report_failure(workspace, build_config, result)
        if strict:
            fail("b2 exited with {} for {}".format(code, build_config.id))
    if not files:
        fail("nothing was staged into {}".format(stage_lib))

    if clean is None:
        clean = not config.build.keep_intermediate
    if clean:
        build_dir = workspace.build_dir(build_config)
        log("removing intermediates: {}".format(build_dir))
        rmtree(build_dir)

    return result
