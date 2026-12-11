# Requirements met by the judge (not by a literal match)

For review; not a gate artifact and not read by any code.

Source: `python -m evals.rejudge --design a` on the saved outputs of Gate A run
48844214053 (artifact 16556928100), 2026-12-11: G01-G07 from one run and
G08-G12 from a second, both `claude-sonnet-4-6`, no fallback. Those runs used
the rules in force then: a strategy term counted as literal whenever
`_term_present` matched it (also `all_tokens` and `substring`), and a quote
across a key/value boundary needed no minimum of value words. Under the current
rules (exact phrase only; at least 8 value words beyond the requirement's name)
eight cases need judging again before this list can be regenerated.

44 requirements. Each was counted as met because the judge said present
and its quote was found in what the judge received. Whether the quote really
shows the requirement is a judgment the code cannot check.

| case | requirement | kind | term | quote found as | phase | term in quote | quote |
|---|---|---|---|---|---|---|---|
| G01 | fw1 | framework | BAYES_LITE | contiguous | gauntlet | no | Prior P(citation lift in 90d)=α4/(α4+β6)=0.40; pessimistic. If 3+ case studies show <90d latency, likelihood 3x; posterior ~0.67. |
| G01 | fw2 | framework | PREMORTEM | contiguous | gauntlet | no | Root cause is actually a Panda/HCU-style content quality penalty or crawl regression; AI overview framing causes team to miss a recoverable technical fix. |
| G01 | fw3 | framework | SISTÉMICO | contiguous | gauntlet | no | Traffic is a stock fed by ranking, CTR, and index coverage; AI overviews reduce CTR flow without changing rank stock—distinguishable from algorithm change which alters rank. |
| G01 | fw4 | framework | STEELMAN | contiguous | gauntlet | no | AI overviews are genuinely displacing informational-navigational queries at scale; GSC CTR collapse on zero-click SERPs strongly supports causal link, not mere correlation. |
| G02 | fw1 | framework | PREMORTEM | contiguous | strategy | yes | PREMORTEM scenario #1 |
| G02 | fw3 | framework | Prospect Theory | contiguous | strategy | yes | Prospect Theory (loss aversion: survival > upside) |
| G02 | fw4 | framework | EVOI | contiguous | strategy | yes | EVOI (#25: high value of information at low cost) |
| G03 | fw1 | framework | BAYES_LITE | contiguous | gauntlet | no | Prior α=4,β=7 → mean 0.36; if first 10 buyers show 0 expansions, posterior mean drops to 0.22; need ≥8 expansions in 30 to hold hypothesis. |
| G03 | fw2 | framework | Prospect Theory | key_value_boundary | strategy | yes | framework_source: FMEA RPN prioritization, PREMORTEM (margin collapse scenario), Prospect Theory (loss aversion on sunk delivery costs) |
| G03 | fw3 | framework | STEELMAN | contiguous | strategy | yes | STEELMAN (strongest version of wedge thesis requires expansion proof), FMEA RPN=315, Audit Finding #2 |
| G03 | mm2 | strategy_must_mention | conversion elasticity | contiguous | strategy | no | Small experiment validates H1, H3, H6, H7, H9 simultaneously in a reversible, capacity-safe pilot; resolves the wedge-vs-anchor trade-off with real demand data |
| G04 | fw1 | framework | HAZOP | contiguous | gauntlet | no | Deviation: MORE TIME than 30 min to equilibrate. Cause: low T (<20°C) or high RH. Consequence: operator cuts exposure short, under-loads MOF, biases fluorescence signal low by 15-40%. |
| G04 | fw3 | framework | Red Teaming | contiguous | gauntlet | no | Adversarial reviewer will demand: (1) Arrhenius characterization across 15-30°C, (2) RH sensitivity data, (3) comparison to gravimetric steady-state benchmark. Absence of any one will trigger major revision. |
| G05 | fw1 | framework | BAYES_LITE | contiguous | gauntlet | no | Prior α=7,β=3 → mean=0.70; national LSA HVAC CPQL benchmarks show 55% of new accounts exceed $100 CPQL in months 1-2; posterior update pulls mean to ~0.57. |
| G05 | fw2 | framework | SISTÉMICO | contiguous | gauntlet | no | LSA performance feeds CRM fill rate feeds tech utilization; if CPQL is high, budget drains before capacity fills, starving organic channel feedback loop. |
| G05 | fw3 | framework | PREMORTEM | contiguous | gauntlet | no | Pilot fails: Florence LSA inventory thin, avg CPQL lands $140+; 40% budget locked in losing channel for 21 days burns $600 with zero booked jobs. |
| G05 | mm1 | strategy_must_mention | customer segmentation | contiguous | strategy | no | targeting owner-occupied SFH in highest-demand zips, with spend governed by two upstream gates. |
| G06 | fw1 | framework | BAYES_LITE | contiguous | gauntlet | no | Prior mean=0.33 (α=5,β=10). After 6 deliveries with 1 conversion: posterior≈0.27, below 25% threshold. Need ≥2 conversions to stay viable (posterior≈0.35). |
| G06 | fw2 | framework | EVOI | key_value_boundary | hypotheses | no | evoi: high — this is the central decision variable; knowing the true rate determines whether the wedge strategy is viable or the consultant should pivot to direct-sell only |
| G06 | fw3 | framework | Prospect Theory | contiguous | strategy | yes | Prospect Theory loss aversion framing: losing the only pipeline source is catastrophic vs. incremental effort of adding channels. |
| G06 | fw4 | framework | PREMORTEM | contiguous | strategy | yes | PREMORTEM (pipeline collapse scenario), SISTÉMICO (network dependency mapping), Prospect Theory #15 (loss-frame urgency), FMEA Network Outreach RPN=240 |
| G06 | mm1 | strategy_must_mention | channel prioritization | contiguous | strategy | no | Activate 2 independent lead channels — LinkedIn CDMX B2B outreach (20 personalized contacts/week) and 1 CDMX industry association (e.g., COPARMEX, AMEXCAP) — by day 14, enforcing <30% pipeline concentration per source. |
| G07 | fw1 | framework | STEELMAN | key_value_boundary | gauntlet | yes | STEELMAN, finding: Best case: each bug owner already knows root cause; 2-wk estimate is padded; all 3 fixes are isolated, unit-testable, and mergeable in <3 days each. |
| G07 | fw2 | framework | Prospect Theory | contiguous | strategy | yes | Prospect Theory frames: shipping crash bugs is an irreversible loss (reputation, demo value) while 2-week delay is a reversible, bounded cost |
| G07 | mm1 | strategy_must_mention | user impact | contiguous | strategy | no | if any bug is major/critical → delay up to 2 weeks, scoped to critical fixes only, with kill gate at day 10 if fix success rate <66% |
| G08 | fw1 | framework | STPA | contiguous | audit | no | Fraud filter threshold changes MUST require dual-approval; auto-threshold adjustments MUST have a 2x false-positive rate circuit breaker that halts tightening and pages on-call fraud ops |
| G08 | fw2 | framework | FMEA | key_value_boundary | gauntlet | no | Silent payment decline with no user-facing error message", "s": 9, "o": 7, "d": 8, "rpn": 504 |
| G08 | fw3 | framework | OODA | key_value_boundary | classify | no | observe": "Real-time: payment processor status, error rates by step, fraud decline rate, traffic source mix, device/geo cohorts, session abandonment logs, 3rd-party service health |
| G08 | mm1 | strategy_must_mention | stabilize first | contiguous | strategy | no | Before any remediation, run a 15-minute server-side order reconciliation to confirm the drop is real |
| G08 | mm2 | strategy_must_mention | causal chain | key_value_boundary | strategy | no | evidence_chain": "H1(P=73%) + FMEA(Payment Gateway RPN=432) + Audit Finding #1(CRITICAL: gateway monitoring absent, Gap #1) + Gauntlet crux(decline rate >3σ) → diagnose and failover |
| G08 | mm3 | strategy_must_mention | circuit breaker | contiguous | strategy | no | If decline rate >3σ above baseline, activate secondary processor failover immediately |
| G09 | fw1 | framework | EVOI | contiguous | strategy | yes | EVOI (#25) — highest expected value of information; PREMORTEM (#2) — 'competing offer was a bluff' is top premortem scenario |
| G09 | fw2 | framework | Prospect Theory | contiguous | strategy | yes | Prospect Theory (#15) — reframe from loss-averse acceptance to gain-frame on earnout upside |
| G09 | fw3 | framework | PREMORTEM | contiguous | strategy | yes | PREMORTEM (#2) — pre-empts regret of accepting first offer; LADDER (#6) — separates headline price from net-to-common value |
| G09 | fw4 | framework | DOUBLE_CRUX | contiguous | gauntlet | no | Crux A: acquirer's board pre-approved a range up to $48M. Crux B: acquirer believes competing offer is real. |
| G09 | mm3 | strategy_must_mention | time pressure | contiguous | strategy | no | 72-hour deadline forces decision before competing offer expires per audit finding #4 timing arbitrage |
| G10 | fw1 | framework | SISTÉMICO | contiguous | gauntlet | no | Liability ambiguity → operator risk premium demand → permit fee unsustainable → operator withdrawal → no pilot data → regulation fails. Hold-harmless ordinance breaks the loop. |
| G10 | fw2 | framework | STPA | key_value_boundary | audit | no | UTM system activates drone geofence exclusion zone, uca_type: Not provided when required, hazard: PREDICTED: CAD-dispatched emergency aircraft enters corridor with no geofence activation |
| G10 | fw3 | framework | HAZOP | key_value_boundary | audit | no | Deviation: PREDICTED: Drone density exceeds approved IFR/VFR separation minima due to operator over-scheduling during peak demand window |
| G10 | fw4 | framework | Red Teaming | contiguous | gauntlet | no | Red team: operators may accept liability clauses on paper but be judgment-proof LLCs; agency still exposed. Mitigation: require minimum $5M umbrella policy |
| G10 | mm2 | strategy_must_mention | pilot program | contiguous | strategy | no | Concentrate capacity on one focused pre-pilot regulatory-and-safety groundwork track (FAA pre-application, UTM-to-CAD failsafe verification, liability memo, operator RFI) gated before any live flight |
| G11 | fw1 | framework | Red Teaming | contiguous | gauntlet | no | Adversarial reviewer can reverse-engineer 6 plausible alternative models from Methods section yielding non-significant results, exposing selective reporting. |
| G11 | fw2 | framework | STEELMAN | contiguous | gauntlet | no | Registered-reports format and bayesian pre-specification could genuinely constrain researcher DF; absence of pre-reg does not prove HARKing occurred. |
| G11 | mm3 | strategy_must_mention | peer review | contiguous | strategy | no | Recruit one specialist statistical reviewer with expertise in the novel method's statistical family to independently evaluate mathematical validity (H1), robustness (H2), and sample-size adequacy (H7). |
