"""Prepare and transfer a staged root filesystem without following links."""

import os
import pathlib
import stat


_PERMISSION_PRESETS = {
    "desktop": {
        "/etc/": (0, 0, "755"),
        "/usr/bin/resizefs": (0, 0, "755"),
        "/usr/bin/zswap-arm-ctrl": (0, 0, "755"),
        "/usr/bin/pacman-init": (0, 0, "755"),
        "/usr/bin/oemcleanup": (0, 0, "755"),
        "/etc/polkit-1/rules.d": (0, 0, "750"),
        "/etc/sudoers.d": (0, 0, "750"),
        "/usr/lib": (0, 0, "755"),
        "/usr/bin": (0, 0, "755"),
        "/usr/share": (0, 0, "755"),
        "/usr": (0, 0, "755"),
        "/home/beryl/.config/autostart/org.beryllium.bakery.desktop": (
            1001,
            1001,
            "755",
        ),
        "/home/beryl/Desktop/org.beryllium.bakery.desktop": (1001, 1001, "755"),
        "/home/beryl/": (1001, 1001, "750"),
        "/home": (0, 0, "755"),
    },
    "headless": {
        "/etc/": (0, 0, "755"),
        "/usr/bin/resizefs": (0, 0, "755"),
        "/usr/bin/zswap-arm-ctrl": (0, 0, "755"),
        "/usr/bin/pacman-init": (0, 0, "755"),
        "/usr/bin/oemcleanup": (0, 0, "755"),
        "/etc/polkit-1/rules.d": (0, 0, "750"),
        "/etc/sudoers.d": (0, 0, "750"),
        "/usr/lib": (0, 0, "755"),
        "/usr/bin": (0, 0, "755"),
        "/usr/share": (0, 0, "755"),
        "/usr": (0, 0, "755"),
        "/home/beryl/": (1001, 1001, "750"),
        "/home": (0, 0, "755"),
    },
    "k1": {
        "/etc/": (0, 0, "755"),
        "/usr/bin/resizefs": (0, 0, "755"),
        "/usr/bin/zswap-arm-ctrl": (0, 0, "755"),
        "/usr/bin/oemcleanup": (0, 0, "755"),
        "/etc/polkit-1/rules.d": (0, 0, "750"),
        "/etc/sudoers.d": (0, 0, "750"),
        "/usr/lib": (0, 0, "755"),
        "/usr/bin": (0, 0, "755"),
        "/usr": (0, 0, "755"),
        "/home/beryl/.config/autostart/org.beryllium.bakery.desktop": (
            1001,
            1001,
            "755",
        ),
        "/home/beryl/Desktop/org.beryllium.bakery.desktop": (1001, 1001, "755"),
        "/home/beryl/": (1001, 1001, "750"),
        "/home": (0, 0, "755"),
    },
    "jupiter": {
        "/etc/": (0, 0, "755"),
        "/usr/bin/resizefs": (0, 0, "755"),
        "/usr/bin/zswap-arm-ctrl": (0, 0, "755"),
        "/usr/bin/oemcleanup": (0, 0, "755"),
        "/etc/polkit-1/rules.d": (0, 0, "750"),
        "/etc/sudoers.d": (0, 0, "750"),
        "/usr/lib": (0, 0, "755"),
        "/usr/bin": (0, 0, "755"),
        "/usr/share": (0, 0, "755"),
        "/usr": (0, 0, "755"),
        "/home/beryl/.config/autostart/org.beryllium.bakery.desktop": (
            1001,
            1001,
            "755",
        ),
        "/home/beryl/Desktop/org.beryllium.bakery.desktop": (1001, 1001, "755"),
        "/home/beryl/": (1001, 1001, "750"),
        "/home": (0, 0, "755"),
    },
    "plasma": {
        "/etc/": (0, 0, "755"),
        "/usr/bin/resizefs": (0, 0, "755"),
        "/usr/bin/zswap-arm-ctrl": (0, 0, "755"),
        "/usr/share/libalpm/hooks/50-gdm-no-gnome.hook": (0, 0, "755"),
        "/usr/bin/pacman-init": (0, 0, "755"),
        "/usr/bin/oemcleanup": (0, 0, "755"),
        "/etc/polkit-1/rules.d": (0, 0, "750"),
        "/etc/sudoers.d": (0, 0, "750"),
        "/usr/lib": (0, 0, "755"),
        "/usr/bin": (0, 0, "755"),
        "/usr/share": (0, 0, "755"),
        "/usr": (0, 0, "755"),
        "/home/beryl/.config/autostart/org.beryllium.bakery.desktop": (
            1001,
            1001,
            "755",
        ),
        "/home/beryl/Desktop/org.beryllium.bakery.desktop": (1001, 1001, "755"),
        "/home/beryl/": (1001, 1001, "750"),
        "/home": (0, 0, "755"),
    },
}


def permission_map(preset):
    """Return a fresh permission mapping for a named legacy preset."""
    try:
        permissions = _PERMISSION_PRESETS[preset]
    except (KeyError, TypeError):
        raise ValueError("unknown permission preset: {!r}".format(preset)) from None
    return dict(permissions)


def _check_directory(path):
    path = pathlib.Path(path)
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise FileNotFoundError("root directory does not exist: {}".format(path))
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("root is not a real directory: {}".format(path))
    return path


def _parts(value, *, absolute=False):
    if not isinstance(value, str) or not value or "\x00" in value:
        raise ValueError("path must be a non-empty string")
    if absolute:
        if not value.startswith("/") or value.startswith("//"):
            raise ValueError("path has the wrong absolute form: {!r}".format(value))
        raw_parts = value[1:].split("/")
    else:
        if value.startswith("/"):
            raise ValueError("path has the wrong absolute form: {!r}".format(value))
        raw_parts = value.split("/")
    parts = tuple(part for part in raw_parts if part)
    if not parts or any(part in (".", "..") for part in parts):
        raise ValueError("unsafe path: {!r}".format(value))
    return parts


def _root_path(root, relative, *, allow_final_symlink=False, missing_ok=False):
    """Locate a root-relative path without accepting symlink ancestors."""
    root = _check_directory(root)
    parts = _parts(relative)
    current = root
    for index, part in enumerate(parts):
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            if missing_ok:
                return None
            raise
        final = index == len(parts) - 1
        if stat.S_ISLNK(info.st_mode):
            if not (final and allow_final_symlink):
                raise ValueError("symlink in confined path: {}".format(current))
        elif not final and not stat.S_ISDIR(info.st_mode):
            raise ValueError("non-directory path component: {}".format(current))
    return current


def _ensure_directory(root, parts):
    root = _check_directory(root)
    current = root
    for part in parts:
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            current.mkdir(mode=0o755)
            info = current.lstat()
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError(
                "destination component is not a real directory: {}".format(current)
            )
    return current


def _source_path(root, relative, *, expected="file", missing_ok=False):
    root = _check_directory(root)
    parts = _parts(relative)
    current = root
    for index, part in enumerate(parts):
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            if missing_ok:
                return None
            raise
        if stat.S_ISLNK(info.st_mode):
            raise ValueError("symlink in source path: {}".format(current))
        final = index == len(parts) - 1
        if not final and not stat.S_ISDIR(info.st_mode):
            raise ValueError("non-directory source component: {}".format(current))
    if expected == "file" and not stat.S_ISREG(info.st_mode):
        raise ValueError("source is not a regular file: {}".format(current))
    if expected == "directory" and not stat.S_ISDIR(info.st_mode):
        raise ValueError("source is not a real directory: {}".format(current))
    return current


def _permission_values(value):
    if not isinstance(value, (tuple, list)) or len(value) != 3:
        raise ValueError("permission value must be (uid, gid, mode)")
    uid, gid, mode = value
    try:
        uid = int(uid)
        gid = int(gid)
    except (TypeError, ValueError):
        raise ValueError("permission owner IDs must be integers") from None
    if uid < 0 or gid < 0 or not isinstance(mode, str):
        raise ValueError("invalid permission owner or mode")
    if not mode or any(character not in "01234567" for character in mode):
        raise ValueError("permission mode must be octal")
    return uid, gid, int(mode, 8)


def _set_metadata(path, info, uid, gid, mode):
    owner_changed = info.st_uid != uid or info.st_gid != gid
    if owner_changed:
        os.chown(path, uid, gid, follow_symlinks=False)
    if not stat.S_ISLNK(info.st_mode) and (
        owner_changed or stat.S_IMODE(info.st_mode) != mode
    ):
        os.chmod(path, mode, follow_symlinks=False)


def _apply_overlay_ownership(path, uid, gid):
    info = path.lstat()
    if info.st_uid != uid or info.st_gid != gid:
        os.chown(path, uid, gid, follow_symlinks=False)
    if stat.S_ISDIR(info.st_mode):
        with os.scandir(path) as entries:
            children = [pathlib.Path(entry.path) for entry in entries]
        for child in children:
            _apply_overlay_ownership(child, uid, gid)


def fix_permissions(root, permissions, *, strict=False, overlay_ownership=False):
    """Apply explicit modes; recurse ownership only on the pre-pacstrap overlay."""
    root = _check_directory(root)
    for key, value in permissions.items():
        if not isinstance(key, str):
            raise ValueError("permission paths must be strings")
        recursive = key.endswith("/")
        relative = key.rstrip("/")
        if not relative.startswith("/"):
            raise ValueError("permission paths must be root-relative absolute paths")
        parts = _parts(relative, absolute=True)
        uid, gid, mode = _permission_values(value)
        path = _root_path(
            root,
            "/".join(parts),
            allow_final_symlink=True,
            missing_ok=not strict,
        )
        if path is None:
            continue
        if recursive and overlay_ownership:
            _apply_overlay_ownership(path, uid, gid)
        _set_metadata(path, path.lstat(), uid, gid, mode)


def _remove_entry(root, relative):
    path = _root_path(root, relative, allow_final_symlink=True, missing_ok=True)
    if path is None:
        return
    info = path.lstat()
    if stat.S_ISDIR(info.st_mode):
        path.rmdir()
    else:
        path.unlink()


def _ensure_parent(root, relative):
    parts = _parts(relative)
    return _ensure_directory(root, parts[:-1]), parts[-1]


def _write_text(root, relative, text, mode=0o644):
    parent, leaf = _ensure_parent(root, relative)
    destination = parent / leaf
    try:
        info = destination.lstat()
    except FileNotFoundError:
        info = None
    if info is not None and not stat.S_ISREG(info.st_mode):
        raise ValueError(
            "refusing to write through non-regular destination: {}".format(destination)
        )
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(destination, flags, mode)
    try:
        os.fchmod(descriptor, mode)
        with os.fdopen(descriptor, "w", encoding="utf-8", closefd=False) as stream:
            stream.write(text)
    finally:
        os.close(descriptor)


def _copy_xattrs(source, destination, *, descriptors=False):
    # Capabilities and ACLs must be restored after chown/chmod, which can clear them.
    options = {} if descriptors else {"follow_symlinks": False}
    source_names = set(os.listxattr(source, **options))
    destination_names = set(os.listxattr(destination, **options))
    for name in destination_names - source_names:
        os.removexattr(destination, name, **options)
    # Apply capabilities last, after ACLs that can alter permissions.
    for name in sorted(
        source_names, key=lambda item: (item == "security.capability", item)
    ):
        os.setxattr(destination, name, os.getxattr(source, name, **options), **options)


def _copy_file(source, destination, info, *, owner=None):
    source_fd = os.open(source, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    destination_fd = None
    try:
        source_info = os.fstat(source_fd)
        if not stat.S_ISREG(source_info.st_mode):
            raise ValueError("source changed type during copy: {}".format(source))
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
        destination_fd = os.open(destination, flags, stat.S_IMODE(info.st_mode))
        while True:
            block = os.read(source_fd, 1024 * 1024)
            if not block:
                break
            view = memoryview(block)
            while view:
                written = os.write(destination_fd, view)
                view = view[written:]
        destination_info = os.fstat(destination_fd)
        uid, gid = owner or (source_info.st_uid, source_info.st_gid)
        if (destination_info.st_uid, destination_info.st_gid) != (uid, gid):
            os.fchown(destination_fd, uid, gid)
        os.fchmod(destination_fd, stat.S_IMODE(source_info.st_mode))
        _copy_xattrs(source_fd, destination_fd, descriptors=True)
    finally:
        os.close(source_fd)
        if destination_fd is not None:
            os.close(destination_fd)


def _copy_entry(source, destination_root, relative, *, owner=None):
    source_info = source.lstat()
    uid, gid = owner or (source_info.st_uid, source_info.st_gid)
    parts = _parts(relative)
    parent = _ensure_directory(destination_root, parts[:-1])
    destination = parent / parts[-1]
    if pathlib.Path(os.path.abspath(source)) == pathlib.Path(
        os.path.abspath(destination)
    ):
        raise ValueError("source and destination are the same path")
    try:
        destination_info = destination.lstat()
    except FileNotFoundError:
        destination_info = None

    if stat.S_ISDIR(source_info.st_mode):
        if destination_info is not None and not stat.S_ISDIR(destination_info.st_mode):
            raise ValueError(
                "refusing to traverse non-directory destination: {}".format(destination)
            )
        if destination_info is None:
            destination.mkdir(mode=0o700)
        with os.scandir(source) as entries:
            children = sorted(
                (pathlib.Path(entry.path) for entry in entries),
                key=lambda path: path.name,
            )
        for child in children:
            _copy_entry(
                child, destination_root, "/".join(parts + (child.name,)), owner=owner
            )
        # A skeleton merge must not reset an existing private directory's metadata.
        if owner is not None and destination_info is not None:
            return
        copied_info = destination.lstat()
        _set_metadata(
            destination,
            copied_info,
            uid,
            gid,
            stat.S_IMODE(source_info.st_mode),
        )
        _copy_xattrs(source, destination)
        return

    if stat.S_ISLNK(source_info.st_mode):
        if destination_info is not None:
            if stat.S_ISDIR(destination_info.st_mode):
                raise ValueError(
                    "refusing to replace destination directory: {}".format(destination)
                )
            destination.unlink()
        os.symlink(os.readlink(source), destination)
        copied_info = destination.lstat()
        _set_metadata(
            destination,
            copied_info,
            uid,
            gid,
            stat.S_IMODE(source_info.st_mode),
        )
        _copy_xattrs(source, destination)
        return

    if not stat.S_ISREG(source_info.st_mode):
        raise ValueError("unsupported source file type: {}".format(source))
    if destination_info is not None and not stat.S_ISREG(destination_info.st_mode):
        raise ValueError(
            "refusing to write through non-regular destination: {}".format(destination)
        )
    if (
        owner is not None
        and destination_info is not None
        and destination_info.st_nlink > 1
    ):
        destination.unlink()
    _copy_file(source, destination, source_info, owner=owner)


def copy_tree(source, destination, *, owner=None):
    """Merge a tree's contents without following source or destination links."""
    source = _check_directory(source)
    destination = _check_directory(destination)
    source_absolute = pathlib.Path(os.path.abspath(source))
    destination_absolute = pathlib.Path(os.path.abspath(destination))
    if (
        source_absolute == destination_absolute
        or source_absolute in destination_absolute.parents
        or destination_absolute in source_absolute.parents
    ):
        raise ValueError("source and destination trees must not overlap")
    with os.scandir(source) as entries:
        children = sorted(
            (pathlib.Path(entry.path) for entry in entries), key=lambda path: path.name
        )
    for child in children:
        _copy_entry(child, destination, child.name, owner=owner)


def _resolve_link(root, link_parts, target):
    absolute = target.startswith("/")
    resolved = [] if absolute else list(link_parts[:-1])
    pending = [part for part in target.split("/") if part]
    seen = set()
    while pending:
        part = pending.pop(0)
        if part == ".":
            continue
        if part == "..":
            if not resolved:
                raise ValueError("symlink escapes staged root: {}".format(target))
            resolved.pop()
            continue
        candidate = root.joinpath(*resolved, part)
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            # Missing guest paths are valid, but keep processing '..' to reject escapes.
            resolved.append(part)
            continue
        if stat.S_ISLNK(info.st_mode):
            marker = tuple(resolved + [part])
            if marker in seen:
                raise ValueError("symlink loop in staged root: {}".format(candidate))
            seen.add(marker)
            next_target = os.readlink(candidate)
            if next_target.startswith("/"):
                resolved = []
            pending = [item for item in next_target.split("/") if item] + pending
        else:
            if pending and not stat.S_ISDIR(info.st_mode):
                raise ValueError(
                    "non-directory symlink target component: {}".format(candidate)
                )
            resolved.append(part)
    return root.joinpath(*resolved)


def validate_symlinks(root):
    """Require staged links to stay confined; permit absent guest targets."""
    root = _check_directory(root)

    def visit(directory, relative):
        with os.scandir(directory) as entries:
            children = sorted(
                (pathlib.Path(entry.path) for entry in entries),
                key=lambda path: path.name,
            )
        for child in children:
            info = child.lstat()
            child_relative = relative + (child.name,)
            if stat.S_ISLNK(info.st_mode):
                _resolve_link(root, child_relative, os.readlink(child))
            elif stat.S_ISDIR(info.st_mode):
                visit(child, child_relative)

    visit(root, ())


def _read_packages(path):
    packages = []
    for line in path.read_text(encoding="utf-8").splitlines():
        package = line.strip()
        if package and not package.startswith("#"):
            packages.append(package)
    return packages


def _clear_machine_ids(root):
    _remove_entry(root, "etc/machine-id")
    _remove_entry(root, "var/lib/dbus/machine-id")


def _copy_skel_to_users(root):
    passwd = _root_path(root, "etc/passwd", missing_ok=True)
    if passwd is None:
        return
    if not stat.S_ISREG(passwd.lstat().st_mode):
        raise ValueError("staged passwd is not a regular file")
    skel = _root_path(root, "etc/skel", missing_ok=True)
    if skel is None:
        return
    if not stat.S_ISDIR(skel.lstat().st_mode):
        raise ValueError("staged skel is not a real directory")
    users = []
    for line in passwd.read_text(encoding="utf-8").splitlines():
        fields = line.split(":")
        if len(fields) < 7:
            continue
        username = fields[0]
        try:
            uid = int(fields[2])
            gid = int(fields[3])
        except ValueError:
            continue
        if (
            1000 < uid < 2000
            and 0 <= gid < 4294967295
            and username not in ("", ".", "..")
            and "/" not in username
            and "\x00" not in username
        ):
            users.append((username, uid, gid))
    for username, uid, gid in users:
        existing = _root_path(root, "home/" + username, missing_ok=True)
        home = _ensure_directory(root, ("home", username))
        if existing is None:
            _set_metadata(home, home.lstat(), uid, gid, 0o750)
        copy_tree(skel, home, owner=(uid, gid))


def _apply_replacements(ctx):
    for source_name, destination_name in ctx.profile.replacements:
        source = _source_path(ctx.config, source_name, expected="file")
        _copy_entry(source, ctx.stage, destination_name)


def _protect_accounts(stage):
    # Git cannot represent private modes on overlay files.
    for name in ("shadow", "gshadow", "shadow-", "gshadow-"):
        path = _root_path(stage, "etc/" + name, missing_ok=True)
        if path is not None:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError(f"unsafe account file: {path}")
            _set_metadata(path, info, 0, 0, stat.S_IMODE(info.st_mode) & 0o600)


def prepare(ctx):
    """Stage overlay and packages, then apply image-specific rootfs adjustments."""
    stage = _check_directory(ctx.stage)
    config = _check_directory(ctx.config)
    profile = ctx.profile
    permissions = profile.permissions
    if isinstance(permissions, str):
        permissions = permission_map(permissions)
    if not isinstance(permissions, dict):
        raise ValueError("profile permissions must be a preset name or mapping")

    overlay = _source_path(config, "alarmimg", expected="directory", missing_ok=True)
    if overlay is not None:
        copy_tree(overlay, stage)
    fix_permissions(stage, permissions, strict=False, overlay_ownership=True)
    _protect_accounts(stage)

    packages_path = _source_path(config, "packages." + profile.arch)
    pacman_conf = _source_path(config, "pacman.conf." + profile.arch)
    packages = _read_packages(packages_path)
    ctx.run(
        [
            "pacstrap",
            "-c",
            "-C",
            str(pacman_conf),
            "-M",
            "-G",
            str(stage),
        ]
        + packages
    )

    ctx._assert_no_mounts_below(stage)
    _clear_machine_ids(stage)
    if (
        isinstance(profile.permissions, str)
        and _root_path(
            stage, "usr/bin/zswap-arm-ctrl", missing_ok=True, allow_final_symlink=True
        )
        is None
    ):
        permissions = permissions.copy()
        permissions.pop("/usr/bin/zswap-arm-ctrl", None)
    fix_permissions(stage, permissions, strict=True)
    _copy_skel_to_users(stage)
    _write_text(stage, "version", "Beryllium OS {}\n".format(ctx.version))
    _apply_replacements(ctx)
    _protect_accounts(stage)
    validate_symlinks(stage)


def measure(ctx):
    """Return the staged tree's allocated size in KiB."""
    output = ctx.run(
        ["du", "-s", "--exclude=proc", "--", str(_check_directory(ctx.stage))],
        capture=True,
    )
    if not isinstance(output, str):
        raise ValueError("du did not return text output")
    fields = output.split()
    if not fields:
        raise ValueError("du returned no size")
    try:
        size = int(fields[0])
    except ValueError:
        raise ValueError("du returned an invalid size") from None
    if size < 0:
        raise ValueError("du returned a negative size")
    return size


def transfer(ctx):
    """Copy the staged tree onto the mounted root without following destination links."""
    copy_tree(ctx.stage, ctx.root)
