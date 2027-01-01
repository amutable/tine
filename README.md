<!--
SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
SPDX-License-Identifier: MPL-2.0
-->

# tine

tine composes operating-system images out of packages and pinned third-party repositories with
[Buck2](https://buck2.build/). Every build action runs in an unprivileged sandbox without network access.
Each image layer describes a complete filesystem snapshot. tine's primary output targets are [unified kernel
images](https://uapi-group.org/specifications/specs/unified_kernel_image/) and dm-verity protected GPT
disks in various formats, and also additional artifacts like
[SBOM](https://en.wikipedia.org/wiki/Software_supply_chain).

## Requirements

The host needs only:

 * Linux ≥ 6.16 with unprivileged user namespaces. On Ubuntu you need to allow them with a
 [sysctl](https://www.freedesktop.org/software/systemd/man/latest/sysctl.d.html):
   `kernel.apparmor_restrict_unprivileged_userns=0`.
 * A host root that supports `pivot_root()`; some kernels cannot pivot an initramfs root
 * glibc ≥ 2.17, which the pinned Python that starts every sandbox links against. The pinned Python looks
   for the glibc loader at the standard path, such as `/lib64/ld-linux-x86-64.so.2`. NixOS keeps its loader
   elsewhere and has a stub at the standard path. When no loader runs from the standard path, `tine` binds
   the loader of the host's `python3` over it in its own mount namespace. The bind needs a file at the
   standard path, which NixOS's `environment.stub-ld.enable` option creates.
 * `python3` ≥ 3.14 on `PATH`, or ≥ 3.12 together with `zstd`
 * `git`
 * `/bin/sh`, which runs the fetch of a Rust project's git dependencies
 * `/dev/kvm` to run VMs for testing; without it, you can still build everything
 * Read access to `/proc/sys/kernel/overflowuid` for directory exports

tine uses the host's `python` and `git` to bootstrap itself and to read the project's git state, such as the
version an image derives from it. A build also runs the host's `git` to fetch git checkouts, and the host's
`git` and `/bin/sh` to fetch the git dependencies of Rust projects. It unpacks the pinned Python with the
host's `python3`. Every other tool a build runs is pinned. The first [`tine`](bin/tine) invocation that runs
Buck fetches and verifies the pinned Buck2 binary into `${XDG_CACHE_HOME:-~/.cache}/tine/buck2` (one
directory per pin, safe to delete), and `tine github` fetches the pinned `gh` the same way. Everything else
is fetched and cached by Buck itself.

### HOME directory

Buck2 refuses to start without `$HOME` (some CI environments don't set it), as it runs its daemon from
there. In that case, the `bin/tine` command sets `$HOME` to a gitignored `.buck/` in the project root
before running anything: the Buck2 download from above then lands there, too.

Kill the daemon if you change the home directory between runs.

## Quick start

The commands below spell the entry point `tine`; it is [`bin/tine`](bin/tine) in a checkout, so run it
from there, or put it on `PATH`.

Build a minimal tar image with a few packages and custom files:

```sh
tine buck build //examples/image:demo.fedora
```

Build a bootable GPT disk with a unified kernel image and dm-verity protected `/usr`:

```sh
tine buck build //examples/image:boot-demo.fedora
```

Boot it in an ephemeral VM:

```sh
tine buck run //examples/image:boot-demo-vm.fedora
```

Images are declared in ordinary `BUCK` files ([examples/image/BUCK](examples/image/BUCK) has the complete
demos):

```Starlark
load("@tine//image:defs.bzl", "image")

image.archive(
    name = "demo",
    packages = ["bash", "coreutils"],
    ops = [
        image.ops.copy("marker.txt", "/etc/tine/marker"),
        image.ops.run(["/usr/bin/bash", "-c", "echo built-by-tine >> /etc/tine/marker"], chroot = True),
    ],
    format = "tar",
)
```

## Using tine from your project

### Initialization

Check out this repository inside the project, as a pinned git clone, worktree, or submodule. Register
that directory as the `tine` cell with `init`, then build:

```sh
git submodule add https://github.com/amutable/tine tine
tine/bin/tine init          # write tine.toml, .buckconfig, and .gitignore
tine/bin/tine buck build //packages/...
```

`init` records the cell in `tine.toml` and generates the project's `.buckconfig` from the checkout's
defaults. Each ordinary `tine buck` command regenerates that file from the selected checkout, including
a mounted override. Put persistent project settings in `[buckconfig.*]` tables in `tine.toml`; direct
edits to the generated `.buckconfig` are overwritten.

### Naming build files other than `BUCK`

By default, Buck reads build files named `BUCK`. If another Buck setup adds its own `BUCK` files to the
project, for example in a downstream copy, give the project's build files another name in `tine.toml` and
rename them:

```toml
[buckconfig.buildfile]
name = "TINE"
```

Buck then reads only `TINE` files in the project and treats `BUCK` files as ordinary source files. The
setting applies to the project's cell only, so the build files of the tine cell keep their name. Buck has
no setting for the name of `PACKAGE` files, so they keep their name too.

### Pinning tine without a submodule

`init --bootstrap` pins the commit of the tine checkout it runs from in the project's `tine.lock.json`,
and writes a `bin/tine` that the project commits. Run it in the project directory, from a checkout of tine
outside the project. Its commit must be on the default branch of its origin, because other clones of the
project fetch the commit from there. An SSH origin is pinned as its https URL:

```sh
~/src/tine/bin/tine init --bootstrap   # also write tine.lock.json and bin/tine
bin/tine buck build //packages/...
```

The first run of `bin/tine` clones the pinned commit into `tine/`. `init --bootstrap` lists `/tine/` in the
`.gitignore` that it writes, and asks you to add it to a `.gitignore` that exists. `tine update tine` moves
the pin to the newest commit of the branch it follows, and so does `tine update`. Each of them also rewrites
`bin/tine`, `.buckconfig` and the [copy of tine's update workflow](#pull-requests-for-pin-updates) with the
newly pinned tine, and `--commit` commits the changed files with the pin.

Every run of `bin/tine` moves the checkout to the pinned commit, as long as the checkout is still at the
commit that `bin/tine` checked out last. A checkout on a branch, with commits of your own or with
uncommitted changes stays as it is, and each run of `bin/tine` warns that it is not at the pinned commit.
Move it to the commit that the warning names, and `bin/tine` moves it to later pins again:

```sh
git -C tine fetch
git -C tine checkout --detach 3f2a9c81d0e4
```

In a project that already has a `.buckconfig`, `init --bootstrap` writes only `bin/tine`, `.buckconfig` and
the pin. Run it there to update `bin/tine` without moving the pin:

```sh
bin/tine init --bootstrap
```

To keep tine's files out of the project root, pass `--subdir`. `init --bootstrap --subdir` writes
`tine/tine.toml`, `tine/tine.lock.json` and `tine/bin/tine`, and `tine/bin/tine` clones the pin into
`tine/tine/`. Run `tine/bin/tine` wherever this section says `bin/tine`.

To switch a project that pins tine with a submodule at `tine/`, run `init --bootstrap` from the
submodule, which pins the submodule's commit. Then remove the submodule, and the next run of `bin/tine`
clones the pin into `tine/`:

```sh
tine/bin/tine init --bootstrap
git rm tine
echo /tine/ >> .gitignore
```

### Configuration

Keep `tine.toml` and the generated `.buckconfig` committed in the consuming project. The latter is a
bootstrap file: tine needs it to locate the project before it can refresh the defaults. Ignoring it
would leave a fresh clone unable to run `tine buck` without recreating that file first.

Use `tine.local.toml` or `.buckconfig.local` for machine-local overrides, and keep both untracked. tine
updates only its generated block in `.buckconfig.local`, preserving text outside that block.

To keep the project root clean, move `tine.toml` to a `tine/` directory in the project root. tine then reads
`tine.local.toml` from `tine/` as well, and `tine update` updates `tine/tine.lock.json`. Paths in `tine.toml`
stay relative to the project root. tine fails if the project has a `tine.toml` in its root and another one in
`tine/`. Put the tine checkout in a subdirectory such as `tine/tine` in this layout. When `tine/` is the tine
checkout itself, tine ignores the `tine.toml` in it.

Image versions can be derived from the project's Git history; see
[images.md](docs/user/images.md#image-versioning).

### Pull requests for pin updates

`tine github configure` writes a GitHub workflow that updates the project's pins and catalog every Sunday
and opens pull requests with the result. The workflow needs a project that pins tine with
[`init --bootstrap`](#pinning-tine-without-a-submodule), because it runs the project's `bin/tine` to clone
the pinned tine on a fresh runner. It also waits for the pull request's CI to start, so the project
needs a workflow that runs on `pull_request`.

Name the project's GitHub repository in `tine.toml` first:

```toml
[github]
repository = "systemd/systemd"
```

The workflow runs its job only in that repository. In a fork of the project, the job would fail, because a
fork has no `DEPLOY_KEY` secret.

Run the command once. It also sets up the deploy key that the workflow pushes with. The command runs the
`gh` that tine pins and the host's `ssh-keygen`. Without a `gh` login, it runs `gh auth login` first, which
sets `gh` to use SSH for git. The login needs admin rights on the repository in `tine.toml`:

```sh
bin/tine github configure
```

The command copies tine's own `.github/workflows/update.yml` into the project. The copy starts with an
`@generated` line. When `tine update` moves the tine pin, it rewrites the copy if it still starts with that
line. It doesn't write the copy again after you delete it. To change the copy, delete its `@generated` line
first. tine then leaves the file alone, and you update it by hand. `tine github configure` also leaves alone
an existing `update.yml` without that line, so delete a copy that you made by hand before you run it.

The workflow moves every pin each week, and also when you start it by hand. It opens one pull request for
each group in `[update.groups]` of `tine.toml`, and one for the pins that no group lists:

```toml
[update.groups]
toolchain = ["buck2", "ruff", "ty"]
fedora = ["fedora.rawhide"]
```

A group lists pins of `tine.lock.json` or of the catalog's `pins.json`. `tools` in a group means every pin of
`tine.lock.json`, and `catalog` every pin of the catalog's `pins.json`. A pin can be in one group only. A
group name contains lowercase letters and digits, separated by single `-` or `_`, and can't be `other`,
`tools`, `catalog` or the name of a pin in `tine.lock.json`. Without `[update.groups]`, the workflow opens a
single pull request with every pin. Each group has its own label, `bot-update-<group>`, and the label of the
remaining pins is `bot-update-other`. A group whose update fails opens an issue with its label, and the
workflow skips only that group until you close the issue. `tine update toolchain` moves the pins of one group
on your machine, and `tine update other` moves the remaining pins.

When you remove or rename a group, close the open pull request and failure issue of the old group. When you
move a pin to another group, or from the remaining pins into a new group, close the open pull request that
moves the pin. Otherwise two pull requests move the pin, and the one that you merge second conflicts. The
workflow force-pushes the branch `update-<group>` of each group, so don't give a branch of your own a name
that starts with `update-`.

`tine update` locks the catalog after it moves catalog pins.

`tine github configure` fails if the `repository` key is missing, or if the repository has another name on
GitHub, for example after a rename. When `tine update` moves the tine pin, it also fails without the key if
the copy still starts with the `@generated` line, and it keeps the previous pin. Add the key and run
`tine update` again.

If you rename the repository, change the key, then rewrite the copy and commit the changes:

```sh
bin/tine github update-workflows
```

The copy skips its job in a repository with any other name, so the job that would rewrite the copy doesn't
run either. tine's own update workflow runs only in `amutable/tine`.

If `tine.lock.json` pins a private git repository by its `repository` URL, the workflow needs a token for
it. Create a token with read access to the contents of that one repository, and store it as a secret of the
project's `self` environment. `tine github configure` limits that environment to the default branch, so a
workflow on another branch can't read the token.

```sh
gh secret set FIRMWARE_TOKEN --env self
```

Then map the repository's URL to the name of the secret in `tine.toml`. The runners only see committed
files, so tine refuses `[github.credentials]` in `tine.local.toml`:

```toml
[github.credentials]
"https://github.com/acme/firmware" = "FIRMWARE_TOKEN"
```

Write each URL as `tine.lock.json` pins it: `https://`, the host and the repository's path, without a
trailing `/`. tine refuses a URL with a user name, a query or `%` escapes, and a path with other characters
than letters, digits and `.-_~`. Before its first `bin/tine` command, the copy tells git to use the token
for every URL that starts with the repository's URL. If the job can't read the secret, that step fails and
names the secret. Run `tine github configure` again after you change the table. `tine update` writes the step
again from the table whenever it moves the tine pin.

A release pin of a private repository still fails, because `tine update` reads GitHub releases with the token
of the workflow itself.

A second run keeps the deploy key if the repository still has the key and the `DEPLOY_KEY` secret of the
`self` environment, and adds a new key otherwise. To replace the key, pass `--rotate-deploy-key`:

```sh
bin/tine github configure --rotate-deploy-key
```

While a pull request or a failure issue that the update workflow opened for a group is still open, the next
runs skip that group. A workflow of your own that runs `bin/tine github pull-request` does nothing while a
pull request or a failure issue with its label is open.

A workflow that you write yourself can open pull requests the same way. Copy the `environment`,
`permissions`, the checkout step and the `GH_TOKEN` of the copied update workflow into it, and run the change
with `bin/tine github pull-request`. `bin/tine github pull-request --help` lists the options.

### Entry point

The entry point is [`bin/tine`](bin/tine). For Buck commands and completion, an existing `tine` on `PATH`
automatically hands over to the configured tine cell's `bin/tine`, even without a mount. There is no need
to change `PATH` when selecting another checkout. Move to a newer tine with `git submodule update`, with
`tine update tine` in a project that `init --bootstrap` set up, or with the equivalent change in your
own `git clone`.

Buck reads the checkout in place, so a branch or an uncommitted edit is active immediately.

`tine` has several top-level verbs; see `tine --help`:

```sh
tine buck <arguments>    # run the pinned Buck2, passing <arguments> verbatim
tine box                 # run the project's root box target
tine mount <verb>        # manage external directories mounted over project paths
tine cache-status        # report on the shim serving the shared build cache
tine init [<path>]       # write the configuration a project needs, for the checkout this command is in
tine init --bootstrap    # the same, for a clone of the pinned commit that bin/tine creates
tine lock [<package>]    # write the catalog snapshots and box locks that the pins produce
tine update [<name>...]  # move the pins to the newest upstream releases and snapshots
tine github <verb>       # set up and run the GitHub workflow that opens pull requests for pin updates
tine completion <shell>  # print the completion script for bash, fish or zsh
```

Use `tine buck` instead of running Buck2 directly so that builds use your selected checkouts.

## Shell completion

Install shell completion from inside a project:

```sh
tine completion fish > ~/.config/fish/completions/tine.fish
tine completion bash > ~/.local/share/bash-completion/completions/tine
tine completion zsh > ~/.local/share/zsh/site-functions/_tine   # any directory on $fpath
```

Target completion neither downloads Buck2 nor refreshes shared configuration. Run an ordinary
`tine buck` command first to fetch the binary if target completion has no results.

### Fast local development

To test a development checkout of tine in a consuming project, mount it over the one the project
registered:

```sh
tine mount add tine ~/Projects/tine    # use this checkout as tine/
tine mount list                        # list targets and their active sources
tine mount remove tine                 # use the project's checkout again
```

Mounts work the same for other parts of an image that come from a git repository, such as Go or Rust
projects; see [fetching project sources](docs/user/git.md). `tine mount list` shows the active local
source, or `default` when a target is not overridden. `add` creates a missing directory for a declared
checkout slot. Builds use the selected checkout, including uncommitted edits; selecting a different tine
checkout also selects its command, rules, and pinned Buck2.

Mount changes take effect on the next `tine buck`. Switching mounts can interrupt builds already using a
different checkout. Mounting requires unprivileged user namespaces, which some distributions disable.

A consuming OS monorepo ("OS.git" in these docs) additionally holds package sources under
`packages/<distro>/<branch>/<package>`, imported and updated from upstream dist-gits (Fedora, or CentOS
Stream) by the [importer](docs/user/importer.md). Those build as ordinary Buck targets and feed images,
so an image build rebuilds exactly the affected packages.

## Pinned dependencies

[`tine.lock.json`](tine.lock.json) declares the supported Buck2 and every other tool tine uses
internally. `tine update` moves those pins. tine depends on fixes in its Buck2 fork, so running
another Buck2 is unsupported.

## Developing tine

```sh
tine buck run tine//tools:check         # lint, type-check, unit tests
tine buck run tine//tools:fmt           # auto-format and auto-fix
tine lock --check                       # assert the committed catalog lock matches
tine buck build tine//... catalog//...  # build everything: the catalog, examples, tooling
tools/ci.sh                             # the whole CI pipeline: checks, builds, image tests
```

The full command list is in [AGENTS.md](AGENTS.md).

## Documentation

User guides:

- [Building images](docs/user/images.md): host requirements, declaring images and layers, output formats,
  the VM runner
- [Publishing images to AWS EC2](docs/user/aws.md): importing a disk as an AMI, and booting a test
  instance
- [Publishing quarry releases](docs/user/quarry.md): a release folder with the
  [TUF](https://theupdateframework.io/) targets.
  [quarry](https://github.com/amutable/quarry) updates machines from that.
- [Building Rust projects](docs/user/cargo.md): building a checked-out Rust project offline, with its
  crate graph in the executables and image SBOM
- [Building Go projects](docs/user/go.md): the same for a checked-out Go project, whose module list go
  itself embeds in the executables
- [Fetching project sources](docs/user/git.md): pinning an external project, or use a local checkout
  for development
- [Building RPM packages](docs/user/rpm.md): building a package from a spec, a dist-git repository or a
  source rpm, its build dependencies
- [Maintaining packages](docs/user/importer.md): importing and updating packages from upstream
  distributions, local modifications, branch curation
- [Development boxes](docs/user/box.md): pinned interactive development environments
- [Pinning downloads](docs/user/http.md): downloading a file or tool release pinned in `tine.lock.json`
- [Signing with external keys](docs/user/signing-pkcs11.md): Secure Boot, PCR policy and verity signing
  over PKCS#11, with the keys outside the build
- [Shared build cache](docs/user/remote-cache.md): configuring it, the keys, the bucket, and reading the
  shim's counters

Design:

- [Architecture](docs/design/architecture.md): component model, decision record, current limitations,
  roadmap
- [Package import machinery](docs/design/packages.md): branch layout, metadata, consistency checks,
  rebuild strategy
- [Self-hosting approaches](docs/design/self-host-approaches.md): future design for the BuildRequires
  cycle
- [Shared build cache design](docs/design/remote-cache.md): threat model, bucket layout, signatures and
  keys

## License

tine is distributed under the [Mozilla Public License 2.0](./COPYING) (SPDX `MPL-2.0`).
