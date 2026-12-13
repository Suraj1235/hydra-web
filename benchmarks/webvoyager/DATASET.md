# WebVoyager dataset (not vendored)

`run_webvoyager.py` expects `--data-dir benchmarks/webvoyager/vendor/WebVoyager/data`.
That data is **not committed** — it belongs to the WebVoyager authors and carries
their licence, so it is fetched rather than copied into this repo.

```bash
mkdir -p benchmarks/webvoyager/vendor/WebVoyager/data
cd benchmarks/webvoyager/vendor/WebVoyager/data
curl -sSL -O https://raw.githubusercontent.com/MinorJerry/WebVoyager/main/data/WebVoyager_data.jsonl
curl -sSL -O https://raw.githubusercontent.com/MinorJerry/WebVoyager/main/data/reference_answer.json
```

`WebVoyager_data.jsonl` is 643 tasks across 15 live sites; `reference_answer.json`
holds the reference answers this runner scores against.

## Read this before quoting a WebVoyager number

**Our score is not comparable to published ones.** This runner scores by fuzzy
match against `reference_answer.json` and stamps every row
`judge_mode="reference_answer_match"`. Published figures (browser-use 88.3–89.1%)
use WebVoyager's **official GPT-4V auto-evaluator**. Different judge, different
measurement.

Measured on the first run (2026-08-06, 3 Cambridge Dictionary tasks), the fuzzy
judge also **punishes correct answers**: Hydra returned Cambridge's definition of
"sustainability" verbatim and scored 0.516 = miss, because the reference carries
syllable-dotted IPA (`/səˌsteɪ.nəˈbɪl.ə.ti/`) and the answer did not.

So treat this as an internal directional signal only. The runner captures a final
screenshot per task with `--screenshots` precisely so the same traces can be
re-scored by a vision judge later with no re-running.

## First run, for reference

```
answered 3/3   reference-matched 0/3   ratios 0.516 / 0.374 / 0.334
every task: steps=1, browser_launched=True
```

The score was the least interesting part. Two of the three answers gave the
*general-dictionary* definition rather than Cambridge's, at one step — i.e. the
run answered from model knowledge instead of reading the site it was pointed at.
On a navigation benchmark that is the cardinal failure, and it looks like success
to any checker that only asks whether an answer was produced.
