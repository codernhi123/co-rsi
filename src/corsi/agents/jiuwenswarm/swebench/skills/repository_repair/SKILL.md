---
name: repository_repair
description: Guide a focused functional repair in a checked-out repository.
---

# Repository repair

Use `list_files`, `glob`, `grep`, and `read_file` to inspect the checkout. Prefer `edit_file` for focused edits.
Keep all operations inside the checked-out repository. Use
paths relative to the checkout root, or the equivalent absolute path when required by the tool.

Start with source files or symbols named in the issue. Once you have enough evidence,
make the smallest change that preserves existing callers.
Reserve calls to write and verify the patch before continuing exploration.

Before replacing an existing file with `write_file`, read it in full. For long files,
use consecutive `read_file` windows with `offset` and `limit` through the end of the file.
Preserve the lines outside the edit when writing the complete file.

After editing, re-read the changed region to verify the file contents.
Use `bash` for focused checks when feasible. Report what you checked.
