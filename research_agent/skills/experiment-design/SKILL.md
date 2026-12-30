---
name: experiment-design
description: Design reproducible experiments that test a specific hypothesis.
stage: plan
tags: [evaluation, baselines, reproducibility]
tools: [list_benchmarks, inspect_benchmark]
---

# Experiment Design

1. Translate the hypothesis into a primary metric and a success criterion. Document dataset versions, splits, and exclusions.
2. Select comparable baselines and ablations. Hold data and compute budgets constant where possible, and record any exceptions.
3. Define seeds or repeats, uncertainty estimates, and checks for data leakage. Keep evaluation data separate during tuning.
4. Specify the run order, resource budget, stopping criteria, and artifacts to save. Start with a smoke test that exercises the full pipeline.
