from .plan import Boot, Disk, Part, Write


def _boot_and_root(
    boot_start,
    boot_end,
    boot_hint="fat32",
    boot_flags=("boot", "esp"),
    root_start=None,
):
    if root_start is None:
        root_start = boot_end
    return (
        Part("boot", boot_start, boot_end, hint=boot_hint, flags=boot_flags),
        Part("root", root_start, "100%", hint="root", label="primary"),
    )


def edk2(board, *, seed=None):
    if seed is None:
        seed = (
            "/usr/share/edk2/devel/"
            + board
            + "/"
            + board
            + "_UEFI_Release_latest.img"
        )
    return Disk(
        # The seed supplies p1; only its p2 boot and p3 root are added here.
        parts=_boot_and_root("9M", "32M"),
        seed=seed,
    )


def rockchip(end="528M"):
    return Disk(
        parts=_boot_and_root("16M", end),
        writes=(
            Write("idbloader.img", offset=64 * 512),
            Write("u-boot.itb", offset=16384 * 512),
        ),
    )


def plain():
    return Disk(parts=_boot_and_root("0%", "512M"))


def k1():
    return Disk(
        parts=(
            # Legacy mkpart flags target p1 (fsbl), not the FAT p5 partition.
            Part("fsbl", "128KiB", "384KiB", flags=("boot", "esp")),
            Part("env", "384KiB", "448KiB"),
            Part("opensbi", "1MiB", "2MiB"),
            Part("uboot", "2MiB", "4MiB"),
            Part("boot", "32M", "544M", hint="fat32"),
            Part("root", "544", "100%", hint="root", label="primary"),
        ),
        writes=(
            Write("FSBL.bin", target="fsbl"),
            Write("env.bin", target="env"),
            Write("fw_dynamic.itb", target="opensbi"),
            Write("u-boot.itb", target="uboot"),
        ),
        first_pass=4,
        early_writes=(Write("bootinfo_sd.bin", offset=0, boot_code=True),),
    )


def jupiter():
    return Disk(
        parts=_boot_and_root("32M", "544M"),
        writes=(
            Write("bootinfo_sd.bin", offset=0, boot_code=True),
            Write("FSBL.bin", offset=256 * 512),
            Write("u-boot-env-default.bin", offset=768 * 512),
            Write("u-boot-opensbi.itb", offset=1664 * 512),
        ),
    )


def sunxi():
    return Disk(
        parts=_boot_and_root("16M", "528M", boot_flags=("boot",)),
        table="msdos",
        writes=(Write("u-boot-sunxi-with-spl.bin", offset=8 * 1024),),
    )


def rock4():
    return Disk(
        # Preserve the client's literal `32Mib` start token.
        parts=_boot_and_root("32Mib", "544M"),
        writes=(
            Write("idbloader.img", offset=64 * 512),
            Write("uboot.img", offset=16384 * 512),
            Write("trust.img", offset=24576 * 512),
        ),
    )


def vim4():
    return Disk(
        parts=_boot_and_root(
            "16M", "528M", boot_hint="ext4", boot_flags=("boot",)
        ),
        table="msdos",
        writes=(
            # Keep bytes 442..511 untouched between these two copies.
            Write(
                "u-boot.bin.sd.bin.signed",
                offset=0,
                length=442,
                boot_code=True,
            ),
            Write(
                "u-boot.bin.sd.bin.signed",
                offset=512,
                source_offset=512,
            ),
        ),
    )


def grub(cmdline, dtb=""):
    return Boot(kind="grub", cmdline=cmdline, dtb=dtb)


def extlinux(text, cmdline, suffix=""):
    return Boot(kind="extlinux", text=text, cmdline=cmdline, suffix=suffix)


def update(text):
    return Boot(kind="update", text=text)
