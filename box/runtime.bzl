# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""Represent reusable execution environments and run commands inside them."""

ASSEMBLY_SDE = 1739577600

BoxInfo = provider(
    # Carry the configured sandbox through providers so anonymous targets can reuse it.
    doc = "A reusable execution environment built from one base OS release.",
    fields = {
        "layers": provider_field(list[Artifact]),  # the box root, as trees stacked lowest first
        "sandbox": provider_field(Dependency),
    },
)

def box_run(
    box: BoxInfo,
    exe: Dependency | str | None = None,
    network: bool = False,
    relaxed: bool = False,
    name: str | None = None,
    ro_binds: dict[str, str] = {},
    setenv: dict[str, typing.Any] = {},
    pass_env: list[str] = [],
) -> RunInfo:
    """Enter a box, optionally running a command or interactive relaxed leaf.

    name marks a relaxed entry as that development box, in the prompt and in `TINE_BOX`.
    ro_binds maps a host path to where it appears inside, for the rare action that must reach host
    state; setenv adds to the sandbox's otherwise fixed environment, each value a string or an
    argument such as an artifact's path. Both are for non-hermetic actions such as signing against
    an externally held key, never for build inputs.

    pass_env names variables that the sandbox copies from Buck's environment when they are set. Only
    the name is on the command line, so the value does not change the action digest. A value must
    not change what the action produces either: it is for the address of a cache, never for a build
    input. An action that runs on a remote executor doesn't get the variables.
    """
    run = cmd_args(box.sandbox[RunInfo])
    for layer in box.layers:
        run.add("--tools", layer)
    if relaxed:
        run.add("--relaxed")
    else:
        run.add("--bind-cwd", "--source-date-epoch", str(ASSEMBLY_SDE))
    if name != None:
        run.add("--box", name)
    if network:
        run.add("--network")

    # The sandbox creates each bind's mount point, which only works where the parent is writable, so a
    # destination belongs under the /run tmpfs rather than under the box's read-only root.
    # Sort dict args as usual to retain stable command lines for buck input caching.
    for source in sorted(ro_binds):
        destination = ro_binds[source]
        for path in (source, destination):
            if ":" in path:
                fail("box_run: ro_binds path cannot contain ':', got {!r}".format(path))
        run.add("--ro-bind", "{}:{}".format(source, destination))
    for variable in sorted(setenv):
        run.add("--setenv", cmd_args(variable, setenv[variable], delimiter = "="))
    for variable in sorted(pass_env):
        run.add("--pass-env", variable)
    run.add("--")
    if isinstance(exe, Dependency):
        info = exe[DefaultInfo]
        run.add(cmd_args(info.default_outputs[0], hidden = info.other_outputs))
    elif exe != None:
        run.add(exe)
    return RunInfo(args = run)
