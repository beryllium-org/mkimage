from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
import re
import runpy

from .rootfs import permission_map


_PART_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\Z")
_POSITION = re.compile(
    r"([0-9]+(?:\.[0-9]+)?)(B|KB|MB|GB|TB|KiB|MiB|GiB|TiB|K|M|G|T|s)?\Z", re.IGNORECASE
)
_PERCENT = re.compile(r"([0-9]+(?:\.[0-9]+)?)%\Z")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_STAGES = (
    "prepare",
    "staged",
    "layout",
    "mount",
    "transfer",
    "mounted",
    "configure",
    "configured",
    "release",
    "publish",
)
_HOOK_STAGES = frozenset(("staged", "mounted", "configured"))
_SUPPORTED_ARCHES = frozenset(("aarch64", "armv7h", "riscv64"))
_HINT = re.compile(r"[A-Za-z0-9][A-Za-z0-9.+_-]*\Z")


def _sequence_tuple(value: object, field: str) -> tuple[object, ...]:
    if isinstance(value, (str, bytes, bytearray)):
        raise ValueError(f"{field} must be a sequence, not text or bytes")
    try:
        return tuple(value)  # type: ignore[arg-type]
    except TypeError as error:
        raise ValueError(f"{field} must be a sequence") from error


@dataclass(frozen=True)
class Part:
    name: str
    start: str
    end: str
    hint: str = ""
    flags: tuple[str, ...] = ()
    label: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "flags", _sequence_tuple(self.flags, "flags"))


@dataclass(frozen=True)
class Write:
    source: str | Path | bytes
    target: str = "disk"
    offset: int = 0
    source_offset: int = 0
    length: int | None = None
    boot_code: bool = False


@dataclass(frozen=True)
class Disk:
    parts: tuple[Part, ...]
    writes: tuple[Write, ...] = ()
    table: str = "gpt"
    seed: str | Path | None = None
    first_pass: int = 0
    early_writes: tuple[Write, ...] = ()
    name: str = "system"
    suffix: str = ""
    size_kib: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "parts", _sequence_tuple(self.parts, "parts"))
        object.__setattr__(self, "writes", _sequence_tuple(self.writes, "writes"))
        object.__setattr__(
            self, "early_writes", _sequence_tuple(self.early_writes, "early_writes")
        )


@dataclass(frozen=True)
class Boot:
    kind: str
    text: str = ""
    cmdline: str = ""
    suffix: str = ""
    dtb: str = ""


@dataclass(frozen=True)
class Metadata:
    match: str
    description: str
    duration: int = 160


@dataclass(frozen=True)
class Hook:
    stage: str
    name: str
    fn: object
    requires: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "requires", _sequence_tuple(self.requires, "hook requirements")
        )


@dataclass(frozen=True)
class Profile:
    arch: str
    edition: str
    name: str
    disk: Disk | tuple[Disk, ...]
    boot: Boot | tuple[Boot, ...]
    version_format: str = "%Y-%m-%d"
    fs: str = "btrfs"
    boot_fs: str = "fat32"
    boot_mount: str = "/boot"
    permissions: str | dict[str, object] = "desktop"
    simple_vfat: bool = False
    net: bool = False
    replacements: tuple[tuple[str, str], ...] = ()
    metadata: Metadata | None = None
    hooks: tuple[Hook, ...] = ()
    slack_kib: int = 0
    api: int = 2

    def __post_init__(self) -> None:
        if not isinstance(self.disk, Disk):
            object.__setattr__(self, "disk", _sequence_tuple(self.disk, "disk"))
        if not isinstance(self.boot, Boot):
            object.__setattr__(self, "boot", _sequence_tuple(self.boot, "boot"))
        replacements = _sequence_tuple(self.replacements, "replacements")
        object.__setattr__(
            self,
            "replacements",
            tuple(
                _sequence_tuple(replacement, "replacement")
                for replacement in replacements
            ),
        )
        object.__setattr__(self, "hooks", _sequence_tuple(self.hooks, "hooks"))
        if isinstance(self.permissions, dict):
            object.__setattr__(self, "permissions", dict(self.permissions))

    @property
    def disks(self) -> tuple[Disk, ...]:
        if isinstance(self.disk, Disk):
            return (self.disk,)
        if isinstance(self.disk, tuple):
            return self.disk
        return (self.disk,)  # type: ignore[return-value]


@dataclass(frozen=True)
class _WriteInfo:
    write: Write
    source_size: int
    effective_length: int
    source_path: str | None


def _fail(message: str) -> None:
    raise ValueError(message)


def _check_text(value: object, field: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        _fail(f"{field} must be text")
    if not allow_empty and not value:
        _fail(f"{field} must not be empty")
    if "\x00" in value:
        _fail(f"{field} contains a NUL byte")
    return value


def _check_name(value: object, field: str) -> str:
    text = _check_text(value, field)
    if text in (".", "..") or not _PART_NAME.fullmatch(text):
        _fail(f"unsafe {field}: {text!r}")
    return text


def _check_suffix(value: object, field: str, *, allow_empty: bool = True) -> str:
    text = _check_text(value, field, allow_empty=allow_empty)
    if "/" in text or "\\" in text or _CONTROL.search(text):
        _fail(f"unsafe {field}: {text!r}")
    if text in (".", ".."):
        _fail(f"unsafe {field}: {text!r}")
    return text


def _relative_parts(value: object, field: str) -> tuple[str, ...]:
    text = _check_text(value, field)
    if text.startswith(("/", "\\")) or "\\" in text or _CONTROL.search(text):
        _fail(f"unsafe {field} path: {text!r}")
    components = tuple(text.split("/"))
    if any(component in ("", ".", "..") for component in components):
        _fail(f"unsafe {field} path: {text!r}")
    return components


def _config_root(config: Path) -> Path:
    if not isinstance(config, Path):
        _fail("config must be a pathlib.Path")
    try:
        resolved = config.resolve(strict=True)
    except OSError as error:
        _fail(f"missing config path {config}: {error}")
    return resolved if resolved.is_dir() else resolved.parent


def _local_file(base: Path, value: str | Path, field: str) -> Path:
    raw = value.as_posix() if isinstance(value, Path) else value
    components = _relative_parts(raw, field)
    candidate = base.joinpath(*components)
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as error:
        _fail(f"missing {field} {raw!r}: {error}")
    try:
        resolved.relative_to(base)
    except ValueError:
        _fail(f"unsafe {field} path escapes config: {raw!r}")
    if not resolved.is_file():
        _fail(f"missing regular {field} file: {raw!r}")
    return resolved


def _seed_path(base: Path, seed: str | Path, *, host: bool) -> Path | None:
    raw = seed.as_posix() if isinstance(seed, Path) else seed
    text = _check_text(raw, "seed")
    path = Path(text)
    if path.is_absolute():
        allowed = Path("/usr/share/edk2/devel")
        if "\\" in text or _CONTROL.search(text) or ".." in path.parts:
            _fail(f"unsafe absolute seed path: {text!r}")
        try:
            relative = path.relative_to(allowed)
        except ValueError:
            _fail(f"unsafe absolute seed path: {text!r}")
        if not relative.parts or relative == Path("."):
            _fail(f"unsafe absolute seed path: {text!r}")
        if not host:
            return None
        try:
            resolved = path.resolve(strict=True)
            resolved.relative_to(allowed.resolve(strict=True))
        except (OSError, ValueError) as error:
            _fail(f"missing or unsafe host seed {text!r}: {error}")
    else:
        components = _relative_parts(text, "seed")
        local = base.joinpath(*components)
        if not host:
            return None
        try:
            resolved = local.resolve(strict=True)
            resolved.relative_to(base)
        except (OSError, ValueError) as error:
            _fail(f"missing or unsafe local seed {text!r}: {error}")
    if not resolved.is_file():
        _fail(f"seed is not a regular file: {text!r}")
    return resolved


def _position_value(value: str) -> int | None:
    percent = _PERCENT.fullmatch(value)
    if percent:
        amount = Decimal(percent.group(1))
        if amount > 100:
            _fail(f"partition percentage is over 100: {value!r}")
        return None
    match = _POSITION.fullmatch(value)
    if not match:
        _fail(f"invalid partition position: {value!r}")
    amount_text, unit = match.groups()
    if unit is None:
        return None
    factors = {
        "b": 1,
        "k": 1000,
        "kb": 1000,
        "m": 1000**2,
        "mb": 1000**2,
        "g": 1000**3,
        "gb": 1000**3,
        "t": 1000**4,
        "tb": 1000**4,
        "kib": 1024,
        "mib": 1024**2,
        "gib": 1024**3,
        "tib": 1024**4,
        "s": 512,
    }
    factor = factors[unit.lower()]
    try:
        return int(Decimal(amount_text) * factor)
    except InvalidOperation:
        _fail(f"invalid partition position: {value!r}")
    raise AssertionError("unreachable")


def _position_bound(value: str, disk_size: int | None) -> int | None:
    percent = _PERCENT.fullmatch(value)
    if percent:
        amount = Decimal(percent.group(1))
        if amount > 100:
            _fail(f"partition percentage is over 100: {value!r}")
        if amount == 0:
            return 0
        if disk_size is None:
            return None
        return int(Decimal(disk_size) * amount / 100)
    return _position_value(value)


def _part_extent(
    part: Part, disk_size: int | None = None
) -> tuple[int, int | None] | None:
    start = _position_bound(part.start, disk_size)
    end = _position_bound(part.end, disk_size)
    if start is not None and end is not None:
        if end <= start:
            _fail(f"partition {part.name!r} has empty or reversed bounds")
        return start, end
    start_pct = _PERCENT.fullmatch(part.start)
    end_pct = _PERCENT.fullmatch(part.end)
    if (
        start_pct
        and end_pct
        and Decimal(end_pct.group(1)) <= Decimal(start_pct.group(1))
    ):
        _fail(f"partition {part.name!r} has empty or reversed bounds")
    if start is not None:
        return start, end
    return None


def _source_size(
    base: Path, source: str | Path | bytes, field: str
) -> tuple[int, str | None]:
    if isinstance(source, bytes):
        return len(source), None
    if not isinstance(source, (str, Path)):
        _fail(f"{field} source must be bytes or a relative path")
    path_value = source.as_posix() if isinstance(source, Path) else source
    resolved = _local_file(base, path_value, field)
    return resolved.stat().st_size, path_value


def _write_info(base: Path, write: Write, field: str) -> _WriteInfo:
    if not isinstance(write, Write):
        _fail(f"{field} entries must be Write records")
    if not isinstance(write.target, str) or not write.target:
        _fail("write target must be 'disk' or a partition role")
    if write.target != "disk":
        _check_name(write.target, "write target")
    source_size, source_path = _source_size(base, write.source, field)
    for value, name in (
        (write.offset, "offset"),
        (write.source_offset, "source_offset"),
    ):
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            _fail(f"write {name} must be a non-negative integer")
    if write.length is not None and (
        isinstance(write.length, bool)
        or not isinstance(write.length, int)
        or write.length <= 0
    ):
        _fail("write length must be a positive integer or None")
    if not isinstance(write.boot_code, bool):
        _fail("write boot_code must be boolean")
    if write.source_offset >= source_size:
        _fail(f"write source bounds exceed source size ({source_size} bytes)")
    effective_length = (
        source_size - write.source_offset if write.length is None else write.length
    )
    if write.source_offset + effective_length > source_size:
        _fail(f"write source bounds exceed source size ({source_size} bytes)")
    return _WriteInfo(write, source_size, effective_length, source_path)


def _validate_permissions(permissions: object) -> None:
    if isinstance(permissions, str):
        if permissions not in ("desktop", "headless", "k1", "jupiter", "plasma"):
            _fail(f"unsupported permissions preset: {permissions!r}")
        return
    if not isinstance(permissions, dict):
        _fail("permissions must be a known preset or a legacy mapping")
    for path, values in permissions.items():
        text = _check_text(path, "permission path")
        if (
            text == "/"
            or not text.startswith("/")
            or "\\" in text
            or _CONTROL.search(text)
        ):
            _fail(f"unsafe permission path: {text!r}")
        components = text[1:].split("/")
        if any(component in (".", "..") for component in components):
            _fail(f"unsafe permission path: {text!r}")
        if any(not component for component in components[:-1]) or (
            not components[-1] and not text.endswith("/")
        ):
            _fail(f"unsafe permission path: {text!r}")
        if not isinstance(values, (tuple, list)) or len(values) != 3:
            _fail(f"permission entry {text!r} must contain uid, gid and mode")
        uid, gid, mode = values
        for owner in (uid, gid):
            if (
                isinstance(owner, bool)
                or not isinstance(owner, (int, str))
                or (isinstance(owner, int) and owner < 0)
                or (isinstance(owner, str) and not owner)
            ):
                _fail(f"permission entry {text!r} has an invalid uid or gid")
        if not isinstance(mode, str) or not mode or "\\x00" in mode or "/" in mode:
            _fail(f"permission entry {text!r} has an invalid mode")


def _validate_profile_fields(profile: Profile) -> None:
    if (
        isinstance(profile.api, bool)
        or not isinstance(profile.api, int)
        or profile.api != 2
    ):
        _fail("profile api must be 2")
    arch = _check_text(profile.arch, "architecture")
    if arch not in _SUPPORTED_ARCHES:
        _fail(f"unsupported architecture: {arch!r}")
    _check_text(profile.edition, "edition")
    name = _check_text(profile.name, "profile name")
    if (
        "{version}" not in name
        or "{" in name.replace("{version}", "")
        or "}" in name.replace("{version}", "")
    ):
        _fail("profile name must contain a literal {version} placeholder")
    if "/" in name or "\\" in name or _CONTROL.search(name):
        _fail(f"unsafe profile name: {name!r}")
    _check_text(profile.version_format, "version_format")
    if profile.fs not in ("btrfs", "ext4"):
        _fail(f"unsupported root filesystem: {profile.fs!r}")
    if profile.boot_fs not in ("fat12", "fat32", "ext4"):
        _fail(f"unsupported boot filesystem: {profile.boot_fs!r}")
    mount = _check_text(profile.boot_mount, "boot_mount")
    if (
        not mount.startswith("/")
        or mount == "/"
        or "\\" in mount
        or _CONTROL.search(mount)
        or mount.endswith("/")
    ):
        _fail(f"unsafe boot mount path: {mount!r}")
    if any(component in ("", ".", "..") for component in mount.split("/")[1:]):
        _fail(f"unsafe boot mount path: {mount!r}")
    if not isinstance(profile.simple_vfat, bool) or not isinstance(profile.net, bool):
        _fail("simple_vfat and net must be booleans")
    if (
        isinstance(profile.slack_kib, bool)
        or not isinstance(profile.slack_kib, int)
        or profile.slack_kib < 0
    ):
        _fail("slack_kib must be a non-negative integer")
    _validate_permissions(profile.permissions)
    if profile.metadata is not None:
        if not isinstance(profile.metadata, Metadata):
            _fail("metadata must be Metadata or None")
        _check_text(profile.metadata.match, "metadata match")
        _check_text(profile.metadata.description, "metadata description")
        if (
            isinstance(profile.metadata.duration, bool)
            or not isinstance(profile.metadata.duration, int)
            or profile.metadata.duration <= 0
        ):
            _fail("metadata duration must be a positive integer")


def _validate_disk(
    disk: Disk,
    profile: Profile,
    base: Path,
    *,
    host: bool,
    roles: set[str],
    disk_names: set[str],
) -> None:
    if not isinstance(disk, Disk):
        _fail("profile disks must contain Disk records")
    _check_name(disk.name, "disk name")
    if disk.name in disk_names:
        _fail(f"duplicate disk name: {disk.name!r}")
    disk_names.add(disk.name)
    _check_suffix(disk.suffix, "disk suffix")
    if disk.table not in ("gpt", "msdos"):
        _fail(f"invalid table type for disk {disk.name!r}: {disk.table!r}")
    if isinstance(disk.size_kib, bool) or (
        disk.size_kib is not None
        and (not isinstance(disk.size_kib, int) or disk.size_kib <= 0)
    ):
        _fail(f"disk {disk.name!r} size_kib must be a positive integer or None")
    if disk.seed is not None:
        if disk.table != "gpt":
            _fail(f"seeded disk {disk.name!r} must use GPT")
        if not isinstance(disk.seed, (str, Path)):
            _fail("disk seed must be a path")
        _seed_path(base, disk.seed, host=host)
    if (
        isinstance(disk.first_pass, bool)
        or not isinstance(disk.first_pass, int)
        or not 0 <= disk.first_pass <= len(disk.parts)
    ):
        _fail(f"disk {disk.name!r} first_pass is outside partition bounds")
    if disk.early_writes and disk.first_pass == 0:
        _fail(f"disk {disk.name!r} early_writes require a nonzero first_pass")
    if not disk.parts:
        _fail(f"disk {disk.name!r} must declare partitions")
    if (
        not any(isinstance(part, Part) and part.name == "root" for part in disk.parts)
        and disk.size_kib is None
    ):
        _fail(f"non-root disk {disk.name!r} requires explicit size_kib")

    parts_by_name: dict[str, Part] = {}
    extents: list[tuple[str, int, int | None]] = []
    disk_size = disk.size_kib * 1024 if disk.size_kib is not None else None
    for part in disk.parts:
        if not isinstance(part, Part):
            _fail(f"disk {disk.name!r} partitions must be Part records")
        _check_name(part.name, "partition role")
        if part.name == "disk":
            _fail("partition role 'disk' is reserved")
        if part.name in roles:
            _fail(f"duplicate partition role: {part.name!r}")
        roles.add(part.name)
        parts_by_name[part.name] = part
        if not isinstance(part.hint, str) or (
            part.hint and not _HINT.fullmatch(part.hint)
        ):
            _fail(f"invalid filesystem hint for partition {part.name!r}: {part.hint!r}")
        if part.name == "boot" and not part.hint:
            _fail(
                "boot partition must declare a filesystem hint; the boot role is always "
                "attached and formatted, so an empty (raw) hint would misrepresent it"
            )
        _check_text(part.start, f"partition {part.name} start")
        _check_text(part.end, f"partition {part.name} end")
        extent = _part_extent(part, disk_size)
        if extent is not None:
            extents.append((part.name, extent[0], extent[1]))
            if (
                disk_size is not None
                and extent[1] is not None
                and extent[1] > disk_size
            ):
                _fail(f"partition {part.name!r} exceeds disk {disk.name!r} size")
        if isinstance(part.flags, (str, bytes)):
            _fail(f"partition {part.name!r} flags must be a sequence")
        if any(not isinstance(flag, str) for flag in part.flags):
            _fail(f"partition {part.name!r} flags must be text")
        if len(set(part.flags)) != len(part.flags) or any(
            flag not in ("boot", "esp") for flag in part.flags
        ):
            _fail(f"invalid or duplicate flags for partition {part.name!r}")
        if disk.table == "msdos" and "esp" in part.flags:
            _fail(f"msdos partition {part.name!r} cannot use the GPT esp flag")
        label = _check_text(
            part.label, f"partition {part.name} label", allow_empty=True
        )
        if _CONTROL.search(label):
            _fail(f"unsafe partition label for {part.name!r}")
    for index, (name, start, end) in enumerate(extents):
        for other_name, other_start, other_end in extents[index + 1 :]:
            if (end is None or other_start < end) and (
                other_end is None or start < other_end
            ):
                _fail(f"partition bounds overlap: {name!r} and {other_name!r}")

    for write in disk.early_writes:
        info = _write_info(base, write, "early write")
        if info.write.target != "disk" and info.write.target not in parts_by_name:
            _fail(
                f"early write target {info.write.target!r} is not a partition on disk {disk.name!r}"
            )
        if info.write.target != "disk" and info.write.target not in {
            part.name for part in disk.parts[: disk.first_pass]
        }:
            _fail(
                f"early write target {info.write.target!r} is not created in first_pass"
            )
    write_infos = [(_write_info(base, write, "write"), False) for write in disk.writes]
    write_infos.extend(
        (_write_info(base, write, "early write"), True) for write in disk.early_writes
    )
    all_ranges: dict[str, list[tuple[int, int, bool]]] = {}
    for info, early in write_infos:
        write = info.write
        if disk.seed is not None and write.target == "disk":
            _fail(
                f"disk write cannot target a seeded disk with unknown preserved regions: {disk.name!r}"
            )
        if write.boot_code and (
            write.target != "disk"
            or write.offset != 0
            or write.offset + info.effective_length > 446
        ):
            _fail(
                "boot-code write must target disk byte zero and remain within [0, 446)"
            )
        if write.target != "disk":
            part = parts_by_name.get(write.target)
            if part is None:
                _fail(
                    f"write target {write.target!r} is not a partition on disk {disk.name!r}"
                )
            if part.hint:
                _fail(f"write target {write.target!r} must name a raw partition")
            if early and write.target not in {
                item.name for item in disk.parts[: disk.first_pass]
            }:
                _fail(
                    f"early write target {write.target!r} is not created in first_pass"
                )
            extent = _part_extent(part, disk_size)
            if (
                extent is not None
                and extent[1] is not None
                and write.offset + info.effective_length > extent[1] - extent[0]
            ):
                _fail(f"write exceeds raw partition bounds for {write.target!r}")
        elif write.boot_code:
            if write.offset != 0 or write.offset + info.effective_length > 446:
                _fail("boot-code write must be at byte zero and remain within [0, 446)")
        else:
            protected_end = 17_408 if disk.table == "gpt" else 512
            if (
                write.offset < protected_end
                and write.offset + info.effective_length > 0
            ):
                _fail(f"disk write overlaps protected {disk.table} table bytes")
        if write.target == "disk":
            end_offset = write.offset + info.effective_length
            if disk_size is not None and end_offset > disk_size:
                _fail(f"disk write exceeds disk {disk.name!r} size")
            if (
                disk_size is not None
                and disk.table == "gpt"
                and write.offset < disk_size
                and end_offset > disk_size - 17_408
            ):
                _fail(f"disk write overlaps backup GPT table bytes on {disk.name!r}")
            for part_name, part_start, part_end in extents:
                if (
                    write.offset < (part_end if part_end is not None else end_offset)
                    and part_start < end_offset
                ):
                    _fail(f"disk write overlaps partition {part_name!r}")
        end_offset = write.offset + info.effective_length
        ranges = all_ranges.setdefault(write.target, [])
        for other_start, other_end, _other_early in ranges:
            if write.offset < other_end and other_start < end_offset:
                _fail(f"overlapping writes to {write.target!r} on disk {disk.name!r}")
        ranges.append((write.offset, end_offset, early))


def _validate_boot(boot: Boot) -> None:
    if not isinstance(boot, Boot):
        _fail("profile boot entries must be Boot records")
    if boot.kind not in ("extlinux", "update", "grub"):
        _fail(f"unsupported boot kind: {boot.kind!r}")
    for value, field in (
        (boot.text, "boot text"),
        (boot.cmdline, "boot cmdline"),
        (boot.dtb, "boot dtb"),
    ):
        if not isinstance(value, str) or "\x00" in value:
            _fail(f"{field} must be text without NUL bytes")
    # This is verbatim extlinux config content, not a filename suffix.
    _check_text(boot.suffix, "boot suffix", allow_empty=True)


def validate(profile: Profile, config: Path, *, host: bool = False) -> None:
    if not isinstance(profile, Profile):
        _fail("profile must be a Profile record")
    if not isinstance(host, bool):
        _fail("host must be boolean")
    base = _config_root(config)
    _validate_profile_fields(profile)
    _local_file(base, f"packages.{profile.arch}", "packages list")
    _local_file(base, f"pacman.conf.{profile.arch}", "pacman config")
    overlay = base / "alarmimg"
    if overlay.exists() or overlay.is_symlink():
        try:
            resolved_overlay = overlay.resolve(strict=True)
            resolved_overlay.relative_to(base)
        except (OSError, ValueError) as error:
            _fail(f"missing or unsafe overlay directory: {error}")
        if not resolved_overlay.is_dir():
            _fail("alarmimg input must be a directory")
    disks = profile.disks
    if not disks:
        _fail("profile must contain at least one disk")
    roles: set[str] = set()
    disk_names: set[str] = set()
    for disk in disks:
        _validate_disk(
            disk, profile, base, host=host, roles=roles, disk_names=disk_names
        )
    suffixes = [disk.suffix for disk in disks]
    if len(set(suffixes)) != len(suffixes):
        _fail("disk suffixes produce colliding output filenames")
    if "root" not in roles:
        _fail("profile must declare a root partition")
    root_parts = [part for disk in disks for part in disk.parts if part.name == "root"]
    if len(root_parts) != 1 or root_parts[0].hint not in ("root", profile.fs):
        _fail("root partition must resolve to the profile root filesystem")

    boots = (profile.boot,) if isinstance(profile.boot, Boot) else profile.boot
    if not isinstance(boots, tuple) or not boots:
        _fail("profile must contain one or more Boot records")
    for boot in boots:
        _validate_boot(boot)

    hook_names: set[str] = set()
    for hook in profile.hooks:
        if not isinstance(hook, Hook):
            _fail("profile hooks must contain Hook records")
        if not isinstance(hook.stage, str) or hook.stage not in _HOOK_STAGES:
            _fail(f"unsupported hook stage: {hook.stage!r}")
        _check_name(hook.name, "hook name")
        if hook.name in hook_names:
            _fail(f"duplicate hook name: {hook.name!r}")
        hook_names.add(hook.name)
        if not callable(hook.fn):
            _fail(f"hook {hook.name!r} fn must be callable")
        if any(
            not isinstance(requirement, str) or not requirement
            for requirement in hook.requires
        ):
            _fail(f"hook {hook.name!r} requirements must be non-empty text")
        if len(set(hook.requires)) != len(hook.requires):
            _fail(f"hook {hook.name!r} has duplicate requirements")

    for replacement in profile.replacements:
        if len(replacement) != 2:
            _fail("replacements must contain source/destination pairs")
        source, destination = replacement
        _local_file(base, source, "replacement source")
        _relative_parts(destination, "replacement destination")


def load(config: Path) -> Profile:
    if not isinstance(config, Path):
        _fail("config must be a pathlib.Path")
    profile_file = config / "profile.py" if config.is_dir() else config
    if not profile_file.is_file():
        _fail(f"missing profile file: {profile_file}")
    try:
        namespace = runpy.run_path(str(profile_file))
    except (OSError, SyntaxError) as error:
        _fail(f"cannot load profile {profile_file}: {error}")
    profile = namespace.get("profile")
    if not isinstance(profile, Profile):
        _fail(f"{profile_file} must export a Profile named 'profile'")
    return profile


def stages(profile: Profile) -> tuple[str, ...]:
    if not isinstance(profile, Profile):
        _fail("profile must be a Profile record")
    return _STAGES


def _write_description(info: _WriteInfo) -> dict[str, object]:
    if info.source_path is None:
        source: dict[str, object] = {"kind": "bytes", "size": info.source_size}
    else:
        source = {"kind": "path", "path": info.source_path, "size": info.source_size}
    return {
        "source": source,
        "target": info.write.target,
        "offset": info.write.offset,
        "source_offset": info.write.source_offset,
        "length": info.write.length,
        "effective_length": info.effective_length,
        "boot_code": info.write.boot_code,
    }


def _part_description(part: Part, profile: Profile) -> dict[str, object]:
    resolved_hint = profile.fs if part.hint == "root" else part.hint or None
    if part.name == "root" and part.hint:
        filesystem: str | None = profile.fs
    elif part.name == "boot" and part.hint:
        filesystem = profile.boot_fs
    else:
        filesystem = None
    return {
        "role": part.name,
        "start": part.start,
        "end": part.end,
        "hint": part.hint,
        "resolved_hint": resolved_hint,
        "format": filesystem,
        "flags": list(part.flags),
        "label": part.label or part.name,
        "raw": part.hint == "",
        "logical_target": f"part:{part.name}",
    }


def _boot_description(boot: Boot) -> dict[str, str]:
    return {
        "kind": boot.kind,
        "text": boot.text,
        "cmdline": boot.cmdline,
        "suffix": boot.suffix,
        "dtb": boot.dtb,
    }


def describe(profile: Profile, config: Path, version: str) -> dict[str, object]:
    validate(profile, config)
    version_text = _check_text(version, "version")
    permissions = (
        permission_map(profile.permissions)
        if isinstance(profile.permissions, str)
        else dict(profile.permissions)
    )
    if "/" in version_text or "\\" in version_text or _CONTROL.search(version_text):
        _fail(f"unsafe version: {version_text!r}")
    rendered_name = profile.name.replace("{version}", version_text)
    boots = (profile.boot,) if isinstance(profile.boot, Boot) else profile.boot
    disk_descriptions: list[dict[str, object]] = []
    required_inputs: list[dict[str, object]] = [
        {"kind": "packages", "path": f"packages.{profile.arch}"},
        {"kind": "pacman_config", "path": f"pacman.conf.{profile.arch}"},
    ]
    overlay = _config_root(config) / "alarmimg"
    if overlay.exists():
        required_inputs.append(
            {"kind": "overlay", "path": "alarmimg", "optional": True}
        )
    unresolved_uuids: list[str] = []
    actions: list[dict[str, object]] = [
        {"stage": "prepare", "action": "prepare_rootfs", "target": "staged-tree"}
    ]
    # rootfs.prepare applies replacements during the prepare stage, before the
    # staged hooks run; rootfs.measure happens first in the layout stage.
    for source, destination in profile.replacements:
        actions.append(
            {
                "stage": "prepare",
                "action": "replace_staged_file",
                "source": source,
                "target": f"staged:{destination}",
            }
        )
    for hook in profile.hooks:
        if hook.stage == "staged":
            actions.append(
                {
                    "stage": "staged",
                    "action": "hook",
                    "name": hook.name,
                    "requires": list(hook.requires),
                }
            )
    actions.append(
        {"stage": "layout", "action": "measure_rootfs", "target": "staged-tree"}
    )

    for disk in profile.disks:
        part_descriptions = [_part_description(part, profile) for part in disk.parts]
        early_infos = [
            _write_info(_config_root(config), write, "early write")
            for write in disk.early_writes
        ]
        write_infos = [
            _write_info(_config_root(config), write, "write") for write in disk.writes
        ]
        disk_descriptions.append(
            {
                "name": disk.name,
                "suffix": disk.suffix,
                "filename": f"{rendered_name}{disk.suffix}.img",
                "table": disk.table,
                "size_kib": disk.size_kib,
                "seed": disk.seed.as_posix()
                if isinstance(disk.seed, Path)
                else disk.seed,
                "first_pass": disk.first_pass,
                "partitions": part_descriptions,
                "early_writes": [_write_description(info) for info in early_infos],
                "writes": [_write_description(info) for info in write_infos],
            }
        )
        for info in early_infos + write_infos:
            if info.source_path is not None:
                required_inputs.append(
                    {
                        "kind": "write",
                        "disk": disk.name,
                        "path": info.source_path,
                        "target": info.write.target,
                    }
                )
        if disk.seed is not None:
            required_inputs.append(
                {
                    "kind": "seed",
                    "disk": disk.name,
                    "path": disk.seed.as_posix()
                    if isinstance(disk.seed, Path)
                    else disk.seed,
                    "host_check": True,
                }
            )
        actions.append(
            {
                "stage": "layout",
                "action": "create_image",
                "target": f"disk:{disk.name}",
                "size_kib": disk.size_kib,
                "size_policy": {
                    "mode": "fixed" if disk.size_kib is not None else "measured-rootfs",
                    "measured_rootfs_kib": "unresolved"
                    if disk.size_kib is None
                    else None,
                    "slack_kib": profile.slack_kib,
                    "ext4_overhead_kib": 1_100_000
                    if profile.fs == "ext4" and disk.size_kib is None
                    else 0,
                },
            }
        )
        if disk.seed is not None:
            actions.append(
                {
                    "stage": "layout",
                    "action": "seed_disk",
                    "target": f"disk:{disk.name}",
                    "source": disk.seed.as_posix()
                    if isinstance(disk.seed, Path)
                    else disk.seed,
                    "preserve_existing_partition": "p1",
                }
            )
        if disk.first_pass:
            actions.append(
                {
                    "stage": "layout",
                    "action": "partition_table",
                    "target": f"disk:{disk.name}",
                    "table": disk.table,
                    "pass": "first",
                    "partitions": part_descriptions[: disk.first_pass],
                }
            )
            for info in early_infos:
                action = _write_description(info)
                action.update(
                    {
                        "stage": "layout",
                        "action": "write",
                        "disk": disk.name,
                        "pass": "early",
                    }
                )
                actions.append(action)
            if disk.first_pass < len(disk.parts):
                actions.append(
                    {
                        "stage": "layout",
                        "action": "append_partitions",
                        "target": f"disk:{disk.name}",
                        "table": disk.table,
                        "partitions": part_descriptions[disk.first_pass :],
                        "preserve_existing_labels": True,
                    }
                )
        else:
            actions.append(
                {
                    "stage": "layout",
                    "action": "partition_table",
                    "target": f"disk:{disk.name}",
                    "table": disk.table,
                    "pass": "final",
                    "partitions": part_descriptions,
                }
            )
        for info in write_infos:
            action = _write_description(info)
            action.update(
                {
                    "stage": "layout",
                    "action": "write",
                    "disk": disk.name,
                    "pass": "final",
                }
            )
            actions.append(action)
        for part in disk.parts:
            if part.name in ("boot", "root"):
                actions.append(
                    {
                        "stage": "layout",
                        "action": "attach_volume",
                        "target": f"volume:{part.name}",
                        "disk": disk.name,
                        "partition": part.name,
                        "filesystem": (
                            profile.fs
                            if part.name == "root"
                            else profile.boot_fs
                            if part.name == "boot"
                            else part.hint
                        )
                        if part.hint
                        else None,
                        "label": part.label or part.name,
                        "mountpoint": "" if part.name == "root" else profile.boot_mount,
                    }
                )
                if part.hint:
                    unresolved_uuids.append(part.name)

    mount_volumes = [
        {
            "role": part.name,
            "disk": disk.name,
            "filesystem": profile.fs if part.name == "root" else profile.boot_fs,
            "mountpoint": "" if part.name == "root" else profile.boot_mount,
            "label": part.label or part.name,
        }
        for disk in profile.disks
        for part in disk.parts
        if part.name in ("boot", "root") and part.hint
    ]
    actions.append(
        {
            "stage": "mount",
            "action": "mount_filesystems",
            "target": "root-tree",
            "volumes": mount_volumes,
            "root_fs": profile.fs,
            "boot_fs": profile.boot_fs,
            "boot_mount": profile.boot_mount,
        }
    )
    actions.append(
        {
            "stage": "transfer",
            "action": "transfer_rootfs",
            "source": "staged-tree",
            "target": "root-tree",
            "include_hidden_files": True,
            "preserve_symlinks": True,
        }
    )
    for hook in profile.hooks:
        if hook.stage == "mounted":
            actions.append(
                {
                    "stage": "mounted",
                    "action": "hook",
                    "name": hook.name,
                    "requires": list(hook.requires),
                }
            )
    actions.append(
        {
            "stage": "configure",
            "action": "configure_boot_and_fstab",
            "target": "root-tree",
            "boot": [_boot_description(boot) for boot in boots],
            "root_uuid": "<unresolved:root>",
            "boot_fs": profile.boot_fs,
            "boot_mount": profile.boot_mount,
            "simple_vfat": profile.simple_vfat,
            "net": profile.net,
        }
    )
    for hook in profile.hooks:
        if hook.stage == "configured":
            actions.append(
                {
                    "stage": "configured",
                    "action": "hook",
                    "name": hook.name,
                    "requires": list(hook.requires),
                }
            )
    actions.extend(
        (
            {
                "stage": "release",
                "action": "release_resources",
                "target": "all-owned-volumes",
            },
            {
                "stage": "publish",
                "action": "publish_images",
                "targets": [f"disk:{disk.name}" for disk in profile.disks],
            },
        )
    )
    for source, destination in profile.replacements:
        _local_file(_config_root(config), source, "replacement source")
        required_inputs.append(
            {"kind": "replacement", "path": source, "target": destination}
        )

    metadata: dict[str, object] | None = None
    if profile.metadata is not None:
        metadata = {
            "match": profile.metadata.match,
            "description": profile.metadata.description,
            "duration": profile.metadata.duration,
        }
    return {
        "api": profile.api,
        "permissions": permissions,
        "profile": {
            "arch": profile.arch,
            "edition": profile.edition,
            "name_template": profile.name,
            "name": rendered_name,
            "version": version_text,
            "version_format": profile.version_format,
            "fs": profile.fs,
            "boot_fs": profile.boot_fs,
            "boot_mount": profile.boot_mount,
            "permissions": profile.permissions,
            "simple_vfat": profile.simple_vfat,
            "net": profile.net,
            "replacements": [list(replacement) for replacement in profile.replacements],
            "metadata": metadata,
            "slack_kib": profile.slack_kib,
        },
        "disks": disk_descriptions,
        "boot": [_boot_description(boot) for boot in boots],
        "hooks": [
            {"stage": hook.stage, "name": hook.name, "requires": list(hook.requires)}
            for hook in profile.hooks
        ],
        "required_inputs": required_inputs,
        "unresolved_uuids": unresolved_uuids,
        "actions": actions,
    }
