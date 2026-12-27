"""Static legacy-to-v2 parity checks for all in-tree image profiles.

The legacy profiledef files are parsed as syntax and only a deliberately small
expression subset is interpreted. They are never imported, compiled, or run.
"""

import ast
import os
from pathlib import Path
import unittest


EXPECTED_BOARDS = frozenset(
    """
    cpi4-image dtv-cm5-image edge2-cinnamon-image
    fydetabduo-image itx-3588j-image itx-3588j-image-headless
    milkv-jupiter-image muse-pi-pro-image nova-image nova-image-headless
    nova-image-uboot nx5-image opi-cm5-image opi-cm5-image-headless
    opi-cm5-tablet-image opi-r2s opi-rv2 opi-zero2w-image opi-zero3-image
    opi5-image opi5-max-image opi5-pro-image opi5-ultra-image
    opi5-ultra-image-headless opi5b-image opi5plus-image orion-o6-image
    r58s-image r58x-4g-image r58x-image r58x-pro-image radxa-cm5-image
    radxa-zero3e-image radxa-zero3e-image-headless rock4c-plus-image
    rock4c-plus-image-headless rock5a-image rock5b-image rock5bp-image
    rock5bp-image-headless rock5c-image rock5c-image-headless rock5d-image
    rock5itx-image rock5t-image rpi3-image rpi4-image rpi5-image
    """.split()
)


class LegacySyntaxError(AssertionError):
    """A legacy profile uses syntax this static extractor does not recognize."""


def _expr(node, names):
    """Evaluate only literals and simple literal-building AST nodes."""
    try:
        return ast.literal_eval(node)
    except (ValueError, TypeError, SyntaxError):
        pass

    if isinstance(node, ast.Name) and node.id in names:
        return names[node.id]
    if isinstance(node, ast.List):
        return [_expr(item, names) for item in node.elts]
    if isinstance(node, ast.Tuple):
        return tuple(_expr(item, names) for item in node.elts)
    if isinstance(node, ast.Dict):
        return {
            _expr(key, names): _expr(value, names)
            for key, value in zip(node.keys, node.values)
        }
    if isinstance(node, ast.Subscript):
        return _expr(node.value, names)[_expr(node.slice, names)]
    if isinstance(node, ast.Attribute):
        value = _expr(node.value, names)
        if isinstance(value, dict) and node.attr in value:
            return value[node.attr]
        raise LegacySyntaxError(
            "unsupported attribute expression: " + ast.unparse(node)
        )
    if isinstance(node, ast.BinOp):
        left = _expr(node.left, names)
        right = _expr(node.right, names)
        if isinstance(node.op, ast.Add):
            return left + right
        if isinstance(node.op, ast.Sub):
            return left - right
        if isinstance(node.op, ast.Mult):
            return left * right
        if isinstance(node.op, ast.Div):
            return left / right
        raise LegacySyntaxError("unsupported binary expression: " + ast.unparse(node))
    if isinstance(node, ast.UnaryOp):
        value = _expr(node.operand, names)
        if isinstance(node.op, ast.Not):
            return not value
        if isinstance(node.op, ast.USub):
            return -value
        if isinstance(node.op, ast.UAdd):
            return +value
        raise LegacySyntaxError("unsupported unary expression: " + ast.unparse(node))
    if isinstance(node, ast.BoolOp):
        values = [_expr(item, names) for item in node.values]
        if isinstance(node.op, ast.And):
            return all(values)
        if isinstance(node.op, ast.Or):
            return any(values)
    if isinstance(node, ast.Compare) and len(node.ops) == 1:
        left = _expr(node.left, names)
        right = _expr(node.comparators[0], names)
        op = node.ops[0]
        if isinstance(op, ast.Eq):
            return left == right
        if isinstance(op, ast.NotEq):
            return left != right
        if isinstance(op, ast.Is):
            return left is right
        if isinstance(op, ast.IsNot):
            return left is not right
    if isinstance(node, ast.JoinedStr):
        chunks = []
        for item in node.values:
            if isinstance(item, ast.Constant):
                chunks.append(str(item.value))
            elif isinstance(item, ast.FormattedValue):
                chunks.append(str(_expr(item.value, names)))
            else:
                raise LegacySyntaxError("unsupported f-string expression")
        return "".join(chunks)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        args = [_expr(arg, names) for arg in node.args]
        if node.func.id == "str" and len(args) == 1:
            return str(args[0])
        if node.func.id == "int" and len(args) == 1:
            return int(args[0])
    raise LegacySyntaxError("unsupported legacy expression: " + ast.unparse(node))


def _assignment_nodes(tree):
    result = {}
    for statement in tree.body:
        if isinstance(statement, ast.Assign):
            for target in statement.targets:
                if isinstance(target, ast.Name):
                    result[target.id] = statement.value
        elif isinstance(statement, ast.AnnAssign) and isinstance(
            statement.target, ast.Name
        ):
            result[statement.target.id] = statement.value
    return result


def _legacy_values(assignments):
    values = {"img_version": "{version}"}
    for name, node in assignments.items():
        if isinstance(node, ast.Lambda):
            continue
        if name == "img_version":
            continue
        values[name] = _expr(node, values)
    return values


def _version_format(assignments):
    node = assignments.get("img_version")
    if not isinstance(node, ast.Call) or not node.args:
        raise LegacySyntaxError("img_version is not a literal strftime call")
    return _expr(node.args[0], {})


def _lambda_value(assignments, name, arguments):
    node = assignments.get(name)
    if node is None:
        return []
    if not isinstance(node, ast.Lambda):
        raise LegacySyntaxError(name + " is not a lambda")
    env = dict(arguments)
    for parameter, argument in zip(node.args.args, arguments.values()):
        env[parameter.arg] = argument
    return _expr(node.body, env)


def _command_lists(assignments, values):
    args = {"config_dir": "__CONFIG__/", "disk": "@disk"}
    return (
        _lambda_value(assignments, "partition_prefix", args),
        _lambda_value(assignments, "partition_suffix", args),
    )


def _parse_size(value):
    if value.isdigit():
        return int(value)
    suffix = value[-1].lower()
    factors = {"k": 1024, "m": 1024 * 1024, "g": 1024 * 1024 * 1024}
    if suffix in factors and value[:-1].isdigit():
        return int(value[:-1]) * factors[suffix]
    raise LegacySyntaxError("unsupported dd size: " + value)


def _partition_rows(assignments, values, prefixes):
    table_node = assignments.get("partition_table")
    if not isinstance(table_node, ast.Lambda):
        raise LegacySyntaxError("missing partition_table lambda")
    table_env = {"img_size": 1_000_000, "fs": values["fs"]}
    table = _expr(table_node.body, table_env)
    uboot_parts = values.get("uboot_parts", 0)
    rows = []

    if uboot_parts:
        for command in prefixes:
            for index, token in enumerate(command):
                if token == "mkpart":
                    if index + 3 >= len(command):
                        raise LegacySyntaxError("incomplete mkpart in partition_prefix")
                    role, start, end = command[index + 1 : index + 4]
                    rows.append((role, start, end, "", (), role))

    for role, detail in table.items():
        if role in {"uboot", "UEFI"}:
            continue
        if not isinstance(detail, (list, tuple)) or len(detail) < 4:
            raise LegacySyntaxError("unexpected partition_table row: " + str(role))
        logical_role = "root" if role == "primary" else role
        label = "primary" if role == "primary" else role
        rows.append((logical_role, detail[0], detail[1], detail[3], (), label))

    seed = None
    for command in prefixes:
        if not command or command[0] != "dd":
            continue
        options = dict(item.split("=", 1) for item in command[1:] if "=" in item)
        source = options.get("if")
        target = options.get("of")
        if source and target == "@disk":
            if source.startswith("/usr/share/edk2/") or source.endswith(
                "blank_bios.img"
            ):
                seed = (
                    source
                    if source.startswith("/usr/share/edk2/")
                    else source.removeprefix("__CONFIG__/").lstrip("/")
                )
                break

    has_uefi = values.get("has_uefi", False)
    boot_set_esp = values.get("boot_set_esp", True)
    flagged_number = 2 if has_uefi else 1
    part_offset = 1 if seed else 0
    flagged_index = flagged_number - part_offset - 1
    if boot_set_esp and 0 <= flagged_index < len(rows):
        row = rows[flagged_index]
        rows[flagged_index] = row[:4] + (("boot", "esp"), row[5])
    elif 0 <= flagged_index < len(rows):
        row = rows[flagged_index]
        rows[flagged_index] = row[:4] + (("boot",), row[5])

    return table, rows, seed


def _legacy_writes(prefixes, suffixes, rows, seed):
    writes = []
    part_numbers = {
        index + (2 if seed else 1): row[0] for index, row in enumerate(rows)
    }
    for phase, commands in (("early", prefixes), ("normal", suffixes)):
        for command in commands:
            if not command or command[0] != "dd":
                continue
            options = dict(item.split("=", 1) for item in command[1:] if "=" in item)
            source = options.get("if")
            target = options.get("of")
            if not source or not target:
                raise LegacySyntaxError("dd lacks if=/of= in legacy profile")
            if source.startswith("__CONFIG__/"):
                source = source.removeprefix("__CONFIG__/").lstrip("/")
            if phase == "early" and target == "@disk" and source == seed:
                continue
            block_size = _parse_size(options.get("bs", "512"))
            offset = int(options.get("seek", "0")) * block_size
            source_offset = int(options.get("skip", "0")) * block_size
            count = options.get("count")
            length = int(count) * block_size if count is not None else None
            if source.startswith("__CONFIG__/"):
                source = source.removeprefix("__CONFIG__/")
            if target == "@disk":
                target_name = "disk"
            elif target.startswith("@diskp"):
                number = int(target.removeprefix("@diskp"))
                if number not in part_numbers:
                    raise LegacySyntaxError("dd targets an unmapped legacy partition")
                target_name = part_numbers[number]
            else:
                raise LegacySyntaxError("unsupported dd target: " + target)
            boot_code = (
                target_name == "disk"
                and offset == 0
                and (
                    source == "bootinfo_sd.bin"
                    or (length is not None and length <= 446)
                )
            )
            writes.append(
                (source, target_name, offset, source_offset, length, boot_code)
            )
    return writes


class _ActiveCallFinder(ast.NodeVisitor):
    def __init__(self, names):
        self.names = names
        self.calls = []

    def visit_If(self, node):
        try:
            condition = bool(_expr(node.test, self.names))
        except LegacySyntaxError:
            self.generic_visit(node)
            return
        self.visit_statements(node.body if condition else node.orelse)

    def visit_statements(self, statements):
        for statement in statements:
            self.visit(statement)

    def visit_Call(self, node):
        self.calls.append(node)
        self.generic_visit(node)


def _call_name(node):
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return ""


def _active_calls(source, values):
    tree = ast.parse(source)
    cfg = dict(values)
    cfg.setdefault("has_uefi", False)
    cfg.setdefault("uboot_parts", 0)
    cfg.setdefault("configtxt_suffix", None)
    cfg["img_version"] = "{version}"
    env = {"cfg": cfg, "args": {"no_compress": False}}
    finder = _ActiveCallFinder(env)
    finder.visit_statements(tree.body)
    return sorted(finder.calls, key=lambda node: (node.lineno, node.col_offset)), env


def _legacy_boot(assignments, values, calls, env):
    result = []
    for call in calls:
        kind = _call_name(call)
        if kind == "create_extlinux_conf":
            text = _expr(call.args[1], env)
            cmdline = _expr(call.args[2], env)
            result.append(
                ("extlinux", text, cmdline, values.get("configtxt_suffix", ""), "")
            )
        elif kind == "grub_install":
            result.append(
                ("grub", "", values.get("grubcmdl", ""), "", values.get("grubdtb", ""))
            )
        elif kind == "u_boot_update":
            result.append(("update", _expr(call.args[1], env), "", "", ""))
    return result


def _string_prefix(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _string_prefix(node.left)
    return None


def _metadata_from_call(call, env):
    if not call.args or not isinstance(call.args[0], ast.List):
        return None
    command = call.args[0].elts
    if not any(
        isinstance(item, ast.Constant) and item.value == "--meta" for item in command
    ):
        return None
    metadata = {}
    for item in command:
        prefix = _string_prefix(item)
        if not prefix or "=" not in prefix:
            continue
        key = prefix.split("=", 1)[0]
        if key not in {"label", "builder", "date", "match", "link", "duration", "desc"}:
            continue
        try:
            value = _expr(item, env)
        except LegacySyntaxError:
            # v1's date uses time.ctime(); its value is checked in the VM plan.
            if key == "date":
                continue
            raise
        if isinstance(value, str) and "=" in value:
            key, field_value = value.split("=", 1)
            if key == "desc":
                key = "description"
            metadata[key] = field_value
    return metadata


def _legacy_metadata(calls, env):
    for call in calls:
        if _call_name(call) == "check_output":
            metadata = _metadata_from_call(call, env)
            if metadata is not None:
                return metadata
    return None


def _legacy_replacements(calls, env):
    replacements = []
    for call in calls:
        if (
            _call_name(call) != "run"
            or not call.args
            or not isinstance(call.args[0], ast.List)
        ):
            continue
        try:
            command = _expr(call.args[0], env)
        except LegacySyntaxError:
            continue
        if len(command) >= 3 and command[0] == "cp":
            source, destination = command[-2:]
            if source.startswith("__CONFIG__/") and destination.startswith("__ROOT__/"):
                replacements.append(
                    (
                        source.removeprefix("__CONFIG__/").lstrip("/"),
                        destination.removeprefix("__ROOT__/").lstrip("/"),
                    )
                )
    return replacements


def _legacy_profile(path):
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    assignments = _assignment_nodes(tree)
    values = _legacy_values(assignments)
    version_format = _version_format(assignments)

    cfg_values = dict(values)
    cfg_values["config_dir"] = "__CONFIG__/"
    cfg_values["install_dir"] = "__ROOT__"
    cfg_values["img_version"] = "{version}"
    cfg_values["img_name"] = values["img_name"]
    values["img_name"] = values["img_name"]

    prefixes, suffixes = _command_lists(assignments, values)
    table, parts, seed = _partition_rows(assignments, values, prefixes)
    writes = _legacy_writes(prefixes, suffixes, parts, seed)

    calls, env = _active_calls(values["mkcmds"], values)
    env["config_dir"] = "__CONFIG__/"
    env["mnt_dir"] = "__MOUNT__"
    env["cfg"].update(cfg_values)
    env["cfg"].setdefault("has_uefi", False)
    env["cfg"].setdefault("uboot_parts", 0)
    env["cfg"]["img_name"] = values["img_name"]
    env["cfg"]["img_version"] = "{version}"
    boot = _legacy_boot(assignments, values, calls, env)
    metadata = _legacy_metadata(calls, env)
    replacements = _legacy_replacements(calls, env)

    boot_fs = None
    for command in prefixes + suffixes:
        if not command:
            continue
        if command[0] == "mkfs.fat":
            width = "32" if "-F32" in command else "12" if "-F12" in command else None
            if width is None:
                raise LegacySyntaxError("unknown FAT width")
            boot_fs = "fat" + width
        elif command[0] == "mkfs.ext4":
            boot_fs = "ext4"
    if boot_fs is None:
        raise LegacySyntaxError("no static boot filesystem formatter found")

    fstab = next((call for call in calls if _call_name(call) == "create_fstab"), None)
    fstab_keywords = (
        {item.arg: _expr(item.value, env) for item in fstab.keywords} if fstab else {}
    )
    return {
        "name": values["img_name"],
        "version_format": version_format,
        "arch": values["arch"],
        "edition": values["edition"],
        "fs": values["fs"],
        "permissions": values["perms"],
        "table": "gpt" if values.get("use_gpt", True) else "msdos",
        "parts": parts,
        "seed": seed,
        "writes": writes,
        "first_pass": values.get("uboot_parts", 0),
        "boot_fs": boot_fs,
        "boot_mount": "/boot/efi" if values.get("has_uefi", False) else "/boot",
        "simple_vfat": fstab_keywords.get("simple_vfat", False),
        "net": fstab_keywords.get("net", False),
        "boot": boot,
        "metadata": metadata,
        "replacements": replacements,
    }


def _as_sequence(value):
    if value is None:
        return ()
    if isinstance(value, (tuple, list)):
        return tuple(value)
    return (value,)


def _normalize_permission_value(value):
    if isinstance(value, dict):
        return {key: _normalize_permission_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return tuple(_normalize_permission_value(item) for item in value)
    return value


def _field(value, name):
    if not hasattr(value, name):
        raise AssertionError("v2 object lacks required field " + name)
    return getattr(value, name)


def _normalize_path(value):
    if isinstance(value, Path):
        return value.as_posix()
    return str(value)


def _actual_permissions(profile, description):
    permission_spec = _field(profile, "permissions")
    if isinstance(permission_spec, dict):
        return {
            key: tuple(str(item) for item in value)
            for key, value in permission_spec.items()
        }
    if not isinstance(permission_spec, str):
        raise AssertionError("permissions must be a named preset or legacy map")
    effective = description.get("permissions")
    if not isinstance(effective, dict):
        raise AssertionError(
            "plan.describe must expose the expanded 'permissions' map for parity"
        )
    return {key: tuple(str(item) for item in value) for key, value in effective.items()}


def _actual_disk(profile):
    disks = tuple(_field(profile, "disks"))
    if len(disks) != 1:
        raise AssertionError("each retained legacy profile describes one disk")
    disk = disks[0]
    parts = []
    for part in _field(disk, "parts"):
        name = _field(part, "name")
        hint = _field(part, "hint")
        if hint == "root":
            hint = _field(profile, "fs")
        label = _field(part, "label") or name
        parts.append(
            (
                name,
                _field(part, "start"),
                _field(part, "end"),
                hint,
                tuple(_field(part, "flags")),
                label,
            )
        )
    writes = []
    for write in tuple(_field(disk, "early_writes")) + tuple(_field(disk, "writes")):
        writes.append(
            (
                _normalize_path(_field(write, "source")),
                _field(write, "target"),
                _field(write, "offset"),
                _field(write, "source_offset"),
                _field(write, "length"),
                _field(write, "boot_code"),
            )
        )
    return disk, parts, writes


def _permission_preset(board):
    if "headless" in board:
        return "headless"
    if board in {"opi-rv2", "opi-r2s", "muse-pi-pro-image"}:
        return "k1"
    if board == "milkv-jupiter-image":
        return "jupiter"
    return "desktop"


class ProfileParityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        explicit = os.environ.get("MKIMAGE_IMAGES_REPO")
        cls.images_repo = (
            Path(explicit).expanduser()
            if explicit
            else Path(__file__).resolve().parents[2] / "images"
        )
        if not cls.images_repo.is_dir():
            raise AssertionError(
                "images repository not found; set MKIMAGE_IMAGES_REPO to its explicit path"
            )

        original = {
            path.parent.name: path for path in cls.images_repo.glob("*/profiledef")
        }
        actual_boards = set(original)
        if actual_boards != set(EXPECTED_BOARDS):
            missing = sorted(set(EXPECTED_BOARDS) - actual_boards)
            unexpected = sorted(actual_boards - set(EXPECTED_BOARDS))
            raise AssertionError(
                "original profiledef inventory differs; "
                + "missing="
                + repr(missing)
                + ", unexpected="
                + repr(unexpected)
            )
        v2_missing = sorted(
            board
            for board in EXPECTED_BOARDS
            if not (cls.images_repo / board / "profile.py").is_file()
        )
        if v2_missing:
            raise AssertionError(
                "missing v2 profile.py files: " + ", ".join(v2_missing)
            )

        # plan.load evaluates only trusted v2 profiles; no legacy profiledef is imported.
        from mkimg import plan

        cls.plan = plan
        cls.original = {
            board: _legacy_profile(original[board]) for board in sorted(EXPECTED_BOARDS)
        }
        cls.loaded = {}
        cls.descriptions = {}
        for board in sorted(EXPECTED_BOARDS):
            config = cls.images_repo / board
            profile = cls.plan.load(config)
            description = cls.plan.describe(profile, config, "2031-02-03")
            if not isinstance(description, dict):
                raise AssertionError(
                    "plan.describe must return a JSON-serializable dict"
                )
            cls.loaded[board] = profile
            cls.descriptions[board] = description

    def test_inventory_includes_one_v2_only_vim4(self):
        self.assertEqual(len(EXPECTED_BOARDS), 48)
        actual = {p.parent.name for p in self.images_repo.glob("*/profile.py")}
        self.assertEqual(actual, EXPECTED_BOARDS | {"vim4-image"})
        self.assertEqual(set(self.loaded), set(EXPECTED_BOARDS))
        self.assertEqual(set(self.original), set(EXPECTED_BOARDS))

    def test_mainline_vim4(self):
        from mkimg import vim4

        config = self.images_repo / "vim4-image"
        profile = self.plan.load(config)
        self.plan.describe(profile, config, "20310203")
        self.assertEqual(profile.disk, vim4())
        self.assertEqual(profile.disk.parts[0].end, "528M")
        self.assertEqual(profile.disk.parts[1].start, "528M")
        self.assertGreaterEqual(profile.slack_kib, 524288)
        self.assertEqual((profile.boot_fs, profile.boot_mount), ("ext4", "/boot"))
        self.assertEqual(profile.metadata.match, "BOARD=VIM4")
        self.assertEqual(profile.boot.kind, "extlinux")
        lines = {line.strip() for line in profile.boot.text.splitlines()}
        self.assertTrue(
            {
                "kernel /vmlinuz-linux",
                "initrd /initramfs-linux.img",
                "fdt /dtbs/amlogic/amlogic-t7-a311d2-khadas-vim4.dtb",
                "menu background /beryllium.bmp",
            }
            <= lines
        )
        packages = set((config / "packages.aarch64").read_text().splitlines())
        self.assertTrue({"linux", "linux-headers", "beryllium-logo"} <= packages)
        self.assertFalse(
            {"linux-vim", "linux-vim-headers", "vim4-post-install"} & packages
        )
        for logo in ("boot/beryllium.bmp", "usr/share/fenix/logo.bmp"):
            self.assertEqual((config / "alarmimg" / logo).read_bytes()[:2], b"BM")

    def test_every_profile_preserves_legacy_build_contract(self):
        for board in sorted(EXPECTED_BOARDS):
            with self.subTest(board=board):
                old = self.original[board]
                profile = self.loaded[board]
                description = self.descriptions[board]

                for field in (
                    "arch",
                    "edition",
                    "name",
                    "version_format",
                    "fs",
                    "boot_fs",
                    "boot_mount",
                    "simple_vfat",
                    "net",
                ):
                    self.assertEqual(old[field], _field(profile, field), field)
                self.assertEqual(
                    _normalize_permission_value(old["permissions"]),
                    _normalize_permission_value(
                        _actual_permissions(profile, description)
                    ),
                    "permissions",
                )

                disk, actual_parts, actual_writes = _actual_disk(profile)
                self.assertEqual(
                    old["table"], _field(disk, "table"), "disk table family"
                )
                old_parts = [
                    (name, start, end, hint, flags, label)
                    for name, start, end, hint, flags, label in old["parts"]
                ]
                self.assertEqual(
                    old_parts,
                    actual_parts,
                    "ordered partition geometry, hints and flags",
                )
                old_seed = old["seed"]
                actual_seed = _field(disk, "seed")
                actual_seed = (
                    None if actual_seed is None else _normalize_path(actual_seed)
                )
                self.assertEqual(old_seed, actual_seed, "firmware seed")
                self.assertEqual(
                    old["first_pass"], _field(disk, "first_pass"), "K1 first table pass"
                )
                self.assertEqual(
                    old["writes"],
                    actual_writes,
                    "firmware payloads, targets and byte ranges",
                )

                actual_boot = []
                for boot in _as_sequence(_field(profile, "boot")):
                    actual_boot.append(
                        (
                            _field(boot, "kind"),
                            _field(boot, "text"),
                            _field(boot, "cmdline"),
                            _field(boot, "suffix"),
                            _field(boot, "dtb"),
                        )
                    )
                self.assertEqual(
                    old["boot"], actual_boot, "boot writer order and literal payload"
                )

                actual_metadata = _field(profile, "metadata")
                if old["metadata"] is None:
                    self.assertIsNone(actual_metadata, "unexpected metadata")
                else:
                    self.assertIsNotNone(actual_metadata, "missing metadata")
                    for key in ("match", "description", "duration"):
                        expected_value = old["metadata"][key]
                        actual_value = _field(actual_metadata, key)
                        if key == "description":
                            actual_value = actual_value.format(
                                edition=_field(profile, "edition"), version="{version}"
                            )
                        elif key == "duration":
                            expected_value = str(expected_value)
                            actual_value = str(actual_value)
                        self.assertEqual(
                            expected_value, actual_value, "metadata " + key
                        )

                actual_replacements = tuple(
                    (_normalize_path(source), _normalize_path(destination))
                    for source, destination in _field(profile, "replacements")
                )
                self.assertEqual(
                    tuple(old["replacements"]),
                    actual_replacements,
                    "staged payload replacements",
                )

                if isinstance(_field(profile, "permissions"), str):
                    self.assertEqual(
                        _permission_preset(board),
                        _field(profile, "permissions"),
                        "permission preset",
                    )


if __name__ == "__main__":
    unittest.main()
