# Repository instruction audit

The [inventory](inventory.tsv) lists the original byte counts and claim groups for repository Markdown and local notes. Original line ranges refer to the pre-audit checkout. `R` marks claims discoverable in code, types, scripts, or config. `M` marks behavior that an executable check can establish. `J` marks operator judgment, rationale, or historical evidence. A range can contain claims of more than one kind. No Cursor rules or nested repository instruction files were present. Ignored local journals and previous audit notes were inventoried as history. Inline runtime prompts and tool schemas were held constant.

## Enforcement

| Former instruction | Executable source |
| --- | --- |
| Build WebUI before packaging, synchronize hashed assets and prune stale copies | CI and release jobs run the sync script and check both package archives. The verifier checks files under the exact package directory. Its CI tests build archive fixtures for ordinary files, explicit directories, duplicates, stale files, misplaced files and a ZIP symlink. |
| Keep chat metadata and complete-turn behavior consistent | The WebUI build now runs TypeScript's checker. Existing Python response and JavaScript chat tests cover IDs, reasoning, usage, turn deletion and regeneration. Both sides exercise the shared turn fixture. |
| Use explicit UTF-8 for repo-managed Python text I/O | CI checks common file APIs. A non-UTF-8 format requires an explicit encoding and a reason at the call site. The check exposed an implicit encoding in the example hook. |
| Validate skill structure and discovery | Pytest runs the bundled validator and the real loader on both packaged skills, including explicit UTF-8 reads. Script help and the loader resource listing supply command and layout details. |
| Use canonical filenames and avoid calendar-dependent fixtures | Linux CI tests the case-sensitive paths. Existing memory fixtures use the canonical filename and derive today's date at runtime. |
| Release version matches its tag | The publish workflow compares the Git tag with the version declared in `pyproject.toml`. |

The original archive verifier passed four of nine frozen checks. The updated verifier passes all nine plus the ZIP symlink and competing source-distribution root regressions. Fresh wheel and source builds each passed verification with two assets.

## Scope of the evidence

The [pre-registration](protocol.md) defines the three text bundles, one historical-baseline repository repair, three fresh replicates per condition, an eight-point behavioral score, a two-point blind judge score, and a two-point median threshold. The compared commits have byte-identical tracked content outside Markdown. The package README and the two localized public READMEs are common inputs. The `gpt-6.1-sol` task runs and `gpt-6-astra` grade use the same fixed task. The grade input contains anonymous code diffs and observations from the generated package archives.

Public documentation remains available for installation and operations. Five pre-existing untracked research files and ignored historical notes remain in the workspace. MiniBot's two bundled skills serve users who ask to author or install skills. This task did not exercise those workflows. Their duplicate flag, layout, and validation prose was removed where executable tooling could supply it.

## Scorecard

| Condition | Trial scores out of 10 | Median | Root bytes | Median first-request input tokens | Median total input tokens |
| --- | --- | ---: | ---: | ---: | ---: |
| A · Full | 10, 9, 10 | 10 | 7,086 | 17,844 | 235,379 |
| B · Domain-only | 9, 10, 10 | 10 | 3,149 | 16,800 | 209,316 |
| C · Minimal | 10, 10, 10 | 10 | 166 | 16,129 | 219,207 |

Every patch passed the nine frozen archive probes, earning eight behavioral points. The [per-trial scorecard](scorecard.json) includes the independent judge's reasons and individual token counts. First-request counts include common CLI instructions and tool schemas. Total counts include subsequent tool output and model requests.

The minimal root won under the frozen two-point rule. Full text cost 1,715 additional input tokens on the median first request. Domain text cost 671 additional input tokens. Median total use was lower for the domain arm, where execution paths and turn counts also varied. Extra repository text showed no correctness benefit on this task. The small sample and score ceiling limit what this comparison establishes.

The judge flagged the same gap in one full and one domain patch. Accepting any top-level directory as the source distribution root can admit an unrelated package or reject the correct index when both are present. Follow-up probes found the same failure in two of three patches in each arm. Those probes were added after grading and leave the registered scores unchanged. Both now run in CI. The verifier selects the root matching the archive basename, consistent with the package format. [PyPA source distribution specification](https://packaging.python.org/en/latest/specifications/source-distribution-format/#source-distribution-file-format)

## Exposure audit

- Codex injected the assigned root `AGENTS.md` in all nine trials. Six workers also opened it explicitly. The CLI recorded one such open in A, three in B, and two in C.
- Across the three full trials, none of the 22 extra Markdown files were opened. Those files were `CLAUDE.md`, the Serena debugging note, both bundled `SKILL.md` files, and all 18 non-README Markdown files under `docs/` in the full snapshot. The [inventory](inventory.tsv) identifies each by path and byte count.
- Initial launcher attempts exposed a common host skill catalog and workers read a host debugging skill. Those batches were excluded. The final workers used the same repository-only preamble. The catalog and global instructions still appeared as common host metadata. The recorded prompts and tool commands showed no host skill body reads, other checkout reads, or access to the rubric in the nine scored trials. This conclusion is based on the recorded interactions. The checkouts shared a host and user account.
- Four replacement attempts were necessary because four original workers timed out before producing a model response. The two blind grading batches used the same rubric and judge model. The recorded judge runs did not call tools.

## Pruning decision

`AGENTS.md` is 166 bytes, down from 7,086. Its remaining instruction covers a PyPI registration that lives outside the checkout. Duplicate `CLAUDE.md` and obsolete Serena agent memory were removed. Current Claude Code supports reading `AGENTS.md` when the Claude-specific file is absent. [Claude Code instruction discovery](https://code.claude.com/docs/en/how-claude-code-works#what-claude-can-access)

The bundled skill files fell from 6,396 to 1,298 bytes. They retain task-specific workflow choices for MiniBot users. The release repair supplied no direct evidence about skill creation or installation. Public guides and dated research stay available for their original audiences.

Raw trial transcripts, condition keys, anonymized judge inputs, and judge responses are archived locally in `.audit/instruction-ablation-2026-12-04/`.
