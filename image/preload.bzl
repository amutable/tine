# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""A built disk with preloaded extensions and portable images."""

load("//:specs.bzl", "specs")
load("//box:defs.bzl", "box")
load("//distribution:defs.bzl", "distribution")
load("//platform:architecture.bzl", "architecture")
load(":ami.bzl", "AMI_IMPORT_ATTR", "declare_ami_from_base")
load(":compression.bzl", compression_switch = "enabled")
load(":ddi.bzl", "DISK_FORMATS", "DdiInfo", "DiskConversionInfo", "SIZE_PATTERN", "VIRTUAL_SIZE_FORMATS")
load(":extension.bzl", "ExtensionInfo", "check_portable", "ddi_image_name", "system_extension")
load(":image.bzl", "IMAGE_TOOLS_ATTR", "ImageToolsInfo", "VERSION_PATTERN", "check_name", "spec_path")
load(":publish.bzl", "PublishedFile", "PublishedInfo")
load(":version.bzl", "resolve_version")

def _esp_path(directory: str, disk: Artifact, sysupdate_layout: bool) -> str:
    """Where `disk` goes on the ESP below `directory`.

    With `sysupdate_layout=True` it uses the systemd-sysupdate layout. vpick reads the version and
    architecture from what sits between the image name and ".raw", so drop the DDI's class suffix.
    The directory gives systemd the image name.

    Otherwise, it is <name>.raw, from which systemd takes the image name.
    """
    name = ddi_image_name(disk)
    if not sysupdate_layout:
        return "/{}/{}.raw".format(directory, name)
    stem = disk.basename.removesuffix(".raw").removesuffix(".sysext").removesuffix(".confext")
    return "/{}/{}.raw.v/{}.raw".format(directory, name, stem)

def _ddi_preloaded_disk_impl(ctx: AnalysisContext) -> list[Provider]:
    base_info = ctx.attrs.base[DdiInfo]
    base = base_info.disk
    if base == None:
        fail("ddi_preloaded_disk: {} has no composed disk".format(ctx.attrs.base.label))
    if ctx.attrs.virtual_size != None and not regex_match(SIZE_PATTERN, ctx.attrs.virtual_size):
        fail("ddi_preloaded_disk: invalid virtual_size {!r}".format(ctx.attrs.virtual_size))

    # First boot of the base claims the room past its partitions, so the preloaded disk needs as much.
    virtual_size = ctx.attrs.virtual_size or base_info.virtual_size

    # With a version, named as image.disk's outputs, so that every build has names of its own, as EC2
    # requires for AMIs.
    image_id = check_name("ddi_preloaded_disk image_id", ctx.attrs.image_id or ctx.label.name)
    version = ctx.attrs.version
    if version == None:
        basename = image_id
    else:
        check_name("ddi_preloaded_disk version", version, VERSION_PATTERN)
        basename = "{}_{}_{}".format(image_id, version, architecture.spelling(ctx.attrs._arch, "systemd"))

    sources = []
    for dep in ctx.attrs.extensions:
        system_extension("ddi_preloaded_disk", dep)
        sources.append(("extensions", dep[DdiInfo].disk))
    for dep in ctx.attrs.portables:
        check_portable("ddi_preloaded_disk", dep)
        sources.append(("portables", dep[DdiInfo].disk))
    files = {}
    for directory, disk in sources:
        path = _esp_path(directory, disk, ctx.attrs.sysupdate_layout)
        if path in files:
            fail("ddi_preloaded_disk: two DDIs go to {}".format(path))
        files[path] = disk

    # Unlike image.disk, this has no raw, and each format is a run of the driver of its own, which edits
    # the ESP and converts in one action. A base can be a disk with gigabytes of holes, such as an
    # imported release, and Buck would hash and cache a raw of it in full.
    disks = {}
    for format in DISK_FORMATS:
        out = ctx.actions.declare_output("{}.{}".format(basename, format))
        ctx.actions.run(
            cmd_args(
                box.run(box = ctx.attrs._box[box.Info], exe = ctx.attrs._tools[ImageToolsInfo].preload),
                specs.args(
                    ctx.actions,
                    spec_path(format, "preload"),
                    {
                        "base": base,
                        "compress": ctx.attrs.compression_enabled,
                        "files": files,
                        "format": format,
                        "out": out.as_output(),
                        "virtual_size": virtual_size if format in VIRTUAL_SIZE_FORMATS else None,
                    },
                ),
            ),
            category = "preload",
            identifier = format,
            allow_cache_upload = False,
        )
        disks[format] = out

    # Same shape as image.disk
    published = {
        format: PublishedInfo(
            artifacts = {out.basename: PublishedFile(artifact = out, kind = "disk", subkind = format)},
            image = basename,
            version = version,
        )
        for format, out in disks.items()
    }
    sub_targets = {format: [DefaultInfo(default_output = out), DiskConversionInfo(format = format, image = out), published[format]] for format, out in disks.items()}

    # A base that registers as an AMI has `[ami]`, as a bootable image.disk with an ESP does.
    base_ami = ctx.attrs.base[DefaultInfo].sub_targets.get("ami")
    if base_ami != None:
        sub_targets["ami"] = declare_ami_from_base(
            ctx.actions,
            base_parameters = base_ami[DefaultInfo].default_outputs[0],
            basename = basename,
            disk = disks["raw.zst"],
            importer = ctx.attrs._ami_import[RunInfo],
            version = version,
            virtual_size = ctx.attrs.virtual_size,
        )
    return [
        DefaultInfo(default_output = disks["raw.zst"], sub_targets = sub_targets),
        DdiInfo(disk = disks["raw.zst"], partitions = [], virtual_size = virtual_size),
        published["raw.zst"],
    ]

_ddi_preloaded_disk = rule(
    impl = _ddi_preloaded_disk_impl,
    attrs = {
        "base": attrs.dep(providers = [DdiInfo], doc = "the disk, raw or zstd-compressed, whose ESP gets the DDIs"),
        "compression_enabled": attrs.bool(default = False, doc = "set by the macro; whether compression is on"),
        "extensions": attrs.list(
            attrs.dep(providers = [DdiInfo, ExtensionInfo]),
            default = [],
            doc = "system extensions, put on the ESP below /extensions",
        ),
        "image_id": attrs.option(attrs.string(), default = None, doc = "the image name in the output names; the target name by default"),
        "portables": attrs.list(
            attrs.dep(providers = [DdiInfo]),
            default = [],
            doc = "portable service images and their extensions, put on the ESP below /portables",
        ),
        "sysupdate_layout": attrs.bool(
            default = True,
            doc = "whether the DDIs go to the ESP in the layout of systemd-sysupdate, or as plain <name>.raw",
        ),
        "version": attrs.option(
            attrs.string(),
            default = None,
            doc = 'the version in the output names <image_id>_<version>_<arch>, which are just <image_id> without one; the macro resolves "auto"',
        ),
        "virtual_size": attrs.option(
            attrs.string(),
            default = None,
            doc = "size of the disk a qcow2 or vmdk describes, and of the AMI's root volume, e.g. \"20G\", instead of the base's",
        ),
        "_arch": attrs.string(default = architecture.configured()),
        # The tools box of the release has the tools that read the partition table, write the FAT and
        # convert the disk.
        "_box": distribution.TOOLS_BOX_ATTR,
    }
    | AMI_IMPORT_ATTR
    | IMAGE_TOOLS_ATTR,
    supports_incoming_transition = True,
)

def ddi_preloaded_disk(
    name: str,
    image_id: str | None = None,
    version: str | Select | None = None,
    distro: str | None = None,
    visibility: list[str] | None = None,
    target_compatible_with: list[str] | Select | None = None,
    **kwargs,
) -> None:
    """Declare one, compatible with the distributions its package serves.

    `version` accepts `"auto"` and `"auto:<base>"`, as image.disk's does.
    """
    _ddi_preloaded_disk(
        name = name,
        compression_enabled = compression_switch(),
        image_id = image_id,
        # The disk writes no partitions, so it passes no labels, as an extension does.
        version = resolve_version("ddi_preloaded_disk {}".format(name), version, image_id = image_id or name),
        **(distribution.distributed(name, distro, visibility, target_compatible_with) | kwargs),
    )

def _imported_disk_impl(ctx: AnalysisContext) -> list[Provider]:
    disk = ctx.attrs.disk

    # The preload driver tells the two apart by name.
    if not (disk.basename.endswith(".raw") or disk.basename.endswith(".raw.zst")):
        fail("imported_disk: {} is neither a .raw nor a .raw.zst".format(disk.basename))
    if ctx.attrs.virtual_size != None and not regex_match(SIZE_PATTERN, ctx.attrs.virtual_size):
        fail("imported_disk: invalid virtual_size {!r}".format(ctx.attrs.virtual_size))
    sub_targets = {}
    if ctx.attrs.ami != None:
        # As the `[ami]` of an image.disk, which image.ddi_preloaded_disk takes the parameters from.
        sub_targets["ami"] = [DefaultInfo(default_output = ctx.attrs.ami, other_outputs = [disk])]
    return [
        DefaultInfo(default_output = disk, sub_targets = sub_targets),
        DdiInfo(disk = disk, partitions = [], virtual_size = ctx.attrs.virtual_size),
    ]

_imported_disk = rule(
    impl = _imported_disk_impl,
    attrs = {
        "ami": attrs.option(
            attrs.source(),
            default = None,
            doc = "the disk's AMI RegisterImage parameters (.ami.json), which an [ami] subtarget provides",
        ),
        "disk": attrs.source(doc = "the disk, a .raw or .raw.zst"),
        "virtual_size": attrs.option(
            attrs.string(),
            default = None,
            doc = 'size of the virtual disk the release boots from, e.g. "20G", which image.ddi_preloaded_disk keeps',
        ),
    },
    supports_incoming_transition = True,
)

def imported_disk(
    name: str,
    distro: str | None = None,
    visibility: list[str] | None = None,
    target_compatible_with: list[str] | Select | None = None,
    **kwargs,
) -> None:
    """Declare a disk built elsewhere, such as a published release, as a base for image.ddi_preloaded_disk."""
    _imported_disk(name = name, **(distribution.distributed(name, distro, visibility, target_compatible_with) | kwargs))
