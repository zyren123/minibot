---
name: skill-creator
description: Design or update a MiniBot skill, including its trigger, workflow, and resources.
---

Use `scripts/init_skill.py --help` to scaffold a new skill. Choose a project directory when the user asks for a shared skill.

Write the description around concrete requests that should trigger the skill. Put workflow steps here and move material used only in specific cases into references. Preserve an existing skill's name unless its purpose changes.

Run `scripts/quick_validate.py <skill_dir>`, confirm MiniBot lists the intended skill, and try one realistic request that should trigger it.
