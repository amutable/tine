# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""Read the pins of the catalog cell's pins.json."""

# A project that declares its own catalog cell keeps its own pins.json there, so its targets read its pins.
load("@catalog//:pins.json", _PINS = "value")

def pin_key(name: str) -> str:
    """The key in pins.json of the pin `name` that a target in the calling package reads."""

    # refresh-catalog only re-snapshots the root package of the catalog cell. A pinned target in another
    # package would never move.
    if native.get_cell_name() != "catalog" or native.package_name() != "":
        fail("{}: only targets in the root package of the catalog cell read pins".format(name))
    return name

def has_pin(key: str) -> bool:
    return key in _PINS

def pinned_versions(key: str) -> list[str]:
    # A catalog declares a target, such as go.releases, before refresh-catalog --advance pins its first
    # versions.
    pin = _PINS.get(key, {"versions": []})
    versions = pin.get("versions") if type(pin) == type({}) else None
    if type(versions) != type([]) or [version for version in versions if type(version) != type("") or not version]:
        fail("catalog//:pins.json pins {} to {!r}, which has no list of versions".format(key, pin))
    return versions

def pinned_snapshot(key: str) -> str:
    pin = _PINS.get(key)
    if pin == None:
        fail("catalog//:pins.json has no pin for {}".format(key))
    snapshot = pin.get("snapshot") if type(pin) == type({}) else None
    if type(snapshot) != type("") or not snapshot:
        fail("catalog//:pins.json pins {} to {!r}, which has no snapshot".format(key, pin))
    return snapshot
