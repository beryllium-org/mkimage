<div align="center">

# MKImage V2

**The object-oriented Arch System Image builder**

![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white)
![Linux](https://img.shields.io/badge/host-Linux-24292f?style=flat-square&logo=linux&logoColor=white)
![Targets](https://img.shields.io/badge/targets-AArch64%20%7C%20RISC--V-1793d1?style=flat-square)
[![License](https://img.shields.io/badge/license-GPLv3-288462?style=flat-square)](LICENSE)

[Board profiles](https://github.com/beryllium-org/images) · [First build](#first-build) · [Profile API](#profile-api) · [VM validation](docs/vm-validation.md)

</div>

MKImage builds flashable Arch-based system images from Python board profiles. It installs packages with `pacstrap`, lays out a disk image, writes firmware, configures the bootloader and publishes a raw or xz-compressed image. The [Beryllium OS images repository](https://github.com/beryllium-org/images) supplies the boards, packages and filesystem overlays.

## First build

> [!WARNING]
> Build inside a disposable Linux VM with a private filesystem, no host shares, no credentials and no physical devices passed through. Profiles and hooks execute Python **even during planning**. Review them first. A chroot is not a sandbox.

Use Python 3.11 or newer. The builder uses the standard library. The guest needs `pacstrap`, `arch-chroot`, loop support, `parted`, `sfdisk`, filesystem tools for the selected board and `xz` for compression. For cross-architecture builds, register the target's static QEMU interpreter through `binfmt_misc` before building.

With `mkimage/` and `images/` checked out side by side, run these from `mkimage/` as an ordinary user:

```bash
board=../images/opi-rv2
./mkimage.py --check -c "$board"
./mkimage.py --plan -c "$board"
```

`--check` validates the profile and inputs. `--plan --json` prints the plan for tooling without creating a disk. To execute it in the guest, give each attempt its own workspace:

```bash
build=$(mktemp -d /var/tmp/mkimage.XXXXXXXX)
mkdir -m 700 "$build/work" "$build/out"
sudo ./mkimage.py -c "$board" -w "$build/work" -o "$build/out" -ff
ls -lh "$build/out"
```

Work and output must be separate, existing directories owned by root or the user invoking `sudo`. Only work must be empty. Paths like `~/BUILD`, `/tmp/BUILD` and `/mnt/Array/BUILD` are fine. Use a directory inside a mount, not the mountpoint itself. Avoid symlinks and group/world write permissions. The private run directory remains root-owned.

You can reuse `~/Images` for output. MKImage warns and atomically replaces a same-name regular file without prompting. It refuses symlinks and leaves unrelated files alone. New `.img` and `.img.xz` files belong to the invoking user's UID and GID under `sudo`, or to root when run directly as root.

### Follow a build

On a terminal, the live display shows the running command, recent output, elapsed time and completed stages. The bar counts stages, not estimated time. A failed stage leaves its diagnostics visible.

| Option | Effect |
| --- | --- |
| `--progress plain` | Stream full command logs instead of redrawing the terminal. |
| `--ci` | Use CI settings and plain logs. Redirected stderr and `TERM=dumb` also select plain logs. |
| `NO_COLOR=1` | Keep live updates without colour. |
| `-ff` | Use faster xz compression. |
| `-x` | Publish an uncompressed disk image. |

## Profile API

Each board directory exports a `profile` object from `profile.py`. The disk and boot recipes are independent. For example, the [Orange Pi RV2](https://github.com/beryllium-org/images/blob/main/opi-rv2/profile.py) uses `k1()` to place firmware in four named partitions, then `update()` to generate the boot menu. The [Rock 4C+](https://github.com/beryllium-org/images/blob/main/rock4c-plus-image/profile.py) uses `rock4()` for three fixed-offset writes and `extlinux()` for a direct boot entry.

| Object | Responsibility |
| --- | --- |
| `Profile` | Architecture, edition, image name, filesystems and board-specific inputs. |
| `Disk`, `Part`, `Write` | Partition geometry, flags, firmware offsets and named targets. |
| `Boot` | GRUB, direct extlinux configuration or `u-boot-update`. |
| `Hook` | Board code at the staged, mounted or configured phase. |
| `Metadata` | Device-specific information attached to compressed artifacts. |

See the [public API](mkimg/__init__.py), [disk and boot recipes](mkimg/recipes.py) and [validation rules](mkimg/plan.py). Legacy `profiledef` files are reference material only. V2 never falls back to the old builder.

## Validation and release

Follow the [VM validation gates](docs/vm-validation.md) before publishing. The [images workflow](https://github.com/beryllium-org/images/blob/main/.github/workflows/build.yml) selects release targets. A successful build establishes neither firmware compatibility nor a hardware boot.

[GNU General Public License v3](LICENSE)
