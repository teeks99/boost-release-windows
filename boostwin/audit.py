"""Checking the release archives against the tree they were made from.

The smoke tests run on each configuration's stage directory, before anything
is packaged.  ``package`` then merges six stage directories per compiler and
architecture into the Boost source tree and archives the result, and nothing
looked at what came out the other end.  This does, without a compiler:

*   **the merge**: every configuration stages its own copy of each CMake
    package's top level files, and if they disagree the archive holds
    whichever was copied last;
*   **the archives**: every file in each one has to be the file it was made
    from -- name, size and CRC -- with nothing missing and nothing extra, and
    the ``.7z``, which nothing else ever unpacks, has to pass ``7z t``;
*   **the CMake packages**: b2 writes the way from every ``cmake`` package to
    the headers, the libraries and the DLLs into the package itself.  The
    1.93.0 binaries shipped a way to the headers that only existed on the
    build machine (see CONTRIBUTING.md), so every package is resolved against
    the archive's own layout: the headers have to be in the directory the
    library directory is in, and every library a package names has to be in
    the archive.

The CMake checks read the files in the merged tree rather than the archive;
the CRC comparison is what makes those the same bytes.
"""
import filecmp
import posixpath
import re
import subprocess
import zipfile
import zlib
from pathlib import Path

from .util import Timer, log

# A configuration's own CMake package: lib64-msvc-14.3/cmake/<package>/...
_PACKAGE_FILE = re.compile(r"(?:^|/)lib[^/]*-msvc-[^/]+/cmake/[^/]+/[^/]+$")

# The one place b2 writes an absolute path into a package: a check for
# whether the directory it was generated in still exists.  Each
# configuration writes its own stage directory there.
_ABSOLUTE_PATH = re.compile(r'"(?:[A-Za-z]:)?/[^"]*"')

# How a package defines where things are.  Anything else that sets one of
# these is reported rather than skipped: this check exists because of how
# _BOOST_INCLUDEDIR once went wrong.
_DIR_DEFINITION = re.compile(
    r"^[ \t]*(?:get_filename_component|set)[ \t]*\([ \t]*"
    r"(_BOOST_(?:INCLUDE|LIB|DLL)DIR)\b(.*)$", re.MULTILINE)
_RELATIVE_DIR = re.compile(
    r'^\s*"\$\{_BOOST_CMAKEDIR\}/([^"]*)"\s+ABSOLUTE\s*\)\s*$')
_ABSOLUTE_DIR = re.compile(r'^\s*"([^"$]*)"\s*\)\s*$')
_FILE_REFERENCE = re.compile(r"\$\{_BOOST_(?:LIB|DLL)DIR\}/([^\"'\s)]+)")

# Enough to say what is wrong without burying it.
_MAX_LISTED = 20


def crc32(path, chunk=1024 * 1024):
    value = 0
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(chunk), b""):
            value = zlib.crc32(block, value)
    return value & 0xFFFFFFFF


class Checksums(object):
    """CRCs of files on disk, each read once.

    Every library directory goes into its own zip and into the .7z.
    """

    def __init__(self):
        self._known = {}

    def __call__(self, path):
        key = str(path)
        if key not in self._known:
            self._known[key] = crc32(path)
        return self._known[key]


def tree_files(directory):
    """Every file under ``directory``, named the way its archive names it.

    The archives are made from the directory's parent, so every name starts
    with the directory's own: ``lib64-msvc-14.3/...``, ``boost_1_93_0/...``.
    """
    directory = Path(directory)
    return {path.relative_to(directory.parent).as_posix(): path
            for path in directory.rglob("*") if path.is_file()}


def zip_members(path):
    """``{name: (size, crc)}`` for every file in a zip."""
    with zipfile.ZipFile(path) as archive:
        return {info.filename: (info.file_size, info.CRC)
                for info in archive.infolist() if not info.is_dir()}


def parse_sevenzip_listing(text):
    """``{name: (size, crc)}`` from the output of ``7z l -slt``.

    ``crc`` is None where 7-Zip gives none, which it does for an empty file.
    7-Zip on Windows separates directories with a backslash.
    """
    _header, separator, body = text.partition("\n----------")
    if not separator:
        return None
    members = {}
    for block in re.split(r"\r?\n[ \t]*\r?\n", body):
        fields = {}
        for line in block.splitlines():
            key, separator, value = line.partition(" = ")
            if separator:
                fields[key.strip()] = value.strip()
        if not fields.get("Path"):
            continue
        attributes = fields.get("Attributes", "").split(" ")[0]
        if fields.get("Folder") == "+" or "D" in attributes:
            continue
        crc = fields.get("CRC")
        members[fields["Path"].replace("\\", "/")] = (
            int(fields.get("Size") or 0), int(crc, 16) if crc else None)
    return members


def sevenzip_members(sevenzip, path):
    # -sccUTF-8: on Windows, 7-Zip writes to a pipe in the OEM code page --
    # 437 on the runners -- unless told otherwise, and Boost.Wave's
    # utf8-test-ßµ™∃/file.hpp comes back as utf8-test-\xe1\xe6??/file.hpp:
    # one file missing from the archive, and another that is not on disk.
    completed = subprocess.run([str(sevenzip), "l", "-slt", "-sccUTF-8",
                                str(path)],
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    text = completed.stdout.decode("utf-8", errors="replace")
    members = parse_sevenzip_listing(text) if completed.returncode == 0 else None
    if members is None:
        return None, "7-Zip could not list it (exit code {}):\n{}".format(
            completed.returncode, text.strip())
    return members, None


def sevenzip_test(sevenzip, path):
    """Unpack the whole archive in memory and check every CRC: ``7z t``."""
    completed = subprocess.run([str(sevenzip), "t", "-bso0", "-bsp0",
                                "-sccUTF-8", str(path)],
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if completed.returncode == 0:
        return None
    return "7z t failed with exit code {}: {}".format(
        completed.returncode,
        completed.stdout.decode("utf-8", errors="replace").strip())


def _listed(problems, label):
    """``problems``, with the tail summarised past ``_MAX_LISTED``."""
    if len(problems) <= _MAX_LISTED:
        return problems
    rest = len(problems) - _MAX_LISTED
    return problems[:_MAX_LISTED] + ["... and {} more {}".format(rest, label)]


def compare(members, expected, checksum):
    """Problems between an archive's ``members`` and the files it was made from."""
    missing = sorted(set(expected) - set(members))
    extra = sorted(set(members) - set(expected))
    problems = _listed(["{} is missing".format(name) for name in missing],
                       "missing")
    problems += _listed(["{} is in the archive but not in the tree it was "
                         "made from".format(name) for name in extra],
                        "extra")
    different = []
    for name in sorted(set(members) & set(expected)):
        size, crc = members[name]
        path = expected[name]
        actual = path.stat().st_size
        if size != actual:
            different.append("{} is {} bytes in the archive and {} on disk"
                             .format(name, size, actual))
        elif crc is not None and actual and crc != checksum(path):
            different.append("{} does not have the contents of the file it "
                             "was made from (CRC {:08X}, expected {:08X})"
                             .format(name, crc, checksum(path)))
    return problems + _listed(different, "that differ")


def _resolve(directory, relative):
    """``relative`` from archive path ``directory``; None if it leaves the archive."""
    resolved = posixpath.normpath(posixpath.join(directory, relative))
    if resolved == ".":
        return ""
    if resolved == ".." or resolved.startswith("../"):
        return None
    return resolved


def _shown(path):
    return path or "the top of the archive"


def cmake_problems(names, read_text):
    """Every CMake package in an archive, resolved against the archive itself.

    ``names`` are the files in the archive, ``read_text(name)`` gives one's
    contents.  A ``lib*-msvc-*`` directory's packages are in
    ``<library directory>/cmake/<package>/``, and they say where everything
    is relative to ``<library directory>/cmake``: the headers have to be the
    directory the library directory is in -- the top of a per-compiler zip,
    which goes into the top directory of the Boost source release -- and the
    libraries and DLLs the library directory itself.
    """
    names = set(names)
    problems = []
    for name in sorted(names):
        if not _PACKAGE_FILE.search(name) or not name.endswith(".cmake"):
            continue
        cmake_dir = posixpath.dirname(posixpath.dirname(name))
        lib_dir = posixpath.dirname(cmake_dir)
        top = posixpath.dirname(lib_dir)
        wanted = {"_BOOST_INCLUDEDIR": top,
                  "_BOOST_LIBDIR": lib_dir,
                  "_BOOST_DLLDIR": lib_dir}
        text = read_text(name)

        for variable, rest in _DIR_DEFINITION.findall(text):
            relative = _RELATIVE_DIR.match(rest)
            if relative:
                resolved = _resolve(cmake_dir, relative.group(1))
                if resolved is None:
                    problems.append(
                        "{}: {} is {}, which is outside the archive".format(
                            name, variable,
                            posixpath.join(cmake_dir, relative.group(1))))
                elif resolved != wanted[variable]:
                    problems.append("{}: {} is {}, not {}".format(
                        name, variable, _shown(resolved),
                        _shown(wanted[variable])))
                continue
            absolute = _ABSOLUTE_DIR.match(rest)
            if absolute:
                problems.append("{}: {} is {}, a path on the build machine"
                                .format(name, variable, absolute.group(1)))
            else:
                problems.append(
                    "{}: {} is set in a way this check does not understand: "
                    "{}  (if b2 has changed how it writes these, update "
                    "boostwin.audit)".format(name, variable, rest.strip()))

        for file_name in sorted(set(_FILE_REFERENCE.findall(text))):
            if posixpath.join(lib_dir, file_name) not in names:
                problems.append("{}: names {}, which is not in {}".format(
                    name, file_name, lib_dir))

    tops = sorted({posixpath.dirname(posixpath.dirname(posixpath.dirname(
        posixpath.dirname(name)))) for name in names
        if _PACKAGE_FILE.search(name)})
    for top in tops:
        # Only a self-contained archive has the headers in it; a zip's go
        # where the Boost source release is unpacked.
        if top and posixpath.join(top, "boost", "version.hpp") not in names:
            problems.append("the CMake packages look for the headers in {}, "
                            "which has no boost/version.hpp".format(top))
    return problems


def _package_text(path):
    """A package file with the build machine's paths taken out."""
    return _ABSOLUTE_PATH.sub('"<absolute path>"',
                              Path(path).read_text(encoding="utf-8",
                                                   errors="replace"))


def _same(first, second):
    if first.suffix == ".cmake":
        return _package_text(first) == _package_text(second)
    return filecmp.cmp(first, second, shallow=False)


def merge_conflicts(stage_dirs):
    """CMake package files the configurations do not agree about.

    Every configuration stages its own copy of each package's
    ``boost_*-config.cmake``, ``BoostConfig.cmake`` and the rest, and
    :func:`boostwin.package.merge_into_source` copies them on top of each
    other, so the archives keep whichever came last.  That is fine while the
    copies agree -- they differ only in the absolute path of the stage
    directory each was generated in, which b2 writes into a symlink check,
    so that is left out of the comparison -- and it hides whatever one of
    them got wrong when they do not.

    Libraries are not compared.  Two configurations staging a library under
    one name are one variant built twice, because the name is the variant:
    every shared build stages Boost's static-only libraries, which the
    matching static build stages too, and the two copies differ in
    timestamps and nothing that matters.

    ``stage_dirs`` are the ``libNN-msvc-X.Y`` directories in the order
    merge_into_source copies them.  Returns ``{library directory name:
    [problem, ...]}``.
    """
    copies = {}
    for stage_dir in stage_dirs:
        stage_dir = Path(stage_dir)
        cmake_dir = stage_dir / "cmake"
        if not cmake_dir.is_dir():
            continue
        for path in cmake_dir.rglob("*"):
            if path.is_file():
                key = (stage_dir.name, path.relative_to(stage_dir).as_posix())
                copies.setdefault(key, []).append(path)

    def owner(path):
        # stage/<config id>/libNN-msvc-X.Y/...; a CI download puts each
        # artifact in a stage-<config id> directory instead.
        for parent in path.parents:
            if parent.name.startswith("lib") and "-msvc-" in parent.name:
                return parent.parent.name
        return str(path)

    conflicts = {}
    for (lib_dir, relative), paths in sorted(copies.items()):
        for other in paths[1:]:
            if not _same(paths[0], other):
                conflicts.setdefault(lib_dir, []).append(
                    "{}/{} differs between {} and {}; the archives hold the "
                    "copy from {}".format(lib_dir, relative, owner(paths[0]),
                                          owner(other), owner(paths[-1])))
                break
    return conflicts


def check_archive(archive, directory, sevenzip=None, checksum=None,
                  conflicts=()):
    """Audit one archive made from ``directory``; returns a result dict.

    ``conflicts`` are the merge problems for what went into it, reported
    here because the archive is where they end up.
    """
    archive = Path(archive)
    checksum = checksum or Checksums()
    problems = list(conflicts)
    expected = tree_files(directory)
    if archive.suffix == ".zip":
        members = zip_members(archive)
    else:
        members, error = sevenzip_members(sevenzip, archive)
        if members is None:
            return {"archive": archive.name, "ok": False, "files": 0,
                    "problems": problems + [error]}
    problems += compare(members, expected, checksum)
    problems += _listed(cmake_problems(
        members, lambda name: expected[name].read_text(
            encoding="utf-8", errors="replace") if name in expected else ""),
        "in the CMake packages")
    if archive.suffix == ".7z":
        error = sevenzip_test(sevenzip, archive)
        if error:
            problems.append(error)
    return {"archive": archive.name, "ok": not problems,
            "files": len(members), "problems": problems}


def check_archives(archives, sevenzip=None, conflicts=None):
    """Audit ``[(archive, directory it was made from), ...]``.

    ``conflicts`` is :func:`merge_conflicts`' result: a library directory's
    conflicts fail its own zip and the .7z, which holds every one.
    """
    conflicts = conflicts or {}
    checksum = Checksums()
    results = []
    with Timer("check archives"):
        for archive, directory in archives:
            directory = Path(directory)
            if directory.name in conflicts:
                mine = conflicts[directory.name]
            elif Path(archive).suffix == ".7z":
                mine = [problem for name in sorted(conflicts)
                        for problem in conflicts[name]]
            else:
                mine = []
            result = check_archive(archive, directory, sevenzip=sevenzip,
                                   checksum=checksum, conflicts=mine)
            log("  {:<55} {:>7} files  {}".format(
                result["archive"], result["files"],
                "ok" if result["ok"] else "FAIL"))
            for problem in result["problems"]:
                log("    " + problem)
            results.append(result)
    return results
