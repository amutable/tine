# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""Render the version an image carries from the components build configuration carries.

A version derived from git state cannot be computed inside the graph, so `bin/tine` queries git
for what one is made of and writes those components to build configuration. How much of the commit
hash a snapshot keeps is decided here rather than there: the budget belongs to the image, whose
longest partition label has to stay inside GPT's limit, and two images of one project share a git
state without sharing a budget.

"Image versioning" in images.md explains the shapes and their ordering.
"""

load(
    ":image.bzl",
    "AUTO",
    "AUTO_PREFIX",
    "FILENAME_PATTERN",
    "GPT_LABEL_LIMIT",
    "check_name",
)

_SECTION = "tine"

# bin/tine writes the components of the tags of these prefixes, see `version_tag_prefixes` there.
_TAG_PREFIXES = "version-tag-prefixes"
_TAG_PREFIX_PATTERN = "^[a-zA-Z0-9_-]+$"

# What an uncommitted tree adds to the version it is built on. Written after the hash so that it
# sorts above the commit it carries, and kept to two characters because they come out of the same
# 36-character label budget the hash shrinks against.
_DIRTY = "-d"

def _components(declared: str | None, tag_prefix: str | None) -> struct | None:
    # A declared base counts in the height and a derived one in the distance from its tag, so only
    # the one about to be read has to be there. The tag of a prefix has its own version and distance.
    if declared != None:
        base = declared
        count = read_root_config(_SECTION, "version-height")
    elif tag_prefix != None:
        base = read_root_config(_SECTION, "version-tag-" + tag_prefix)
        count = read_root_config(_SECTION, "version-count-" + tag_prefix)
    else:
        base = read_root_config(_SECTION, "version-base")
        count = read_root_config(_SECTION, "version-count")
    commit = read_root_config(_SECTION, "version-commit")
    if base == None or commit == None or count == None:
        return None

    # Only an uncommitted tree carries the key, so its absence is what says the checkout was clean.
    return struct(
        base = base,
        count = int(count),
        commit = commit,
        dirty = read_root_config(_SECTION, "version-dirty") != None,
    )

def _room(labels: list[str], image_id: str) -> struct:
    """What the tightest label carrying a version leaves for one, and which label that is.

    Rendering the label twice is what counts its placeholders: `format` is the only thing that reads
    the escapes and repeats the way the rule that renders these labels for real will.
    """
    room = struct(characters = GPT_LABEL_LIMIT, label = None)
    for label in labels:
        empty = len(label.format(image_id = image_id, version = ""))
        occurrences = len(label.format(image_id = image_id, version = "x")) - empty
        if occurrences == 0:
            continue
        characters = (GPT_LABEL_LIMIT - empty) // occurrences
        if characters < room.characters:
            room = struct(characters = characters, label = label)
    return room

def _render(what: str, components: struct, declared: str | None, image_id: str, room: struct) -> str:
    base = components.base
    count = components.count
    dirty = _DIRTY if components.dirty else ""

    if declared == None and count == 0:
        # Only the version a tag names can be spelled bare, and an uncommitted tree holds more than
        # the tag does. A declared base names no commit, so it always carries what tells two builds
        # of it apart.
        version = base + dirty
    else:
        # git only lengthens the abbreviation on ambiguity, so shrink manually: the hash names the
        # commit for tracking, ordering comes from the base and the commit count. Never below four
        # characters, so a budget that cannot hold one leaves the shortest candidate to be reported.
        version = "{}^{}-{}{}".format(base, count, components.commit[:12], dirty)
        for length in range(11, 3, -1):
            if len(version) <= room.characters:
                break
            version = "{}^{}-{}{}".format(base, count, components.commit[:length], dirty)

    if len(version) > room.characters:
        fail(
            "{}: version {!r} needs {} characters where label {!r} leaves {} of GPT's {}".format(
                what,
                version,
                len(version),
                room.label,
                room.characters,
                GPT_LABEL_LIMIT,
            )
            + ' (image_id "{}" takes {}). Shorten the image_id, or declare a shorter version.'.format(
                image_id,
                len(image_id),
            ),
        )
    return version

def _tagged(what: str, tag_prefix: str, declared: str) -> bool:
    """Whether the latest tag of `tag_prefix` names a version of the declared base."""
    check_name(what + " tag_prefix", tag_prefix, _TAG_PREFIX_PATTERN)
    prefixes = [prefix.strip() for prefix in read_root_config(_SECTION, _TAG_PREFIXES, "").split(",")]
    if tag_prefix not in prefixes:
        fail(
            "{}: tag_prefix {!r} is missing from [{}] {}, so bin/tine does not look for its tags".format(
                what,
                tag_prefix,
                _SECTION,
                _TAG_PREFIXES,
            )
        )
    tagged = read_root_config(_SECTION, "version-tag-" + tag_prefix)
    return tagged != None and (tagged == declared or tagged.endswith("-" + declared))

def resolve_version(
    what: str,
    version: str | Select | None,
    *,
    labels: list[str] = [],
    image_id: str = "",
    tag_prefix: str | None = None,
) -> str | Select | None:
    """Resolve `"auto"` and `"auto:<base>"` against configuration, leaving every other version alone.

    `"auto"` takes its base from the latest tag as well; `"auto:1.4.2"` declares the base and takes
    only what orders one build of it against the next. `labels` are the partition label patterns the
    image carries, of which the longest decides how much of the commit hash survives; an image whose
    version reaches no label passes none.

    With a `tag_prefix`, `"auto:<base>"` takes the version of the latest `<tag_prefix>-v*` tag if
    it is the base or ends with `-<base>`, such as `k8s-v1.36.0` or `k8s-v26.12.24-0030-1.36.0` for
    the base 1.36.0. The project lists the prefix in `[tine] version-tag-prefixes`. With another
    tag or none, the base stays as declared.
    """
    if tag_prefix != None and (type(version) != type(AUTO) or not version.startswith(AUTO_PREFIX)):
        fail('{}: a tag_prefix needs the version "auto:<base>", not {!r}'.format(what, version))
    if type(version) != type(AUTO):
        return version
    if version == AUTO:
        declared = None
    elif version.startswith(AUTO_PREFIX):
        declared = check_name(what + " version", version[len(AUTO_PREFIX) :], FILENAME_PATTERN)
        if tag_prefix != None and _tagged(what, tag_prefix, declared):
            declared = None
    else:
        return version

    components = _components(declared, tag_prefix)
    if components == None:
        fail(
            "{}: version {!r} needs the version components `bin/tine` writes to ".format(what, version)
            + ".buckconfig.local, which says there why it wrote none; build through `bin/tine`, or "
            + "name the version outright",
        )
    return _render(what, components, declared, image_id, _room(labels, image_id))
