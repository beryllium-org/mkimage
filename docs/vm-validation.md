# mkimage v2 VM validation gate

This is the post-implementation validation plan. Do not execute it from the host
or treat static parity as permission to build. The host-side migration work is
static-only; this plan is for a later, separately approved disposable Linux VM.
The VM gate must pass before CI rollout or any full profile builds.

## Non-negotiable isolation

- Use a fresh, disposable VM snapshot with a private scratch filesystem. Revert
  the snapshot after the validation run.
- Disable host directory shares (including virtiofs/9p), shared folders,
  clipboard/file transfer, USB storage, and all host block-device passthrough.
  Do not attach credentials, SSH agents, release tokens, or host configuration.
  If package downloads are needed, permit only the network access needed by the
  guest; do not mount host caches into it.
- Confirm the guest sees only its expected virtual boot/root disks and no
  passed-through host devices. Builds and disk tests use newly created regular
  image files inside the guest, never a physical device or the VM boot disk as
  a build target.
- Keep logs and snapshots outside the disposable build run directory. If
  ownership or cleanup is uncertain, stop, preserve evidence, and revert the
  VM; do not attempt broad or system-wide cleanup.
- Never run v1 as a test, compare against a v1-built image, or use a physical
  device as a target. The legacy `profiledef` baseline is parsed statically by
  `tests/test_profiles.py`; it is not imported or executed.

## Gate 0 — inventory and rootless parity

1. Check out the intended mkimage and images revisions inside the VM. Set
   `MKIMAGE_IMAGES_REPO` to the explicit images checkout if it is not the
   sibling `../images` directory. Run only the standard-library unittest
   profile parity suite at this gate:

   ```sh
   MKIMAGE_IMAGES_REPO=/path/to/images python3 -m unittest discover \
     -s tests -p 'test_profiles.py' -v
   ```

2. Require 48 legacy pairs plus the v2-only mainline `vim4-image`.
   A missing original `profiledef` for a retained legacy board, a
   missing v2 `profile.py`, an unknown AST expression, or a mismatch is a hard
   failure; no board may be skipped. Review mismatches rather than loosening
   the test to hide them.
3. Confirm the parity output covers date/name templates, exact permissions,
   boot writer order and literal payloads, partition family/geometry/flags,
   firmware seed and byte-write source/target/offset/length, replacement files,
   and explicit metadata match/description/duration. For named permission
   presets, `plan.describe()` must include their expanded legacy permission map
   at top-level key `permissions`; aliases alone are not parity evidence. The
   suite reads old profile data with AST-only extraction and loads only trusted
   v2 profiles.
4. Run rootless planner/check and temporary-fixture unit tests. Verify planning
   does not create output/work trees, touch `/dev`, allocate loops, mount,
   format, or invoke package/build/boot tools. Capture command-call traces and
   assert no destructive action was reached.

No privileged build or full image build starts until Gates 0–2 pass.

## Gate 1 — sentinels and fail-closed paths

- Create two guest-local regular-file sentinels containing distinct fixed byte
  patterns. Record their hashes, sizes, and contents. These are refusal-test
  inputs, not block devices. Exercise every user-facing target/path entry point
  with each sentinel and with guest device-looking paths; require rejection
  before any write, formatter, mount, loop attach, or output publication. Check
  hashes and contents are unchanged afterward. If proving rejection of an
  existing loop path, the only allowed sentinel device is a guest-created loop
  backed by one of these files; never write through it, and verify its backing
  sentinel and mapping identity are unchanged.
- Exercise malformed paths: absolute paths where a relative path is required,
  `..` traversal, empty/ambiguous names, missing inputs, existing non-empty
  work trees, non-regular output collisions, config/work/out overlap, and output under protected guest
  system locations. The operation must fail before side effects.
- Rebuild into a populated output directory under sudo. Verify the warning, caller UID/GID, unrelated files and restoration of the previous image if publication of a later disk fails.
- Exercise symlinks at every relevant boundary: config, work, output, source,
  destination, and final path component; include a link swapped between
  validation and use. Require rejection or safe containment without following
  a link outside the owned tree. Verify no file outside a temporary fixture
  changes.
- Check raw targets and caller-supplied loop/device names are not accepted by
  the API. Only a loop created from the run's pinned regular image may become a
  target. Do not create or write a real block device to demonstrate refusal.
- Snapshot read-only guest state before and after each negative case: mount
  table, loop inventory, and visible block-device inventory. There must be no
  unowned mount, loop, device node, deleted path, or artifact. A failed
  assertion ends the gate; preserve the VM for inspection or revert it.

## Gate 2 — fault and interruption teardown

Use test-only injected command failures and tiny disposable image files. Do
not use a complete release build to discover teardown behavior.

- Inject failures at image creation, seed write/relocation, table application,
  geometry verification, loop attach, format, mount, transfer, each boot writer,
  chroot, compression, metadata, and publication. Include short reads/writes,
  busy loop allocation, missing loop support, malformed partition reports, and
  failed unmount/detach.
- Interrupt while a child process is running and during mount/loop ownership
  transitions (SIGINT and SIGTERM). Confirm nonzero result, child/process-group
  stop, reverse-order cleanup of only resources registered to that run, and no
  published partial output.
- Confirm success release is idempotent. On teardown failure, the run is
  poisoned: retain its work tree and logs, do not publish, and do not delete or
  detach a resource whose identity/ownership cannot be verified.
- Compare pre/post mount and loop snapshots against the run's ownership ledger.
  Any leftover owned resource is a failure requiring VM revert, not an excuse
  for broad cleanup.

## Gate 3 — small-file disk semantics

Only after all negative tests pass, use small known payloads and regular-file
backing images in the isolated guest. Compare actual partition reports and
read-back bytes with the v2 plan and the static legacy signature; do not build
v1 images.

Cover at minimum:

- seeded EDK2 GPT (including the preserved seed partition), fresh Rockchip
  loader/FIT writes, and a no-raw-loader layout;
- K1's two table passes and named partition targets, Orange Pi DOS/Sunxi,
  Rock 4C+ firmware offsets and staged `nvram.txt`, VIM4's preserved
  `[442,512)` range, and Jupiter's gap/raw firmware writes;
- FAT12 versus FAT32, ext4 boot, GPT versus DOS, boot flags (including the
  historical K1 p1 flag), root-last geometry, start/end token spelling, and
  exact source/target/byte ranges;
- UUID resolution and generated fstab/boot references using the named root
  volume. Check no generated output contains a host device path.

Use a byte-pattern sentinel in each test image to prove untouched gaps and
protected ranges remain unchanged. After each case, verify only the test's own
mapping/mounts existed and were released. A valid partition table is not a
hardware boot claim.

## Gate 4 — representative builds, then full build matrix

After the negative and small-file gates pass, build only in the same disposable
VM, from regular-file-backed images. Begin with one board per distinct disk
family and the high-risk boot/output cases: seeded EDK2, Rockchip loader/FIT,
no-loader/RPi, K1, Sunxi/DOS, Rock 4C+, mainline VIM4, Jupiter, Edge2,
and a dual-writer RPi case. Pin package inputs, firmware, and one fixed build
version where possible.

For compressed metadata-bearing cases, read metadata back from the completed
artifact and compare label, builder, date, match, link, duration, and
human-readable description to the profile contract. Check VIM4/Edge2 metadata
is applied only to compressed output and that raw output remains unmodified.
Also inspect installed boot payloads, fstab UUIDs, owners, symlinks,
subvolumes, installed package set, and image size. Do not use compressed hashes
as parity evidence when timestamps or compressors vary.

Only after every representative succeeds with clean teardown may the VM run
all 49 v2 builds. Save per-board logs and artifact manifests; require exactly
one result per expected board and no partial artifact after any injected
failure. Hardware boot tests, if separately approved, are a later gate and are
not replaced by this VM plan.

## Completion record

Record VM image/snapshot identity, mkimage/images revisions, Python version,
exact test/build commands, 49-profile inventory result, representative families,
artifact metadata read-back, before/after mount and loop inventories, injected
failures, interruptions, and any retained failure trees. State explicitly
whether the full matrix ran. A passed profile parity suite alone is not a
passed VM gate.
