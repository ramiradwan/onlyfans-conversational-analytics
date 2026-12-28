# Startup and qualification

The [acceptance manifest](acceptance-manifest.json) defines the 38 jobs, hardware profiles, query samples, idle waits, deadlines and limits. Each campaign uses one source revision, one recorded start time for synthetic history and the current evidence protocol. Earlier evidence remains historical.

## Verify startup

Reopen a safely copied store in a fresh process. The follower must reach the current source revision and count every message before readiness. An unchanged store must serve the correct first answer without analyzing the same messages again. Exercise source changes, replacement of either file, analyzer changes, expiry, retention and interrupted updates. A stale snapshot must never supply an answer.

The startup trace begins at child entry. Readiness fixes the measured interval. Join callbacks before writing the trace and leave missing ends incomplete. Report nested spans and uncovered time. Keep `cold_readiness_seconds` inclusive and record independent post-test verification separately.

Use serial admission for native tests and paired measurements. Compare identical copies of 100,000 messages in distinct processes on four-core 8 GiB and 16 GiB profiles. Keep failures and inconclusive results. Require correct answers, safety and resource checks, improved readiness on both profiles and an explanation of the remaining time before promoting the candidate.

## Reuse input with explicit provenance

`analytics_qualification_baselines.adopt_verified_input` requires two clean, signed source contexts and matching runtime, fixture, manifest, message count, variant and event kinds. It copies the closed database set and checks canonical content, stored message identities, per-message analysis, sums and summaries. The results must match the donor. The collector checks source identities and donor hashes again before sealing the copy. It records the donor's original build time and zero initial builds on the new source. Reusing verified data gives no qualification credit.

## Preflight every route

The campaign router uses `analytics_qualification.required_jobs(manifest)` for all six collector families.

| Family | Jobs | Existing collector |
| --- | ---: | --- |
| Questions | 24 | `analytics_qualification_runner.run_source` with `run_questions=True` |
| Packaged behavior | 2 | `analytics_qualification_packaged.run`, mode `package` |
| Packaged mutations | 4 | The same packaged collector, mode `matrix` |
| Packaged visibility | 6 | The same packaged collector, mode `visibility` |
| Regression | 1 | `analytics_qualification_runner.run_regressions` |
| Source CI | 1 | `analytics_qualification_runner.run_ci` |

`--campaign-plan` prints all routes without starting a worker. `--campaign-template` writes exact-source/manifest bindings and null prerequisite references; it never invents accepted setup or authentication. Populate the template only with actual reviewed files and their SHA-256 hashes. It has exactly one entry for every mandatory job.

For questions, bind the real hardware handoff. For each packaged job, bind its actual package descriptor, hardware handoff and separately reviewed setup record. No two packaged jobs may share the selected writable data/browser directories. Setup review is not a substitute for runtime extraction/source checks, genuine authorized capture, UI checks and actual lifecycle evidence, all of which the existing public collector still enforces.

The historically reserved onboarded installation permits only its reviewed job. It does not grant setup approval for the other eleven packaged jobs. Obtain genuine normal setup/consent and job-specific reviews where required; do not clone the reserved consent state. Missing setup is BLOCKED and must be surfaced before the final long run.

Source CI requires a review bound to the final source and actual GitHub authentication in the same guest execution context. A successful host workflow is not the source-CI receipt. The source-CI collector still obtains the exact required workflow/job evidence itself. Regression must execute its actual test groups, not be credited from development diagnostics.

## Public execution interfaces

Commands below are forms, not valid ready-made job inputs. Resolve actual paths from the final deployment and use the existing native serial owner. Never wrap a dispatcher twice.

```powershell
python tools/qualify_analytics_baseline.py --closure --output <closure> --campaign-plan
python tools/qualify_analytics_baseline.py --closure --output <closure> --resume --campaign-template <new-template.json>
python tools/qualify_analytics_baseline.py --closure --output <closure> --resume --campaign-inputs <reviewed-inputs.json> --profile <actual-profile> --preflight-campaign
python tools/qualify_analytics_baseline.py --closure --output <closure> --resume --campaign-inputs <reviewed-inputs.json> --profile <actual-profile> --run-job <exact-required-job-id>
python tools/qualify_analytics_baseline.py --closure --output <closure> --resume --campaign-inputs <reviewed-inputs.json> --profile <actual-profile> --run-campaign
```

`--run-job` is the host coordinator's one-job dispatch seam. It refuses an unknown tuple and does not create a second attempt for an already attempted tuple. `--run-campaign` runs jobs whose actual profile and prerequisites are ready; blocked jobs remain explicitly listed and cannot yield aggregate PASS. The host coordinator must perform actual normal VM profile transitions and supply the next reviewed configuration. It must not manufacture profile evidence or treat a route being present as proof that setup is complete.

The first constrained populated/fresh result remains the initial gate. The route order then exposes reference populated/fresh and reference visibility early, followed by stable profile groups. Missing references do not create failed duplicate attempts: preflight reports them before dispatch. An existing failed/unaccepted attempt requires review; the router does not retry it unchanged. A public failure stops dispatch. Accepted tuples are read from real public evidence and never rerun automatically.

For the public in-process campaign, the stop file is `<closure-parent>/<closure-name>.stop-after-current`, outside the immutable closure. Existing private host controllers retain their own external `STOP_AFTER_CURRENT` contract. At a stop boundary, finish the current job, preserve/export complete evidence, verify native joins and use normal shutdown/release. Never edit a running source/input or restore over unexported evidence.

## Final candidate

Freeze the reviewed source, dependencies, artifacts and helper identities before collecting results. Run the required CI checks, including the scale workflow, on the same revision. A changed runtime starts with zero accepted jobs. Preserve the latest complete evidence and all referenced objects across installation or checkpoint changes. If export fails, repair it without rerunning a completed test.

Qualification requires all 38 mandatory jobs and evidence validity to pass for that exact revision and its artifacts. Preserve the final receipts.
