Working on the build itself
===========================

[README.md](README.md) is about running a build. This is about how it is put
together: how a compiler is found, how the matrix reaches CI, what the smoke
tests actually check, and the handful of places where Windows or Boost forced
a decision that is not obvious from the code.

The driver is the `boostwin` package. It has no third party dependencies, and
everything except `build` and `test` runs anywhere — which is why the matrix,
the packaging and all of the tests can be exercised on Linux.

```
python -m unittest discover -s tests -t .
```

The tests cover everything that does not need a compiler: the matrix, the
release naming, toolset selection against a fake Visual Studio tree, the
inventory and autolink checks, and packaging against a fake build root. CI
runs them before it starts any Windows runner, so a broken `build.toml` costs
seconds rather than a matrix of jobs.


The build root layout
---------------------

```
downloads/            the source and dependency archives, downloaded once
deps/                 unpacked Python, zlib, bzip2 and 7-Zip
src/boost_1_93_0/     the Boost source, with b2 built in it
work/<short id>/      bin.v2, user-config.jam, the MSVC setup script
stage/<config id>/    libNN-msvc-X.Y plus meta/ (logs, toolchain, test results)
out/                  the release archives
verify/msvc-X.Y-NN/   one zip unpacked into the source release, and the results
```

Only the work tree uses the short id, and it spells the variant the way b2
does -- `msvc-14.5-arm64-lib-sgd` rather than
`msvc-14.5-arm64-debug-static-static`:

*   `lib` or `dll` for `link`. b2 gives a static library the prefix `lib`
    and an import library no prefix at all, and a directory cannot be named
    "no prefix".
*   then b2's ABI tag: `s` for a static runtime, `g` for a debug runtime and
    `d` for a debug build -- so `sgd`. (b2 also has `y` for python-debugging
    and `p`/`n` for STLport; neither is in this matrix.) A release build
    against a shared runtime has no ABI tag at all, in b2's naming and here.

b2's `mt` is the one part left out. Every configuration is multithreaded --
single-threaded Boost is a relic -- so it distinguishes nothing in a
directory name. The staged files still carry it, because that part is b2's
to decide, not ours, and `boostwin.inventory` expects it there.

So `work/msvc-14.5-arm64-lib-sgd/` reads like the
`libboost_*-vc145-mt-sgd-a64-1_93.lib` files in the stage directory beside
it, and both spellings come from one definition on `BuildConfig`, so they
cannot drift apart. The toolset and the architecture stay verbatim: they
are what `--toolset` and `--arch` take, and what tells you which compiler a
directory belongs to. Anything the short id leaves out has to stay constant
across the matrix, and loading a `build.toml` where it does not is refused
rather than left to build two configurations on top of each other.

The reason for shortening it at all is that everything b2 creates lives
under there, and those paths run close to Windows' limit (see
[below](#why-the-intermediate-paths-are-hashed)); nothing reads the
directory back by name. The staged output keeps the full id, because the CI
artifact names and `package` do match on it.


### Where the CMake packages look for the headers

b2 stages a `cmake` directory beside the libraries, and writes into every
`boost_*-config.cmake` in it the way from there to the headers, as a
relative path. The headers are wherever `--stage-includedir` says, and
without it b2 takes the root of the Boost source tree. From
`stage/<config id>/libNN-msvc-X.Y`, outside the tree, that comes out as
`../../../../src/boost_1_93_0/`, a path that only exists on the build
machine.

In a release the library directory sits next to `boost/`, so `boostwin
build` passes `--stage-includedir=stage/<config id>`, the directory the
library directory is in. b2 then writes `"${_BOOST_CMAKEDIR}/../../"`, just
as it did when the libraries were staged inside the tree. That is all the
option does in a stage build: b2 copies no headers there.

The 1.93.0 binaries shipped without this, and nothing on the build machine
noticed: the stage directory and the merged tree are both four directories
below the build root, so there the wrong path happened to reach the right
headers. Anywhere the archives were unpacked, `find_package(Boost)` handed
out an include directory that did not exist.


How a toolset is selected
-------------------------

A GitHub runner image ships one Visual Studio, but each one carries several
MSVC toolsets side by side and the installer can add more. So a toolset entry
names a Visual Studio *version range*, the toolset to select inside it, and
the MSVC versions that are acceptable:

```toml
[[toolset]]
name = "14.1"
runner = "windows-2022"
vs_version_range = "[17.0,18.0)"     # Visual Studio 2022
vcvars_ver = "14.16"                 # the v141 toolset inside it
msvc_versions = ["14.1"]             # what the result has to be
archs = ["32", "64"]
install_components = ["Microsoft.VisualStudio.Component.VC.v141.x86.x64"]
```

`boostwin toolchain` finds that Visual Studio with `vswhere`, adds any missing
`install_components`, resolves the exact `VC/Tools/MSVC/<version>` directory,
then writes a small batch file that calls `vcvarsall.bat <arch>
-vcvars_ver=<that exact version>`. `user-config.jam` points b2 at both that
script and the matching `cl.exe`, so nothing is left to auto-detection and the
produced libraries carry the right `vc141` tag.

`msvc_versions` is the safety net. If the resolved toolset is not from one of
those families the build stops and says so, rather than quietly producing (for
example) v145 binaries named `vc143`. Which runner label carries which Visual
Studio is not stable -- GitHub moved `windows-latest` and `windows-2025` onto
the Visual Studio 2026 image in June 2026, leaving `windows-2022` as the only
label with Visual Studio 2022 -- so the current mapping is:

| toolset | architectures | runner | Visual Studio | MSVC |
| --- | --- | --- | --- | --- |
| msvc-14.1 | 32, 64 | `windows-2022` | 2022 | v141, installed on demand |
| msvc-14.2 | 32, 64 | `windows-2022` | 2022 | v142, side by side |
| msvc-14.3 | 32, 64 | `windows-2022` | 2022 | v143, the default |
| msvc-14.5 | 32, 64 | `windows-2025` | 2026 | v145, the default |
| msvc-14.5 | arm64 | `windows-11-vs2026-arm` | 2026 | v145, the default |

`python -m boostwin toolchain --list` prints every Visual Studio on a machine
and which toolset each one satisfies, which is the quickest way to check a
runner image against this table. The build jobs run it too, so it is in the
log before anything can fail.

When `windows-2022` is eventually retired, msvc-14.3 moves to a Visual Studio
2026 image by setting `vcvars_ver = "14.44"` -- that toolset ships with VS 2026
as a side-by-side component, and `msvc_versions` will confirm it.


Architectures
-------------

`32` and `64` are built by every toolset. `arm64` is built by **msvc-14.5
only**: v141, v142 and v143 are there for people still targeting the x86 and
x64 desktops, and the Arm64 runner images carry Visual Studio 2022 or 2026,
not the older products.

arm64 is built **natively**, on an Arm64 runner, rather than cross compiled
from the x64 one. Cross compiling would produce the libraries perfectly well,
but nothing could then be run: the smoke program and the Boost.Python
extension are built *and executed* as part of every configuration's test, and
that is most of what the test is worth. So the one architecture that needs a
different machine names it, and the rest of the toolset is unchanged:

```toml
[[toolset]]
name = "14.5"
runner = "windows-2025"
archs = ["32", "64", "arm64"]
arch_runners = { arm64 = "windows-11-vs2026-arm" }
```

`windows-11-vs2026-arm` rather than `windows-11-arm` for the same reason
msvc-14.3 still says `windows-2022`: the plain label carries Visual Studio
2022 until GitHub moves it, and the explicit one is right either way. If
`arch_runners` names an architecture the toolset does not build, the config
is rejected rather than quietly ignored.

Everything downstream follows from the architecture key, so arm64 needs no
special handling: `--arch arm64` selects it, b2 gets
`architecture=arm address-model=64`, the libraries stage into
`libarm64-msvc-14.5` with Boost's own `-a64-` tag, and they ship as
`...-bin-msvc-14.5-arm64.zip` beside the other per compiler zips and inside
the same full `.7z`.

The only piece that is not derived is the Visual Studio smoke project: a
`.vcxproj` has to declare `Configuration|Platform` pairs literally, so
[smoke/vs/msvc-14.5/](smoke/vs/msvc-14.5/) carries the six `ARM64`
configurations alongside `Win32` and `x64`. A test checks that every
configuration in the matrix has one, so an architecture added to
`build.toml` and not to the projects fails before CI starts.


### Boost.Context on arm64, and what it costs

Two things about the arm64 binaries come from Boost itself rather than from
anything here, and both are worth knowing before you use them.

**Boost.Context is the winfib build.** Boost.Context's own Jamfile forces
`<context-impl>winfib` on Windows ARM64 -- its fcontext assembly is not used
there -- and that composes to `-DBOOST_USE_WINFIB`. Nothing
auto-detects it: `boost/context/fiber.hpp` selects `fiber_fcontext.hpp`
unless a consumer defines the same macro. So **code using Boost.Context from
the arm64 binaries has to be compiled with `BOOST_USE_WINFIB` defined**, or
it will fail to link on `make_fcontext`. The smoke project defines it for its
`ARM64` configurations rather than hiding the requirement in `smoke.cpp`,
which makes the smoke test prove the rule holds.

**Boost.Coroutine and Boost.Fiber are not in the arm64 zip.** Boost.Context
forces winfib only on itself; both of those libraries are then built without
`BOOST_USE_WINFIB` and compile against the fcontext interface, which the
winfib `boost_context` does not provide. Coroutine could not work either way
-- it uses `context::detail::fcontext_t` directly.

Letting them fail to build is not enough. A shared build does fail, at link
time, but a static build has no link step to fail: b2 archives the objects
and stages them, and they would ship in the arm64 zip without anything
noticing. So arm64 is built without them. An architecture's `without` goes
to b2 as `--without-<library>`, on top of `[build].without`:

```toml
[arch.arm64]
without = ["coroutine", "fiber"]
```

They are also declared as conditional libraries instead of required ones, so
an arm64 configuration is not failed for their absence:

```toml
[[smoke.conditional_libs]]
libs = ["coroutine", "fiber"]
arch = ["32", "64"]
```

That is narrow on purpose. `package`'s cross-check between configurations
still reports anything *else* that goes missing from arm64 but built
everywhere else, so this does not turn into a blanket exemption.


### Why the intermediate paths are hashed

b2 names every intermediate directory after the whole property set --
`msvc-14.5/release/address-model-64/architecture-arm/link-static/runtime-link-static/threadapi-win32/threading-multi/`
-- 116 characters before the file name starts. `architecture` is only in
there when it is not the default, so an arm64 build's paths run about 32
characters longer than the same x64 one, and an arm64 build with a static
runtime went past Windows' 260 character `MAX_PATH`.

That failure is a quiet one: `lib.exe` cannot open its own response file,
reports `LNK1104`, and b2 carries on with the rest of the build. So
`boost_serialization`, `boost_wserialization`, `boost_type_erasure` and
`boost_python314` were simply absent from the staged output, and the first
sign of it was the inventory check.

`boostwin build` therefore passes b2 `--hash`, which replaces that whole
path with an MD5 of it, and the work directory is named with the
configuration's short id rather than its full one. Together those take the
longest path in the matrix from 266 characters to 184 -- 76 to spare, and
every configuration comes down, not just the two that were over. The cost
is that `bin.v2` directory names are no longer readable, which only matters
with `[build].keep_intermediate` on; where the libraries are staged is
named explicitly with `--stage-libdir` and does not change.


When b2 fails
-------------

b2 does not stop at a target it cannot build. It builds everything that
does not need it, skips what does, and exits 1 at the end, so a failure
leaves a stage directory with something missing rather than an empty one --
the `LNK1104` [above](#why-the-intermediate-paths-are-hashed) is what that
looks like. `boostwin build` does not fail on that exit code (`--strict`
makes it), because whether what is missing matters is for the smoke tests
to say: **inventory** fails the configuration when a required library is
not there. The one failure it stops on is nothing staged at all.

What it does instead is run b2 a second time, with the same command, before
anything is cleaned up. b2 only builds what is out of date, so the second
pass tries exactly what failed and what was skipped for lack of it. When the
failure was a one-off, that builds it, and nothing is missing. When it was
not, the same errors come out again with nothing else around them, in
`meta/build-second-pass.log`. It is what the hand-run builds always did --
build, then run the same b2 again into the log that got published -- except
that it only happens when there is something to try again.

Either way it is reported, and nothing fails because of it:

*   **an annotation** on the run's page names the configuration and lists
    what failed: a warning when it failed twice, a notice when the second
    pass built it;
*   **the job summary** gives both exit codes and, when the second pass
    failed, its output from where b2 starts building;
*   **`result_matrix.txt`** marks the build column `warn` when it failed
    twice and `retry` when the second pass built it. `release.yaml` refuses
    neither: a library that went missing fails **inventory**, and that it
    does refuse;
*   **the `-<arch>bitlog.txt`** in the release has the second pass straight
    after that configuration's first.

A failure that only costs a library `[smoke].required_libs` does not name --
one Boost added since the list was last brought up to date, say -- turns
nothing red. The annotation is where that shows, and the
[cross-check](#the-smoke-tests) between configurations if others built it.


The smoke tests
---------------

Run per configuration, against the libraries that configuration just staged:

1.  **inventory** — every staged file is named for this exact configuration
    (`vc143`, `mt`, `sgd`, `x64` and so on), and no required library is
    missing. The required list is `[smoke].required_libs` in `build.toml`,
    plus any `[[smoke.conditional_libs]]` entry that applies -- those are
    filtered by `variant`, `link`, `runtime_link` and `arch`, which is how
    Boost.Python is expected only against a shared runtime and
    Boost.Coroutine and Boost.Fiber only off arm64.
2.  **compile** — the checked-in Visual Studio project for this toolset
    (`smoke/vs/msvc-<toolset>/BoostSmoke.vcxproj`, built with `msbuild`; see
    below) builds [smoke/smoke.cpp](smoke/smoke.cpp), which uses about
    fifteen Boost libraries and names none of them: everything is pulled in
    by Boost's auto-linking. It is compiled with `BOOST_LIB_DIAGNOSTIC`, and
    every Boost name the compiler asks for must be a file that was actually
    staged. That is the check that library naming and the build variant
    agree. Libraries from the Windows SDK are reported but not required --
    Boost.Atomic auto-links `synchronization.lib` for `WaitOnAddress`.

    `[smoke].extra_link_libs` names the few libraries Boost fails to
    auto-link. Boost.JSON's compiled code calls `boost::charconv::to_chars`
    but only includes charconv's *detail* config, which carries no autolink
    block; a shared build hides that inside the DLL, a static one does not
    link at all. They are resolved from the staged directory by stem, so the
    file name still comes from what the build actually produced.

    A `LNK1104` naming one of ours is reported as "the build did not stage
    ..." rather than as a bare msbuild exit code: a library that failed to
    build fails both this check and **inventory**, and only one of them is
    the cause.
3.  **run** — the program runs and its checks pass, which exercises threads,
    filesystem, serialization and a zlib and bzip2 round trip through
    Boost.Iostreams (so the bundled zlib and bzip2 really did get built in).
    This happens inside the same `msbuild` invocation as **compile**:
    `BoostSmoke.vcxproj` runs the program itself as a post-build step, so
    boostwin never launches it directly. A non-zero exit there is msbuild
    error `MSB3073`, which is how `boostwin.smoke` tells "it failed to
    build" apart from "it built, but running it failed" without spawning a
    process of its own.
4.  **python** — `BoostSmokePython.vcxproj` builds a Boost.Python extension
    module, and its own post-build step imports it with the matching
    interpreter and exercises it -- again inside one `msbuild` invocation,
    the same way. Only for shared / shared. Debug works too, even though the
    dependency Python packages carry no debug binaries: Boost.Python's
    `wrap_python.hpp` hides `_DEBUG` from `Python.h`, so a debug module
    links the release import library. [smoke/python_ext_test.py](smoke/python_ext_test.py)
    hands the staged directory to `os.add_dll_directory` itself, because
    Python 3.8 and later do not use `PATH` to resolve an extension module's
    DLLs -- which is what a user of these binaries has to do too.

`package` also cross-checks the configurations against each other: all six
variants of a compiler and architecture should contain the same libraries,
and so should the same variant across compilers. A library that
`[[smoke.conditional_libs]]` says does not apply to a configuration is not
counted against it, which is what keeps Boost.Python's absence from the
static-runtime builds, and Coroutine's and Fiber's from arm64, out of the
warnings -- while anything nobody declared still shows up.


### Checking the archives

Everything above runs on a configuration's stage directory, before anything
is packaged. `package` then merges six stage directories per compiler and
architecture into the Boost source tree and archives the result, and
[boostwin/audit.py](boostwin/audit.py) checks what came out, without a
compiler, before `result_matrix.txt` is written:

*   every file in each zip and in the `.7z` is the file it was made from --
    name, size and CRC -- with nothing missing and nothing extra. The `.7z`,
    which nothing else ever unpacks, has to pass `7z t` as well.
*   the CMake package files that every configuration stages its own copy of
    have to agree, apart from the stage directory b2 writes into each one:
    the archives hold whichever copy was merged last. Libraries staged by
    two configurations are not compared. Their name is their variant, and
    Boost's static-only libraries are staged by both the shared and the
    static build of one, two copies that differ only in timestamps.
*   every CMake package in every archive is resolved against the archive's
    own layout. `_BOOST_INCLUDEDIR` has to be the directory the library
    directory is in: the top of a zip, which goes into the top of the source
    release, or `boost_1_93_0/` in the `.7z`, which has to hold
    `boost/version.hpp`. `_BOOST_LIBDIR` and `_BOOST_DLLDIR` have to be the
    library directory, and every library a package names has to be in the
    archive. This is what would have caught
    [the 1.93.0 packages](#where-the-cmake-packages-look-for-the-headers),
    and it catches the next path b2 writes that only exists on the build
    machine.

Each archive gets a row at the bottom of `result_matrix.txt`, with any
problems listed under it. `package` writes everything either way, then exits
non-zero if an archive failed; in CI that fails the run, and `release.yaml`
will not publish it.


### Smoke testing the archives

`boostwin verify` runs the smoke tests against the archives themselves, the
way someone who downloads them would use them. For each compiler and
architecture it unpacks the Boost source release the build started from into
`<build root>/verify/msvc-<toolset>-<arch>/unpacked by a user/` -- a path with
a space in it, and nowhere near the build -- unpacks that compiler's zip into
its top directory as [README.md](README.md) says to, and then, for each
configuration in the zip:

*   **compile**, **run** and **python** — the Visual Studio projects below,
    with their `.props` pointing at the unpacked release instead of the stage
    directory;
*   **cmake** and **cmake-run** —
    [smoke/cmake/BoostSmoke](smoke/cmake/BoostSmoke/CMakeLists.txt) builds
    the same `smoke.cpp` through `find_package(Boost CONFIG)`, told nothing
    but `Boost_DIR`. The headers, the libraries, the DLLs and the
    dependencies between libraries (charconv for json, zlib and bzip2 for
    iostreams) all come from the packages, and a shared build's DLLs are
    copied from wherever the packages say they are. Then the program runs
    under `ctest`;
*   **cmake-python** —
    [smoke/cmake/BoostSmokePython](smoke/cmake/BoostSmokePython/CMakeLists.txt)
    builds the Boost.Python module the same way, through the `python314`
    component, and imports it. Shared / shared only, like **python**.

The CMake projects need a release's layout, with the library directory next
to `boost/`, and a stage directory is not one, so `test` does not run them.
They use the NMake Makefiles generator inside the configuration's own MSVC
environment, so the compiler is exactly the one that built the libraries,
chosen the same way. They ask the packages for exactly the configuration's
variant: `Boost_USE_STATIC_LIBS`, `Boost_USE_STATIC_RUNTIME`,
`Boost_USE_DEBUG_LIBS` and `Boost_USE_RELEASE_LIBS` are all set, and every
library the packages pick (`Boost_VERBOSE` lists them) has to carry the
configuration's tags. CMake is the copy Visual Studio ships, or failing that
the one on `PATH`. The top of each `CMakeLists.txt` says how to build it by
hand.

The results go to `verify/msvc-<toolset>-<arch>/results/`: a `verify.json`
and the logs for each configuration, and `verify_matrix.txt` for all of them.


### The Visual Studio projects

[smoke/vs/](smoke/vs/) has a real `.sln` for every toolset in `build.toml` --
`msvc-14.1/BoostSmoke.sln`, `msvc-14.2/...`, and so on -- each with a
`BoostSmoke.vcxproj` (builds and runs [smoke/smoke.cpp](smoke/smoke.cpp)) and
a `BoostSmokePython.vcxproj` (builds and imports
[smoke/python_ext.cpp](smoke/python_ext.cpp)). `boostwin test` (and
`boostwin verify`) drives them
with `msbuild` for the **compile**/**run**/**python** checks above and reads
the result out of msbuild's own output -- there is no separate `cl.exe` path,
and boostwin never runs the built `.exe`/`.pyd` itself; the project's own
post-build step does. They can also be opened directly in their own Visual
Studio, or in a newer one -- Visual Studio 2026 can open all four, offering
to retarget the platform toolset for whichever ones it does not have
installed.

Each project has `Debug`/`Release` crossed with the three link/runtime-link
combinations Boost supports (plain, `-Static`, `-StaticRuntime`), times the
platforms its toolset builds: twelve configurations for msvc-14.1 to
msvc-14.3 (`Win32`/`x64`), eighteen for msvc-14.5, which adds `ARM64`.
None of that is enough on its own,
though: the projects do not know where a build staged its libraries. That
comes from a `.props` file under each project's `generated/` folder, named
after the `Configuration|Platform` it belongs to (e.g.
`generated/Release-x64.props`), which `boostwin.vsproj.write_props` writes on
every `boostwin test` or `verify` run for whichever configuration it just
tested. Opening
a project before that has happened once will build (and its post-build step
will fail to run) with no Boost include or library path; build (or `test`)
that configuration from the command line first, or hand-write a
`generated/<Configuration>-<Platform>.props` with
`BoostIncludeDir`/`BoostLibDir` (and, for the Python project,
`PythonIncludeDir`/`PythonLibDir`/`PythonExe`) set yourself.


GitHub Actions
--------------

[.github/workflows/build.yaml](.github/workflows/build.yaml) has five jobs:

*   **matrix** — runs the tests, then `boostwin matrix --github` to produce
    the job list. It runs on Linux and takes seconds, which is the point:
    a mistake in `build.toml` stops here rather than on a matrix of Windows
    runners.
*   **downloads** — fetches the source and dependencies once and uploads them
    as an artifact, so the Boost servers see one download per run rather than
    one per configuration.
*   **build** — one job per configuration, on the runner image that
    configuration names: `runs-on` comes straight out of the matrix, which is
    how the arm64 jobs land on the Arm64 runner while the rest of msvc-14.5
    stays on the x64 one. Uploads `stage-<config id>`.
*   **package** — downloads every stage artifact, assembles the release and
    [checks the archives](#checking-the-archives).
*   **verify** — one job per compiler and architecture, on the runner image
    that built it: downloads the release the package job uploaded and
    [smoke tests its zip](#smoke-testing-the-archives) with
    `boostwin verify`. Uploads `verify-msvc-<toolset>-<arch>` with the
    results and logs.

Nothing about the matrix is written twice: the workflow reads the same
`build.toml` that a local build does, through the same code, so CI and a
hand-run build cannot drift apart.

[.github/workflows/release.yaml](.github/workflows/release.yaml) is separate,
and only ever runs by hand. It publishes what a finished run of `build.yaml`
packaged, so it needs nothing from the repository and has no checkout: a job
with write access never runs code from the commit it is publishing. It works
out the tag from the name of the artifact, because the GitHub API does not give
back the inputs a run was started with.


### Trying a change to the workflow

`workflow_dispatch` only appears in the Actions tab once the workflow file is
on the default branch, so a change to this workflow cannot be tested with
**Run workflow** until it has been merged. Pushes and pull requests have no
such restriction: both run the version of the workflow in the branch itself.

So, while working on a branch:

*   Add the branch to `on: push: branches:`. Every push then runs the
    workflow, including the packaging job.
*   A push to anything other than `master`, and every pull request, builds
    only the `TRIAL_*` slice set in the workflow's `env:` block -- three
    configurations by default, which finish in about the time one does.
    Widen or narrow that slice as you work through what you want to prove.
*   A pull request runs the same slice but skips packaging, which makes it
    the cheap option when you only want to know that the build still works.

Remove the branch from `branches:` when the work merges.

`release.yaml` has no push trigger, on purpose, so a change to it can only be
tried once it is on the default branch. Its `draft` input is the safe way to do
that: a draft creates no tag and is only visible to people with write access,
and it can be deleted afterwards.

Jobs do not fail the run when b2 reports errors — Boost does not always build
cleanly everywhere, and the result matrix is part of the release. The smoke
tests are what decide whether a configuration is good.
