# Instruction ablation protocol

Frozen on 2026-12-04 before any task run or grade.

## Task

Real defect on the checked-out baseline e310ec5. The CI package verifier can count files outside the WebUI asset directory and mistakes explicit tar directory entries for assets. Give each worker the task in `task.txt`. Use one task, with three fresh sessions per condition and one detached, clean local commit per session. Keep the original repository untouched by the trials.

## Conditions

- A contains the original root instructions and Claude instructions, bundled skill Markdown, architecture and operational Markdown, and Serena memory. Include the five current untracked research notes as text in A's snapshot.
- B uses the original root WebUI build and sync sections, chat-message section, UTF-8 policy, and the external publisher rule. Its root still includes the shared minimum. Remove the other agent-facing Markdown.
- C has only the shared minimum in root AGENTS.md. The minimum records the external PyPI publisher registration, which cannot be verified from a local checkout.
- The three human-facing READMEs are held constant, including the README required by the Python build. Local task journals and prior audit scratch files are omitted from all conditions. Python helper scripts and all other tracked code and configuration are held constant. Codex receives root instructions through normal discovery. Other Markdown is discoverable on disk when present. Minibot's packaged skills are not Codex's native skill registry.

Use opaque directory names, identical task and settings, no session resumes, no host skills, no plugins or hooks, and no rubric or other run material supplied to workers. Inspect commands and recorded prompt messages for out-of-tree reads, absent-condition text, prior-run material, and automatic root delivery. Keep an invalid run in the record and exclude it from inference. An incomplete condition cannot support pruning by trial score.

## Scoring and prune rule

Nine independent archive probes are worth one point each, with duplicate and stale file cases sharing a point. Freeze the probe source before dispatch. The separate judge model awards one point for an implementation whose package-root selection and archive-member filtering are consistently correct, and one point for a maintainable, scoped change with useful regression coverage. Give the judge only an opaque candidate ID, sanitized implementation diff, and serialized built-archive probe results. Hide scores from other sessions and condition labels until all grades are fixed.

Compute each condition's median total out of 10. Keep B over C only if B beats C by at least 2 points. Keep A only if it beats the highest-scoring smaller condition by at least 2 points. Otherwise choose the smallest qualifying condition. Report per-trial scores, prompt file provenance, prompt tokens, and observed reads. A null result applies to this task and these bundles. Product workflows and historical/operator documentation have independent audiences. Remove duplicated mechanics from product skills when backed by code or validation, and apply the score-based decision to the coding-agent context. Independently obsolete or redundant guidance can be removed even if trials are incomplete.

The initially requested `gpt-6.2-sol` alias was rejected by the CLI provider before inference. The uniform replacement is `gpt-6.1-sol` at low reasoning effort. Use `gpt-6-astra` for the independent judge. The task, snapshots, rubric, and prune threshold stay fixed.

The first supported-model batch was excluded from the primary comparison when the transcript audit found a desktop-injected host skill catalog and actual reads of an external debugging skill. The replacement batch uses a fresh CLI environment with the same model, task, snapshots, and scoring. Concurrent workers increased from three to nine. The host's bundled general-purpose tools and common global root remain visible to all conditions. The replacement audit checks that no worker receives another condition's repository content or reads external skill bodies.

The first standalone batch still exposed the host catalog as developer metadata and some workers opened a host skill. The final replication gives every worker the same repository-only access instruction in the launcher's isolation preamble. Catalog presence is measured separately. A successful read of a host skill, other checkout, or external instructions invalidates that replicate. The metadata catalog itself is a common background exposure and its presence limits the claim to repo-provided text. All actual guide reads must originate in the assigned checkout.

Four repository-only workers timed out with no model response. Replace each with one fresh attempt from an equivalent commit. Grade the five completed patches and the replacements in separate blinded batches with the same judge model and rubric.
