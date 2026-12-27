<div align="center">

# MKImage V2

**The object-oriented Arch System Image builder**

![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white)
![Linux](https://img.shields.io/badge/host-Linux-24292f?style=flat-square&logo=linux&logoColor=white)
![Targets](https://img.shields.io/badge/targets-AArch64%20%7C%20RISC--V-1793d1?style=flat-square)
[![License](https://img.shields.io/badge/license-GPLv3-288462?style=flat-square)](LICENSE)

[Board profiles](https://github.com/beryllium-org/images) · [Building an image](#building-an-image) · [Adding a board](#adding-a-board)

</div>

We use MKImage to build the ARM and RISC-V images for Beryllium OS. The builder lives here. The package lists, filesystem overlays and bootloader files for each board live in [images](https://github.com/beryllium-org/images).

## Building an image

With `mkimage` and `images` checked out next to each other, run this from `mkimage/` to build an uncompressed image for the Orange Pi RV2:

```bash
mkdir -p ~/BUILD ~/Images
sudo ./mkimage.py -c ../images/opi-rv2 -w ~/BUILD -o ~/Images -x
```

The result is `~/Images/Beryllium-RISCV64-OPI-RV2-<date>.img`. If you build it again on the same day, MKImage prints a warning and replaces the old image once the new one is ready. Under `sudo`, the finished image belongs to you.

`-w` needs an empty directory with room for both the unpacked system and the disk image. You can reuse `-o` across builds. Both directories must belong to you or root and must not be group or world writable. If you're building on another drive, use a directory on it (e.g. `/mnt/Array/BUILD`) rather than the mountpoint itself. Neither path can contain symlinks.

Leave out `-x` for an `.img.xz` compressed with `xz -9e`, or use `-ff` for `xz -1` while testing.

### Dependencies

You'll need Linux with loop device support, Python 3.11 or newer, `arch-install-scripts`, `util-linux`, `parted` and the filesystem tools your board uses (`btrfs-progs`, `e2fsprogs` or `dosfstools`). Some disk layouts also need `sgdisk`. Install `xz` for compressed images.

If the host can't run the target binaries natively, register the appropriate static QEMU interpreter with `binfmt_misc`. For the RV2 example on an x86 or ARM host, that's `qemu-riscv64-static`.

### Checking a profile

```bash
./mkimage.py -c ../images/opi-rv2 --check
./mkimage.py -c ../images/opi-rv2 --plan
```

`--check` validates the profile and its inputs. `--plan` shows what MKImage would build. Add `--json` for scripts. Both commands load `profile.py` as Python, so only use profiles you trust. Neither needs root.

For full command output, use `--progress plain`. MKImage also switches to plain logs with `--ci`, when you redirect stderr or when `TERM=dumb`. Set `NO_COLOR=1` to keep the live display without colour.

## Adding a board

Start with a board that boots the same way. Copy its directory in `images/` and edit the `profile` object in `profile.py`. V2 ignores the old `profiledef` file.

The disk layout and boot menu are separate choices. For example:

- The [Orange Pi RV2](https://github.com/beryllium-org/images/blob/main/opi-rv2/profile.py) uses `k1()` to write `bootinfo_sd.bin` at the start of the image and put the rest of the firmware in four partitions. `update()` supplies the settings for `u-boot-update`.
- The [Rock 4C+](https://github.com/beryllium-org/images/blob/main/rock4c-plus-image/profile.py) uses `rock4()` to write `idbloader.img`, `uboot.img` and `trust.img` at fixed offsets. `extlinux()` writes the boot entry directly.

Check [recipes.py](mkimg/recipes.py) for an existing layout before writing your own. If you need a custom one, `Disk` describes the partition table, `Part` defines a partition and `Write` puts a firmware file at a byte offset or in a named partition. The [profile definitions](mkimg/plan.py) list the available fields and defaults.

To include the board in release builds, add its directory name to the appropriate architecture list in the [images workflow](https://github.com/beryllium-org/images/blob/main/.github/workflows/build.yml).

[GNU General Public License v3](LICENSE)
