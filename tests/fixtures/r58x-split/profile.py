from mkimg.plan import Disk, Part, Profile, Write
from mkimg.recipes import extlinux


profile = Profile(
    arch="aarch64",
    edition="Cinnamon",
    name="BredOS-ARM-r58x-{version}",
    fs="btrfs",
    boot_fs="fat32",
    boot_mount="/boot",
    disk=(
        Disk(
            name="boot",
            suffix="_BOOT",
            size_kib=150000,
            parts=(
                Part("boot", "16M", "150M", hint="fat32", flags=("boot", "esp")),
            ),
            writes=(
                Write("idbloader.img", offset=64 * 512),
                Write("u-boot.itb", offset=16384 * 512),
            ),
        ),
        Disk(
            name="rootfs",
            suffix="_ROOTFS",
            parts=(Part("root", "0%", "100%", hint="root", label="primary"),),
        ),
    ),
    boot=extlinux(
        text=(
            "label BredOS ARM\n"
            "    kernel /vmlinuz-linux-rockchip\n"
            "    initrd /initramfs-linux-rockchip.img\n"
            "    fdt /dtbs/rockchip/rk3588-blueberry-edge-v10-linux.dtb\n"
            "\n"
        ),
        cmdline=(
            "earlycon=uart8250,mmio32,0xfeb50000 console=ttyFIQ0 console=tty1 "
            "consoleblank=0 loglevel=0 panic=10 rootwait rw init=/sbin/init "
            "rootflags=subvol=@ rootfstype=btrfs cgroup_enable=cpuset "
            "cgroup_memory=1 cgroup_enable=memory swapaccount=1 "
            "irqchip.gicv3_pseudo_nmi=0 switolb=1 coherent_pool=2M"
        ),
    ),
)
