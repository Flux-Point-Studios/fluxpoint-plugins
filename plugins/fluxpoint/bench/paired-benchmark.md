# Paired benchmarks

Use a paired benchmark to compare two revisions on a workload whose timing varies between runs. Each pair executes both revisions on fresh copies of one fixture. A receipt records the Git commits and trees, fixture identity, run order, raw measurements, and correctness observations. The benchmark runs on demand.

## Measure SessionStart

Run these commands from a Fluxpoint checkout containing both revisions. Choose a new output path for each capture.

```sh
plugin=plugins/fluxpoint
manifest="$plugin/bench/session-start/pinned.json"
bash "$plugin/scripts/py.sh" paired-benchmark.py \
  --repo . --baseline f8b1f57 --candidate a9a40ce \
  --manifest "$manifest" --output pins-receipt.json

bash "$plugin/scripts/py.sh" paired-benchmark.py \
  --repo . --manifest "$manifest" --evaluate pins-receipt.json
```

The pinned fixture was written for Fluxpoint 1.51.0 and 1.52.0. It supplies identical work and packet bytes to the two revisions and dispatches the SessionStart command from each revision's hook manifest. Both see ten open requirements. The fixture expects the older hook to omit the last two from its status window and the newer hook to restore their exact ordered prefix. Use `bench/session-start/legacy.json` with the same revisions to measure the cost in a workspace that has no pins. When comparing other revisions, choose expectations for those revisions before capture.

`hookMs` measures hook dispatch on the local host. Fixture setup and output checking happen outside that interval. A completed sample measures delivery to hook stdout. Provider cache reuse, model behavior and end-to-end session latency require their own observations.

## Define a workload

The manifest selects a fixture directory, one argument vector, the pair count and warmup count, an order seed, a per-run timeout, named metrics with units, and expected observations for each arm. The shared driver must receive the selected checkout through a `{source}` argument. Use `{fixture}` for the shared fixture and `{python}` for the interpreter running the benchmark. The [pinned manifest](session-start/pinned.json) and [driver](session-start/fixture/measure.py) give a complete example.

The driver emits a JSON object with three fields.

| Field | What to record |
|---|---|
| `workload` | Facts about the work actually performed, such as operation, input digest and number of processed records. Both arms and all repetitions must agree. |
| `observations` | The output properties that establish correctness for this case. Each arm must match its declared expectations. |
| `metrics` | One numeric measurement for each declared metric, in its declared unit. |

A faster command that skips records must change the reported workload and invalidate the comparison. Record independently observable work and outcomes in the driver. Identical labels alone cannot establish equivalence. The driver and both revisions run as trusted local code.

## Read and verify the result

`valid: true` means every sample completed the declared work and met its expected observations. A slower candidate can pass. A workload mismatch gives a nonzero exit, raw diagnostics, and a null summary.

Read `medianPairedDelta` as the median of candidate minus baseline **within each measured pair**. Warmups are checked for correctness and excluded from the summary. `baselineMedian` and `candidateMedian` describe each arm separately. `medianPairedRatio` is null if any measured pair has a zero baseline. Report the case, pair count, host and units alongside a timing result.

Reevaluation checks the receipt against the supplied manifest, fixture and repository and recomputes the summary from the recorded driver output. The receipt digest detects edits. Trust in the original measurements depends on who produced the receipt and which driver they used.

For a pass/fail ceiling on an exactly repeatable integer such as bundle size or test count, use the existing [deterministic metric guard](../../../docs/deterministic-metrics.md).
