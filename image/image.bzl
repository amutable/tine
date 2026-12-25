# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""Logical filesystem images stored as complete snapshots and immutable blobs."""

load("//:specs.bzl", "specs")
load("//box:defs.bzl", "box")
load("//distribution:defs.bzl", "distribution")
load("//package:install.bzl", "resolve_packages")
load("//package:manager.bzl", "PackageManagerInfo")
load("//package:system.bzl", "PackageSystemInfo")
load("//platform:architecture.bzl", "architecture")
load(":sign.bzl", "SigningAccess", "SigningKeyInfo", "external_signing_execution", "key_source_arguments", "merge_signing_access")

ImageToolsInfo = provider(
    doc = "The pinned drivers every image rule and terminal output runs.",
    fields = {
        "archive": provider_field(Dependency),
        "convert": provider_field(Dependency),
        "ddi": provider_field(Dependency),
        "layer": provider_field(Dependency),
        "manifest": provider_field(Dependency),
        "preload": provider_field(Dependency),
        "python": provider_field(Dependency),
        "sbom": provider_field(Dependency),
        "syft": provider_field(Dependency),
        "uki": provider_field(Dependency),
    },
)

_TOOLS = [
    "archive",
    "convert",
    "ddi",
    "layer",
    "manifest",
    "preload",
    "python",
    "sbom",
    "syft",
    "uki",
]

def _image_tools_impl(ctx: AnalysisContext) -> list[Provider]:
    return [
        DefaultInfo(),
        ImageToolsInfo(**{name: getattr(ctx.attrs, name) for name in _TOOLS}),
    ]

image_tools = rule(
    impl = _image_tools_impl,
    attrs = {name: attrs.dep(providers = [RunInfo]) for name in _TOOLS},
)

# Every rule resolves its drivers through one bundle instead of a private attribute each.
IMAGE_TOOLS_ATTR = {
    "_tools": attrs.exec_dep(providers = [ImageToolsInfo], default = "tine//image:tools"),
}

NAME_PATTERN = "^[a-zA-Z0-9._-]+$"

# "+" would collide with sd-boot's boot-counting suffixes and "~" is systemd's pre-release
# separator, so filename components accept the latter but never the former.
FILENAME_PATTERN = "^[a-zA-Z0-9._~-]+$"

# Versions additionally accept "^", systemd's post-release separator.
VERSION_PATTERN = "^[a-zA-Z0-9._~^-]+$"

# What a GPT partition label holds, which is what a rendered label has to stay inside.
GPT_LABEL_LIMIT = 36

# The version a caller asks to have rendered from build configuration instead of declaring outright,
# on its own or before the base to render it around. A version accepts no ":", so neither spelling
# can collide with one a caller means literally. `version.bzl` resolves them.
AUTO = "auto"
AUTO_PREFIX = "auto:"

def check_name(what: str, value: str, pattern: str = NAME_PATTERN) -> str:
    """Reject a name that cannot survive the path, label, or filename it ends up in."""
    if not regex_match(pattern, value):
        fail("invalid {}: {!r}".format(what, value))
    return value

def check_version(what: str, value: str) -> str:
    """Reject a version that is not one, an unresolved `auto` above all.

    A rule sees a version once its declaration macro has resolved it, so a sentinel arriving here
    came from a rule that resolves nothing, or through a `select()`, which cannot be read where the
    resolving happens. Left alone it would pass as a literal and name partitions and files `auto`.
    """
    if value == AUTO or value.startswith(AUTO_PREFIX):
        fail(
            "{}: version {!r} reached the build unresolved. Declare it on a rule that renders it ".format(what, value)
            + "(archive, sysext, confext, extension, portable, initrd_image, disk) and not through a "
            + 'select(), or name the version outright; see "Image versioning" in images.md.',
        )
    return check_name(what, value, VERSION_PATTERN)

def _path(identifier: str | None, name: str) -> str:
    return identifier + "/" + name if identifier != None else name

def declare_out(ctx: AnalysisContext, identifier: str | None, name: str, dir: bool = False) -> Artifact:
    """Declare an output, scoped to `identifier` when one composition declares several."""
    return ctx.actions.declare_output(_path(identifier, name), dir = dir)

def spec_path(identifier: str | None, driver: str) -> str:
    """Name a driver's spec, scoped like the outputs of the same composition step."""
    return _path(identifier, driver + ".spec.json")

ImageSbomInfo = provider(
    doc = "SPDX and CycloneDX SBOMs generated from one logical image.",
    fields = {
        "cyclonedx": provider_field(Artifact),
        "spdx": provider_field(Artifact),
    },
)

ImageInfo = provider(
    doc = "A logical filesystem image represented by snapshot stores and lazy metadata.",
    fields = {
        "box": provider_field(Dependency),
        # Accumulated install specs; they seed the local-packages closure of every derived layer
        # so lower-layer packages keep their local backing in later solves.
        "install_specs": provider_field(list[str], default = []),
        "layers": provider_field(list[Artifact]),
        # Every path the assembled tree holds, as a UAPI.16 file manifest.
        "manifest": provider_field(Artifact),
        "package_manager": provider_field(Dependency | None, default = None),
        # Absent only when the image installs no packages and so has no package system.
        "pkgdb": provider_field(Artifact | None, default = None),
        "sbom": provider_field(ImageSbomInfo),
    },
)

def _image_command(
    ctx: AnalysisContext,
    *,
    box_dep: Dependency,
    layers: list[Artifact],
    exe: Dependency,
    driver: str,
    identifier: str | None,
    spec: dict[str, typing.Any],
    signing_access: SigningAccess | None = None,
) -> cmd_args:
    return cmd_args(
        box.run(
            box = box_dep[box.Info],
            exe = exe,
            ro_binds = signing_access.ro_binds if signing_access else {},
            setenv = signing_access.setenv if signing_access else {},
        ),
        specs.args(
            ctx.actions,
            spec_path(identifier, driver),
            {"lower": layers} | spec,
        ),
    )

def terminal_image_command(
    ctx: AnalysisContext,
    *,
    image: ImageInfo,
    exe: Dependency,
    driver: str,
    spec: dict[str, typing.Any],
    identifier: str | None = None,
    signing_access: SigningAccess | None = None,
) -> cmd_args:
    """Run a terminal driver against one finalized logical-image stack.

    The stack joins the driver's own fields in one spec. `signing_access`
    grants the driver what an externally held signing key needs from the host.
    """
    return _image_command(
        ctx,
        signing_access = signing_access,
        driver = driver,
        box_dep = image.box,
        exe = exe,
        identifier = identifier,
        layers = image.layers,
        spec = spec,
    )

def pkgdb_paths(image: ImageInfo) -> list[str]:
    """Where the image's package system keeps its database.

    Empty for an image with no package manager, which installed no packages and so has no
    database to strip.
    """
    if image.package_manager == None:
        return []
    return image.package_manager[PackageManagerInfo].package_system[PackageSystemInfo].database_paths

def image_metadata_subtargets(image: ImageInfo) -> dict[str, list[Provider]]:
    """Expose the canonical metadata carried by a logical image."""
    sub_targets = {
        "manifest": [DefaultInfo(default_output = image.manifest)],
        "sbom": [
            DefaultInfo(
                default_outputs = [image.sbom.spdx, image.sbom.cyclonedx],
                sub_targets = {
                    "cyclonedx": [DefaultInfo(default_output = image.sbom.cyclonedx)],
                    "spdx": [DefaultInfo(default_output = image.sbom.spdx)],
                },
            ),
            image.sbom,
        ],
    }
    if image.pkgdb != None:
        sub_targets["pkgdb"] = [DefaultInfo(default_output = image.pkgdb)]
    return sub_targets

def image_providers(
    *,
    image: ImageInfo,
    default_outputs: list[Artifact] = [],
    other_outputs: list[Artifact] = [],
    sub_targets: dict[str, list[Provider]] = {},
    extra: list[Provider] = [],
) -> list[Provider]:
    """Publish a terminal result together with its logical image and lazy metadata views.

    A caller's own entry for a view wins, which is how a rule that knows the name its artifacts are
    published under lets the views publish themselves under it too.
    """
    merged = image_metadata_subtargets(image)
    merged.update(sub_targets)
    return [
        DefaultInfo(
            default_outputs = default_outputs,
            other_outputs = other_outputs,
            sub_targets = merged,
        ),
        image,
        image.sbom,
    ] + extra

# Only an `image.layer()` target provides ImageLayerInfo. `image.ops.copy()` copies the tree of a target that
# provides it, and copies every other target as its default output. A product such as an archive provides
# ImageInfo as well, so ImageInfo can't tell a layer from a product.
ImageLayerInfo = provider(fields = {})

ImageInstallInfo = provider(
    doc = "Packages and operations a target contributes to any image installing it.",
    fields = {
        "operations": provider_field(list[typing.Any]),
        "packages": provider_field(list[str], default = []),
    },
)

LayerOperation = tuple

# Recursive type aliases are unavailable, so nested lists become dynamic at this boundary.
LayerOperationTree = LayerOperation | list[typing.Any]

# An operation argument, or a `select()` over it: Buck resolves the select where the rule reads the
# operation, so the helpers pass it through untouched.
Selectable = str | Select
SelectableArtifact = str | Artifact | Select

# Operations replayed by the layer driver.

def _run(cmd: list[SelectableArtifact | tuple] | Select, env: dict[str, Selectable] = {}, chroot: bool | Select = False) -> LayerOperation:
    """Run `cmd` against the image, either with the box's tooling or the image's own.

    By default the box supplies the userspace and the image is mounted at /buildroot. With
    `chroot`, the command runs inside the image instead, and the project is bind-mounted read-only at a
    fixed path which becomes the working directory, so an artifact argument resolves the same
    either way and a script the repository owns can simply be run. A chrooted command writes its outputs
    to paths in the image because its project working directory is read-only.

    An argument names a build artifact by being one, by spelling `$(location //target)` in a
    BUCK file, or by naming a file of the BUCK file's package with `image.ops.source()`. A plain argument
    that names a file of the project fails the build, because Buck doesn't rebuild the image when such a
    file changes. Buck's macro parser claims `$(...)`, so a shell substitution has to be written
    `\\$(...)`; an unescaped one fails to parse rather than reaching the shell.
    """
    return ("run", cmd, _environment(env), chroot)

def _python(cmd: list[SelectableArtifact | tuple], env: dict[str, Selectable] = {}, chroot: bool | Select = False) -> LayerOperation:
    """Run a python script against the image, with the interpreter Buck already pins.

    `chroot` picks the image's view exactly as it does for `run`: mounted at /buildroot by default,
    or the script's own root. Either way the interpreter is the relocatable one Buck fetches for its
    own bootstrap, so the image never needs a python of its own. `cmd` is the script and its
    arguments, each naming artifacts as a `run` argument does.

    The rule prepends the interpreter rather than this naming it: a driver runs on the machine
    building, so it is the one the rule already holds for the execution platform. Reaching for it
    here, where only a target-configured `$(location)` is available, would fetch a second copy.
    """
    if not cmd:
        fail("python: cmd must not be empty")
    return ("python", cmd, _environment(env), chroot)

def _source(path: str) -> tuple:
    """Name a file of the BUCK file's package as an argument of `run` or `python`."""
    return ("source", path)

def _environment(env: dict[str, Selectable]) -> dict[str, Selectable]:
    return {name: env[name] for name in sorted(env)}

def _mkdir(path: Selectable) -> LayerOperation:
    """Create a directory in the image."""
    return ("mkdir", path)

def _symlink(target: Selectable, path: Selectable) -> LayerOperation:
    """Create a symlink at `path` pointing at `target`."""
    return ("symlink", target, path)

def _write_file(path: Selectable, content: Selectable = "") -> LayerOperation:
    """Write a file at `path` in the image holding exactly `content`."""
    return ("write_file", path, content)

def _remove(path: Selectable) -> LayerOperation:
    """Remove every image path matching an absolute glob pattern."""
    return ("remove", path)

def _copy(source: SelectableArtifact | None, destination: Selectable, path: str | None = None) -> LayerOperation:
    """Copy a declared artifact or the tree of an image layer to an absolute path in the image.

    A layer's tree keeps the modes, extended attributes and hardlinks it has in the layer. The destination
    must not exist yet or be an empty directory, and it gets the mode of the layer's root directory.

    `path` copies only the given file or directory from a directory artifact, relative to its top.

    A `select()` may resolve `source` to `None`, in which case nothing is copied: that is how a
    tree only some distributions ship is one operation rather than a target per distribution.
    """
    return ("copy", source, destination, path)

def _copy_source(source: Dependency | Artifact, path: str | None) -> Artifact | list[Artifact]:
    """Resolve the source of a copy to an artifact, or to the snapshot stores of an image layer."""
    if isinstance(source, Artifact):
        artifact = source
    elif source.get(ImageLayerInfo) != None:
        if path != None:
            fail("image copy: {} is an image layer, which has no path to pick".format(source.label))
        return source[ImageInfo].layers
    else:
        outputs = source[DefaultInfo].default_outputs
        if len(outputs) != 1:
            fail("image copy: {} must have exactly one default output, not {}".format(source.label, len(outputs)))
        artifact = outputs[0]
    if path == None:
        return artifact
    for part in path.split("/"):
        if part in ("", ".", ".."):
            fail("image copy: path {} must be relative and normalized".format(repr(path)))
    return artifact.project(path)

def _install_from(target: str) -> LayerOperation:
    """Install what an `image_install()` target needs and apply the operations it attaches."""
    return ("install_from", target)

def expand_install_from(ops: list[typing.Any]) -> (list[str], list[typing.Any]):
    """Collect each install_from target's packages and splice its operations in place.

    One pass suffices at every level: a target's provider already carries expanded operations, and
    Starlark has neither recursion nor a while loop to do it any other way.
    """
    packages = []
    expanded = []
    for operation in ops:
        if operation[0] == "install_from":
            info = operation[1][ImageInstallInfo]
            packages += info.packages
            expanded += info.operations
        elif operation[0] == "copy":
            # A select can choose no source for this configuration.
            if operation[1] != None:
                expanded.append(("copy", _copy_source(operation[1], operation[3]), operation[2]))
        else:
            expanded.append(operation)
    return packages, expanded

def _merge_os_release(fields: dict[str, str]) -> LayerOperation:
    """Merge quoted KEY="value" assignments into the image's /usr/lib/os-release."""
    return ("os_release", fields)

def extension_release_operation(path: str, fields: dict[str, str], pin: bool) -> LayerOperation:
    """Write the extension-release file `path` with `fields`.

    With `pin`, the file also matches the os-release of the image below it (see layer.pin_release).
    """
    return ("extension_release", path, fields, pin)

def _depmod() -> LayerOperation:
    """Rebuild the module indexes for every kernel the image installs."""
    return ("depmod",)

def _hwdb(usr: bool = True, strict: bool = True) -> LayerOperation:
    """Compile the image's hwdb.d into the binary database udev reads.

    It lands in /usr, where the image ships it and nothing writable shadows it; `usr = False`
    writes the /etc copy instead. `strict` refuses a source file the image cannot parse.
    """
    return ("hwdb", usr, strict)

def _preset(vendor: bool = False) -> LayerOperation:
    """Enable and disable the image's system and global user units as its preset policy says.

    `vendor = True` writes the enablement symlinks below /usr instead of /etc, for an image that boots
    with an empty /etc. It needs systemctl from systemd 263 or newer in the tools box.
    """
    return ("preset", vendor)

def _locale_gen() -> LayerOperation:
    """Generate the locales the image's /etc/locale.gen lists into the image's locale archive."""
    return ("locale_gen",)

# Every generator, for the compositions: they declare a whole product rather than one layer, so they
# generate the state its packages only describe instead of leaving that to their caller. Each is a
# no-op on an image carrying none of what it acts on, so the same three fit every composition.
_GENERATORS = [_depmod(), _hwdb(), _locale_gen()]

def generated(ops: list[LayerOperation], installs: list[str]) -> list[LayerOperation]:
    """Append the generators `ops` does not already place, which is what a composition ends with."""

    # A layer that installs nothing and does nothing is never declared, and has nothing to generate
    # from either.
    if not ops and not installs:
        return ops

    # A generator the caller placed itself stays the only one of its kind: it was placed there, and
    # configured, on purpose.
    placed = {operation[0]: True for operation in ops}
    return ops + [generator for generator in _GENERATORS if generator[0] not in placed]

def sign_systemd_boot(key: SigningKeyInfo, arch: str) -> list[LayerOperation]:
    """Return operations that sign the image's systemd-boot binary as a `.signed` sibling.

    Sign before anything seals /usr, e.g. a verity partition; architecture.md explains why the signed
    binary must live in the image's own /usr. The key material never enters the image.
    """
    binary = "/buildroot/usr/lib/systemd/boot/efi/systemd-boot{}.efi".format(architecture.ARCHITECTURES[arch].efi)
    return [
        # systemd-sbsign lives outside PATH in the box.
        _run(
            [
                "/usr/lib/systemd/systemd-sbsign",
                "sign",
                "--private-key",
                key.private_key,
                "--certificate",
                key.certificate,
            ]
            + key_source_arguments(key)
            + [
                "--output=" + binary + ".signed",
                binary,
            ],
        ),
    ]

def _install_systemd_boot(key: SigningKeyInfo | None = None) -> list[LayerOperation]:
    """Return operations that install systemd-boot into the image ESP staging paths.

    With a signing key, bootctl prefers the `.signed` binaries (see sign_systemd_boot) and
    writes loader/keys/auto enrollment variables, which sd-boot enrolls on firmware in
    setup mode. The key material never enters the image.
    """
    enroll = []
    if key != None:
        enroll = [
            "--secure-boot-auto-enroll=yes",
            "--certificate",
            key.certificate,
            "--private-key",
            key.private_key,
        ] + key_source_arguments(key)
    return [
        _mkdir("/efi"),
        _run(
            [
                "bootctl",
                "install",
                "--root=/buildroot",
                "--install-source=image",
                "--all-architectures",
                "--no-variables",
            ]
            + enroll,
            env = {
                "SYSTEMD_ESP_PATH": "/efi",
                "SYSTEMD_XBOOTLDR_PATH": "/boot",
            },
        ),
        _remove("/efi/loader/random-seed"),
    ]

ops = struct(
    run = _run,
    python = _python,
    install_from = _install_from,
    mkdir = _mkdir,
    symlink = _symlink,
    write_file = _write_file,
    remove = _remove,
    copy = _copy,
    source = _source,
    merge_os_release = _merge_os_release,
    install_systemd_boot = _install_systemd_boot,
    depmod = _depmod,
    hwdb = _hwdb,
    locale_gen = _locale_gen,
    preset = _preset,
)

def _encode_operation(operation: LayerOperation, python: Dependency) -> LayerOperation:
    if operation[0] not in ("run", "python"):
        return operation

    # -B: the script and its imports are project sources, which no build may write bytecode into.
    prefix = [specs.executable(python), "-B"] if operation[0] == "python" else []

    # A box argument is a plain string, an artifact, a source, or a resolved $(location) macro.
    arguments = prefix + [argument[1] if isinstance(argument, tuple) else argument for argument in operation[1]]

    # The driver fails on a plain argument that names a file of the project. It skips the indexes of
    # the arguments that Buck tracks as inputs. A $(location) macro resolves to a path below buck-out,
    # which the driver skips as well.
    inputs = [index for index, argument in enumerate(arguments) if index < len(prefix) or isinstance(argument, Artifact)]
    return (
        "run",
        [specs.argument(argument) for argument in arguments],
        operation[2],
        operation[3],
        inputs,
    )

def _install_specs(
    packages: list[str],
    package_sets: list[str],
    available: dict[str, list[str]] | None,
) -> list[str]:
    """Resolve a layer's requested packages and symbolic sets into one deduplicated request."""
    requested = list(packages)
    for name in package_sets:
        if available == None:
            fail("image: package_sets requires an image with a package manager")
        members = available.get(name)
        if members == None:
            fail("image: unknown package set {!r}".format(name))
        requested += members
    for spec in requested:
        if not spec:
            fail("image: package names must not be empty")
    return sorted({spec: None for spec in requested})

def _declare_pkgdb(
    ctx: AnalysisContext,
    *,
    box_dep: Dependency,
    layers: list[Artifact],
    package_manager: Dependency,
    identifier: str | None,
) -> Artifact:
    system = package_manager[PackageManagerInfo].package_system[PackageSystemInfo]
    out = declare_out(ctx, identifier, "pkgdb." + system.database_format)
    cmd = _image_command(
        ctx,
        driver = "pkgdb",
        box_dep = box_dep,
        exe = system.pkgdb,
        identifier = identifier,
        layers = layers,
        spec = {"out": out.as_output()},
    )
    ctx.actions.run(cmd, category = "image_pkgdb", identifier = identifier or "pkgdb", allow_cache_upload = False)
    return out

def _declare_manifest(
    ctx: AnalysisContext,
    *,
    tools: ImageToolsInfo,
    box_dep: Dependency,
    layers: list[Artifact],
    identifier: str | None,
) -> Artifact:
    # The name the format reserves for itself, so the listing can be dropped beside a tree of the
    # image it describes and be found there.
    out = declare_out(ctx, identifier, "Uapi16Manifest")
    cmd = _image_command(
        ctx,
        driver = "manifest",
        box_dep = box_dep,
        exe = tools.manifest,
        identifier = identifier,
        layers = layers,
        spec = {"out": out.as_output()},
    )
    ctx.actions.run(cmd, category = "image_manifest", identifier = identifier or "manifest", allow_cache_upload = False)
    return out

def _declare_sbom(
    ctx: AnalysisContext,
    *,
    tools: ImageToolsInfo,
    box_dep: Dependency,
    layers: list[Artifact],
    source_name: str,
    version: str,
    identifier: str | None,
) -> ImageSbomInfo:
    spdx = declare_out(ctx, identifier, "sbom.spdx.json")
    cdx = declare_out(ctx, identifier, "sbom.cdx.json")
    cmd = _image_command(
        ctx,
        driver = "sbom",
        box_dep = box_dep,
        exe = tools.sbom,
        identifier = identifier,
        layers = layers,
        spec = {
            "cdx": cdx.as_output(),
            "source_name": source_name,
            "source_version": version,
            "spdx": spdx.as_output(),
            "syft": specs.executable(tools.syft),
        },
    )
    ctx.actions.run(cmd, category = "image_sbom", identifier = identifier or "sbom", allow_cache_upload = False)

    # One syft run emits both formats; selecting either format still executes the shared action.
    return ImageSbomInfo(cyclonedx = cdx, spdx = spdx)

def declare_image(
    ctx: AnalysisContext,
    *,
    tools: ImageToolsInfo,
    ops: list[LayerOperation],
    packages: list[str] = [],
    package_sets: list[str] = [],
    identifier: str | None = None,
    parent: ImageInfo | None = None,
    box_dep: Dependency | None = None,
    package_manager: Dependency | None = None,
    install_docs: bool = True,
    install_langs: list[str] = [],
    source_name: str | None = None,
    version: str = "0",
    keys: list[SigningKeyInfo | None] = [],
) -> ImageInfo:
    """Declare one logical image layer from resolved providers, packages, and operations.

    The layer installs `packages` and `package_sets` as one request before its operations run, so
    every operation sees the packages this layer adds. `keys` names the signing keys this layer's
    operations use, so that the action can reach one held outside the build. An initial image runs in
    `box_dep`, and a derived image runs in the box of its parent.
    """
    # Every image rule's version reaches its layers through here, which makes this the one place
    # that has to catch one no declaration macro resolved.
    check_version("image version", version)
    if parent != None:
        if package_manager != None:
            fail("image: parent cannot be combined with package_manager")
        box_dep = parent.box
        package_manager = parent.package_manager
        layers = parent.layers
        parent_install_specs = parent.install_specs
    else:
        if box_dep == None:
            fail("image: an image without a parent requires a box")
        layers = []
        parent_install_specs = []

    available_sets = None
    if package_manager != None:
        available_sets = package_manager[PackageManagerInfo].package_sets
    from_targets, operations = expand_install_from(ops)
    install_specs = _install_specs(packages + from_targets, package_sets, available_sets)

    if operations or install_specs:
        closure = None
        package_manager_info = None
        if install_specs:
            if package_manager == None:
                fail("image: installing packages requires an image with a package manager")
            closure = resolve_packages(
                ctx,
                package_manager,
                box_dep,
                install_specs,
                layers,
                identifier = identifier,
                local_seed = parent_install_specs + install_specs,
            )
            package_manager_info = package_manager[PackageManagerInfo]

        snapshot = declare_out(ctx, identifier, "snapshot", dir = True)
        spec = {
            "install": None,
            "lower": layers,
            "operations": [_encode_operation(operation, tools.python) for operation in operations],
            "out": snapshot.as_output(),
        }
        if package_manager_info != None:
            system = package_manager_info.package_system[PackageSystemInfo]
            spec["install"] = {
                "arch": architecture.spelling(package_manager_info.arch, system.arch_schema),
                "docs": install_docs,
                "installer": specs.executable(system.install),
                "langs": install_langs,
                "packages_dir": closure,
            }
        signing_access = merge_signing_access(keys)
        cmd = cmd_args(
            box.run(
                box = box_dep[box.Info],
                exe = tools.layer,
                ro_binds = signing_access.ro_binds,
                setenv = signing_access.setenv,
            ),
            specs.args(ctx.actions, spec_path(identifier, "layer"), spec),
        )
        ctx.actions.run(cmd, category = "image", identifier = identifier or "layer", **external_signing_execution(signing_access))

        layers = layers + [snapshot]
        install_specs = parent_install_specs + install_specs
    else:
        install_specs = parent_install_specs

    pkgdb = None
    if package_manager != None:
        pkgdb = _declare_pkgdb(
            ctx,
            box_dep = box_dep,
            identifier = identifier,
            layers = layers,
            package_manager = package_manager,
        )
    return ImageInfo(
        box = box_dep,
        install_specs = install_specs,
        layers = layers,
        manifest = _declare_manifest(
            ctx,
            tools = tools,
            box_dep = box_dep,
            identifier = identifier,
            layers = layers,
        ),
        package_manager = package_manager,
        pkgdb = pkgdb,
        sbom = _declare_sbom(
            ctx,
            tools = tools,
            box_dep = box_dep,
            identifier = identifier,
            layers = layers,
            source_name = source_name or ctx.label.name,
            version = version,
        ),
    )

def declare_stripped(
    ctx: AnalysisContext,
    *,
    tools: ImageToolsInfo,
    image: ImageInfo,
    name: str,
    identifier: str | None = None,
    strip_pkgdb: bool = False,
    strip_paths: list[str] = [],
    operations: list[LayerOperation] = [],
) -> ImageInfo:
    """Return `image` with `operations` applied and the package database and `strip_paths` removed.

    A terminal output reads the result. The changes are a layer of their own, which the image's
    `[pkgdb]` and `[sbom]` subtargets don't see, and which only exists when there is something to
    change. `name` tells the layer apart from the other layers that `identifier` declares.
    """
    removed = (pkgdb_paths(image) if strip_pkgdb else []) + strip_paths
    operations = operations + [_remove("/" + path.lstrip("/")) for path in removed]
    if not operations:
        return image
    return declare_image(ctx, tools = tools, ops = operations, parent = image, identifier = _path(identifier, name))

IMAGE_OPERATION_ATTR = attrs.one_of(
    # A command takes attrs.arg() whether or not it chroots, so an artifact argument reads the
    # same either way; a shell substitution is escaped as `\\$(...)` at the call site. "python" is
    # the same command with the interpreter the rule holds in front of it.
    attrs.tuple(
        attrs.enum(["run", "python"]),
        attrs.list(attrs.one_of(attrs.tuple(attrs.enum(["source"]), attrs.source()), attrs.arg())),
        attrs.dict(attrs.string(), attrs.string()),
        attrs.bool(),
    ),
    attrs.tuple(
        attrs.enum(["mkdir"]),
        attrs.string(),
    ),
    attrs.tuple(
        attrs.enum(["symlink"]),
        attrs.string(),
        attrs.string(),
    ),
    attrs.tuple(
        attrs.enum(["write_file"]),
        attrs.string(),
        attrs.string(),
    ),
    attrs.tuple(
        attrs.enum(["remove"]),
        attrs.string(),
    ),
    attrs.tuple(
        attrs.enum(["copy"]),
        # A label coerces as a dependency, so that expand_install_from() can tell a layer from other
        # targets. A project path is not a label and coerces as a source.
        attrs.option(attrs.one_of(attrs.dep(), attrs.source(allow_directory = True))),
        attrs.string(),
        attrs.option(attrs.string()),
    ),
    attrs.tuple(
        attrs.enum(["install_from"]),
        attrs.dep(providers = [ImageInstallInfo]),
    ),
    attrs.tuple(
        attrs.enum(["os_release"]),
        attrs.dict(attrs.string(), attrs.string()),
    ),
    attrs.tuple(attrs.enum(["depmod"])),
    attrs.tuple(
        attrs.enum(["hwdb"]),
        attrs.bool(),
        attrs.bool(),
    ),
    attrs.tuple(attrs.enum(["locale_gen"])),
    attrs.tuple(
        attrs.enum(["preset"]),
        attrs.bool(),
    ),
)

# The layer attributes every rule that builds a logical image from operations shares.
IMAGE_ATTRS = {
    "install_docs": attrs.bool(
        default = True,
        doc = "keep documentation; licenses are kept either way (default: keep it)",
    ),
    "install_langs": attrs.list(
        attrs.string(),
        default = [],
        doc = "keep translations only for these languages (default: keep all)",
    ),
    "ops": attrs.list(
        IMAGE_OPERATION_ATTR,
        default = [],
        doc = "ordered operations generated by the public helpers, applied after the install",
    ),
    "package_sets": attrs.list(
        attrs.string(),
        default = [],
        doc = "symbolic package sets the image's OS release names, installed with `packages`",
    ),
    "packages": attrs.list(
        attrs.string(),
        default = [],
        doc = "native packages to install before this layer's operations run",
    ),
    "version": attrs.string(default = "0", doc = "SBOM source version"),
    "_box": distribution.TOOLS_BOX_ATTR,
} | IMAGE_TOOLS_ATTR

def _image_impl(ctx: AnalysisContext) -> list[Provider]:
    image = declare_image(
        ctx,
        tools = ctx.attrs._tools[ImageToolsInfo],
        box_dep = ctx.attrs._box,
        install_docs = ctx.attrs.install_docs,
        install_langs = ctx.attrs.install_langs,
        ops = ctx.attrs.ops,
        package_manager = ctx.attrs.package_manager,
        package_sets = ctx.attrs.package_sets,
        packages = ctx.attrs.packages,
        parent = ctx.attrs.parent[ImageInfo] if ctx.attrs.parent != None else None,
        version = ctx.attrs.version,
    )
    return image_providers(
        default_outputs = image.layers[-1:],
        image = image,
        extra = [ImageLayerInfo()],
    )

_image = rule(
    impl = _image_impl,
    supports_incoming_transition = True,
    attrs = IMAGE_ATTRS
    | {
        "package_manager": attrs.option(
            attrs.dep(providers = [PackageManagerInfo]),
            default = None,
            doc = "the native package manager fixed for an initial image",
        ),
        "parent": attrs.option(
            attrs.dep(providers = [ImageInfo]),
            default = None,
            doc = "the logical image to extend instead of starting an initial image",
        ),
    },
)

def flatten_operations(ops: list[LayerOperationTree]) -> list[LayerOperation]:
    """Flatten nested operation groups so helpers can return ordered sequences."""
    flattened = []
    for operation in ops:
        if type(operation) == "list":
            flattened.extend(flatten_operations(operation))
        else:
            flattened.append(operation)
    return flattened

def initial_package_manager(package_manager: str | Select | None, parent: str | Select | None, distro: str | None) -> str | Select | None:
    """Return the package manager that an image declaration starts its image from.

    An image that names no `package_manager` and no `parent` gets the package manager of its
    distribution. An image with a `parent` gets None, because it uses the package manager of its parent.
    """
    if package_manager != None or parent != None:
        return package_manager
    return distribution.default_package_manager(distro)

def layer(
    name: str,
    ops: list[LayerOperationTree] = [],
    package_manager: str | Select | None = None,
    parent: str | Select | None = None,
    distro: str | None = None,
    visibility: list[str] | None = None,
    target_compatible_with: list[str] | Select | None = None,
    **kwargs,
) -> None:
    """Create an initial image or apply operations on top of a parent image."""
    _image(
        name = name,
        ops = flatten_operations(ops),
        package_manager = initial_package_manager(package_manager, parent, distro),
        parent = parent,
        **(distribution.distributed(name, distro, visibility, target_compatible_with) | kwargs),
    )

def _image_install_impl(ctx: AnalysisContext) -> list[Provider]:
    from_targets, operations = expand_install_from(ctx.attrs.ops)

    # A convenience view: building this target builds what it would copy into an image.
    copies = {}
    for operation in operations:
        if operation[0] == "copy":
            # Stores of different targets can have the same short path, such as `snapshot`. The copies are
            # therefore keyed by artifact.
            for source in operation[1] if isinstance(operation[1], list) else [operation[1]]:
                copies[source] = None
    return [
        DefaultInfo(default_outputs = list(copies)),
        ImageInstallInfo(
            operations = operations,
            packages = sorted({package: None for package in ctx.attrs.packages + from_targets}),
        ),
    ]

_image_install = rule(
    impl = _image_install_impl,
    attrs = {
        "ops": attrs.list(IMAGE_OPERATION_ATTR, default = [], doc = "operations an image applies to install this target"),
        "packages": attrs.list(attrs.string(), default = [], doc = "native packages this target needs installed"),
    },
)

def image_install(name: str, ops: list[LayerOperationTree] = [], packages: list[str] = [], **kwargs) -> None:
    """Attach packages and install operations to a target for `image.ops.install_from()`.

    An image installing this target adds its packages to its own install request, so a reusable
    target declares what it needs rather than leaving it to every caller.
    """
    if not ops and not packages:
        fail("image_install {}: declare the packages or operations that install it".format(name))
    _image_install(name = name, ops = flatten_operations(ops), packages = packages, **(distribution.attrs() | kwargs))
