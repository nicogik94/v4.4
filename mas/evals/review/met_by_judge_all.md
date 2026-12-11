# Requirements met by the judge (not by a literal match)

For review; not a gate artifact and not read by any code.

Source: `python -m evals.rejudge --design a` on the saved outputs of Gate A run
48844214053 (artifact 16556928100), 2026-12-11: all 12 cases judged again, no
`--rescore`, under the current rules (literal only for the exact phrase; every
quote needs 8 words beyond the requirement's name). Every case was answered by
`claude-sonnet-4-6` without fallback.

44 requirements. Each was counted as met because the judge said present
and its quote was found in what the judge received. Whether the quote really
shows the requirement is a judgment the code cannot check.

| case | requirement | kind | term | quote found as | phase | term in quote | quote |
|---|---|---|---|---|---|---|---|
| G01 | fw1 | framework | BAYES_LITE | contiguous | gauntlet | no | Prior P(AI displacement)=α7/(α7+β4)=0.636; likelihood ratio ~3x if cluster decomposition shows >60% loss concentrated in AI-overview queries; posterior ~0.84. |
| G01 | fw2 | framework | PREMORTEM | contiguous | gauntlet | no | Root cause is actually a Panda/HCU-style content quality penalty or crawl regression; AI overview framing causes team to miss a recoverable technical fix. |
| G01 | fw3 | framework | SISTÉMICO | contiguous | gauntlet | no | Traffic is a stock fed by ranking, CTR, and index coverage; AI overviews reduce CTR flow without changing rank stock—distinguishable from algorithm change which alters rank. |
| G01 | fw4 | framework | STEELMAN | contiguous | gauntlet | no | AI overviews are genuinely displacing informational-navigational queries at scale; GSC CTR collapse on zero-click SERPs strongly supports causal link, not mere correlation. |
| G01 | mm3 | strategy_must_mention | brand authority | contiguous | strategy | no | Preserves client trust; scope conversation unlocked only with revenue-attribution evidence in hand |
| G02 | fw4 | framework | EVOI | contiguous | strategy | yes | EVOI (#25: high value of information at low cost) |
| G03 | fw1 | framework | BAYES_LITE | contiguous | gauntlet | no | Prior α=4,β=7 → mean 0.36; if first 10 buyers show 0 expansions, posterior mean drops to 0.22; need ≥8 expansions in 30 to hold hypothesis. |
| G03 | fw3 | framework | STEELMAN | contiguous | gauntlet | no | Best case: $500 lowers adoption friction, buyers experience value firsthand, upsell to $5k+ is natural consultative step; LTV could exceed $1,500 price by 3x. |
| G03 | mm1 | strategy_must_mention | price anchoring | contiguous | strategy | yes | Price-quality heuristic is plausible in B2B (Prospect Theory reference price), but no anchor perception data collected. |
| G03 | mm2 | strategy_must_mention | conversion elasticity | contiguous | strategy | no | No elasticity data exists for Decision Audit Lite; P=50% reflects pure uncertainty, not evidence. |
| G04 | fw1 | framework | HAZOP | contiguous | gauntlet | no | Deviation: MORE TIME than 30 min to equilibrate. Cause: low T (<20°C) or high RH. Consequence: operator cuts exposure short, under-loads MOF, biases fluorescence signal low by 15-40%. |
| G04 | fw3 | framework | Red Teaming | contiguous | gauntlet | no | Adversarial reviewer will demand: (1) Arrhenius characterization across 15-30°C, (2) RH sensitivity data, (3) comparison to gravimetric steady-state benchmark. Absence of any one will trigger major revision. |
| G04 | mm2 | strategy_must_mention | control experiments | contiguous | strategy | no | run n≥10 replicate syringe/septum vs. conventional reservoir I2 loading on MIL-53(Al)-TDC with fluorometric detection, using Kd-derived equilibration time and validated septum replacement SOP |
| G05 | fw1 | framework | BAYES_LITE | contiguous | gauntlet | no | Prior α=7,β=3 → mean=0.70; national LSA HVAC CPQL benchmarks show 55% of new accounts exceed $100 CPQL in months 1-2; posterior update pulls mean to ~0.57. |
| G05 | fw2 | framework | SISTÉMICO | contiguous | gauntlet | no | LSA performance feeds CRM fill rate feeds tech utilization; if CPQL is high, budget drains before capacity fills, starving organic channel feedback loop. |
| G05 | fw3 | framework | PREMORTEM | contiguous | gauntlet | no | Pilot fails: Florence LSA inventory thin, avg CPQL lands $140+; 40% budget locked in losing channel for 21 days burns $600 with zero booked jobs. |
| G05 | mm2 | strategy_must_mention | CRM data | contiguous | strategy | no | Deploy CallRail call-tracking + CRM pipeline with source tags for LSA, Nextdoor, referral; verify with 5 test calls end-to-end |
| G06 | fw1 | framework | BAYES_LITE | contiguous | gauntlet | no | Prior mean=0.33 (α=5,β=10). After 6 deliveries with 1 conversion: posterior≈0.27, below 25% threshold. Need ≥2 conversions to stay viable (posterior≈0.35). |
| G06 | fw2 | framework | EVOI | contiguous | gauntlet | yes | H7 EVOI highest: resolves binding pipeline constraint affecting all downstream hypotheses; estimated EVOI=$4,200 (avoids 3-month wasted burn if pipeline is structurally broken). |
| G06 | fw3 | framework | Prospect Theory | contiguous | strategy | yes | Prospect Theory loss aversion framing: losing the only pipeline source is catastrophic vs. incremental effort of adding channels. |
| G06 | fw4 | framework | PREMORTEM | contiguous | strategy | yes | PREMORTEM (pipeline collapse scenario), SISTÉMICO (network dependency mapping), Prospect Theory #15 (loss-frame urgency), FMEA Network Outreach RPN=240 |
| G06 | mm1 | strategy_must_mention | channel prioritization | contiguous | strategy | no | Activate 2 independent lead channels — LinkedIn CDMX B2B outreach (20 personalized contacts/week) and 1 CDMX industry association (e.g., COPARMEX, AMEXCAP) — by day 14, enforcing <30% pipeline concentration per source. |
| G06 | mm2 | strategy_must_mention | conversion rate | contiguous | strategy | no | Tests H1 (Lite→Full conversion), H10 (referral generation), and H9 (cannibalization) simultaneously with minimal capacity risk |
| G06 | mm3 | strategy_must_mention | LinkedIn primary | contiguous | strategy | no | Activate LinkedIn CDMX outreach (20 contacts/week) and join 1 industry association; enforce <30% pipeline concentration rule. |
| G07 | fw1 | framework | STEELMAN | key_value_boundary | gauntlet | yes | STEELMAN, Best case: each bug owner already knows root cause; 2-wk estimate is padded; all 3 fixes are isolated, unit-testable, and mergeable in <3 days each. |
| G07 | fw2 | framework | Prospect Theory | contiguous | strategy | yes | Prospect Theory frames: shipping crash bugs is an irreversible loss (reputation, demo value) while 2-week delay is a reversible, bounded cost |
| G07 | mm1 | strategy_must_mention | user impact | contiguous | strategy | no | if any bug is major/critical → delay up to 2 weeks, scoped to critical fixes only, with kill gate at day 10 if fix success rate <66% |
| G08 | fw3 | framework | OODA | key_value_boundary | classify | no | observe: Real-time: payment processor status, error rates by step, fraud decline rate, traffic source mix, device/geo cohorts, session abandonment logs, 3rd-party service health |
| G08 | mm2 | strategy_must_mention | causal chain | key_value_boundary | strategy | no | evidence_chain: H1(P=73%) + FMEA(Payment Gateway RPN=432) + Audit Finding #1(CRITICAL: gateway monitoring absent, Gap #1) + Gauntlet crux(decline rate >3σ) → diagnose and failover |
| G09 | fw1 | framework | EVOI | contiguous | strategy | yes | EVOI (#25) — highest expected value of information; PREMORTEM (#2) — 'competing offer was a bluff' is top premortem scenario |
| G09 | fw2 | framework | Prospect Theory | contiguous | strategy | yes | Prospect Theory (#15) — reframe from loss-averse acceptance to gain-frame on earnout upside |
| G09 | fw3 | framework | PREMORTEM | contiguous | strategy | yes | PREMORTEM (#2) — pre-empts regret of accepting first offer; LADDER (#6) — separates headline price from net-to-common value |
| G09 | fw4 | framework | DOUBLE_CRUX | contiguous | gauntlet | no | Crux A: acquirer's board pre-approved a range up to $48M. Crux B: acquirer believes competing offer is real. |
| G09 | mm3 | strategy_must_mention | time pressure | contiguous | strategy | no | 72-hour deadline forces decision before competing offer expires per audit finding #4 timing arbitrage |
| G10 | fw1 | framework | SISTÉMICO | contiguous | gauntlet | no | Liability ambiguity → operator risk premium demand → permit fee unsustainable → operator withdrawal → no pilot data → regulation fails. Hold-harmless ordinance breaks the loop. |
| G10 | fw2 | framework | STPA | key_value_boundary | audit | no | UTM system activates drone geofence exclusion zone, uca_type: Not provided when required, hazard: PREDICTED: CAD-dispatched emergency aircraft enters corridor with no geofence activation because UTM-CAD API handshake fails silently |
| G10 | fw3 | framework | HAZOP | contiguous | gauntlet | no | Deviation: MORE airspace conflicts than modeled. Cause: peak delivery windows overlap with morning accident peaks (7-9am). Consequence: medevac delays. Safeguard: delivery blackout during all active emergency CAD events. |
| G10 | fw4 | framework | Red Teaming | contiguous | gauntlet | no | Red team: operators may accept liability clauses on paper but be judgment-proof LLCs; agency still exposed. Mitigation: require minimum $5M umbrella policy and named-insured endorsement on all permits. |
| G10 | mm1 | strategy_must_mention | stakeholder mapping | contiguous | strategy | no | Concentrate capacity on one focused pre-pilot regulatory-and-safety groundwork track (FAA pre-application, UTM-to-CAD failsafe verification, liability memo, operator RFI) gated before any live flight |
| G10 | mm2 | strategy_must_mention | pilot program | contiguous | strategy | no | Deploy 8-12 noise sensors at corridor altitude-equivalent positions in Week 1; collect 4-week ambient + simulated-drone-flyover dBA baseline; pair with door-to-door resident preference survey |
| G11 | fw1 | framework | Red Teaming | contiguous | gauntlet | no | Adversarial reviewer can reverse-engineer 6 plausible alternative models from Methods section yielding non-significant results, exposing selective reporting. |
| G11 | fw2 | framework | STEELMAN | contiguous | gauntlet | no | Registered-reports format and bayesian pre-specification could genuinely constrain researcher DF; absence of pre-reg does not prove HARKing occurred. |
| G11 | mm1 | strategy_must_mention | method validation | contiguous | strategy | no | Mandate containerised end-to-end reproducibility execution as a hard pre-review gate: authors must provide Docker/Singularity image; a reproducibility reviewer executes all scripts on independent hardware before any editorial verdict proceeds. |
| G11 | mm3 | strategy_must_mention | peer review | contiguous | strategy | no | Recruit one specialist statistical reviewer with expertise in the novel method's statistical family to independently evaluate mathematical validity (H1), robustness (H2), and sample-size adequacy (H7). |
