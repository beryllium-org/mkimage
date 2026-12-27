"""Configure boot loaders inside the mounted image root."""

from . import filesystems
from .runtime import inside


def _ensure_dir(ctx, relative):
    target = inside(ctx.root, relative)
    target.mkdir(parents=True, exist_ok=True)
    return target


def _root_uuid(ctx):
    value = ctx.uuids.get("root")
    if not isinstance(value, str) or not value:
        raise ValueError("root filesystem UUID is unavailable")
    if value.startswith("UUID="):
        value = value[5:]
    if not value or any(char.isspace() for char in value):
        raise ValueError("root filesystem UUID is malformed")
    return value


def _check_paths(ctx, relatives):
    for relative in relatives:
        inside(ctx.root, relative)


def _write_extlinux(ctx, boot):
    _ensure_dir(ctx, "boot/extlinux")
    target = inside(ctx.root, "boot/extlinux/extlinux.conf")
    root_uuid = _root_uuid(ctx)
    content = (
        boot.text
        + "    append root=UUID="
        + root_uuid
        + " "
        + boot.cmdline
        + boot.suffix
    )
    target.write_text(content, encoding="utf-8")


def _write_update_defaults(ctx, text):
    _ensure_dir(ctx, "etc/default")
    target = inside(ctx.root, "etc/default/u-boot")
    target.write_text(text, encoding="utf-8")


def _quoted_setting(value, key):
    if not isinstance(value, str) or "\n" in value or "\r" in value:
        raise ValueError(f"{key} must be a single-line string")
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'{key}="{escaped}"'


def _set_grub_setting(text, key, value, *, commented_default=None):
    setting = _quoted_setting(value, key)
    result = []
    replaced = False
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if stripped.startswith(key + "="):
            if not replaced:
                result.append(setting + "\n")
                replaced = True
            continue
        if commented_default is not None and stripped == commented_default:
            if not replaced:
                result.append(setting + "\n")
                replaced = True
            continue
        result.append(line)

    if not replaced:
        if result and not result[-1].endswith(("\n", "\r")):
            result[-1] += "\n"
        result.append(setting + "\n")
    return "".join(result)


def _write_grub_defaults(ctx, boot):
    _ensure_dir(ctx, "etc/default")
    target = inside(ctx.root, "etc/default/grub")
    content = target.read_text(encoding="utf-8") if target.exists() else ""
    content = _set_grub_setting(
        content,
        "GRUB_CMDLINE_LINUX_DEFAULT",
        boot.cmdline,
    )
    if boot.dtb:
        content = _set_grub_setting(
            content,
            "GRUB_DTB",
            boot.dtb,
            commented_default='# GRUB_DTB="path_to_dtb_file"',
        )
    target.write_text(content, encoding="utf-8")


def _grub_efi_directory(ctx):
    mountpoint = ctx.profile.boot_mount
    if not isinstance(mountpoint, str) or not mountpoint.startswith("/"):
        raise ValueError("boot_mount must be an absolute target path")
    relative = mountpoint.lstrip("/")
    inside(ctx.root, relative)
    return mountpoint.rstrip("/") or "/"


def _install_grub(ctx, boot):
    _write_grub_defaults(ctx, boot)
    _ensure_dir(ctx, "boot/grub")
    efi_directory = _grub_efi_directory(ctx)
    efi_relative = efi_directory.lstrip("/")
    efi_prefix = (efi_relative + "/") if efi_relative else ""
    _check_paths(
        ctx,
        (
            "boot/grub/grub.cfg",
            efi_prefix + "EFI/BOOT/BOOTAA64.EFI",
            efi_prefix + "EFI/Beryllium/grubaa64.efi",
        ),
    )
    ctx.chroot(
        [
            "grub-install",
            "--target=arm64-efi",
            "--efi-directory=" + efi_directory,
            "--removable",
            "--no-nvram",
            "--bootloader-id=Beryllium",
        ]
    )
    ctx.chroot(["grub-mkconfig", "-o", "/boot/grub/grub.cfg"])


def configure(ctx):
    """Apply boot writers in profile order, placing fstab before updaters."""
    profile_boot = ctx.profile.boot
    boots = profile_boot if isinstance(profile_boot, (tuple, list)) else (profile_boot,)
    if not boots:
        raise ValueError("profile has no boot configuration")
    if any(boot.kind not in ("extlinux", "update", "grub") for boot in boots):
        raise ValueError("profile contains an unsupported boot configuration")

    fstab_written = False
    for boot in boots:
        if boot.kind in ("update", "grub") and not fstab_written:
            filesystems.fstab(ctx)
            fstab_written = True

        if boot.kind == "extlinux":
            _write_extlinux(ctx, boot)
        elif boot.kind == "update":
            _write_update_defaults(ctx, boot.text)
            _check_paths(ctx, ("boot", "boot/extlinux/extlinux.conf"))
            ctx.chroot(["u-boot-update"])
        elif boot.kind == "grub":
            _install_grub(ctx, boot)

    if not fstab_written:
        filesystems.fstab(ctx)

