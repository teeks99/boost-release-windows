"""Tests for the parts of boostwin that do not need a compiler.

    python -m unittest discover -s tests
"""
import argparse
import contextlib
import dataclasses
import io
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from boostwin import config as config_module
from boostwin import (audit, cli, cmake_smoke, inventory, msvc, package,
                      paths, smoke, util, verify, vsproj)

from . import fixture

REPO = Path(__file__).resolve().parent.parent
BUILD_TOML = REPO / "build.toml"


def load(**overrides):
    return config_module.load(BUILD_TOML, overrides=overrides or None)


# A Boost release that will never exist (boostwin's major version is always
# 1).  Tests about how things are named pin it, so they do not change with
# what build.toml -- or a BOOSTWIN_RELEASE_* variable in CI -- says is being
# built.  Its libraries end in -1_942_1: b2 keeps a patch level that is not 0.
# It is the first build of the release, even in a CI run of a rebuild.
FAKE_RELEASE = {"version": "942", "minor_version": "1",
                "type": "master-snapshot", "repo": "archives",
                "source_extension": "tar.bz2", "windows_build": "1"}


def load_fake_release(**overrides):
    return load(**dict(FAKE_RELEASE, **overrides))


class ConfigTests(unittest.TestCase):
    def test_matrix_covers_every_dimension(self):
        config = load()
        matrix = config.matrix()
        expected = sum(len(t.archs) for t in config.toolsets) \
            * len(config.variants) * len(config.link_combos)
        self.assertEqual(len(matrix), expected)
        self.assertEqual(len({c.id for c in matrix}), len(matrix))

    def test_configuration_identity(self):
        config = load()
        found = [c for c in config.matrix()
                 if c.id == "msvc-14.3-64-release-static-shared"]
        self.assertEqual(len(found), 1)
        build_config = found[0]
        self.assertEqual(build_config.lib_dir, "lib64-msvc-14.3")
        self.assertEqual(build_config.runner, "windows-2022")
        self.assertIn("toolset=msvc-14.3", build_config.b2_properties)
        self.assertIn("address-model=64", build_config.b2_properties)
        self.assertIn("runtime-link=shared", build_config.b2_properties)

    def test_short_ids_name_exactly_one_configuration_each(self):
        # The work tree is named with short_id, so a spelling that collapsed
        # two configurations would have them building on top of each other.
        # b2's ABI tag alone would: it carries runtime-link and variant but
        # not link, which is why link_tag is in there too.
        config = load()
        matrix = config.matrix()
        self.assertEqual(len({c.short_id for c in matrix}), len(matrix))
        for build_config in matrix:
            self.assertLess(len(build_config.short_id), len(build_config.id))

    def test_short_id_spells_the_variant_the_way_b2_does(self):
        # So a work directory reads like the file names staged beside it.
        config = load()
        expected = {
            "msvc-14.5-arm64-release-static-static": "msvc-14.5-arm64-lib-s",
            "msvc-14.5-arm64-debug-static-static": "msvc-14.5-arm64-lib-sgd",
            "msvc-14.5-arm64-release-shared-shared": "msvc-14.5-arm64-dll",
            "msvc-14.3-64-debug-shared-shared": "msvc-14.3-64-dll-gd",
        }
        found = {c.id: c.short_id for c in config.matrix()
                 if c.id in expected}
        self.assertEqual(found, expected)

    def test_the_abi_tag_is_the_one_the_staged_files_carry(self):
        # inventory checks staged file names against the same tag, so what
        # the work directory is called and what the check enforces cannot
        # drift apart.
        config = load()
        for build_config in config.matrix():
            self.assertEqual(
                inventory.expected_option_tags(build_config),
                ["mt"] + ([build_config.abi_tag] if build_config.abi_tag
                          else []))
            if build_config.abi_tag:
                self.assertTrue(
                    build_config.short_id.endswith("-" + build_config.abi_tag),
                    build_config.short_id)
            # `lib` is b2's own prefix for a static library; an import
            # library has none, which a directory name cannot express.
            self.assertEqual(build_config.link_tag,
                             "lib" if build_config.link == "static" else "dll")

    def test_the_work_directory_drops_mt_but_the_staged_files_keep_it(self):
        # Every configuration is multithreaded, so `mt` distinguishes
        # nothing in a directory name -- but it is b2 that names the files,
        # so the inventory check still has to expect it there.
        config = load()
        for build_config in config.matrix():
            self.assertNotIn("-mt", build_config.short_id)
            self.assertEqual(build_config.option_tags[0], "mt")
            self.assertIn("threading=multi", build_config.b2_properties)

    def test_two_configurations_cannot_share_a_work_directory(self):
        # short_id leaves out what is constant across the matrix, so a
        # build.toml that made one of those vary has to be refused rather
        # than left to build two configurations on top of each other.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "build.toml"
            path.write_text(BUILD_TOML.read_text(encoding="utf-8").replace(
                'variant = ["debug", "release"]',
                'variant = ["debug", "release", "profile"]'),
                encoding="utf-8")
            with self.assertRaises(SystemExit) as raised:
                config_module.load(path)
        message = str(raised.exception)
        self.assertIn("work directory", message)
        self.assertIn("profile", message)

    def test_short_id_keeps_the_parts_that_identify_a_machine(self):
        # Toolset and architecture stay verbatim: they are what tells you
        # which compiler a work directory belongs to, and they are what
        # --toolset and --arch take.
        config = load()
        for build_config in config.matrix():
            self.assertTrue(build_config.short_id.startswith(
                "msvc-{}-{}-".format(build_config.toolset.name,
                                     build_config.arch.key)),
                build_config.short_id)

    def test_release_naming_matches_the_published_layout(self):
        snapshot = load_fake_release()
        self.assertEqual(snapshot.release.release_name,
                         "boost_1_942_1-snapshot")
        self.assertEqual(
            snapshot.release.source_url,
            "https://archives.boost.io/master/boost_1_942_1-snapshot.tar.bz2")

        candidate = load_fake_release(type="rc", rc="1")
        self.assertEqual(candidate.release.release_name, "boost_1_942_1")
        self.assertEqual(
            candidate.release.source_url,
            "https://archives.boost.io/release/1.942.1/source/"
            "boost_1_942_1_rc1.tar.bz2")

        beta = load_fake_release(type="beta-rc", beta="1", rc="1")
        self.assertEqual(beta.release.release_name, "boost_1_942_1_b1")

    def test_a_rebuild_is_named_apart_from_the_first_build(self):
        first = load_fake_release(type="rc", rc="1")
        rebuild = load_fake_release(type="rc", rc="1", windows_build="2")
        self.assertEqual(rebuild.release.release_name, "boost_1_942_1_win2")
        self.assertEqual(rebuild.full_archive_name,
                         "boost_1_942_1_win2-bin-msvc-all.7z")
        # Built from the same source archive, unpacked to the same place.
        self.assertEqual(rebuild.release.source_url, first.release.source_url)
        self.assertEqual(rebuild.release.source_name,
                         first.release.source_name)
        beta = load_fake_release(type="beta-rc", beta="1", rc="1",
                                 windows_build="3")
        self.assertEqual(beta.release.release_name, "boost_1_942_1_b1_win3")

    def test_the_first_build_has_no_build_suffix(self):
        self.assertEqual(load_fake_release(type="rc", rc="1")
                         .release.release_name, "boost_1_942_1")
        with self.assertRaises(SystemExit):
            load_fake_release(windows_build="0")

    def test_a_rebuild_can_be_asked_for_by_the_environment(self):
        # Which is how the workflow's windows_build input arrives.  None
        # leaves it to the environment instead of pinning the first build.
        with mock.patch.dict(os.environ,
                             {"BOOSTWIN_RELEASE_WINDOWS_BUILD": "2"}):
            config = load_fake_release(type="rc", rc="1", windows_build=None)
            self.assertEqual(config.release.release_name,
                             "boost_1_942_1_win2")
        # A dispatch input left blank is the first build.
        with mock.patch.dict(os.environ,
                             {"BOOSTWIN_RELEASE_WINDOWS_BUILD": ""}):
            config = load_fake_release(type="rc", rc="1", windows_build=None)
            self.assertEqual(config.release.release_name, "boost_1_942_1")

    def test_the_full_archive_is_named_all_and_nothing_else(self):
        # It holds every compiler and every architecture, so it says so
        # once.  Listing them would date the name the next time one is
        # added -- which is exactly what arm64 did.
        config = load_fake_release()
        self.assertEqual(config.full_archive_name,
                         "boost_1_942_1-snapshot-bin-msvc-all.7z")
        for arch_key in config.arch_keys:
            self.assertNotIn(arch_key, config.full_archive_name)

    def test_arm64_is_built_by_one_toolset_on_its_own_runner(self):
        # The Arm64 runner images only carry the newest Visual Studio, and
        # arm64 is built natively rather than cross compiled, so exactly one
        # toolset builds it and that one architecture names its own machine.
        config = load()
        arm = [c for c in config.matrix() if c.arch.key == "arm64"]
        self.assertEqual({c.toolset.name for c in arm}, {"14.5"})
        self.assertEqual(len(arm),
                         len(config.variants) * len(config.link_combos))

        toolset = config.toolset("14.5")
        self.assertEqual(toolset.runner_for("arm64"), "windows-11-vs2026-arm")
        # ...and the same compiler's other architectures are untouched.
        for arch_key in ("32", "64"):
            self.assertEqual(toolset.runner_for(arch_key), toolset.runner)
        self.assertEqual(config.toolset("14.3").runner_for("arm64"),
                         "windows-2022")

    def test_an_arch_runner_for_an_unbuilt_architecture_is_rejected(self):
        # Silently ignoring it would leave the build running somewhere the
        # author did not intend.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "build.toml"
            path.write_text(BUILD_TOML.read_text(encoding="utf-8").replace(
                'arch_runners = { arm64 = "windows-11-vs2026-arm" }',
                'arch_runners = { arm46 = "windows-11-vs2026-arm" }'),
                encoding="utf-8")
            with self.assertRaises(SystemExit) as raised:
                config_module.load(path)
        self.assertIn("arm46", str(raised.exception))
        self.assertIn("14.5", str(raised.exception))

    def test_environment_overrides_are_applied(self):
        # patch.dict puts back whatever was set before.  In CI these
        # variables carry the workflow's inputs, and the tests that run after
        # this one have to go on seeing them.
        with mock.patch.dict(os.environ, {
                "BOOSTWIN_RELEASE_VERSION": "942",
                "BOOSTWIN_RELEASE_MINOR_VERSION": "1",
                "BOOSTWIN_RELEASE_TYPE": "release",
                "BOOSTWIN_RELEASE_REPO": "archives",
                # Blank, as it is unless a CI run is a rebuild.
                "BOOSTWIN_RELEASE_WINDOWS_BUILD": ""}):
            self.assertEqual(load().release.release_name, "boost_1_942_1")
            # An explicit flag still wins over the environment.
            self.assertEqual(load(version="943").release.release_name,
                             "boost_1_943_1")

    def test_python_archive_and_directory_names_differ(self):
        # Pinned rather than read from build.toml, so bumping Python there
        # does not break a test about how the names are formed.
        deps = dataclasses.replace(load().deps, python="9.42.1")
        self.assertEqual(deps.python_archive("64"), "Python9.42.1-64.tar.xz")
        self.assertEqual(deps.python_dir("64"), "Python942-64")
        self.assertEqual(deps.python_tag, "942")


class LibraryNameTests(unittest.TestCase):
    def test_parses_a_versioned_layout_name(self):
        parsed = inventory.parse_library_name(
            "libboost_filesystem-vc143-mt-sgd-x64-1_942_1.lib")
        self.assertEqual(parsed["library"], "filesystem")
        self.assertEqual(parsed["toolset_tag"], "vc143")
        self.assertEqual(parsed["option_tags"], ["mt", "sgd"])
        self.assertEqual(parsed["arch_tag"], "x64")

    def test_rejects_names_that_are_not_boost_libraries(self):
        self.assertIsNone(
            inventory.parse_library_name("DEPENDENCY_VERSIONS.txt"))
        self.assertIsNone(inventory.parse_library_name("zlib.lib"))

    def test_expected_tags_cover_every_variant(self):
        config = load()
        wanted = {
            ("release", "shared"): [],
            ("debug", "shared"): ["gd"],
            ("release", "static"): ["s"],
            ("debug", "static"): ["sgd"],
        }
        seen = set()
        for build_config in config.matrix():
            key = (build_config.variant, build_config.runtime_link)
            self.assertEqual(inventory.expected_option_tags(build_config),
                             ["mt"] + wanted[key])
            seen.add(key)
        self.assertEqual(seen, set(wanted))

    def test_expected_arch_tag_handles_arm(self):
        config = load()
        sixty_four = [c for c in config.matrix()
                      if c.arch.key == "64" and c.toolset.name == "14.3"][0]
        self.assertEqual(inventory.expected_arch_tag(sixty_four), "x64")

        arm_config = type(sixty_four)(
            toolset=sixty_four.toolset, arch=config.archs["arm64"],
            variant="release", link="static", runtime_link="shared")
        self.assertEqual(inventory.expected_arch_tag(arm_config), "a64")
        self.assertEqual(arm_config.lib_dir, "libarm64-msvc-14.3")
        self.assertIn("architecture=arm", arm_config.b2_properties)
        self.assertIn("address-model=64", arm_config.b2_properties)

    def test_conditional_libraries_apply_only_where_configured(self):
        config = load()
        shared_runtime = [c for c in config.matrix()
                          if c.runtime_link == "shared"][0]
        static_runtime = [c for c in config.matrix()
                          if c.runtime_link == "static"][0]
        boost_python = "python" + config.deps.python_tag
        self.assertIn(boost_python,
                      inventory.required_libraries(config, shared_runtime))
        self.assertNotIn(boost_python,
                         inventory.required_libraries(config, static_runtime))

    def test_coroutine_and_fiber_are_not_required_on_arm64(self):
        # Neither is built for Windows on ARM64 (see [arch.arm64] in
        # build.toml): both compile against Boost.Context's fcontext
        # interface, which its winfib implementation there does not provide.
        # Requiring them would fail every arm64 configuration.
        config = load()
        for build_config in config.matrix():
            required = inventory.required_libraries(config, build_config)
            for name in ("coroutine", "fiber"):
                self.assertEqual(build_config.arch.key != "arm64",
                                 name in required,
                                 "{} in {}".format(name, build_config.id))
            # ...and nothing else was lost along the way.
            self.assertIn("context", required)
            self.assertIn("thread", required)

    def test_nothing_an_architecture_is_built_without_is_required_there(self):
        # Otherwise every configuration of that architecture would fail its
        # inventory check for a library b2 was told not to build.  (b2 takes
        # library names and inventory stems; for coroutine and fiber the two
        # are the same, which is what lets this compare them.)
        config = load()
        for build_config in config.matrix():
            required = inventory.required_libraries(config, build_config)
            self.assertFalse(set(build_config.arch.without) & set(required),
                             build_config.id)

    def test_an_arch_filter_is_the_only_new_conditional_dimension(self):
        # The filters are matched by name against a BuildConfig, and arch is
        # the one that is not a plain string on it.
        config = load()
        entry = config_module.ConditionalLibs(libs=("example",),
                                              arch=("arm64",))
        arm = [c for c in config.matrix() if c.arch.key == "arm64"][0]
        other = [c for c in config.matrix() if c.arch.key == "64"][0]
        self.assertTrue(entry.applies_to(arm))
        self.assertFalse(entry.applies_to(other))
        # An entry with no filters at all still applies everywhere.
        everywhere = config_module.ConditionalLibs(libs=("example",))
        self.assertTrue(everywhere.applies_to(arm))
        self.assertTrue(everywhere.applies_to(other))


class VsProjTests(unittest.TestCase):
    """The checked-in smoke/vs/msvc-<toolset> projects and their .props."""

    def test_every_toolset_has_a_checked_in_project(self):
        # Otherwise `test` would silently skip the msbuild checks for a
        # toolset build.toml still lists.
        config = load()
        for toolset in config.toolsets:
            self.assertIn(toolset.name, vsproj.PLATFORM_TOOLSET,
                          "msvc-{} has no PlatformToolset mapping".format(
                              toolset.name))
            for path in (vsproj.solution_path(config, toolset),
                        vsproj.vcxproj_path(config, toolset),
                        vsproj.python_vcxproj_path(config, toolset)):
                self.assertTrue(path.is_file(), path)

    def test_configuration_name_covers_every_link_combination(self):
        config = load()
        expected = {
            ("debug", "shared", "shared"): "Debug",
            ("debug", "static", "shared"): "Debug-Static",
            ("debug", "static", "static"): "Debug-StaticRuntime",
            ("release", "shared", "shared"): "Release",
            ("release", "static", "shared"): "Release-Static",
            ("release", "static", "static"): "Release-StaticRuntime",
        }
        seen = set()
        for build_config in config.matrix():
            key = (build_config.variant, build_config.link,
                  build_config.runtime_link)
            self.assertEqual(vsproj.configuration_name(build_config),
                             expected[key])
            seen.add(key)
        self.assertEqual(seen, set(expected))

    def test_platform_name_matches_architecture(self):
        config = load()
        expected = {"32": "Win32", "64": "x64", "arm64": "ARM64"}
        seen = set()
        for build_config in config.matrix():
            self.assertEqual(vsproj.platform_name(build_config),
                             expected[build_config.arch.key])
            seen.add(build_config.arch.key)
        self.assertEqual(seen, set(expected))

    def test_every_configuration_has_a_project_configuration_to_build(self):
        # boostwin drives msbuild with /p:Configuration and /p:Platform, and
        # an msbuild that is handed a pair the project does not declare
        # builds something else rather than failing -- so every entry in the
        # matrix has to be in the checked-in vcxproj.  This is what catches
        # an architecture added to build.toml but not to the projects.
        config = load()
        for build_config in config.matrix():
            toolset = build_config.toolset
            wanted = '"{}|{}"'.format(vsproj.configuration_name(build_config),
                                      vsproj.platform_name(build_config))
            for path in (vsproj.vcxproj_path(config, toolset),
                         vsproj.python_vcxproj_path(config, toolset)):
                # assertTrue rather than assertIn: the latter would put the
                # whole project file in the failure message.
                self.assertTrue(
                    wanted in path.read_text(encoding="utf-8"),
                    "smoke/vs/msvc-{}/{} declares no {} configuration, "
                    "which {} needs".format(toolset.name, path.name, wanted,
                                            build_config.id))

    def test_props_path_is_named_after_configuration_and_platform(self):
        config = load()
        build_config = [c for c in config.matrix()
                       if c.id == "msvc-14.3-64-debug-static-static"][0]
        path = vsproj.props_path(config, build_config)
        self.assertEqual(path.name, "Debug-StaticRuntime-x64.props")
        self.assertEqual(path.parent.name, "generated")

    def test_write_props_fills_in_the_staged_paths(self):
        # write_props necessarily writes next to the checked-in vcxproj
        # (smoke/vs/msvc-.../generated/), not under the sandboxed workspace
        # root, since that is the only path a static vcxproj can Import --
        # so this cleans up after itself instead of leaving it behind.
        config = load()
        build_config = [c for c in config.matrix()
                       if c.id == "msvc-14.3-64-release-shared-shared"][0]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fixture.write(root, config, [build_config])
            workspace = paths.Workspace(root, config)
            path = vsproj.write_props(workspace, build_config)
            self.addCleanup(path.unlink, missing_ok=True)
            text = path.read_text(encoding="utf-8")
        self.assertIn("<BoostIncludeDir>", text)
        self.assertIn(str(workspace.source).replace("/", "\\"), text)
        self.assertIn(str(workspace.stage_lib(build_config)).replace(
            "/", "\\"), text)
        # boost_charconv has to be linked explicitly; fixture.write stages
        # it under its required-library name, so it should be resolved here
        # too, the same way check_compile_and_run resolves it.
        self.assertIn("<BoostExtraLibs>", text)
        self.assertIn("charconv", text)

    def test_v141_projects_do_not_rely_on_the_bare_10_0_sdk_alias(self):
        # WindowsTargetPlatformVersion 10.0 stands for "whichever Windows 10
        # SDK is installed" only from MSBuild's v160 (Visual Studio 2019)
        # targets onwards.  A v141 build goes through the v150 targets, which
        # take it literally, look for an SDK directory named 10.0 and stop
        # with MSB8036 -- so the v141 projects have to resolve a concrete
        # version themselves.  Newer toolsets are free to keep the alias.
        config = load()
        toolsets = [t for t in config.toolsets
                    if vsproj.platform_toolset(t) == "v141"]
        self.assertTrue(toolsets, "build.toml no longer lists a v141 toolset")
        for toolset in toolsets:
            for path in (vsproj.vcxproj_path(config, toolset),
                         vsproj.python_vcxproj_path(config, toolset)):
                text = path.read_text(encoding="utf-8")
                self.assertNotIn("<WindowsTargetPlatformVersion>10.0<", text,
                                 path)
                self.assertIn("GetLatestSDKTargetPlatformVersion", text,
                              path)

    def test_the_arm64_smoke_build_matches_the_context_implementation(self):
        # b2 builds Boost.Context with <context-impl>winfib on Windows ARM64,
        # which carries -DBOOST_USE_WINFIB.  boost/context/fiber.hpp does no
        # auto-detection, so without the same macro the smoke program gets
        # the fcontext implementation and fails to link on make_fcontext --
        # which is exactly what a consumer of these binaries would hit.
        config = load()
        arm = [c for c in config.matrix() if c.arch.key == "arm64"]
        self.assertTrue(arm, "build.toml no longer builds arm64")
        for build_config in arm:
            text = vsproj.vcxproj_path(
                config, build_config.toolset).read_text(encoding="utf-8")
            self.assertIn("BOOST_USE_WINFIB", text)
            self.assertIn("'$(Platform)'=='ARM64'", text)

    def test_msbuild_is_told_which_windows_sdk_to_use(self):
        # Same reason: whatever the project asks for, the version vcvarsall
        # resolved wins, so the smoke build uses the SDK the libraries under
        # test were built against.
        config = load()
        build_config = [c for c in config.matrix()
                        if c.toolset.name == "14.1"][0]
        toolchain = mock.Mock(env={}, info={"vs_path": "vs",
                                            "windows_sdk": "10.0.22621.0"})
        completed = mock.Mock(returncode=0, stdout=b"")
        with tempfile.TemporaryDirectory() as tmp:
            workspace = paths.Workspace(Path(tmp), config)
            with mock.patch.object(smoke.vsproj, "find_msbuild",
                                   return_value=Path("MSBuild.exe")), \
                    mock.patch.object(smoke.subprocess, "run",
                                      return_value=completed) as run, \
                    contextlib.redirect_stdout(io.StringIO()):
                smoke._msbuild(
                    workspace, build_config, toolchain,
                    vsproj.vcxproj_path(config, build_config.toolset),
                    "compile.log")
        command = run.call_args[0][0]
        self.assertIn("/p:WindowsTargetPlatformVersion=10.0.22621.0", command)


class B2CommandTests(unittest.TestCase):
    """How boostwin drives b2 for one configuration."""

    def commands(self):
        config = load()
        with tempfile.TemporaryDirectory() as tmp:
            workspace = paths.Workspace(Path(tmp), config)
            for build_config in config.matrix():
                yield build_config, cli.build_module.b2_command(
                    workspace, build_config)

    def test_the_work_tree_is_short_and_the_stage_tree_is_not(self):
        # Two different jobs: the work tree holds b2's own paths, which run
        # close to MAX_PATH, and nothing reads it back by name.  The stage
        # tree is what CI artifacts and `package` match on, so it keeps the
        # full configuration id.
        config = load()
        with tempfile.TemporaryDirectory() as tmp:
            workspace = paths.Workspace(Path(tmp), config)
            for build_config in config.matrix():
                self.assertEqual(workspace.work(build_config).name,
                                 build_config.short_id)
                self.assertEqual(workspace.stage(build_config).name,
                                 build_config.id)

    def test_target_paths_are_hashed(self):
        # b2 names every intermediate directory after the full property set,
        # which is 116 characters before the file name.  architecture-arm is
        # 32 of those and only appears for arm64, which took an arm64
        # static-runtime build's longest response file past Windows' 260
        # character MAX_PATH: lib.exe failed with LNK1104, b2 carried on, and
        # boost_serialization, boost_wserialization, boost_type_erasure and
        # boost_python314 were simply absent from the staged output.
        for build_config, command in self.commands():
            self.assertIn("--hash", command, build_config.id)

    def test_hashing_does_not_move_the_staged_output(self):
        # --hash only renames what is under --build-dir.  Where the
        # libraries land is named explicitly, and packaging depends on it.
        for build_config, command in self.commands():
            staged = [a for a in command if a.startswith("--stage-libdir=")]
            self.assertEqual(len(staged), 1, build_config.id)
            self.assertTrue(staged[0].endswith("/" + build_config.lib_dir),
                            staged[0])

    def test_cmake_packages_look_for_the_headers_beside_the_libraries(self):
        # b2 writes the include directory into every staged
        # boost_*-config.cmake as the way from <stage-libdir>/cmake to
        # --stage-includedir.  Left to b2's default, the source tree, that
        # was ../../../../src/boost_1_93_0/, and the 1.93.0 binaries shipped
        # it.  In a release the library directory sits next to boost/, so
        # it has to be ../../ -- what the 1.91 binaries shipped.
        for build_config, command in self.commands():
            options = {}
            for argument in command:
                name, _, value = argument.partition("=")
                options[name] = value
            self.assertIn("--stage-includedir", options, build_config.id)
            relative = os.path.relpath(options["--stage-includedir"],
                                       options["--stage-libdir"] + "/cmake")
            self.assertEqual(Path(relative).as_posix(), "../..",
                             build_config.id)

    def test_arm64_is_built_without_coroutine_and_fiber(self):
        # A shared arm64 build of either fails to link, but a static one has
        # no link step to fail: b2 archives the objects and stages them, and
        # the arm64 zip ships two libraries nobody can link against.
        for build_config, command in self.commands():
            arm64 = build_config.arch.key == "arm64"
            for library in ("coroutine", "fiber"):
                self.assertEqual("--without-" + library in command, arm64,
                                 "{} for {}".format(library, build_config.id))
            # ...on top of what every architecture leaves out, not instead.
            self.assertIn("--without-mpi", command, build_config.id)


# What b2 prints, abridged, building msvc-14.3-64-debug-shared-shared with
# one file that does not compile: its configuration, the actions it runs,
# the compiler's complaint, its verdict on that file and on the library that
# needed it, and its counts.  A second pass prints the same configuration,
# and then has only what failed to try again.
B2_WORK = "D:\\boostwin\\work\\msvc-14.3-64-dll-gd\\bin.v2\\"
B2_LOG_DIR = B2_WORK + "libs\\log\\build\\5f0e2a"
B2_CONFIGURATION = [
    "notice: [msvc-cfg] msvc-14.3 detected, command: 'cl.exe'",
    "Performing configuration checks",
    "",
    "    - default address-model    : 64-bit (cached)",
    "...patience...",
    "...found 4210 targets...",
]
B2_COMPILE_FAILS = [
    "compile-c-c++ " + B2_LOG_DIR + "\\dump.obj",
    "dump.cpp",
    "libs\\log\\src\\dump.cpp(42): error C2065: 'x': undeclared identifier",
    "",
    '    call "D:\\boostwin\\work\\msvc-14.3-64-dll-gd\\setup-msvc.bat" >nul',
    'cl "libs\\log\\src\\dump.cpp" -Fo"' + B2_LOG_DIR + '\\dump.obj"',
    "",
    "...failed compile-c-c++ " + B2_LOG_DIR + "\\dump.obj...",
    "...skipped <p" + B2_LOG_DIR + ">boost_log-vc143-mt-gd-x64-1_942_1.dll "
    "for lack of <p" + B2_LOG_DIR + ">dump.obj...",
]
B2_FIRST_PASS = B2_CONFIGURATION + [
    "...updating 814 targets...",
    "compile-c-c++ " + B2_WORK + "libs\\filesystem\\build\\9c41d7\\path.obj",
    "path.cpp",
] + B2_COMPILE_FAILS + [
    "...failed updating 1 target...",
    "...skipped 1 target...",
    "...updated 812 targets...",
]
B2_SECOND_PASS_FAILS = B2_CONFIGURATION + [
    "...updating 2 targets...",
] + B2_COMPILE_FAILS + [
    "...failed updating 1 target...",
    "...skipped 1 target...",
]
B2_SECOND_PASS_BUILDS = B2_CONFIGURATION + [
    "...updating 2 targets...",
    "compile-c-c++ " + B2_LOG_DIR + "\\dump.obj",
    "dump.cpp",
    "msvc.link.dll " + B2_LOG_DIR + "\\boost_log-vc143-mt-gd-x64-1_942_1.dll",
    "...updated 2 targets...",
]
# b2 giving up before it builds anything, as it does over a broken toolset.
B2_STOPS = B2_CONFIGURATION[:1] + [
    "error: msvc initialization: parameter 'version' inconsistent",
    "error: no value was specified in earlier initialization",
    "error: an explicit value is specified now",
]
# How the failure above is recorded and reported.
B2_DUMP_FAILED = "compile-c-c++ libs\\log\\build\\5f0e2a\\dump.obj"


def b2_text(lines):
    return "\n".join(lines) + "\n"


class SecondPassTests(unittest.TestCase):
    """b2 run a second time when it fails, as the hand-run builds did.

    b2 only builds what is out of date, so a second run tries just what
    failed: it builds it when the failure was a one-off, and otherwise says
    the same thing again with nothing else around it.  b2 never runs here:
    ``run`` is replaced with a stand-in that writes what it would have.
    """

    ID = "msvc-14.3-64-debug-shared-shared"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.config = load_fake_release()
        self.build_config, = [c for c in self.config.matrix()
                              if c.id == self.ID]
        self.workspace = paths.Workspace(self.tmp / "root",
                                         self.config).ensure_layout()
        fixture.write_source_tree(self.workspace.source,
                                  self.config.release.version)
        self.workspace.b2.write_text("")  # build() only checks it is there
        # The matrix job runs these tests under Actions, where a stray
        # annotation or summary would land on its run.
        environment = mock.patch.dict(os.environ, {
            "GITHUB_ACTIONS": "", "GITHUB_STEP_SUMMARY": ""})
        environment.start()
        self.addCleanup(environment.stop)
        self.calls = []
        self.output = ""

    def b2(self, *passes):
        """Stand in for b2: ``(exit code, output lines, libraries staged)``
        for each time it is run, in order."""
        build_dir = self.workspace.build_dir(self.build_config)
        stage = self.workspace.stage_lib(self.build_config)

        def run(command, cwd=None, env=None, log_file=None, check=True,
                quiet=False):
            code, lines, libraries = passes[len(self.calls)]
            self.calls.append({"command": list(command),
                               "log": Path(log_file),
                               "intermediates": build_dir.exists()})
            build_dir.mkdir(parents=True, exist_ok=True)
            with open(log_file, "a", encoding="utf-8") as handle:
                handle.write(b2_text(lines))
            for library in libraries:
                for name in fixture.library_files(self.config,
                                                  self.build_config, library):
                    if name:
                        (stage / name).write_text("x" * 128)
            return code

        patch = mock.patch.object(cli.build_module, "run", side_effect=run)
        patch.start()
        self.addCleanup(patch.stop)

    def build(self, under_actions=False, **kwargs):
        output = io.StringIO()
        environment = {"GITHUB_ACTIONS": "true" if under_actions else ""}
        try:
            with mock.patch.dict(os.environ, environment), \
                    contextlib.redirect_stdout(output):
                return cli.build_module.build(
                    self.workspace, self.build_config, toolchain=None,
                    **kwargs)
        finally:
            self.output = output.getvalue()

    def annotation(self):
        """``(command, message lines)`` of the one annotation printed."""
        printed = [line for line in self.output.splitlines()
                   if line.startswith("::")]
        self.assertEqual(len(printed), 1, printed)
        _, command, message = printed[0].split("::", 2)
        return command, message.split("%0A")

    def write_log(self, lines, newline="\n"):
        log_file = self.tmp / "b2.log"
        log_file.write_bytes((newline.join(lines) + newline).encode("utf-8"))
        return log_file

    def test_a_build_that_succeeds_runs_b2_once(self):
        self.b2((0, B2_CONFIGURATION + ["...updating 814 targets...",
                                        "...updated 814 targets..."],
                 ["filesystem", "log"]))
        result = self.build(under_actions=True)
        self.assertEqual(len(self.calls), 1)
        self.assertIsNone(result["second_pass"])
        self.assertEqual(result["failed"], [])
        self.assertFalse(
            self.workspace.second_pass_log(self.build_config).exists())
        self.assertNotIn("::", self.output)

    def test_a_failure_runs_the_same_b2_again_before_cleaning_up(self):
        self.b2((1, B2_FIRST_PASS, ["filesystem"]),
                (0, B2_SECOND_PASS_BUILDS, ["log"]))
        result = self.build()
        first, second = self.calls
        self.assertEqual(second["command"], first["command"])
        self.assertEqual(first["log"],
                         self.workspace.build_log(self.build_config))
        self.assertEqual(second["log"],
                         self.workspace.second_pass_log(self.build_config))
        # What the first pass built is what lets the second try only what
        # failed, so the intermediates go only once both have run.
        self.assertTrue(second["intermediates"])
        self.assertFalse(
            self.workspace.build_dir(self.build_config).exists())

        self.assertEqual(result["b2_exit_code"], 1)
        self.assertEqual(result["failed"], [B2_DUMP_FAILED])
        self.assertEqual(result["second_pass"]["b2_exit_code"], 0)
        self.assertEqual(result["second_pass"]["failed"], [])
        # Counted after both passes: the second one staged Boost.Log.
        self.assertEqual(result["staged_files"], 4)
        recorded = self.workspace.meta(self.build_config) / "build.json"
        self.assertEqual(json.loads(recorded.read_text()), result)

    def test_what_fails_twice_is_a_warning_on_the_run(self):
        self.b2((1, B2_FIRST_PASS, ["filesystem"]),
                (1, B2_SECOND_PASS_FAILS, []))
        result = self.build(under_actions=True)  # and the step carries on
        self.assertEqual(result["second_pass"]["failed"], [B2_DUMP_FAILED])
        command, message = self.annotation()
        self.assertEqual(command, "warning title=b2 failed for " + self.ID)
        self.assertEqual(message[1:3], ["Still failing:", B2_DUMP_FAILED])

    def test_a_one_off_failure_is_a_notice_on_the_run(self):
        self.b2((1, B2_FIRST_PASS, ["filesystem"]),
                (0, B2_SECOND_PASS_BUILDS, ["log"]))
        self.build(under_actions=True)
        command, message = self.annotation()
        self.assertEqual(command, "notice title=b2 failed once for " + self.ID)
        self.assertEqual(message[1:3],
                         ["Failed the first time:", B2_DUMP_FAILED])

    def test_away_from_actions_a_failure_is_only_logged(self):
        self.b2((1, B2_FIRST_PASS, ["filesystem"]),
                (1, B2_SECOND_PASS_FAILS, []))
        self.build()
        self.assertNotIn("::", self.output)
        self.assertIn("warning: b2 exited with 1, and with 1 on a second "
                      "pass", self.output)

    def test_an_annotation_lists_ten_failures_and_counts_the_rest(self):
        failures = ["...failed compile-c-c++ {}\\f{}.obj...".format(
            B2_LOG_DIR, number) for number in range(12)]
        output = (B2_CONFIGURATION + ["...updating 12 targets..."]
                  + failures + ["...failed updating 12 targets..."])
        self.b2((1, output, ["filesystem"]), (1, output, []))
        self.build(under_actions=True)
        _, message = self.annotation()
        self.assertIn("compile-c-c++ libs\\log\\build\\5f0e2a\\f9.obj", message)
        self.assertNotIn("compile-c-c++ libs\\log\\build\\5f0e2a\\f10.obj",
                         message)
        self.assertIn("...and 2 more", message)

    def test_strict_still_fails_but_after_the_second_pass(self):
        self.b2((1, B2_FIRST_PASS, ["filesystem"]),
                (0, B2_SECOND_PASS_BUILDS, ["log"]))
        with self.assertRaises(SystemExit):
            self.build(strict=True)
        self.assertEqual(len(self.calls), 2)
        recorded = self.workspace.meta(self.build_config) / "build.json"
        self.assertEqual(
            json.loads(recorded.read_text())["second_pass"]["b2_exit_code"], 0)

    def test_b2_that_builds_nothing_still_gets_a_second_pass(self):
        # A broken toolset, say.  Nothing is staged, so the step fails, and
        # the annotation and the second pass's log are there to say why.
        self.b2((1, B2_STOPS, []), (1, B2_STOPS, []))
        with self.assertRaises(SystemExit) as raised:
            self.build(under_actions=True)
        self.assertIn("nothing was staged", str(raised.exception))
        self.assertEqual(len(self.calls), 2)
        command, _ = self.annotation()
        self.assertTrue(command.startswith("warning "), command)

    def test_failed_actions_are_read_from_a_windows_log(self):
        # run() copies b2's \r\n into a file that translates the \n again,
        # so on Windows a line can end in \r\r\n.
        link = ("...failed msvc.link.dll {0}\\boost_log.dll "
                "{0}\\boost_log.lib...".format(B2_LOG_DIR))
        log_file = self.write_log(B2_FIRST_PASS + [link], newline="\r\r\n")
        self.assertEqual(cli.build_module.failed_actions(log_file), [
            B2_DUMP_FAILED,
            "msvc.link.dll libs\\log\\build\\5f0e2a\\boost_log.dll "
            "libs\\log\\build\\5f0e2a\\boost_log.lib",
        ])

    def test_a_path_is_cut_short_only_below_bin_v2(self):
        # b2 is given posix paths, so it may print them that way too.  A
        # copy into the stage directory is not under bin.v2 at all.
        staged = "D:\\boostwin\\stage\\lib\\boost_log-vc143-mt-gd-x64-1_942_1.dll"
        log_file = self.write_log([
            "...failed compile-c-c++ {}/dump.obj...".format(
                B2_LOG_DIR.replace("\\", "/")),
            "...failed common.copy {}...".format(staged),
        ])
        self.assertEqual(cli.build_module.failed_actions(log_file), [
            B2_DUMP_FAILED.replace("\\", "/"),
            "common.copy " + staged,
        ])

    def test_the_excerpt_starts_where_b2_starts_building(self):
        log_file = self.write_log(B2_SECOND_PASS_FAILS, newline="\r\r\n")
        text, left_out = cli.build_module.second_pass_excerpt(log_file)
        self.assertEqual(text.splitlines(),
                         B2_SECOND_PASS_FAILS[len(B2_CONFIGURATION):])
        self.assertEqual(left_out, 0)

    def test_a_long_excerpt_is_cut_and_says_by_how_much(self):
        log_file = self.write_log(B2_SECOND_PASS_FAILS)
        building = B2_SECOND_PASS_FAILS[len(B2_CONFIGURATION):]
        text, left_out = cli.build_module.second_pass_excerpt(
            log_file, max_lines=3)
        self.assertEqual(text.splitlines(), building[:3])
        self.assertEqual(left_out, len(building) - 3)
        text, left_out = cli.build_module.second_pass_excerpt(
            log_file, max_chars=len(building[0]) + 1)
        self.assertEqual(text, building[0])
        self.assertEqual(left_out, len(building) - 1)

    def test_when_b2_builds_nothing_the_excerpt_is_the_end(self):
        log_file = self.write_log(B2_STOPS)
        text, left_out = cli.build_module.second_pass_excerpt(
            log_file, max_lines=2)
        self.assertEqual(text.splitlines(), B2_STOPS[-2:])
        self.assertEqual(left_out, len(B2_STOPS) - 2)

    def summarise(self, result):
        summary = self.tmp / "summary.md"
        with mock.patch.dict(os.environ,
                             {"GITHUB_STEP_SUMMARY": str(summary)}):
            cli._summarise_build(self.workspace, self.build_config, result)
        return summary.read_text(encoding="utf-8")

    def test_the_job_summary_has_what_the_second_pass_could_not_build(self):
        self.b2((1, B2_FIRST_PASS, ["filesystem"]),
                (1, B2_SECOND_PASS_FAILS, []))
        text = self.summarise(self.build())
        self.assertIn("- b2 exit code: `1`", text)
        self.assertIn("- second pass: exit code `1`, 1 action still failing",
                      text)
        self.assertIn("<details>", text)
        self.assertIn("error C2065", text)
        # From where b2 starts building: its configuration is no help.
        self.assertNotIn("Performing configuration checks", text)

    def test_the_job_summary_of_a_one_off_failure_says_it_recovered(self):
        self.b2((1, B2_FIRST_PASS, ["filesystem"]),
                (0, B2_SECOND_PASS_BUILDS, ["log"]))
        text = self.summarise(self.build())
        self.assertIn("- second pass: exit code `0`, built what the first "
                      "pass could not", text)
        self.assertNotIn("<details>", text)


def run_cli(*argv):
    """Run a boostwin command against this repo's build.toml, capturing output."""
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = cli.main(["--config-file", str(BUILD_TOML)] + list(argv))
    return code, buffer.getvalue()


class InfoAndMatrixTests(unittest.TestCase):
    """What the two read-only commands put in front of someone."""

    def test_info_describes_every_matrix_dimension(self):
        code, output = run_cli("info")
        self.assertEqual(code, 0)
        for expected in ("toolsets", "msvc-14.1", "architectures",
                         "32, 64, arm64", "variants", "debug, release",
                         "link", "shared/shared", "static/static",
                         "threading", "configurations", "54"):
            self.assertIn(expected, output)

    def test_info_does_not_mention_github_runners(self):
        # Runner labels mean nothing to someone building on their own machine.
        _code, output = run_cli("info")
        self.assertNotIn("windows-", output)

    def test_matrix_lists_configuration_ids_only(self):
        code, output = run_cli("matrix", "--toolset", "14.3", "--arch", "64")
        self.assertEqual(code, 0)
        self.assertIn("msvc-14.3-64-release-static-shared", output)
        self.assertNotIn("windows-", output)
        self.assertIn("6 configurations", output)

    def test_matrix_shows_runners_when_asked(self):
        code, output = run_cli("matrix", "--toolset", "14.3", "--runners")
        self.assertEqual(code, 0)
        self.assertIn("windows-2022", output)
        self.assertIn("runner image", output)

    def test_matrix_json_always_carries_the_runner(self):
        # CI needs it even though the human listing does not show it.
        code, output = run_cli("matrix", "--json", "--id",
                               "msvc-14.5-64-release-static-shared")
        self.assertEqual(code, 0)
        entries = json.loads(output)
        self.assertEqual(entries[0]["runner"], "windows-2025")

    def test_matrix_json_carries_the_per_architecture_runner(self):
        # runs-on comes straight out of this, so the arm64 jobs landing on
        # the Arm64 image is the whole mechanism.
        code, output = run_cli("matrix", "--json", "--id",
                               "msvc-14.5-arm64-release-static-shared")
        self.assertEqual(code, 0)
        entries = json.loads(output)
        self.assertEqual(entries[0]["runner"], "windows-11-vs2026-arm")
        self.assertEqual(entries[0]["arch"], "arm64")
        self.assertEqual(entries[0]["lib_dir"], "libarm64-msvc-14.5")


class DocumentedCommandTests(unittest.TestCase):
    """Every command line the docs show has to be one the tool accepts."""

    COMMAND = re.compile(r"python3? -m boostwin ([^\n#`]*)")
    SOURCES = ("README.md", "CONTRIBUTING.md", "build.toml",
               ".github/workflows/build.yaml")

    def documented_commands(self):
        for name in self.SOURCES:
            text = (REPO / name).read_text(encoding="utf-8")
            for line in text.splitlines():
                for arguments in self.COMMAND.findall(line):
                    arguments = arguments.strip()
                    # Skip anything the shell would have expanded first.
                    if not arguments or "$" in arguments or "{" in arguments:
                        continue
                    yield name, arguments

    def test_the_docs_show_at_least_a_few_commands(self):
        self.assertGreaterEqual(len(list(self.documented_commands())), 8)

    def test_every_documented_command_parses(self):
        parser = cli.build_parser()
        for name, arguments in self.documented_commands():
            with self.subTest(source=name, command=arguments):
                try:
                    parser.parse_args(shlex.split(arguments))
                except SystemExit:
                    self.fail("{} documents a command boostwin rejects: "
                              "python -m boostwin {}".format(name, arguments))


class VersionRangeTests(unittest.TestCase):
    """The Visual Studio version ranges in build.toml must select correctly.

    Matched here rather than by vswhere's own -version option, so it is worth
    pinning down: getting it wrong means a runner with the right compiler
    installed reports that it has none.
    """

    def test_visual_studio_2022_range(self):
        for version in ("17.0", "17.14.37628.2", "17.99.9"):
            self.assertTrue(msvc.version_in_range(version, "[17.0,18.0)"),
                            version)
        for version in ("16.11.53", "18.0", "18.9.12120.119"):
            self.assertFalse(msvc.version_in_range(version, "[17.0,18.0)"),
                             version)

    def test_visual_studio_2026_range(self):
        for version in ("18.0", "18.9.12120.119", "18.10.12201.205"):
            self.assertTrue(msvc.version_in_range(version, "[18.0,19.0)"),
                            version)
        for version in ("17.14.37628.2", "19.0"):
            self.assertFalse(msvc.version_in_range(version, "[18.0,19.0)"),
                             version)

    def test_bracket_kinds_and_open_ends(self):
        self.assertFalse(msvc.version_in_range("17.0", "(17.0,18.0)"))
        self.assertTrue(msvc.version_in_range("17.1", "(17.0,18.0)"))
        self.assertTrue(msvc.version_in_range("18.0", "[17.0,18.0]"))
        self.assertTrue(msvc.version_in_range("25.0", "[17.0,)"))
        self.assertFalse(msvc.version_in_range("16.0", "[17.0,)"))

    def test_a_bare_version_means_that_one_or_newer(self):
        self.assertTrue(msvc.version_in_range("17.5", "17.0"))
        self.assertFalse(msvc.version_in_range("16.5", "17.0"))

    def test_a_missing_version_never_matches(self):
        self.assertFalse(msvc.version_in_range("", "[17.0,18.0)"))

    # What each GitHub runner label actually carries.  windows-latest and
    # windows-2025 were moved onto the Visual Studio 2026 image in June 2026,
    # which is why anything needing Visual Studio 2022 says windows-2022.
    RUNNER_VISUAL_STUDIO = {
        "windows-2022": "17.14.37628.2",
        "windows-2025": "18.9.12120.119",
        "windows-latest": "18.9.12120.119",
        "windows-2025-vs2026": "18.9.12120.119",
        "windows-11-arm": "17.14.37628.2",
        "windows-11-vs2026-arm": "18.10.12201.205",
    }

    def test_each_toolset_asks_for_the_visual_studio_its_runner_has(self):
        # Per configuration rather than per toolset: an arch_runners entry
        # sends one architecture to a different image, which has to carry a
        # Visual Studio that satisfies the same range.
        config = load()
        for build_config in config.matrix():
            runner = build_config.runner
            self.assertIn(
                runner, self.RUNNER_VISUAL_STUDIO,
                "{} uses an unknown runner label".format(build_config.id))
            version = self.RUNNER_VISUAL_STUDIO[runner]
            self.assertTrue(
                msvc.version_in_range(
                    version, build_config.toolset.vs_version_range),
                "{} runs on {}, which has Visual Studio {}, but asks for "
                "{}".format(build_config.id, runner, version,
                            build_config.toolset.vs_version_range))

    def test_arm64_builds_on_an_arm_runner(self):
        # Native, not cross compiled: b2, the smoke program and the
        # Boost.Python extension all run on the machine that built them.
        config = load()
        for build_config in config.matrix():
            self.assertEqual(build_config.arch.key == "arm64",
                             build_config.runner.endswith("-arm"),
                             build_config.id)

    def test_every_configured_toolset_range_is_understood(self):
        config = load()
        known = {
            "[17.0,18.0)": "17.14.37628.2",   # windows-2025 today
            "[18.0,19.0)": "18.9.12120.119",  # windows-2025-vs2026 today
        }
        for toolset in config.toolsets:
            self.assertIn(toolset.vs_version_range, known,
                          "unrecognised range for msvc-" + toolset.name)
            self.assertTrue(msvc.version_in_range(
                known[toolset.vs_version_range], toolset.vs_version_range))


def make_visual_studio(root, toolsets, default=None):
    """A directory tree shaped like a Visual Studio installation."""
    root = Path(root)
    for name in toolsets:
        (root / "VC" / "Tools" / "MSVC" / name).mkdir(parents=True)
    build = root / "VC" / "Auxiliary" / "Build"
    build.mkdir(parents=True, exist_ok=True)
    (build / "Microsoft.VCToolsVersion.default.txt").write_text(
        default or toolsets[-1])
    return root


class ToolsetSelectionTests(unittest.TestCase):
    """Picking the MSVC toolset out of whichever Visual Studio is installed.

    GitHub moved the windows-2025 label onto the Visual Studio 2026 image in
    June 2026; these pin down that such a move is refused loudly rather than
    producing v145 binaries labelled vc143.
    """

    # What each image actually carries.
    VS2022 = ["14.29.30133", "14.44.35207"]
    VS2026 = ["14.29.30133", "14.44.35207", "14.50.35000"]

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.config = load()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def toolset(self, name):
        return self.config.toolset(name)

    def test_family_matching(self):
        for name, prefix, expected in (
            ("14.16.27023", "14.16", True),
            ("14.16.27023", "14.1", True),
            ("14.29.30133", "14.2", True),
            ("14.29.30133", "14.1", False),
            ("14.44.35207", "14.4", True),
            ("14.44.35207", "14.3", False),
            ("14.34.31933", "14.3", True),
            ("14.50.35000", "14.5", True),
            ("14.50.35000", "14.4", False),
        ):
            self.assertEqual(msvc.matches_msvc_version(name, prefix), expected,
                             "{} vs {}".format(name, prefix))

    def test_visual_studio_2022_satisfies_141_142_and_143(self):
        vs = make_visual_studio(self.root / "vs2022", self.VS2022)
        self.assertEqual(
            msvc.require_toolset_directory(vs, self.toolset("14.3")).name,
            "14.44.35207")
        self.assertEqual(
            msvc.require_toolset_directory(vs, self.toolset("14.2")).name,
            "14.29.30133")
        # v141 has to be installed first, so nothing is selected yet.
        self.assertIsNone(
            msvc.select_toolset_directory(vs, self.toolset("14.1")))

    def test_visual_studio_2026_satisfies_145(self):
        vs = make_visual_studio(self.root / "vs2026", self.VS2026)
        self.assertEqual(
            msvc.require_toolset_directory(vs, self.toolset("14.5")).name,
            "14.50.35000")

    def test_143_refuses_a_visual_studio_2026_default(self):
        # Exactly what happened when windows-2025 became the VS 2026 image:
        # the default toolset is v145, and calling it vc143 would be wrong.
        vs = make_visual_studio(self.root / "vs2026", self.VS2026)
        with self.assertRaises(SystemExit) as raised:
            msvc.require_toolset_directory(vs, self.toolset("14.3"))
        message = str(raised.exception)
        self.assertIn("14.50.35000", message)
        self.assertIn("runner image", message)

    def test_145_refuses_a_visual_studio_2022(self):
        vs = make_visual_studio(self.root / "vs2022", self.VS2022)
        with self.assertRaises(SystemExit) as raised:
            msvc.require_toolset_directory(vs, self.toolset("14.5"))
        self.assertIn("14.44.35207", str(raised.exception))

    def test_a_pinned_toolset_works_in_either_visual_studio(self):
        # 14.2 is a side-by-side toolset on both images, so it does not care
        # which Visual Studio hosts it.
        for name, toolsets in (("vs2022", self.VS2022), ("vs2026", self.VS2026)):
            vs = make_visual_studio(self.root / name, toolsets)
            self.assertEqual(
                msvc.require_toolset_directory(vs, self.toolset("14.2")).name,
                "14.29.30133")

    def test_the_default_marker_is_preferred_over_the_newest(self):
        vs = make_visual_studio(self.root / "vs2022", self.VS2022,
                                default="14.29.30133")
        self.assertEqual(msvc.default_toolset(vs).name, "14.29.30133")

    def test_a_visual_studio_with_no_toolsets_is_reported(self):
        vs = self.root / "empty"
        (vs / "VC").mkdir(parents=True)
        with self.assertRaises(SystemExit) as raised:
            msvc.require_toolset_directory(vs, self.toolset("14.3"))
        self.assertIn("none", str(raised.exception))


class InventoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.config = load_fake_release()
        self.build_config = [c for c in self.config.matrix()
                             if c.id == "msvc-14.3-64-debug-static-static"][0]
        self.root = Path(self.tmp.name)
        fixture.write(self.root, self.config, [self.build_config])
        self.workspace = paths.Workspace(self.root, self.config)

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_complete_staging_directory_passes(self):
        result = inventory.check_inventory(self.workspace, self.build_config)
        self.assertTrue(result["ok"], result.get("problems"))
        self.assertIn("filesystem", result["libraries"])

    def test_a_missing_required_library_fails(self):
        lib_dir = self.workspace.stage_lib(self.build_config)
        for path in lib_dir.glob("*boost_thread-*"):
            path.unlink()
        result = inventory.check_inventory(self.workspace, self.build_config)
        self.assertFalse(result["ok"])
        self.assertTrue(any("thread" in problem
                            for problem in result["problems"]))

    def test_a_file_from_the_wrong_variant_fails(self):
        lib_dir = self.workspace.stage_lib(self.build_config)
        # A release file that has strayed into the debug staging directory.
        stray = lib_dir / "libboost_thread-vc143-mt-s-x64-1_942_1.lib"
        stray.write_text("x")
        result = inventory.check_inventory(self.workspace, self.build_config)
        self.assertFalse(result["ok"])
        self.assertTrue(any("option tags" in problem
                            for problem in result["problems"]))

    def test_a_file_from_the_wrong_toolset_fails(self):
        lib_dir = self.workspace.stage_lib(self.build_config)
        stray = lib_dir / "libboost_thread-vc142-mt-sgd-x64-1_942_1.lib"
        stray.write_text("x")
        result = inventory.check_inventory(self.workspace, self.build_config)
        self.assertFalse(result["ok"])
        self.assertTrue(any("toolset tag" in problem
                            for problem in result["problems"]))

    def test_an_empty_staging_directory_fails(self):
        # Every library gone; b2's cmake directory, which is not one, stays.
        lib_dir = self.workspace.stage_lib(self.build_config)
        for path in lib_dir.iterdir():
            if path.is_file():
                path.unlink()
        self.assertTrue((lib_dir / "cmake").is_dir())
        result = inventory.check_inventory(self.workspace, self.build_config)
        self.assertFalse(result["ok"])


class AutolinkTests(unittest.TestCase):
    """What Boost's auto-linking asks the linker for, against what was staged.

    Not every request is ours: Boost.Atomic pulls in the Windows SDK's
    synchronization.lib, and BOOST_LIB_DIAGNOSTIC reports it with its quotes
    still attached.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.lib_dir = Path(self.tmp.name)
        for name in ("boost_filesystem-vc143-mt-x64-1_942_1.lib",
                     "boost_thread-vc143-mt-x64-1_942_1.lib",
                     "libboost_exception-vc143-mt-x64-1_942_1.lib"):
            (self.lib_dir / name).write_text("x")

    def tearDown(self):
        self.tmp.cleanup()

    def test_staged_boost_libraries_pass(self):
        boost, system, problems = smoke.classify_autolink(
            self.lib_dir, ["boost_filesystem-vc143-mt-x64-1_942_1.lib",
                           "boost_thread-vc143-mt-x64-1_942_1.lib",
                           "libboost_exception-vc143-mt-x64-1_942_1.lib"])
        self.assertEqual(problems, [])
        self.assertEqual(len(boost), 3)
        self.assertEqual(system, [])

    def test_a_windows_sdk_library_is_not_required_to_be_staged(self):
        boost, system, problems = smoke.classify_autolink(
            self.lib_dir, ['"synchronization".lib',
                           "boost_thread-vc143-mt-x64-1_942_1.lib"])
        self.assertEqual(problems, [])
        self.assertEqual(system, ["synchronization.lib"])
        self.assertEqual(boost, ["boost_thread-vc143-mt-x64-1_942_1.lib"])

    def test_a_boost_library_that_was_not_staged_fails(self):
        _boost, _system, problems = smoke.classify_autolink(
            self.lib_dir, ["boost_thread-vc143-mt-x64-1_942_1.lib",
                           "boost_regex-vc143-mt-x64-1_942_1.lib"])
        self.assertEqual(len(problems), 1)
        self.assertIn("boost_regex", problems[0])

    def test_a_boost_library_from_the_wrong_variant_fails(self):
        # A debug name against a release staging directory: the file is not
        # there, which is the whole point of checking.
        _boost, _system, problems = smoke.classify_autolink(
            self.lib_dir, ["boost_thread-vc143-mt-gd-x64-1_942_1.lib"])
        self.assertEqual(len(problems), 1)
        self.assertIn("-mt-gd-", problems[0])

    def test_linking_nothing_from_boost_fails(self):
        _boost, _system, problems = smoke.classify_autolink(
            self.lib_dir, ['"synchronization".lib'])
        self.assertTrue(any("no Boost libraries" in p for p in problems))

        _boost, _system, problems = smoke.classify_autolink(self.lib_dir, [])
        self.assertTrue(any("no Boost libraries" in p for p in problems))

    def test_the_diagnostic_line_is_recognised(self):
        # Exactly the shape cl.exe emits, including the quoted system library.
        output = (
            "smoke.cpp\n"
            "Linking to lib file: boost_atomic-vc143-mt-x64-1_942_1.lib\n"
            'Linking to lib file: "synchronization".lib\n'
            "Linking to lib file: boost_thread-vc143-mt-x64-1_942_1.lib\n")
        found = smoke.AUTOLINK_LINE.findall(output)
        self.assertEqual(found, ["boost_atomic-vc143-mt-x64-1_942_1.lib",
                                 '"synchronization".lib',
                                 "boost_thread-vc143-mt-x64-1_942_1.lib"])


class ExtraLinkTests(unittest.TestCase):
    """Libraries the smoke program must name because Boost does not."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.lib_dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_static_library_is_found_by_stem(self):
        name = "libboost_charconv-vc143-mt-x64-1_942_1.lib"
        (self.lib_dir / name).write_text("x")
        resolved, problems = smoke.extra_link_libraries(
            self.lib_dir, ["charconv"])
        self.assertEqual(problems, [])
        self.assertEqual([p.name for p in resolved], [name])

    def test_an_import_library_is_found_by_stem(self):
        name = "boost_charconv-vc143-mt-gd-x64-1_942_1.lib"
        (self.lib_dir / name).write_text("x")
        (self.lib_dir / "boost_charconv-vc143-mt-gd-x64-1_942_1.dll").write_text("x")
        resolved, problems = smoke.extra_link_libraries(
            self.lib_dir, ["charconv"])
        self.assertEqual(problems, [])
        self.assertEqual([p.name for p in resolved], [name])

    def test_a_missing_library_is_reported(self):
        resolved, problems = smoke.extra_link_libraries(
            self.lib_dir, ["charconv"])
        self.assertEqual(resolved, [])
        self.assertEqual(len(problems), 1)
        self.assertIn("boost_charconv", problems[0])

    def test_a_library_the_linker_could_not_open_is_named(self):
        # Two checks fail for one cause when a library does not build:
        # inventory says it is missing, and the smoke link cannot open it.
        # The compile check has to say which, or the result matrix points at
        # the smoke project instead of at the build.
        output = (
            "  Linking to lib file: libboost_serialization-vc145-mt-s-a64-1_942_1.lib\n"
            "LINK : fatal error LNK1104: cannot open file "
            "'libboost_serialization-vc145-mt-s-a64-1_942_1.lib' [BoostSmoke.vcxproj]\n")
        self.assertEqual(
            smoke.missing_link_libraries(output),
            ["libboost_serialization-vc145-mt-s-a64-1_942_1.lib"])

    def test_a_missing_system_library_is_not_blamed_on_the_build(self):
        # Only Boost names mean "this configuration did not stage it".
        output = ("LINK : fatal error LNK1104: cannot open file "
                  "'python942.lib'\n")
        self.assertEqual(smoke.missing_link_libraries(output), [])

    def test_nothing_configured_asks_for_nothing(self):
        self.assertEqual(smoke.extra_link_libraries(self.lib_dir, []),
                         ([], []))

    def test_every_extra_library_is_also_a_required_one(self):
        # Otherwise a build could stage nothing for it and the inventory
        # check would stay quiet while the link failed.
        config = load()
        for stem in config.smoke.extra_link_libs:
            self.assertIn(stem, config.smoke.required_libs)


class DependencyOrderingTests(unittest.TestCase):
    """Dependencies must be unpacked before the toolchain is resolved.

    Resolving the toolchain writes user-config.jam, and that step decides
    whether to configure Boost.Python by checking whether the Python
    dependency has already been unpacked.  On a fresh build root, doing
    this the other way round silently produces a user-config.jam with no
    Boost.Python at all -- only a log warning, no error.
    """

    ID = "msvc-14.3-64-release-static-shared"

    def _args(self, command, *extra):
        parser = cli.build_parser()
        return parser.parse_args(
            ["--config-file", str(BUILD_TOML), command, "--id", self.ID]
            + list(extra))

    def _workspace(self, args, build_root):
        args.build_root = build_root
        return cli.make_workspace(args)

    def _patch_common(self, order):
        fake_toolchain = mock.Mock(env={})

        def record_extract(*_args, **_kwargs):
            order.append("extract_dependencies")

        def record_toolchain(*_args, **_kwargs):
            order.append("toolchain_for")
            return fake_toolchain

        patches = [
            mock.patch.object(cli.source, "fetch"),
            mock.patch.object(cli.source, "extract_dependencies",
                              side_effect=record_extract),
            mock.patch.object(cli.source, "prepare"),
            mock.patch.object(cli, "toolchain_for",
                              side_effect=record_toolchain),
            mock.patch.object(cli.build_module, "build", return_value={
                "b2_exit_code": 0, "staged_files": 0, "staged_bytes": 0,
                "seconds": 0.0}),
            mock.patch.object(cli.smoke, "test",
                              return_value={"ok": True, "checks": []}),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def test_run_unpacks_dependencies_before_resolving_the_toolchain(self):
        order = []
        self._patch_common(order)
        with tempfile.TemporaryDirectory() as tmp:
            args = self._args("run", "--no-fetch")
            workspace = self._workspace(args, tmp)
            self.assertEqual(cli.cmd_run(workspace, args), 0)
        self.assertEqual(order, ["extract_dependencies", "toolchain_for"])

    def test_prepare_unpacks_dependencies_before_resolving_the_toolchain(self):
        order = []
        self._patch_common(order)
        with mock.patch.object(cli, "WINDOWS", True), \
             tempfile.TemporaryDirectory() as tmp:
            args = self._args("prepare", "--no-fetch")
            workspace = self._workspace(args, tmp)
            self.assertEqual(cli.cmd_prepare(workspace, args), 0)
        self.assertEqual(order, ["extract_dependencies", "toolchain_for"])

    def test_all_unpacks_dependencies_before_resolving_the_toolchain(self):
        order = []
        self._patch_common(order)
        with tempfile.TemporaryDirectory() as tmp:
            args = self._args("all", "--no-fetch", "--no-package")
            workspace = self._workspace(args, tmp)
            self.assertEqual(cli.cmd_all(workspace, args), 0)
        self.assertEqual(order[0], "extract_dependencies")
        self.assertIn("toolchain_for", order)


class PackageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.config = load_fake_release()
        self.root = Path(self.tmp.name)
        fixture.write(self.root, self.config)
        self.workspace = paths.Workspace(self.root, self.config).ensure_layout()

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_complete_build_keeps_the_established_archive_name(self):
        lib_dirs = sorted({c.lib_dir for c in self.config.matrix()})
        self.assertEqual(package.full_archive_name(self.config, lib_dirs),
                         "boost_1_942_1-snapshot-bin-msvc-all.7z")
        self.assertEqual(package.missing_lib_dirs(self.config, lib_dirs), [])

    def test_a_partial_build_is_named_partial(self):
        # Otherwise a one compiler trial produces a file called msvc-all.
        # Unlike the complete archive, this one keeps the compiler and
        # architecture list: there it is the only thing saying what is
        # actually inside.
        name = package.full_archive_name(self.config, ["lib64-msvc-14.3"])
        self.assertEqual(
            name, "boost_1_942_1-snapshot-bin-msvc-partial-14.3-64.7z")
        self.assertNotIn("all", name)
        self.assertEqual(len(package.missing_lib_dirs(
            self.config, ["lib64-msvc-14.3"])), 8)

    def test_a_missing_architecture_is_still_partial(self):
        lib_dirs = sorted(c.lib_dir for c in self.config.matrix()
                          if c.arch.key == "64")
        self.assertIn("partial",
                      package.full_archive_name(self.config, set(lib_dirs)))

    def test_packaging_one_toolset_names_everything_for_that_toolset(self):
        # Exactly the six configuration trial: one complete library
        # directory, and a full archive that does not claim to be a release.
        trial = [c for c in self.config.matrix()
                 if c.toolset.name == "14.3" and c.arch.key == "64"]
        self.assertEqual(len(trial), 6)
        root = Path(self.tmp.name) / "trial"
        fixture.write(root, self.config, trial)
        workspace = paths.Workspace(root, self.config).ensure_layout()
        package.package(workspace)
        names = {p.name for p in workspace.out.iterdir()}
        self.assertIn("boost_1_942_1-snapshot-bin-msvc-14.3-64.zip", names)
        self.assertIn("boost_1_942_1-snapshot-bin-msvc-partial-14.3-64.7z",
                      names)
        self.assertNotIn("boost_1_942_1-snapshot-bin-msvc-all.7z", names)
        # and that one zip holds every variant of the six
        with zipfile.ZipFile(
                workspace.out / "boost_1_942_1-snapshot-bin-msvc-14.3-64.zip"
        ) as archive:
            entries = archive.namelist()
        for tag in ("-mt-x64-", "-mt-gd-x64-", "-mt-s-x64-", "-mt-sgd-x64-"):
            self.assertTrue(any(tag in name for name in entries), tag)

    def test_a_rebuild_renames_the_files_but_not_what_is_inside(self):
        # The archives unpack to the same directories as the first build's,
        # so a rebuild goes straight over it, and nothing that points into
        # the tree -- a BOOST_ROOT, a CMake Boost_DIR -- has to change.
        config = load_fake_release(type="rc", rc="1", windows_build="2")
        trial = [c for c in config.matrix()
                 if c.toolset.name == "14.3" and c.arch.key == "64"]
        root = self.root / "rebuild"
        fixture.write(root, config, trial)
        workspace = paths.Workspace(root, config).ensure_layout()
        package.package(workspace)
        out = workspace.out
        names = {path.name for path in out.iterdir()}
        for name in ("boost_1_942_1_win2-bin-msvc-14.3-64.zip",
                     "boost_1_942_1_win2-bin-msvc-partial-14.3-64.7z",
                     "boost_1_942_1_win2-64bitlog.txt"):
            self.assertIn(name, names)

        with zipfile.ZipFile(
                out / "boost_1_942_1_win2-bin-msvc-14.3-64.zip") as archive:
            tops = {name.split("/")[0] for name in archive.namelist()}
        self.assertEqual(tops, {"lib64-msvc-14.3"})

        listing = subprocess.run(
            [workspace.sevenzip, "l", "-slt",
             str(out / "boost_1_942_1_win2-bin-msvc-partial-14.3-64.7z")],
            capture_output=True, text=True, check=True).stdout
        entries = listing.split("----------", 1)[1]
        tops = {re.split(r"[\\/]", line[len("Path = "):])[0]
                for line in entries.splitlines()
                if line.startswith("Path = ")}
        self.assertEqual(tops, {"boost_1_942_1"})

        # The one thing inside that says which build it is.
        text = (out / "DEPENDENCY_VERSIONS.txt").read_text()
        self.assertTrue(text.startswith("Boost 1.942.1 (boost_1_942_1_win2)"),
                        text.splitlines()[0])

    def test_packaging_produces_the_expected_artifacts(self):
        package.package(self.workspace)
        out = self.workspace.out
        names = {path.name for path in out.iterdir()}
        self.assertIn(self.config.full_archive_name, names)
        self.assertIn("DEPENDENCY_VERSIONS.txt", names)
        self.assertIn("SHA256SUMS", names)
        self.assertIn("result_matrix.txt", names)
        self.assertIn("boost_1_942_1-snapshot-32bitlog.txt", names)
        self.assertIn("boost_1_942_1-snapshot-64bitlog.txt", names)
        self.assertIn("boost_1_942_1-snapshot-arm64bitlog.txt", names)
        for toolset in ("14.1", "14.2", "14.3", "14.5"):
            for arch in ("32", "64"):
                self.assertIn(
                    "boost_1_942_1-snapshot-bin-msvc-{}-{}.zip".format(
                        toolset, arch), names)
        # arm64 ships the same way as the rest: its own per compiler zip,
        # and its libraries inside the one .7z with everything else.
        self.assertIn("boost_1_942_1-snapshot-bin-msvc-14.5-arm64.zip", names)

    def test_the_arm64_zip_holds_arm64_libraries(self):
        # Same zip layout as the x86 and x64 ones, with Boost's own a64 tag
        # instead of x86/x64 in the file names.
        package.package(self.workspace, full=False, checksums=False)
        target = self.workspace.out / \
            "boost_1_942_1-snapshot-bin-msvc-14.5-arm64.zip"
        with zipfile.ZipFile(target) as archive:
            entries = [name for name in archive.namelist()
                       if not name.endswith("/")]
        self.assertTrue(entries)
        self.assertTrue(all(name.startswith("libarm64-msvc-14.5/")
                            for name in entries), entries[:5])
        self.assertIn("libarm64-msvc-14.5/DEPENDENCY_VERSIONS.txt", entries)
        for tag in ("-mt-a64-", "-mt-gd-a64-", "-mt-s-a64-", "-mt-sgd-a64-"):
            self.assertTrue(any(tag in name for name in entries), tag)
        self.assertFalse(any("-x64-" in name for name in entries))

    def test_the_full_archive_holds_every_architecture(self):
        # "bundle arm64 in the same 7z" -- the everything archive is the
        # source tree with every libNN-msvc-X.Y directory merged into it.
        lib_dirs = package.merge_into_source(self.workspace,
                                             self.workspace.stages)
        self.assertIn("libarm64-msvc-14.5", lib_dirs)
        self.assertIn("lib32-msvc-14.1", lib_dirs)
        self.assertIn("lib64-msvc-14.5", lib_dirs)
        self.assertEqual(package.full_archive_name(self.config, lib_dirs),
                         "boost_1_942_1-snapshot-bin-msvc-all.7z")

    def test_a_missing_arm64_build_makes_the_archive_partial(self):
        lib_dirs = sorted({c.lib_dir for c in self.config.matrix()
                           if c.arch.key != "arm64"})
        self.assertIn("partial",
                      package.full_archive_name(self.config, lib_dirs))
        self.assertEqual(package.missing_lib_dirs(self.config, lib_dirs),
                         ["libarm64-msvc-14.5"])

    def test_a_per_configuration_zip_holds_one_library_directory(self):
        package.package(self.workspace, full=False, checksums=False)
        target = self.workspace.out / \
            "boost_1_942_1-snapshot-bin-msvc-14.3-64.zip"
        with zipfile.ZipFile(target) as archive:
            entries = [name for name in archive.namelist()
                       if not name.endswith("/")]
        self.assertTrue(entries)
        self.assertTrue(all(name.startswith("lib64-msvc-14.3/")
                            for name in entries), entries[:5])
        self.assertIn("lib64-msvc-14.3/DEPENDENCY_VERSIONS.txt", entries)
        # Every variant of this compiler and architecture ends up together.
        self.assertTrue(any("-mt-gd-x64-" in name for name in entries))
        self.assertTrue(any("-mt-sgd-x64-" in name for name in entries))
        self.assertTrue(any(name.endswith(".dll") for name in entries))

    def test_dependency_versions_records_every_toolset(self):
        package.package(self.workspace, per_config=False, full=False,
                        checksums=False)
        text = (self.workspace.out / "DEPENDENCY_VERSIONS.txt").read_text()
        for toolset in ("14.1", "14.2", "14.3", "14.5"):
            self.assertIn("msvc-" + toolset, text)
        deps = self.config.deps
        self.assertIn("zlib: " + deps.zlib, text)
        self.assertIn("bzip2: " + deps.bzip2, text)
        self.assertIn("Python: " + deps.python, text)

    def test_result_matrix_reports_every_configuration(self):
        package.package(self.workspace, per_config=False, full=False,
                        checksums=False)
        text = (self.workspace.out / "result_matrix.txt").read_text()
        for build_config in self.config.matrix():
            self.assertIn("msvc-" + build_config.toolset.name, text)
        self.assertNotIn("?", text)
        self.assertNotIn("FAIL", text)

    def test_result_matrix_reports_failures(self):
        fixture.write(self.root, self.config, ok=False)
        package.package(self.workspace, per_config=False, full=False,
                        checksums=False)
        text = (self.workspace.out / "result_matrix.txt").read_text()
        self.assertIn("FAIL", text)
        self.assertIn("warn", text)

    def test_result_matrix_marks_what_never_ran(self):
        # This is what lets release.yaml refuse a build of part of the matrix
        # even when the archive's name does not give it away: every compiler
        # and architecture is here, so it is still called msvc-all.
        release_only = [c for c in self.config.matrix()
                        if c.variant == "release"]
        root = Path(self.tmp.name) / "release-only"
        fixture.write(root, self.config, release_only)
        workspace = paths.Workspace(root, self.config).ensure_layout()
        package.package(workspace, per_config=False, full=False,
                        checksums=False)
        lib_dirs = sorted({c.lib_dir for c in release_only})
        self.assertEqual(package.full_archive_name(self.config, lib_dirs),
                         self.config.full_archive_name)
        text = (workspace.out / "result_matrix.txt").read_text()
        never_ran = [line for line in text.splitlines() if " ? " in line]
        self.assertEqual(len(never_ran),
                         len(self.config.matrix()) - len(release_only))

    def test_result_matrix_tells_a_retry_from_a_failure(self):
        # b2 failing, and a second pass building what it missed, leaves
        # nothing missing; failing both times is the 'warn' it always was.
        # release.yaml refuses neither: a library that went missing fails
        # the inventory check, and that it does refuse.
        retried, failed = self.config.matrix()[:2]
        for build_config, second in ((retried, 0), (failed, 1)):
            path = self.workspace.meta(build_config) / "build.json"
            record = json.loads(path.read_text())
            record.update(b2_exit_code=1, failed=[B2_DUMP_FAILED],
                          second_pass={"b2_exit_code": second,
                                       "failed": [B2_DUMP_FAILED] * second,
                                       "seconds": 60.0})
            path.write_text(json.dumps(record))
        package.package(self.workspace, per_config=False, full=False,
                        checksums=False)
        text = (self.workspace.out / "result_matrix.txt").read_text()
        marks = {}
        for build_config in self.config.matrix():
            row = ["msvc-" + build_config.toolset.name, build_config.arch.key,
                   build_config.variant, build_config.link,
                   build_config.runtime_link]
            for line in text.splitlines():
                if line.split()[:5] == row:
                    marks[build_config.id] = line.split()[5]
        self.assertEqual(len(marks), len(self.config.matrix()))
        self.assertEqual(marks.pop(retried.id), "retry")
        self.assertEqual(marks.pop(failed.id), "warn")
        self.assertEqual(set(marks.values()), {"X"})
        self.assertIsNone(RELEASE_REFUSES.search(text))

    def test_the_bitlog_has_a_second_pass_after_its_first(self):
        build_config = [c for c in self.config.matrix()
                        if c.arch.key == "64"][0]
        self.workspace.second_pass_log(build_config).write_text(
            b2_text(B2_SECOND_PASS_FAILS))
        package.package(self.workspace, per_config=False, full=False,
                        checksums=False)
        text = (self.workspace.out /
                "boost_1_942_1-snapshot-64bitlog.txt").read_text()
        first = text.index("b2 output for " + build_config.id)
        second = text.index("=== {}, second pass ===".format(build_config.id))
        # Straight after it, before the next configuration's.
        self.assertEqual(text.index("=== ", first), second)
        self.assertIn("error C2065", text[second:])
        self.assertEqual(text.count(", second pass ==="), 1)

    def test_stage_directories_are_found_in_the_ci_layout(self):
        # actions/download-artifact puts each artifact in its own directory.
        ci_root = self.root / "downloaded"
        for stage in (self.root / "stage").iterdir():
            target = ci_root / ("stage-" + stage.name)
            target.mkdir(parents=True)
            for entry in stage.iterdir():
                entry.rename(target / entry.name)
        found = package.find_stage_dirs(ci_root)
        self.assertEqual(len(found), len(self.config.matrix()))
        package.package(self.workspace, stages_root=ci_root, full=False,
                        checksums=False)
        names = {path.name for path in self.workspace.out.iterdir()}
        self.assertIn("boost_1_942_1-snapshot-bin-msvc-14.5-32.zip", names)
        self.assertIn("boost_1_942_1-snapshot-64bitlog.txt", names)

    def test_discarding_stages_frees_the_inputs(self):
        stages = self.workspace.stages
        package.package(self.workspace, full=False, checksums=False,
                        discard_stages=True)
        self.assertFalse(stages.exists())
        self.assertTrue((self.workspace.out /
                         "boost_1_942_1-snapshot-bin-msvc-14.1-32.zip").exists())

    def _drop_library(self, config_id, library):
        test_json = self.workspace.stages / config_id / "meta" / "test.json"
        record = json.loads(test_json.read_text())
        for check in record["checks"]:
            if check["name"] == "inventory":
                check["libraries"] = [name for name in check["libraries"]
                                      if name != library]
        test_json.write_text(json.dumps(record))

    def test_a_library_missing_from_one_variant_is_reported(self):
        self._drop_library("msvc-14.3-64-release-static-shared", "wave")
        problems = package.check_consistency(self.workspace,
                                             self.workspace.stages)
        self.assertTrue(any("wave" in problem for problem in problems))

    def test_a_library_missing_from_one_toolset_is_reported(self):
        # Present everywhere except msvc-14.1, which the per-toolset grouping
        # cannot see but the per-variant grouping can.
        for build_config in self.config.matrix():
            if build_config.toolset.name == "14.1":
                self._drop_library(build_config.id, "locale")
        problems = package.check_consistency(self.workspace,
                                             self.workspace.stages)
        self.assertTrue(any("locale" in problem and "14.1" in problem
                            for problem in problems), problems[:5])

    def test_boost_python_absent_from_static_runtime_is_not_a_problem(self):
        problems = package.check_consistency(self.workspace,
                                             self.workspace.stages)
        self.assertEqual(problems, [])

    def test_coroutine_and_fiber_absent_from_arm64_is_not_a_problem(self):
        # They are declared conditional in build.toml, so the cross-check
        # between configurations must not report them on every release.
        arm = [c for c in self.config.matrix() if c.arch.key == "arm64"][0]
        self.assertEqual(
            package.unexpected_libraries(self.config, arm),
            {"coroutine", "fiber"})
        problems = package.check_consistency(self.workspace,
                                             self.workspace.stages)
        self.assertEqual(problems, [])

    def test_a_library_missing_only_from_arm64_is_still_reported(self):
        # The point of not requiring coroutine and fiber there is to leave
        # the check able to say something when arm64 loses anything else.
        for build_config in self.config.matrix():
            if build_config.arch.key == "arm64":
                self._drop_library(build_config.id, "regex")
        problems = package.check_consistency(self.workspace,
                                             self.workspace.stages)
        self.assertTrue(any("regex" in problem and "arm64" in problem
                            for problem in problems), problems[:5])
        self.assertFalse(any("coroutine" in problem for problem in problems))

    def _cmake_include_dir(self, config_file):
        """The directory CMake would make of a config's _BOOST_INCLUDEDIR."""
        match = re.search(
            r'get_filename_component\(_BOOST_INCLUDEDIR '
            r'"\$\{_BOOST_CMAKEDIR\}/([^"]*)" ABSOLUTE\)',
            config_file.read_text())
        self.assertIsNotNone(match, config_file)
        cmake_dir = config_file.parent.parent
        return (cmake_dir / match.group(1)).resolve()

    def test_merged_cmake_packages_find_the_headers_wherever_unpacked(self):
        # The 1.93.0 binaries shipped every boost_*-config.cmake saying
        # ../../../../src/boost_1_93_0/ -- the way from the stage directory
        # b2 wrote it in to the build machine's source tree -- so
        # find_package(Boost) handed out an include directory that did not
        # exist anywhere the archives were unpacked.  Not on the build
        # machine, though: stage/<id>/libNN-msvc-X.Y/cmake and
        # src/boost_X_Y_Z/libNN-msvc-X.Y/cmake are both four directories
        # below the build root, so there the wrong path lands on the right
        # headers.  Hence moving the tree before asking where it points.
        # The fixture writes the packages the way b2 would from the command
        # boostwin really runs, so that command is what is on trial here.
        lib_dirs = package.merge_into_source(self.workspace,
                                             self.workspace.stages)
        unpacked = self.root / "unpacked" / "by" / "a user" / "boost"
        unpacked.parent.mkdir(parents=True)
        self.workspace.source.rename(unpacked)
        configs = sorted(unpacked.glob("lib*-msvc-*/cmake/*/*-config.cmake"))
        self.assertEqual(len(configs),
                         len(lib_dirs) * len(fixture.CMAKE_PACKAGES))
        for config_file in configs:
            include_dir = self._cmake_include_dir(config_file)
            self.assertEqual(include_dir, unpacked.resolve(), config_file)
            self.assertTrue((include_dir / "boost" / "version.hpp").exists())

    def test_the_zip_ships_cmake_packages_relative_to_the_tree(self):
        package.package(self.workspace, full=False, checksums=False)
        target = self.workspace.out / \
            "boost_1_942_1-snapshot-bin-msvc-14.5-64.zip"
        version = self.config.release.dotted_version
        with zipfile.ZipFile(target) as archive:
            text = archive.read(
                "lib64-msvc-14.5/cmake/boost_headers-{0}/"
                "boost_headers-config.cmake".format(version)).decode()
        # Byte for byte what the 1.91 binaries shipped.
        self.assertIn('get_filename_component(_BOOST_INCLUDEDIR '
                      '"${_BOOST_CMAKEDIR}/../../" ABSOLUTE)', text)
        self.assertNotIn("../../../", text)


# What release.yaml looks for in result_matrix.txt before it refuses a build.
RELEASE_REFUSES = re.compile(r" (FAIL|\?) ")


def without_stage_includedir(command):
    """b2's command as it was for the 1.93.0 binaries, which shipped broken."""
    return [argument for argument in command
            if not argument.startswith("--stage-includedir=")]


class AuditTests(unittest.TestCase):
    """package's checks on the archives it has just written."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = load_fake_release()
        self.root = Path(self.tmp.name)
        self.trial = [c for c in self.config.matrix()
                      if c.toolset.name == "14.3" and c.arch.key == "64"]

    def workspace(self, root=None, configs=None):
        root = root or self.root / "build"
        fixture.write(root, self.config, configs or self.trial)
        return paths.Workspace(root, self.config).ensure_layout()

    def quietly(self, function, *args, **kwargs):
        with contextlib.redirect_stdout(io.StringIO()):
            return function(*args, **kwargs)

    def zip_path(self, workspace):
        return workspace.out / package.zip_name(self.config, "lib64-msvc-14.3")

    def test_every_archive_package_writes_is_checked_and_passes(self):
        workspace = self.workspace(configs=self.config.matrix())
        checked = self.quietly(package.package, workspace)
        names = {result["archive"] for result in checked}
        # Nine zips, and the .7z wherever there is a 7-Zip to make it.
        self.assertEqual(len(names), 10 if workspace.sevenzip else 9)
        if workspace.sevenzip:
            self.assertIn(self.config.full_archive_name, names)
        for result in checked:
            self.assertTrue(result["ok"], result)
            self.assertGreater(result["files"], 0)
        text = (workspace.out / "result_matrix.txt").read_text()
        self.assertIn(self.config.full_archive_name, text)
        self.assertFalse(RELEASE_REFUSES.search(text), text)

    def test_the_1_93_0_cmake_packages_fail_the_check(self):
        # The regression this exists for: packages written from the stage
        # directory pointing at the build machine's source tree, which
        # nothing on the build machine could see.
        real = cli.build_module.b2_command
        with mock.patch.object(fixture.build, "b2_command",
                               lambda *a, **k: without_stage_includedir(
                                   real(*a, **k))):
            workspace = self.workspace()
        checked = self.quietly(package.package, workspace)
        self.assertTrue(checked)
        for result in checked:
            self.assertFalse(result["ok"], result["archive"])
            self.assertTrue(any("_BOOST_INCLUDEDIR" in problem and
                                "outside the archive" in problem
                                for problem in result["problems"]),
                            result["problems"][:3])
        text = (workspace.out / "result_matrix.txt").read_text()
        refused = [line for line in text.splitlines()
                   if RELEASE_REFUSES.search(line)
                   and line.startswith(self.config.release.release_name)]
        self.assertEqual(len(refused), len(checked), text)
        self.assertIn("outside the archive", text)

    def test_the_package_command_fails_when_an_archive_does(self):
        real = cli.build_module.b2_command
        with mock.patch.object(fixture.build, "b2_command",
                               lambda *a, **k: without_stage_includedir(
                                   real(*a, **k))):
            workspace = self.workspace()
        code, _output = run_cli("--build-root", str(workspace.root),
                                "--release-version", "942",
                                "--minor-version", "1", "--type",
                                "master-snapshot", "--windows-build", "1",
                                "package", "--no-fetch")
        self.assertEqual(code, 1)
        # ...having still written everything, to be looked at.
        self.assertTrue(self.zip_path(workspace).exists())
        self.assertTrue((workspace.out / "SHA256SUMS").exists())

    def test_a_file_missing_from_a_zip_is_caught(self):
        workspace = self.workspace()
        self.quietly(package.package, workspace, full=False, checksums=False)
        original = self.zip_path(workspace)
        shortened = workspace.out / "shortened.zip"
        with zipfile.ZipFile(original) as source, \
                zipfile.ZipFile(shortened, "w") as target:
            dropped = None
            for info in source.infolist():
                if dropped is None and info.filename.endswith(".dll"):
                    dropped = info.filename
                    continue
                target.writestr(info, source.read(info))
        result = audit.check_archive(
            shortened, workspace.source / "lib64-msvc-14.3")
        self.assertFalse(result["ok"])
        self.assertIn("{} is missing".format(dropped), result["problems"])

    def test_a_file_that_changed_after_zipping_is_caught(self):
        workspace = self.workspace()
        self.quietly(package.package, workspace, full=False, checksums=False)
        lib_dir = workspace.source / "lib64-msvc-14.3"
        same_size, longer = sorted(lib_dir.glob("*.lib"))[:2]
        same_size.write_text("y" * len(same_size.read_text()))
        longer.write_text(longer.read_text() + "more")
        result = audit.check_archive(self.zip_path(workspace), lib_dir)
        self.assertFalse(result["ok"])
        problems = "\n".join(result["problems"])
        self.assertIn(same_size.name + " does not have the contents", problems)
        self.assertIn(longer.name + " is", problems)
        self.assertIn("bytes in the archive", problems)

    def test_the_7z_is_listed_and_unpacked(self):
        workspace = self.workspace()
        if not workspace.sevenzip:
            self.skipTest("no 7-Zip on this machine")
        checked = self.quietly(package.package, workspace, per_config=False,
                               checksums=False)
        self.assertEqual(len(checked), 1)
        self.assertTrue(checked[0]["ok"], checked[0]["problems"])
        self.assertTrue(checked[0]["archive"].endswith(".7z"))
        # Every file in the tree, headers and all.
        self.assertEqual(checked[0]["files"],
                         len(audit.tree_files(workspace.source)))

    def test_a_windows_7z_listing_is_read(self):
        # 7-Zip on Windows separates directories with backslashes, flags a
        # directory with D among its attributes and gives no CRC for an
        # empty file.
        listing = "\n".join([
            "Listing archive: x.7z", "", "--", "Path = x.7z", "Type = 7z", "",
            "----------",
            "Path = boost_1_93_0\\lib64-msvc-14.3", "Size = 0",
            "Attributes = D", "CRC = ", "",
            "Path = boost_1_93_0\\boost\\empty.hpp", "Size = 0",
            "Attributes = A", "CRC = ", "",
            "Path = boost_1_93_0\\boost\\version.hpp", "Size = 31",
            "Attributes = RA", "CRC = 3610A686", "",
        ])
        self.assertEqual(audit.parse_sevenzip_listing(listing), {
            "boost_1_93_0/boost/empty.hpp": (0, None),
            "boost_1_93_0/boost/version.hpp": (31, 0x3610A686),
        })

    def test_names_outside_ascii_survive_a_windows_7z_listing(self):
        # 7-Zip on Windows writes to a pipe in the OEM code page unless told
        # otherwise, which failed the 1.94.0 snapshot's .7z on Boost.Wave's
        # utf8-test-ßµ™∃ directory.  This lists the way 7-Zip does there.
        workspace = self.workspace()
        tree = workspace.source
        expected = audit.tree_files(tree)
        self.assertIn(tree.name + "/" + fixture.UTF8_SOURCE_FILE, expected)
        archive = self.root / "everything.7z"

        def windows_7zip(command, **kwargs):
            if command[1] == "t":
                return subprocess.CompletedProcess(command, 0, b"")
            lines = ["", "7-Zip (a) 22.01 (x64)", "",
                     "Listing archive: " + str(archive), "", "--",
                     "Path = " + str(archive), "Type = 7z", "", "----------"]
            for name, path in sorted(expected.items()):
                lines += ["Path = " + name.replace("/", "\\"),
                          "Size = {}".format(path.stat().st_size),
                          "Attributes = A",
                          "CRC = {:08X}".format(audit.crc32(path)), ""]
            code_page = "utf-8" if "-sccUTF-8" in command else "cp437"
            return subprocess.CompletedProcess(
                command, 0,
                "\r\n".join(lines).encode(code_page, errors="replace"))

        with mock.patch.object(audit.subprocess, "run",
                               side_effect=windows_7zip):
            result = audit.check_archive(archive, tree, sevenzip="7za.exe")
        self.assertTrue(result["ok"], result["problems"])
        self.assertEqual(result["files"], len(expected))

    def test_a_package_with_an_absolute_directory_is_caught(self):
        names = {"lib64-msvc-14.3/cmake/boost_x-1.93.0/boost_x-config.cmake"}
        text = 'set(_BOOST_INCLUDEDIR "D:/boostwin/src/boost_1_93_0")\n'
        problems = audit.cmake_problems(names, lambda name: text)
        self.assertEqual(len(problems), 1)
        self.assertIn("a path on the build machine", problems[0])

    def test_a_package_set_some_other_way_is_reported_not_skipped(self):
        names = {"lib64-msvc-14.3/cmake/boost_x-1.93.0/boost_x-config.cmake"}
        text = 'set(_BOOST_LIBDIR "${SOMEWHERE}/lib")\n'
        problems = audit.cmake_problems(names, lambda name: text)
        self.assertEqual(len(problems), 1)
        self.assertIn("does not understand", problems[0])

    def test_a_package_naming_a_library_the_archive_lacks_is_caught(self):
        names = {"lib64-msvc-14.3/cmake/boost_x-1.93.0/"
                 "libboost_x-variant-vc143-mt-x64-1_93-static.cmake",
                 "lib64-msvc-14.3/libboost_x-vc143-mt-x64-1_93.lib"}
        text = ('IMPORTED_LOCATION_RELEASE '
                '"${_BOOST_LIBDIR}/libboost_x-vc143-mt-gd-x64-1_93.lib"\n')
        problems = audit.cmake_problems(names, lambda name: text)
        self.assertEqual(len(problems), 1)
        self.assertIn("libboost_x-vc143-mt-gd-x64-1_93.lib", problems[0])

    def test_the_7z_needs_the_headers_where_the_packages_look(self):
        names = {"boost_1_93_0/lib64-msvc-14.3/cmake/boost_x-1.93.0/"
                 "boost_x-config.cmake"}
        text = ('get_filename_component(_BOOST_INCLUDEDIR '
                '"${_BOOST_CMAKEDIR}/../../" ABSOLUTE)\n')
        problems = audit.cmake_problems(names, lambda name: text)
        self.assertEqual(len(problems), 1)
        self.assertIn("boost/version.hpp", problems[0])
        names.add("boost_1_93_0/boost/version.hpp")
        self.assertEqual(audit.cmake_problems(names, lambda name: text), [])

    def test_stage_paths_in_the_packages_are_not_a_conflict(self):
        # Every configuration writes its own stage directory into its copy
        # of each boost_*-config.cmake; that is the expected difference.
        workspace = self.workspace()
        stage_dirs = package.find_stage_dirs(workspace.stages)
        self.assertEqual(audit.merge_conflicts(stage_dirs), {})

    def test_packages_that_disagree_are_a_conflict(self):
        workspace = self.workspace()
        stage_dirs = package.find_stage_dirs(workspace.stages)
        config_file = next((stage_dirs[2] / "cmake").glob(
            "boost_headers-*/boost_headers-config.cmake"))
        config_file.write_text(config_file.read_text().replace(
            "${_BOOST_CMAKEDIR}/../../", "${_BOOST_CMAKEDIR}/../../../"))
        conflicts = audit.merge_conflicts(stage_dirs)
        self.assertEqual(list(conflicts), ["lib64-msvc-14.3"])
        self.assertIn("boost_headers-config.cmake", conflicts["lib64-msvc-14.3"][0])
        # ...and they fail the archive that carries them.
        checked = self.quietly(package.package, workspace, full=False,
                               checksums=False)
        self.assertFalse(checked[0]["ok"])

    def test_a_library_staged_by_two_configurations_is_not_a_conflict(self):
        # Every shared build stages Boost's static-only libraries, which the
        # matching static build stages too; built twice, they differ in
        # timestamps.
        workspace = self.workspace()
        stage_dirs = package.find_stage_dirs(workspace.stages)
        name = "libboost_exception-{}.lib".format(fixture.file_tag(
            self.config, self.trial[3]))
        copies = [d / name for d in stage_dirs if (d / name).exists()]
        self.assertEqual(len(copies), 2, name)
        copies[0].write_bytes(b"built at one time")
        copies[1].write_bytes(b"built at another!")
        self.assertEqual(audit.merge_conflicts(stage_dirs), {})


def source_release(workspace):
    """Put a source release where `fetch` would, as a tar.bz2 like the real one."""
    import tarfile
    release = workspace.config.release
    archive = workspace.downloads / release.source_file
    archive.parent.mkdir(parents=True, exist_ok=True)
    top = fixture.write_source_tree(
        Path(workspace.root) / "source-release" / release.source_archive_output,
        release.version)
    with tarfile.open(archive, "w:bz2") as tar:
        tar.add(top, arcname=top.name)
    return archive


class OutputTests(unittest.TestCase):
    """What boostwin prints has to reach the log."""

    def test_names_outside_cp1252_are_printed(self):
        # Actions hands Python a pipe, and on Windows Python writes to a pipe
        # in the ANSI code page, cp1252, which has no ∃: reporting
        # Boost.Wave's directory once killed the package step.
        name = "boost_1_94_0/" + fixture.UTF8_SOURCE_FILE
        raw = io.BytesIO()
        pipe = io.TextIOWrapper(raw, encoding="cp1252")

        def handler(workspace, args):
            util.log("    {} is missing".format(name))
            return 0

        parser = argparse.ArgumentParser()
        parser.set_defaults(handler=handler)
        with mock.patch.object(cli, "build_parser", return_value=parser), \
                mock.patch.object(cli, "make_workspace", return_value=None), \
                mock.patch.object(sys, "stdout", pipe), \
                mock.patch.object(sys, "stderr", pipe):
            self.assertEqual(cli.main([]), 0)
            pipe.flush()
        self.assertIn(name.encode("utf-8"), raw.getvalue())

    def test_annotations_are_escaped_and_only_printed_under_actions(self):
        # A newline would end the command, and in a property, so would a
        # colon or a comma.
        printed = io.StringIO()
        with mock.patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}), \
                contextlib.redirect_stdout(printed):
            self.assertTrue(util.github_annotation(
                "warning", "100% of it: done\nnot", title="b2: x, y"))
        self.assertEqual(printed.getvalue(), "::warning title=b2%3A x%2C y"
                                             "::100%25 of it: done%0Anot\n")
        printed = io.StringIO()
        with mock.patch.dict(os.environ, {"GITHUB_ACTIONS": ""}), \
                contextlib.redirect_stdout(printed):
            self.assertFalse(util.github_annotation("warning", "x"))
        self.assertEqual(printed.getvalue(), "")


class VerifyTests(unittest.TestCase):
    """`boostwin verify`: the archives, unpacked the way a user unpacks them."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = load_fake_release()
        self.trial = [c for c in self.config.matrix()
                      if c.toolset.name == "14.3" and c.arch.key == "64"]
        root = Path(self.tmp.name) / "build"
        fixture.write(root, self.config, self.trial)
        self.workspace = paths.Workspace(root, self.config).ensure_layout()
        with contextlib.redirect_stdout(io.StringIO()):
            package.package(self.workspace, full=False, checksums=False)
        source_release(self.workspace)

    def unpack(self):
        with contextlib.redirect_stdout(io.StringIO()):
            return verify.unpack(self.workspace, self.trial[0],
                                 self.workspace.out)

    def test_one_job_per_zip_on_the_runner_with_its_compiler(self):
        config = load()
        jobs = verify.jobs(config.matrix())
        self.assertEqual(len(jobs), 9)
        by_name = {job["name"]: job for job in jobs}
        self.assertEqual(by_name["msvc-14.5-arm64"]["runner"],
                         "windows-11-vs2026-arm")
        self.assertEqual(by_name["msvc-14.1-32"]["runner"], "windows-2022")
        for job in jobs:
            ids = job["ids"].split(",")
            self.assertEqual(len(ids), 6, job)
            self.assertTrue(all(i.startswith(job["name"] + "-") for i in ids))

    def test_a_partial_build_verifies_only_what_was_built(self):
        config = load()
        jobs = verify.jobs([c for c in config.matrix()
                            if c.variant == "release" and c.arch.key == "64"])
        self.assertEqual(len(jobs), 4)
        for job in jobs:
            self.assertEqual(len(job["ids"].split(",")), 3)

    def test_the_matrix_tells_ci_which_verify_jobs_to_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "github_output"
            with mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(output)}):
                code, _text = run_cli("matrix", "--github", "--toolset", "14.5")
            values = dict(line.split("=", 1)
                          for line in output.read_text().splitlines())
        self.assertEqual(code, 0)
        jobs = json.loads(values["verify"])
        self.assertEqual(sorted(job["name"] for job in jobs),
                         ["msvc-14.5-32", "msvc-14.5-64", "msvc-14.5-arm64"])

    def test_ids_may_be_given_as_one_comma_separated_list(self):
        code, output = run_cli(
            "matrix", "--id",
            "msvc-14.3-64-debug-shared-shared,msvc-14.3-64-release-shared-shared")
        self.assertEqual(code, 0)
        self.assertIn("2 configurations", output)

    def test_the_zip_is_unpacked_into_the_source_release(self):
        archive, boost_root, lib_dir = self.unpack()
        self.assertEqual(archive.name, "boost_1_942_1-snapshot-bin-msvc-14.3-64.zip")
        self.assertTrue((boost_root / "boost" / "version.hpp").is_file())
        self.assertEqual(lib_dir.parent, boost_root)
        self.assertIn(" ", str(boost_root))
        # Nowhere near the build: four directories up from the packages is
        # where the 1.93.0 path happened to land on the build machine.
        self.assertNotIn(self.workspace.source, boost_root.parents)

    def test_the_unpacked_packages_find_the_unpacked_headers(self):
        _archive, boost_root, lib_dir = self.unpack()
        configs = sorted(lib_dir.glob("cmake/*/*-config.cmake"))
        self.assertTrue(configs)
        for config_file in configs:
            match = re.search(r'_BOOST_INCLUDEDIR "\$\{_BOOST_CMAKEDIR\}/'
                              r'([^"]*)" ABSOLUTE', config_file.read_text())
            include = (config_file.parent.parent / match.group(1)).resolve()
            self.assertEqual(include, boost_root.resolve(), config_file)

    def test_every_check_runs_against_the_unpacked_release(self):
        archive, boost_root, lib_dir = self.unpack()
        build_config = [c for c in self.trial
                        if c.link == "shared"][0]
        calls = {}

        def recorder(name, result):
            def record(*args, **kwargs):
                calls[name] = (args, kwargs)
                return result
            return record

        passed = {"ok": True, "detail": ""}
        with mock.patch.object(verify.msvc, "prepare",
                               return_value=mock.Mock()), \
                mock.patch.object(verify.smoke, "check_compile_and_run",
                                  recorder("compile", (
                                      dict(passed, name="compile"),
                                      dict(passed, name="run")))), \
                mock.patch.object(verify.smoke, "check_python_extension",
                                  recorder("python",
                                           dict(passed, name="python"))), \
                mock.patch.object(verify.cmake_smoke, "check_program",
                                  recorder("cmake", (
                                      dict(passed, name="cmake"),
                                      dict(passed, name="cmake-run")))), \
                mock.patch.object(verify.cmake_smoke, "check_python",
                                  recorder("cmake-python",
                                           dict(passed, name="cmake-python"))), \
                contextlib.redirect_stdout(io.StringIO()):
            summary = verify.verify_configuration(
                self.workspace, build_config, archive, boost_root, lib_dir)
        self.assertTrue(summary["ok"])
        self.assertEqual([c["name"] for c in summary["checks"]],
                         list(verify.COLUMNS))
        for name in ("compile", "python"):
            kwargs = calls[name][1]
            self.assertEqual(kwargs["include_dir"], boost_root)
            self.assertEqual(kwargs["lib_dir"], lib_dir)
        self.assertEqual(calls["cmake"][0][3], lib_dir)
        written = verify.results_dir(self.workspace, build_config) / \
            build_config.id / "verify.json"
        self.assertEqual(json.loads(written.read_text())["archive"],
                         archive.name)
        self.assertIn("X", verify.verify_matrix([summary]))

    def test_charconv_is_this_configurations_own_in_a_release(self):
        # A stage directory holds one configuration; an unpacked release
        # holds all six, and only one of the charconv files is the right one.
        _archive, _boost_root, lib_dir = self.unpack()
        for build_config in self.trial:
            found, problems = smoke.extra_link_libraries(
                lib_dir, ["charconv"], build_config)
            self.assertEqual(problems, [])
            expected = fixture.library_files(self.config, build_config,
                                             "charconv")[0]
            self.assertEqual(found[0].name, expected, build_config.id)

    def test_the_vs_projects_can_be_pointed_at_a_release(self):
        _archive, boost_root, lib_dir = self.unpack()
        build_config = self.trial[1]
        path = vsproj.write_props(self.workspace, build_config,
                                  include_dir=boost_root, lib_dir=lib_dir)
        self.addCleanup(path.unlink, missing_ok=True)
        text = path.read_text(encoding="utf-8")
        self.assertIn(str(boost_root).replace("/", "\\"), text)
        self.assertIn(str(lib_dir).replace("/", "\\"), text)
        self.assertIn(fixture.library_files(self.config, build_config,
                                            "charconv")[0], text)


class CMakeSmokeTests(unittest.TestCase):
    """smoke/cmake/: the smoke programs built through Boost's CMake packages."""

    def test_there_is_a_cmake_project_beside_each_vs_project(self):
        config = load()
        for name in (cmake_smoke.PROGRAM, cmake_smoke.PYTHON):
            self.assertTrue(
                (cmake_smoke.project_dir(config, name) / "CMakeLists.txt")
                .is_file(), name)

    def test_each_configuration_asks_for_exactly_its_own_variant(self):
        config = load()
        for build_config in config.matrix():
            arguments = cmake_smoke.configure_arguments(
                build_config, "src", "build",
                Path("C:/b/lib64-msvc-14.3/cmake/Boost-1.93.0"))
            options = dict(argument[2:].split("=", 1) for argument in arguments
                           if argument.startswith("-D"))
            debug = build_config.variant == "debug"
            self.assertEqual(options["CMAKE_BUILD_TYPE"],
                             "Debug" if debug else "Release")
            self.assertEqual(options["Boost_USE_STATIC_LIBS"],
                             "ON" if build_config.link == "static" else "OFF")
            self.assertEqual(options["Boost_USE_STATIC_RUNTIME"],
                             "ON" if build_config.runtime_link == "static"
                             else "OFF")
            self.assertEqual(options["Boost_USE_DEBUG_LIBS"],
                             "ON" if debug else "OFF")
            self.assertEqual(options["Boost_USE_RELEASE_LIBS"],
                             "OFF" if debug else "ON")
            self.assertEqual(options["Boost_DIR"],
                             "C:/b/lib64-msvc-14.3/cmake/Boost-1.93.0")
            self.assertEqual(options["BOOST_SMOKE_VERSION"], "1.93.0")

    def test_python_is_the_interpreter_boost_python_was_built_for(self):
        arguments = cmake_smoke.python_arguments(Path("D:/deps/Python314-64"))
        self.assertIn("-DPython3_EXECUTABLE=D:/deps/Python314-64/python.exe",
                      arguments)
        self.assertIn("-DPython3_FIND_REGISTRY=NEVER", arguments)

    def test_another_configurations_files_are_noticed(self):
        config = load()
        build_config = [c for c in config.matrix()
                        if c.id == "msvc-14.3-64-release-static-static"][0]
        output = "\n".join([
            "--   [x] libboost_atomic-vc143-mt-s-x64-1_93.lib",
            "--   [ ] libboost_atomic-vc143-mt-x64-1_93.lib",
            "--   [x] libboost_thread-vc143-mt-x64-1_93.lib",
        ])
        picked = cmake_smoke.selected_libraries(output)
        self.assertEqual(picked, ["libboost_atomic-vc143-mt-s-x64-1_93.lib",
                                  "libboost_thread-vc143-mt-x64-1_93.lib"])
        self.assertEqual(cmake_smoke.foreign_libraries(build_config, picked),
                         ["libboost_thread-vc143-mt-x64-1_93.lib"])

    def run_program_check(self, returncodes, output=b""):
        config = load()
        build_config = [c for c in config.matrix()
                        if c.id == "msvc-14.3-64-release-shared-shared"][0]
        with tempfile.TemporaryDirectory() as tmp:
            lib_dir = Path(tmp) / "lib64-msvc-14.3"
            (lib_dir / "cmake" / "Boost-1.93.0").mkdir(parents=True)
            (lib_dir / "cmake" / "Boost-1.93.0" / "BoostConfig.cmake").touch()
            toolchain = mock.Mock(env={}, cl=Path("cl.exe"),
                                  info={"vs_path": tmp})
            completed = [mock.Mock(returncode=code, stdout=output)
                         for code in returncodes]
            with mock.patch.object(cmake_smoke, "find_cmake",
                                   return_value=Path("cmake")), \
                    mock.patch.object(cmake_smoke.subprocess, "run",
                                      side_effect=completed) as run, \
                    contextlib.redirect_stdout(io.StringIO()):
                results = cmake_smoke.check_program(
                    config, build_config, toolchain, lib_dir,
                    Path(tmp) / "work", Path(tmp) / "logs")
                commands = [call.args[0] for call in run.call_args_list]
                log_text = (Path(tmp) / "logs" / "cmake.log").read_text()
        return results, commands, log_text

    def test_a_passing_program_is_configured_built_and_run(self):
        output = b"--   [x] boost_json-vc143-mt-x64-1_93.lib\n"
        (built, ran), commands, log_text = self.run_program_check(
            [0, 0, 0, 0], output)
        self.assertTrue(built["ok"], built)
        self.assertEqual(built["libraries"],
                         ["boost_json-vc143-mt-x64-1_93.lib"])
        self.assertTrue(ran["ok"])
        self.assertEqual([command[1] for command in commands],
                         ["--version", "-S", "--build", "--output-on-failure"])
        self.assertIn("NMake Makefiles", commands[1])
        self.assertIn("-DCMAKE_CXX_COMPILER=cl.exe", commands[1])
        # One log holds every step, configure command line included.
        self.assertIn("-DBoost_USE_STATIC_LIBS=OFF", log_text)
        self.assertIn("--output-on-failure", log_text)

    def test_a_failed_find_package_is_reported_as_such(self):
        (built, ran), _commands, _log = self.run_program_check([0, 1])
        self.assertFalse(built["ok"])
        self.assertIn("find_package(Boost) failed", built["detail"])
        self.assertIsNone(ran)

    def test_a_program_that_fails_is_a_run_failure(self):
        (built, ran), _commands, _log = self.run_program_check([0, 0, 0, 8])
        self.assertTrue(built["ok"])
        self.assertFalse(ran["ok"])


if __name__ == "__main__":
    unittest.main()
