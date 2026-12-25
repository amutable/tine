<!--
SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
SPDX-License-Identifier: MPL-2.0
-->

# Pinning downloads

`http.file()` downloads a file for each CPU architecture that tine builds for, such as a disk image that
a project builds on. `http.tool()` does the same for a prebuilt program (possibly shipped as an archive),
and makes it runnable. The project's `tine.pins.json` pins every download by sha256 and size, and Buck
checks the download against both. `tine update` updates the pins to the newest upstream release.

## Declaring a download

Add an entry for the download to `tine.pins.json` at the root of the project, or to `tine/tine.pins.json`
when `tine.toml` is in `tine/`. A `BUCK` file loads `tine/tine.pins.json` as `//tine:tine.pins.json`. The
`ruff` entry in tine's own [`tine.pins.json`](../../tine.pins.json) pins a GitHub release.

Then load the entry in a `BUCK` file and declare the download. A file is the target's output, named
`name`:

```starlark
load("//:tine.pins.json", pins = "value")
load("@tine//http:defs.bzl", "http")

http.file(
    name = "os.raw.zst",
    spec = pins["os-disk"],
)
```

A program is a tool:

```starlark
http.tool(
    name = "ruff",
    path = "ruff",
    spec = pins["ruff"],
)
```

`buck run :ruff -- check` runs ruff, and a rule takes `:ruff` as a dependency like any other executable.

## The pin

- `repository` and `release` name a GitHub release, and each `artifact` is a file attached to it.
- `url` replaces `repository` for a download that is not published on GitHub. Each artifact is downloaded
  from `<url>/<artifact>`, and `release` is the version.
- `releases` names the index that `tine update` reads for a pin with a `url`. Its `url` is a page that lists
  the releases, and every match of its `pattern`, a Python regular expression, is a release. `tine update`
  compares the numbers in each match and takes the highest. A prerelease such as `go1.28rc1` ranks by its
  numbers too, so write a pattern that matches only releases. A pin without `releases` stays on its release.
  See [Building with your own Go toolchain](go.md#building-with-your-own-go-toolchain) for an example.
- `signing_keys` lists OpenPGP public key files, relative to `tine.pins.json`. This is for a pin whose `url`
  has `SHA256SUMS` and `SHA256SUMS.gpg` sidecar file. `tine update` then verifies that the signatures match
  one of the given public keys, and takes the artifact digest from `SHA256SUMS` instead of downloading the
  artifact itself. A newer release without these two files, such as a nightly whose build failed, is skipped
  for the next older one, down to the pinned release.
- `platforms` has one entry per architecture, named `arm64` and `x86_64`. Buck downloads the entry of the
  architecture that the target is configured for. A rule attribute declared with `attrs.exec_dep()`, such
  as the `toolchain` of `go.package()`, configures the tool for the machine that runs the build.
- `sha256` and `size` are those of the downloaded file.
- `strip_prefix` is a directory in the archive whose contents become the root of the unpacked tree.

## The arguments

- `spec` is the pin, as loaded from `tine.pins.json`.
- `executable = True` makes the file of `http.file()` executable.

The arguments of `http.tool()` beyond `spec`:

- Without `path` or `directory`, the download is the program itself.
- `path` names the program inside an archive. The program is the target's output. The archive is a tar
  archive, uncompressed or compressed with gzip, bzip2, xz or zstd.
- `directory = True` makes the whole unpacked archive the target's output, for a tool that needs the files
  beside its program. `path` then names the program that `buck run` runs. Without `path`, the target has
  nothing to run.
- `compressed = True` decompresses a download that is a single zstd-compressed program.
- `bootstrap = True` marks the pin of the Python that runs tine's drivers. The host's `python3` unpacks its
  archive, because that Python cannot run before its own archive is unpacked.
- `args` come before the arguments given to `buck run`.

## Updating the pins

Run `tine update` with the pins to update. It updates the `tine.pins.json` of the project that it runs in:

```sh
tine update ruff
```

`tine update` writes the newest release, artifacts, digests and sizes back into the file. `tine update tools`
updates every pin in the file, and `--commit` commits the result. Without a name, `tine update` also moves
the pins of the project's catalog, see [images.md](images.md#commands). `--commit` fails when a tracked file
has uncommitted changes, because it commits the files that it rewrites as they are in the working tree.

A project can keep other files in step with its pins, such as a CI configuration that names a pinned
commit. Name a program that updates them in `[update]` of `tine.toml`, with a path relative to the project
root:

```toml
[update]
hook = "tools/update-hook"
```

When `tine update` moves a pin in `tine.pins.json`, it runs the program in the project root after it writes
`tine.pins.json`. The program reads a JSON object from stdin. Its `moved` key maps the name of each moved pin
to its previous and new release, or commit for a git pin. A pin that only got new digests has the same
release in both:

```json
{"moved": {"ruff": {"previous": "0.15.1", "new": "0.15.2"}}}
```

The program prints a JSON object to stdout. Its `files` key lists the files that the program changed, with
paths relative to the project root:

```json
{"files": [".packit.yml"]}
```

`--commit` commits the files with the pins. A program that changed no file prints `{}`. When the program
fails or prints anything other than such an object, `tine update` restores the previous pins in
`tine.pins.json` and fails. The update workflow on GitHub only sees committed files, so tine refuses
`[update]` in `tine.local.toml`.

`tine update <group>` moves the pins of a group of `[update.groups]`, see [Pull requests for pin
updates](../../README.md#pull-requests-for-pin-updates). `--except` leaves a pin or a group alone, such as in
`tine update tools --except ruff`.

`tine update` also fills in a new pin. Write the entry with `repository` or `url`, `release` and each
platform's `artifact`, leave out `sha256` and `size`, and run `tine update` for that tool. An artifact name
that contains the release version, such as `syft_1.54.1_linux_amd64.tar.gz` in release `v1.54.1`, is matched
to the same file in the newest release.

`tine update` replaces the old release with the new one in each `strip_prefix`, and for a pin with a `url`
also in each artifact name. A release with a leading `v`, such as `v1.2.3`, also replaces `1.2.3` in a name
that doesn't contain `v1.2.3`. When the release of a pin with a `url` changes, `tine update` downloads every
artifact again (unless it has `signing_keys`) to compute its digest and size, and fails if a download ends
early.
