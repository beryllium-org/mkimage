"""Format verified image volumes, mount filesystems, and write fstab."""

from .runtime import inside


_BTRFS_SUBVOLUMES = ("@", "@home", "@log", "@pkg", "@.snapshots")
_BTRFS_MOUNTS = (
    ("home", "home", "compress=zstd,subvol=@home"),
    ("log", "var/log", "compress=zstd,subvol=@log"),
    ("pkg", "var/cache/pacman/pkg", "compress=zstd,subvol=@pkg"),
    ("snapshots", ".snapshots", "compress=zstd,subvol=@.snapshots"),
)


def _run_pinned(ctx, role, argv, *, capture=False):
    volume = ctx.volumes[role]
    volume.verify()
    return ctx.run(
        argv,
        capture=capture,
        pass_fds=(volume.fd,),
    )


def _uuid(ctx, role):
    value = ctx.uuids.get(role)
    if not isinstance(value, str) or not value or any(char.isspace() for char in value):
        raise ValueError(f"missing or malformed {role} filesystem UUID")
    if value.startswith("UUID="):
        value = value[5:]
    if not value:
        raise ValueError(f"missing or malformed {role} filesystem UUID")
    return "UUID=" + value


def _mountpoint(profile):
    mountpoint = profile.boot_mount
    if not isinstance(mountpoint, str) or not mountpoint.startswith("/"):
        raise ValueError("boot_mount must be an absolute target path")
    return mountpoint.rstrip("/") or "/"


def _ensure_dir(ctx, relative):
    target = inside(ctx.root, relative)
    target.mkdir(parents=True, exist_ok=True)
    return target


def _format(ctx, role, filesystem):
    volume = ctx.volumes[role]
    volume.verify()
    device = ctx.device(role)
    if role == "root":
        if filesystem == "btrfs":
            argv = ["mkfs.btrfs", "-f", "-L", "ROOTFS", device]
        elif filesystem == "ext4":
            argv = ["mkfs.ext4", "-F", "-L", "PRIMARY", device]
        else:
            raise ValueError(f"unsupported root filesystem: {filesystem}")
    elif filesystem == "ext4":
        argv = ["mkfs.ext4", "-F", "-L", "BOOT", device]
    elif filesystem == "fat12":
        argv = ["mkfs.fat", "-v", "-F12", "-n", "BOOT", device]
    elif filesystem == "fat32":
        argv = ["mkfs.fat", "-v", "-F32", "-n", "BOOT", device]
    else:
        raise ValueError(f"unsupported boot filesystem: {filesystem}")

    _run_pinned(ctx, role, argv)
    uuid = _run_pinned(
        ctx,
        role,
        ["blkid", "-s", "UUID", "-o", "value", device],
        capture=True,
    ).strip()
    if not uuid or any(char.isspace() for char in uuid):
        raise ValueError(f"blkid returned an invalid UUID for {role}")
    ctx.uuids[role] = uuid


def _create_btrfs_subvolumes(ctx):
    ctx.mount("root", "", options="subvolid=5")
    for name in _BTRFS_SUBVOLUMES:
        target = inside(ctx.root, name)
        ctx.run(["btrfs", "subvolume", "create", str(target)])
    ctx.unmount("")


def _mount_btrfs(ctx, profile):
    _create_btrfs_subvolumes(ctx)
    ctx.mount("root", "", options="compress=zstd,subvol=@")
    for _name, relative, options in _BTRFS_MOUNTS:
        _ensure_dir(ctx, relative)
        ctx.mount("root", relative, options=options)

    boot_relative = _mountpoint(profile).lstrip("/")
    if "boot" in ctx.volumes:
        _ensure_dir(ctx, boot_relative)
        ctx.mount("boot", boot_relative)


def _mount_ext4(ctx, profile):
    ctx.mount("root", "")
    boot_relative = _mountpoint(profile).lstrip("/")
    if "boot" in ctx.volumes:
        _ensure_dir(ctx, boot_relative)
        ctx.mount("boot", boot_relative)


def mount(ctx):
    """Format pinned root/boot volumes, record UUIDs, and mount them."""
    profile = ctx.profile
    if "root" not in ctx.volumes:
        raise ValueError("layout has no root volume")
    if profile.fs not in ("btrfs", "ext4"):
        raise ValueError(f"unsupported root filesystem: {profile.fs}")
    if "boot" in ctx.volumes and profile.boot_fs not in ("fat12", "fat32", "ext4"):
        raise ValueError(f"unsupported boot filesystem: {profile.boot_fs}")

    _format(ctx, "root", profile.fs)
    if "boot" in ctx.volumes:
        _format(ctx, "boot", profile.boot_fs)

    if profile.fs == "btrfs":
        _mount_btrfs(ctx, profile)
    else:
        _mount_ext4(ctx, profile)


def _btrfs_fstab_lines(root_uuid, net):
    net_option = ",_netdev" if net else ""
    return [
        f"{root_uuid} / btrfs rw,relatime,ssd,compress=zstd,space_cache=v2,subvol=/@{net_option} 0 0",
        f"{root_uuid} /.snapshots btrfs rw,relatime,ssd,discard=async,compress=zstd,space_cache=v2,subvol=/@.snapshots{net_option} 0 0",
        f"{root_uuid} /home btrfs rw,relatime,ssd,discard=async,compress=zstd,space_cache=v2,subvol=/@home{net_option} 0 0",
        f"{root_uuid} /var/cache/pacman/pkg btrfs rw,relatime,ssd,discard=async,compress=zstd,space_cache=v2,subvol=/@pkg{net_option} 0 0",
        f"{root_uuid} /var/log btrfs rw,relatime,ssd,discard=async,compress=zstd,space_cache=v2,subvol=/@log{net_option} 0 0",
    ]


def _boot_fstab_line(ctx):
    profile = ctx.profile
    boot_uuid = _uuid(ctx, "boot")
    mountpoint = _mountpoint(profile)
    filesystem = profile.boot_fs
    if filesystem in ("fat12", "fat32"):
        options = "rw,relatime,fmask=0022,dmask=0022,codepage=437,"
        if not profile.simple_vfat:
            options += "iocharset=ascii,"
        options += "shortname=mixed,utf8,errors=remount-ro"
        return f"{boot_uuid} {mountpoint} vfat {options} 0 2"
    if filesystem == "ext4":
        return f"{boot_uuid} {mountpoint} ext4 rw,relatime,errors=remount-ro 0 2"
    raise ValueError(f"unsupported boot filesystem: {filesystem}")


def fstab(ctx):
    """Write fstab using the UUIDs captured from verified image volumes."""
    profile = ctx.profile
    root_uuid = _uuid(ctx, "root")
    if profile.fs == "btrfs":
        lines = _btrfs_fstab_lines(root_uuid, profile.net)
    elif profile.fs == "ext4":
        options = "defaults,_netdev" if profile.net else "defaults"
        lines = [f"{root_uuid} / ext4 {options} 0 0"]
    else:
        raise ValueError(f"unsupported root filesystem: {profile.fs}")

    if not profile.net and "boot" in ctx.volumes:
        lines.append(_boot_fstab_line(ctx))

    etc_dir = inside(ctx.root, "etc")
    etc_dir.mkdir(parents=True, exist_ok=True)
    target = inside(ctx.root, "etc/fstab")
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
