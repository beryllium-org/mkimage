# mkimage v2 development rules

Python 3.11+ standard library, no dependency on typing, no shell command strings, no import side effects, ordinary functions and small records. Comments explain non-obvious invariants. Use unittest. Keep v1 profiledefs unchanged for comparison. No changes to the CI deployment until the VM gate passes. No changes to package lists, overlays or unrelated host configuration.

During implementation on the host: read source and write tests before implementation, but **do not run tests, builds, imports, CLI or VM commands**. Only inspect text, AST and diffs. No sudo, installs, SSH, git mutations, skill edits or generated edits. Use read_file then patch (write_file for new files) manually per file. Commit nothing. Report untested behavior explicitly.

Runtime threat model: accidental misuse, stale mappings, malformed paths/offsets and interruptions. Only trusted builder, profile Python, packages, hooks, firmware helpers and inputs. Root Python, pacstrap and chroots are not a sandbox. Build only in a dedicated disposable Linux VM with no host shares, physical passthrough or credentials. Never test using a host block device. No raw target path API, no dd, no caller-supplied loop, no systemwide cleanup, no host EFI changes. Fail closed before destructive actions. Preserve evidence rather than risk cleanup of an unknown resource.
