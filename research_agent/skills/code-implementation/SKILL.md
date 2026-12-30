---
name: code-implementation
description: Implement a research method in a testable, reproducible workspace.
stage: implement
tags: [implementation, testing, reproducibility]
tools: [list_workspace_files, read_workspace_file, run_sandbox_command]
---

# Code Implementation

1. Locate the existing entry points, data loaders, and evaluation code. Reuse the baseline pipeline where it supports a fair comparison.
2. Implement the smallest end-to-end change. Expose dataset locations, hyperparameters, seeds, and output paths through the project's configuration.
3. Check shapes, metric calculations, and failure cases with small inputs. If command execution is enabled, run a smoke test before a full experiment.
4. Record the run command, resolved configuration, environment, and artifact locations so another researcher can reproduce the run.
