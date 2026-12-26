# CA62-08 guard inputs (answer-free)

`guard-inputs.jsonl` is an exact copy of the 729-row input supplied for the
CA62-08 guard compatibility/entailment adapter.  It is tracked here so the
clean-archive regression in `tests/test_ca62_guards.py` does not depend on the
untracked independent-review directory `docs/review/`.

- Rows: 729; keys are only `id`, `left`, `right`.
- `left` / `right`: three-character patterns over `*01` for ordered variables
  `a`, `b`, `c` (`*` unconstrained, `0` false, `1` true).
- SHA-256: `82772a5a6fbb977fbdf31cc4d51a717fe2a210264323e6fc5384ff8c8cd996df`
- No expected answers are present.  The test recomputes expected results from
  the definition in `工程框架/v0.6.2/26-数学验算手册.md` section 2; the
  independent checker under `docs/review/` is run separately and is not a test
  dependency.


## CA62-09 independent inputs

`inputs09.jsonl` is an exact answer-free copy of the 520-row CA62-09 input
set (only `id`, `path`, `source`, `entry`, `before`, `params`,
`assertions_enabled`).  It contains no oracle truth values or reference
outputs.  SHA-256: `4d677fefda52a83046258c69b180c2c5807274900d6c50f127f289f9323a77b0`.
`tests/test_ca62_09_conditions.py` exercises the product collector on this
fixture; the independent `oracle09.py` verdict is recorded separately in the
delivery evidence.
