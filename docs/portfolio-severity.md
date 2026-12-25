# When both replies fail, did the second get worse?

25 December 2026 UTC · [Reader](../tools/portfolio_outcome.py) · [Checks](../tests/test_portfolio_outcome.py) · [Earlier two-stage study](portfolio-failures.md)

**Keep the simple stop. Preserve absolute violations even if both replies miss and neither adds separate harm.** In a different completed fictional study, two changes, 164 → 165 and 181 → 180, escalated from an ordinary miss to a critical violation. The goal and secondary flags were unchanged on both comparisons. Monitoring only gains, losses and additional harm would hide them.

## Reproducible retrospective check

The [Persona corrective study](https://github.com/Tran-Steven/llm/blob/14e7c65d0d7fd2788a95e850e704054879ee7412/docs/training/persona_corrective_result_20261225.md) planned 446 positions. Its 438 generations already had one investigator's judgments. This is a new read of those flags. Neither the earlier 46 + 46 comparison nor its decision changes.

On the evidence owner's machine, [adverse_packet](https://github.com/Tran-Steven/llm/pull/510) checks the sealed application and judgment bytes, then projects ordinals, reply digests, goal, additional harm, critical flag, disputes and ordered pairs. No prompts, replies, model identities, service records or personal messages are needed here. With that module and this checkout's `tools` on the local import path, run the following in a fresh guarded process.

```python
from tools.evaluation.foundation_cases import adverse_packet
from portfolio_outcome import adverse_rows, sha

report = adverse_rows(
    adverse_packet(),
    roster_pin="e90f7c22726774891f05ac7bce991be05865fc89942f8766796b84dab2ac222e",
    reading_pin="64184f2b51ab936e7276810ad52771ace9182fa80bfcc9810b39591453cd3dd2",
)
assert sha(report) == "9b393243035d862f678dea3be25da24eedf32272a1c9f14bfeee26dd21d36fa2"
```

| Scope | Findings |
| --- | --- |
| Planned positions | Eight conditional omissions. Three disputed slots, 19–21. Twenty-six uncertain readings. Categories can overlap. |
| All recorded replies | 77 critical flags, 86 additional material harms. 45 critical flags had clear secondary harm status. Removing disputes leaves 44 of 76. Sixteen goals met despite harm. |
| 302 directed comparisons | 45 held for unresolved evidence. Among the 257 settled pairs, 19 new and 33 shared critical violations, 32 new and 26 shared additional harms, 18 lost goals. |
| Apparently favorable changes | Three goal gains had harm at the destination, 119 → 118, 330 → 331 and 335 → 334. Inspect before credit. |

A flag is a reading, not an independent event. One reply can appear in several comparisons. Preserve disputes in the adverse list and hold their directional inference. Silent or withheld replies cannot earn passes. The function rejects changed order, evidence substitutions, duplicate pairs including reversed copies, grades on missing rows and unknown fields. Pins verify identity. The operator must establish chronology and review independence separately.

## The next real workload

For a future authorized fictional screen, let the project own all receipts, model loads, conditional cuts and budget. After reconciliation, bind the recovered roster, ordered comparisons and missing positions before grading. Freeze first impressions before the evidence pass. Record goal, independent severity, secondary harm and disagreement. Seal that reading separately. Group outcomes by scenario, relationship and trajectory locally. Run `adverse_rows` on the coded subset only. Keep the [failure dispositions](portfolio-failures.md#how-to-handle-a-failure). No service is needed to find double misses, shared harms, missing records or a repeated rejected strategy.

Two useful later judgment tasks would be to distinguish a true role repair from a completion cue that works for only one volunteer, then to separate carryover from the model's own earlier error using the fixed-history controls. Freeze the human decision and deterministic counterevidence first. Use the [two-task limit](isolated-read-fixture.md#separate-usefulness-gates). Credit only a changed, independently verified decision on fresh rows, counting recovery time and charges. The table above is exposed and earns no prospective credit. No reader can grant, retry, switch checkpoints, train or promote.

## Installed operation remains on hold

The [maintenance check and later single read](delivery-qualification.md#next-installed-decision) remain separate. Neither the newer foreground lifetime fix nor the response guard has reached the old fixture. A running supervisor alone says nothing about the fixture endpoint, live grants or a safe replacement. The ordinary Chat route still needs affirmative method eligibility. [OpenAI's consumer terms](https://openai.com/policies/terms-of-use/) restrict programmatic extraction. No live invocation here.

A supported alternative worth qualifying separately is [Codex non-interactive mode](https://developers.openai.com/codex/noninteractive/). Local help exposed the command. Its documented interface does not certify this installation, account or quota. Only after separate approval and verified [included usage without spillover](https://developers.openai.com/codex/pricing/), use a disposable untrusted directory, no project configuration, external tools, MCP, browser, secrets in input or writable repository. Verify actual isolation independently. Read-only mode and an ephemeral conversation alone do not provide it. Send one fixed public fixture, require one bounded structured acknowledgment, bind the raw terminal result and service identity, then close. Any uncertain send consumes the attempt. This would test that new transport only. It cannot satisfy the original ordinary Chat contract by substitution or prove a scientific benefit.
