# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""Mount target roots and capture output trees in a form Buck can store.

Buck cannot store backslashes in paths, so `capture()` escapes names that contain them.

`readonly_project()` makes the project read-only while a build driver runs. `source_overlay()` gives a
tool that writes into its sources, such as rpmbuild, a view of them that discards the writes.
"""

import errno
import os
import shutil
import stat
import tempfile
from collections.abc import Generator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path

from util import clone_file, fail

import storage
import uapi16
from isolation import (
    AT_FDCWD,
    Bind,
    Close,
    Devices,
    Overlay,
    Tmpfs,
    open_directory,
    submounts,
)
from isolation import (
    chroot as _chroot,
)

BUILDROOT = Path("/buildroot")

_ESC = ".esc."  # `.esc.<escaped>`: a name buck can't store, percent-escaped


def escape(name: str) -> str:
    """Escape a path component Buck cannot store, preserving injectivity."""
    if "\\" not in name and not name.startswith(_ESC):
        return name
    return _ESC + name.replace("%", "%25").replace("\\", "%5C")


def capture(tree: Path) -> None:
    """Escape the names below `tree` that Buck cannot store."""
    for p in sorted(tree.rglob("*"), key=lambda q: len(q.parts), reverse=True):
        escaped = escape(p.name)
        if escaped == p.name:
            continue
        # A rename needs write access to the directory, which a package or %prep can take away.
        mode = stat.S_IMODE(p.parent.lstat().st_mode)
        if not mode & stat.S_IWUSR:
            p.parent.chmod(mode | stat.S_IWUSR)
        p.rename(p.parent / escaped)


def write_buck_tree(snapshot: uapi16.Snapshot, out: Path) -> None:
    """Write the snapshot as a directory that contains only what Buck stores."""
    out.mkdir(parents=True, exist_ok=True)
    out.chmod(0o755)
    for obj in snapshot.objects[1:]:
        path = out.joinpath(*map(escape, obj["name"].split("/")))
        kind = obj["type"]
        if kind == "dir":
            path.mkdir()
            path.chmod(0o755)
        elif kind == "reg":
            clone_file(snapshot.content(obj), path)
            path.chmod(0o755 if obj["mode"] & 0o111 else 0o644)
        elif kind == "lnk":
            path.symlink_to(uapi16.symlink_target(obj))
        else:
            fail(f"rootfs: Buck cannot store the {kind} inode {obj['name']!r}")


@contextmanager
def capture_on_exit(tree: str | Path) -> Generator[Path]:
    """Capture a tree after use without hiding an error from the body."""
    tree = Path(tree)
    try:
        yield tree
    except BaseException as error:
        try:
            capture(tree)
        except BaseException as capture_error:
            error.add_note(
                f"rootfs capture of {tree} also failed: {capture_error.__class__.__name__}: {capture_error}"
            )
        raise
    else:
        capture(tree)


# Root setup.


def _link_repository(repository: Path, git: Path) -> None:
    """Make `git` the `.git` of a linked worktree of `repository`."""
    # git reads the objects, the refs, the list of shallow commits and the config of a linked worktree from
    # the directory that `commondir` names. git_fetch() sets core.worktree to the absolute path of the work
    # tree that the fetch made. git applies core.worktree to the main worktree only. The work tree of the
    # linked worktree is the parent of `git`.
    git.mkdir()
    # `repository` is relative to the project, and git resolves a relative path in `commondir` against `git`.
    (git / "commondir").write_text(f"{repository.absolute()}\n", encoding="utf-8")
    # Without the index of the fetch, `git status` reports every file as changed. With core.splitIndex, the
    # index refers to a `sharedindex.<hash>` file beside it.
    for path in (repository / "HEAD", repository / "index", *repository.glob("sharedindex.*")):
        shutil.copy2(path, git / path.name)
    # Cargo reruns a build script that watches `.git` when a file below `.git` gets a newer time. The files
    # written here get the time of the fetch, so their times don't change between incremental builds.
    fetched = (repository / "HEAD").stat()
    for path in (git / "commondir", git):
        os.utime(path, ns=(fetched.st_atime_ns, fetched.st_mtime_ns))


@contextmanager
def source_overlay(source: Path, target: Path, repository: Path | None = None) -> Generator[Path]:
    """Mount `source` at `target` as an overlay, and discard every write when the context exits.

    `repository` is the repository that a git.fetch() checked `source` out of. With `repository`, `target`
    also contains a `.git` that makes `target` a linked worktree of `repository`.
    """
    # An overlay shows the directory that a mount in its lower directory covers, not the mounted tree.
    # A `tine mount` covers a directory of the project, so directory submounts need overlays of their own.
    # statmount() returns mount points with their symlinks resolved, so `source` needs them resolved too.
    resolved = source.resolve()

    # Buck creates the scratch directory of an action in its output directory in the project, and the
    # sandbox mounts the scratch directory at /var/tmp. When `source` contains Buck's output directory, the
    # upper and work directories below are in the lower directory as well. A lookup of them through the
    # overlay then fails with ELOOP. The overlay shows an empty directory in place of Buck's output directory
    # instead.
    output = None
    if scratch_path := os.environ.get("BUCK_SCRATCH_PATH"):
        output = Path(Path(scratch_path).parts[0]).resolve()
        if output == resolved or not output.is_relative_to(resolved):
            output = None
    layers = [(source, target)]
    # overlayfs only takes directories as layers, so `target` shows the file that a file mount covers.
    points = [Path(point) for point in submounts(str(resolved)) if Path(point).is_dir()]
    points = [point for point in points if output is None or not point.is_relative_to(output)]
    layers += [(point, target / point.relative_to(resolved)) for point in points]
    with ExitStack() as stack:
        scratch = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="source.")))
        for index, (lower, merged) in enumerate(layers):
            upper, work = scratch / str(index) / "upper", scratch / str(index) / "work"
            upper.mkdir(parents=True)
            work.mkdir()
            if index == 0 and repository is not None:
                _link_repository(repository, upper / ".git")
            # Make sure the root directory has the mode and times of the lower directory rather than
            # the tmpdir mode and times.
            attributes = lower.stat()
            upper.chmod(stat.S_IMODE(attributes.st_mode))
            os.utime(upper, ns=(attributes.st_atime_ns, attributes.st_mtime_ns))
            try:
                stack.enter_context(Overlay(lower, upper, work, merged)).mount()
            except OSError as error:
                if error.errno == errno.EINVAL:
                    error.add_note(
                        "Locked mounts below the source can cause EINVAL. A caller must be allowed to clone "
                        "the project's mount tree before the sandbox creates its user namespace to avoid "
                        "locking inherited mounts. `tine buck` prepares that namespace when the project "
                        "has mounts declared with `tine mount`."
                    )
                raise
        if output is not None:
            stack.enter_context(Tmpfs(target / output.relative_to(resolved))).mount()
        yield target


@contextmanager
def readonly_project(project: Path, outputs: Mapping[Path, Path]) -> Generator[None]:
    """Make `project` read-only and change into it, but keep each output directory writable.

    `outputs` maps an output directory under `project` to a mount point outside `project`.
    """
    project = project.absolute()
    if len(set(outputs.values())) != len(outputs):
        raise ValueError(f"readonly_project: outputs share a mount point: {sorted(outputs)}")
    with ExitStack() as stack:
        # The file descriptor refers to the working directory on the writable mount, also while the
        # read-only bind of `project` covers it.
        cwd = stack.enter_context(Close(open_directory(AT_FDCWD, ".", create=False)))
        stack.callback(os.fchdir, cwd)
        root = stack.enter_context(Close(open_directory(AT_FDCWD, str(project), create=False)))
        # Mount the outputs before `project` becomes read-only. A bind of a directory on a read-only
        # mount is read-only too.
        for output, mounted in outputs.items():
            relative = output.relative_to(project) if output.is_absolute() else output
            # A symlink in any component of `output` can point out of `project`. Creating the output
            # through it would make a directory outside `project` writable for the build. open_directory()
            # fails with EXDEV on a path that leaves `project`.
            try:
                with Close(open_directory(root, str(relative.parent), beneath=True)) as parent:
                    # A stale symlink would bind an old content-based output instead of the current output.
                    # A kept action never removes the symlink; `kept_dir()` in project/defs.bzl explains why.
                    with suppress(FileNotFoundError):
                        if stat.S_ISLNK(os.lstat(relative.name, dir_fd=parent).st_mode):
                            os.unlink(relative.name, dir_fd=parent)
                    source = open_directory(parent, relative.name, beneath=True)
            except OSError as error:
                if error.errno != errno.EXDEV:
                    raise
                raise ValueError(f"readonly_project: output leaves the project: {output}") from error
            with Close(source):
                stack.enter_context(Bind(".", mounted, root=source)).mount()
        # The read-only bind covers `project`, but the working directory of this process still
        # refers to the writable mount underneath. After fchdir() into the bind, relative paths of
        # this process and of its children resolve through the read-only bind.
        bind = stack.enter_context(Bind(project, project, readonly=True))
        bind.mount()
        os.fchdir(bind.fd)
        yield


def _apivfs(stack: ExitStack, root: int) -> None:
    """Mount the API and temporary filesystems expected by package scripts in the directory `root`."""
    tty = Path(os.ttyname(2)) if os.isatty(2) else None
    stack.enter_context(Devices("/dev", tty)).mount(root)
    stack.enter_context(Bind(Path("/proc"), "/proc")).mount(root)
    stack.enter_context(Tmpfs("/run")).mount(root)

    # The root splits temporary space as box/sandbox.py does. /tmp is a tmpfs for small files that
    # live briefly. /var/tmp is on disk, because package scripts stage gigabytes there. `buck run`
    # on a box and `buck test` have no scratch directory, so /var/tmp is a tmpfs there as well.
    stack.enter_context(Tmpfs("/tmp", mode="1777")).mount(root)

    if "BUCK_SCRATCH_PATH" not in os.environ:
        stack.enter_context(Tmpfs("/var/tmp", mode="1777")).mount(root)
    else:
        # In a run action, the sandbox mounts the action's scratch directory at /var/tmp, and TMPDIR
        # points there. Buck creates the scratch directory in buck-out, inside the project. /var/tmp
        # is a separate mount, so it stays writable when `readonly_project()` makes the project
        # read-only. The backing directory gets a unique name, because one action can mount several
        # roots.
        backing = Path(
            stack.enter_context(tempfile.TemporaryDirectory(prefix="var-tmp.", ignore_cleanup_errors=True))
        )
        backing.chmod(0o1777)  # what a tmpfs mounted on /var/tmp defaults to
        stack.enter_context(Bind(backing, "/var/tmp")).mount(root)


@contextmanager
def chroot(target: str | Path) -> Generator[Path]:
    """Temporarily enter an already-mounted target root."""
    with _chroot(Path(target)):
        yield Path("/")


@contextmanager
def rootfs(
    target: str | Path,
    *,
    bind: str | Path,
    apivfs: bool = False,
    binds: Sequence[tuple[str | Path, str | Path]] | None = None,
    chroot: bool = False,
    strict_unmount: bool = False,
) -> Generator[Path]:
    """Bind `bind` at `target` with optional API filesystems, extra binds and a chroot."""
    target = Path(target)
    with ExitStack() as stack:
        mounted = stack.enter_context(Bind(Path(bind), target, strict_unmount=strict_unmount))
        mounted.mount()
        # An image layer can contain an absolute symlink at a mount point. The mount points resolve inside
        # the root, so that the symlink doesn't place a mount outside of the root.
        if apivfs:
            _apivfs(stack, mounted.fd)
        for src, dst in binds or []:
            stack.enter_context(Bind(Path(src), dst)).mount(mounted.fd)
        if chroot:
            # Enter last so callbacks resolve paths after the chroot unwinds.
            stack.enter_context(_chroot(target))
        yield Path("/") if chroot else target


@contextmanager
def snapshot_root(
    lower: Sequence[str],
    *,
    out: Path | None = None,
    readonly: bool = False,
    apivfs: bool = False,
    binds: Sequence[tuple[str | Path, str | Path]] | None = None,
    chroot: bool = False,
) -> Generator[storage.Root]:
    """Restore the snapshot stores `lower` and mount the root at `BUILDROOT`.

    With `out`, capture the root into `out` when the body returns, with modification times clamped to
    `SOURCE_DATE_EPOCH`.
    """
    with storage.root(uapi16.Snapshot(lower), readonly=readonly) as restored:
        # capture() reads the root after the unmount, so a process that still writes into it must fail
        # the unmount.
        with rootfs(
            BUILDROOT,
            bind=restored.path,
            apivfs=apivfs,
            binds=binds,
            chroot=chroot,
            strict_unmount=out is not None,
        ):
            yield restored
        if out is not None:
            storage.capture(restored, out, lower, epoch=int(os.environ["SOURCE_DATE_EPOCH"]))
