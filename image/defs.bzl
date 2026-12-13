# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""The public image API.

Load the `image` namespace from here; the modules behind it are implementation structure and may be
rearranged.
"""

load("//kmod:initrd_modules.toml", _INITRD_MODULES = "value")
load(
    ":archive.bzl",
    "COMPRESSIONS",
    "ImageArchiveInfo",
    "ImageSnapshotInfo",
    "OciImageInfo",
    "image_snapshot",
)
load(":boot.bzl", "DirectBootInfo", "UkiInfo", "uki", "uki_profile")
load(
    ":compose.bzl",
    "InitrdInfo",
    "archive",
    "confext",
    "disk",
    "extension",
    "initrd_image",
    "oci",
    "portable",
    "sysext",
)
load(
    ":ddi.bzl",
    "DEFAULT_ROOT_PARTITIONS",
    "DISK_FORMATS",
    "DdiInfo",
    "DiskConversionInfo",
    "RootHashInfo",
    "partition",
    "usr_verity_partitions",
    "verity_partitions",
)
load(":extension.bzl", "ExtensionInfo")
load(
    ":image.bzl",
    "ImageInfo",
    "ImageInstallInfo",
    "ImageSbomInfo",
    "image_install",
    "layer",
    "ops",
)
load(":preload.bzl", "ddi_preloaded_disk", "imported_disk")
load(":publish.bzl", "PublishedFile", "PublishedInfo", "image_artifacts")
load(
    ":sign.bzl",
    "SigningKeyInfo",
    "derived_signing_key",
    "generate_signing_key",
    "pem_signing_key",
    "pkcs11_signing_key",
)
load(":substitute.bzl", "substitute")
load(":version.bzl", "resolve_version")
load(":vm.bzl", "VmInfo", "image_vm")

image = struct(
    # Logical images and the operations that build them.
    layer = layer,
    ops = ops,
    # Terminal outputs.
    snapshot = image_snapshot,
    uki = uki,
    uki_profile = uki_profile,
    resolve_version = resolve_version,
    partition = partition,
    vm = image_vm,
    derived_signing_key = derived_signing_key,
    generate_signing_key = generate_signing_key,
    install = image_install,
    substitute = substitute,
    pem_signing_key = pem_signing_key,
    pkcs11_signing_key = pkcs11_signing_key,
    SigningKeyInfo = SigningKeyInfo,
    # Compositions.
    archive = archive,
    oci = oci,
    sysext = sysext,
    confext = confext,
    extension = extension,
    portable = portable,
    disk = disk,
    ddi_preloaded_disk = ddi_preloaded_disk,
    imported_disk = imported_disk,
    artifacts = image_artifacts,
    initrd = initrd_image,
    # The core kernel modules a UKI carries unless a target says otherwise; extend it with `+`.
    DEFAULT_INITRD_MODULES = _INITRD_MODULES["patterns"],
    # Conventional partition layouts.
    DEFAULT_ROOT_PARTITIONS = DEFAULT_ROOT_PARTITIONS,
    usr_verity_partitions = usr_verity_partitions,
    verity_partitions = verity_partitions,
    COMPRESSIONS = COMPRESSIONS,
    DISK_FORMATS = DISK_FORMATS,
    # Providers.
    ImageInfo = ImageInfo,
    ImageInstallInfo = ImageInstallInfo,
    ImageSbomInfo = ImageSbomInfo,
    ImageArchiveInfo = ImageArchiveInfo,
    ImageSnapshotInfo = ImageSnapshotInfo,
    OciImageInfo = OciImageInfo,
    ExtensionInfo = ExtensionInfo,
    UkiInfo = UkiInfo,
    DirectBootInfo = DirectBootInfo,
    DdiInfo = DdiInfo,
    RootHashInfo = RootHashInfo,
    DiskConversionInfo = DiskConversionInfo,
    InitrdInfo = InitrdInfo,
    PublishedInfo = PublishedInfo,
    VmInfo = VmInfo,
    # The record PublishedInfo keys by published name.
    PublishedFile = PublishedFile,
)
