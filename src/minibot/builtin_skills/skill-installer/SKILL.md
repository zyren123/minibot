---
name: skill-installer
description: Install, update, disable, remove, or inspect MiniBot skills from a local folder or GitHub.
---

Inspect the active skill sources first. Use the bundled listing and GitHub installation scripts with `--help` for supported options. For a local source, validate and copy the whole skill folder.

Use the user skill directory unless the user requests a shared project skill. Inspect local changes before replacing an existing copy. Disable a skill to stop using it. Delete its directory when the user requests removal from disk.

Check `/skills list` or the WebUI Skills view after the change. Report the active source and any overridden copy.
