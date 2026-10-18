# Questionnaire audit and design handoff

Date: 15 October 2026 (Asia/Manila)  
Project: BISU Teacher Evaluation System, local working copy  
Purpose: Give another developer or academic reviewer enough context to propose a safer questionnaire workflow for deployment.

> Implementation update after this audit: Questionnaire management has moved to Superadmin. All ten questionnaire endpoints require the Superadmin role, questionnaire links moved from secretary navigation to Superadmin navigation on desktop and mobile, and the registered questionnaire models in Django admin also require that role. The current editor now lives in `templates/superadmin/questionnaire_list.html`; its former admin template is a compatibility wrapper. Existing versions, period assignments, feedback, and answers were preserved. Seven permission/rendering tests pass without a database connection; SET, SEF, and an existing draft also rendered against existing local records without changing their data fingerprints. Explicit questionnaire selection in Evaluation Periods and the other audit findings remain future work. The original audit below describes the earlier state; the reproduction script was adjusted only to use the new authorization helper.

> Subsequent implementation update: Evaluation Periods now has explicit published SET/SEF selectors in its Add/Edit modals and standalone forms, read-only previews, selected versions in the period list, and selected-version confirmation when opening. Saving a period saves its assignments in the same transaction. Selections cannot change while open or after feedback exists; closing an unused period allows changes again. Assignment synchronization no longer creates assignments or selects a newer version. Missing/invalid configuration blocks opening and evaluation, with no questionnaire fallback; SET activation requires 15 active questions numbered 1–15 for the existing workbook. Student/supervisor submission POSTs and period changes coordinate through a period row lock; submission writes are atomic, and existing feedback is checked on POST as well as GET. Django admin cannot open periods or directly add/change/delete period questionnaire assignments. No model migration or existing data rewrite was required. Twenty-four permission, form, lifecycle, and rendering tests passed using `teacher_eval.test_settings` with an isolated in-memory database. Read-only rendering against local records preserved data fingerprints. The eight audit checks now include regressions for strict resolution and SET compatibility while continuing to document remaining issues. MySQL concurrency was not load-tested, and no database submission uniqueness constraint was added. Publishing validation, editor issues, scoring consistency, and the other unaddressed findings below still require separate work.

## 1. Main assessment

The system already has the right starting idea: questionnaire versions, editable drafts, published versions, and one questionnaire assignment per evaluation period and evaluator type. Retain that foundation.

The main weakness is that these rules are enforced inconsistently. The editor is flexible, the detailed spreadsheet assumes a fixed instrument, and fallback paths can quietly select questions outside the intended period assignment. Submission storage and reporting also have integrity gaps. A redesign should make the approved instrument and scoring policy explicit, rather than simply making the editor more restrictive or more complicated.

Recommended starting design: an institution-approved SET/SEF template with fixed sections, item positions, scale, scoring policy, and export layout; allow controlled new versions of the wording. Bind an explicitly chosen published SET and SEF version to each period before opening. Keep published versions immutable and never silently substitute another questionnaire.

This is a code and data audit, not a claim that the instrument is academically validated or that all deployment security requirements have been reviewed. The repository's “CMO” label was not verified against an authoritative institutional or regulatory document. Institution-specific approval, required wording, weights, and interpretation remain decisions for the responsible academic office.

## 2. Scope and evidence

Reviewed:

- Questionnaire models, authoring forms, management views, templates, and routes.
- Draft creation, duplication, default loading, publishing, deletion, and discovery.
- Period assignment, locking, opening, and editing.
- Student and supervisor evaluation submission, item validation, scoring, and duplicate handling.
- Detailed SET spreadsheet export, shared report calculations, document export, and legacy backfill logic.
- Default question wording, displayed scale, and supervisor verification guidance.
- Read-only aggregate checks against the configured local database.

No application behavior, questionnaires, responses, or database records were changed for this audit. Added only this report and `questionnaire_audit_checks.py`. The latter runs eight mocked reproductions of current behavior without database writes. All eight passed: here “passed” means the described behavior was reproduced, including defects; it does not mean those behaviors are acceptable.

Limitations: no browser usability session, concurrency load test, migration rehearsal, official instrument comparison, or statistical validation was performed. Existing working-copy changes were included as found. Data checks are a local snapshot, not an assertion about a deployed database. Existing seed/import data may explain some anomalies; their origin was not established.

## 3. How the current system works

### Data relationships

```mermaid
flowchart LR
    V[Questionnaire version: type and status] --> Q[Question items: section, order, wording]
    P[Evaluation period] --> A[Assignment per evaluator type]
    A --> V
    F[Feedback: evaluator, teacher, period, totals] --> R[Item answers: rating 1 to 5]
    R --> Q
```

`Feedback` has no direct questionnaire-version reference. Its actual instrument must be inferred from its answer rows. If answers are missing, the feedback record alone cannot establish which version was presented.

### Current lifecycle

1. A secretary account (`admin` role) creates a draft from a published version. A defaults endpoint creates SET and SEF drafts together.
2. Each item has its own Save form. Questions carry section text, description, display order, active status, and optional verification guidance.
3. Publishing requires at least one active question and no duplicate active display orders. It records publisher and time.
4. The normal editor blocks edits/deletes to published questions.
5. Period creation/editing runs an assignment helper. It chooses the highest published version number for each evaluator type; unlocked, unused assignments can be updated to that version automatically.
6. The dedicated Open action checks assignment validity, then opens and locks the period assignments.
7. Evaluation forms resolve questions from the assigned version. If unavailable/empty, they fall back to the highest published version, then to every active question of the evaluator type.
8. POST handlers validate each resolved answer as an integer from 1 to 5, create feedback and item answers, and update student submission status.
9. Scores are total points divided by the maximum possible points, multiplied by 100. The detailed SET spreadsheet specifically expects 15 items.

### Who can manage questionnaires

Questionnaire management checks `is_secretary_role()`, which currently means primary role `admin`, not `superadmin`. Superadmin manages evaluation periods. Questionnaire versions themselves have no college/department scope, so secretaries operate on shared institution-level instruments. This may be intentional, but responsibility and approval need to be explicit.

Sources: `core/view_helpers/roles.py:98`, `core/views_questionnaire.py:159`, `core/views_superadmin/evaluation_periods.py:46`, `core/models.py:1021`.

## 4. Local database snapshot

| Check | Observed result |
| --- | --- |
| Published versions | Student SET v1: 15 active items; supervisor SEF v1: 15 active items |
| Draft versions | Student v3, v4, v5: 15 active items each |
| Differences from published SET v1 | Each existing draft differs at question position 1; no other item-level differences were detected in the compared fields |
| Evaluation periods | 8 total; 1 open |
| Period questionnaire assignments | 16; none missing, pointing to drafts, or mismatching evaluator type |
| Open assignments without a lock | 0 |
| Questions without versions / evaluator-type mismatches | 0 / 0 |
| Duplicate active orders within a version | 0 |
| Feedback records | 457 |
| Feedback records with no item answers | 4, all supervisor records |
| Duplicate student submission groups | 18 groups sharing evaluator + offering + period |
| Duplicate supervisor course groups | 3 groups sharing teacher + period + evaluation course |
| Ratings outside 1–5 | 0 |
| Feedback containing answers from multiple versions | 0 |
| Answer-bearing feedback disagreeing with its assigned period version | 0 |
| Answer-bearing feedback with unexpected/missing question IDs for that assigned version | 0 |
| Stored totals/percentages inconsistent with answer rows | 1 feedback record |
| Database `ATOMIC_REQUESTS` | False |

A duplicate group means multiple records under the grouping key, not the number of extra rows. Supervisor grouping reflects the current handler's apparent one-per-course policy; if multiple supervisors are intended to evaluate independently, that policy must be changed. These counts establish anomalies to investigate, not who created them or whether the data is real, imported, or seeded.

An initial diagnostic comparing text columns across tables encountered MySQL error 1267 (mixed `utf8mb4_unicode_ci` / `utf8mb4_0900_ai_ci` collations). The checks were completed by comparing those values in Python. This does not establish a questionnaire request failure, but schema collation consistency deserves a separate migration review.

## 5. Findings requiring attention before deployment

Priority meanings: **High** affects integrity, historical interpretation, or acceptance of evaluations. **Medium** affects operational clarity, governance, or maintainability. Priorities are audit judgments.

### Q01 — High: Duplicate submission prevention is incomplete

**Evidence:** `core/views_student/evaluation.py:82` and `core/views_supervisor/evaluation.py:100` reject an existing feedback record only on GET. On POST they proceed to create another record. Student `enrollment.is_submitted` prevents an ordinary later submission when consistent, but it does not serialize concurrent requests. Supervisor submissions have no equivalent submitted-enrollment flag. `Feedback` has no uniqueness constraint for an evaluation's business key (`core/models.py:346`).

**Consequence:** A supervisor POST can be replayed after success; simultaneous student POSTs can both pass initial checks. Duplicate records can change response counts and averages. The observed duplicate groups are consistent with this risk, but their cause was not proven.

**Recommendation:** Define the intended uniqueness separately for SET and SEF, reject duplicates on POST, use a transaction and an appropriate row lock, and enforce uniqueness in the database. Decide whether SEF is one evaluation per supervisor or one per teacher/course/period. Database design must account for nullable offering/course fields and MySQL's supported constraint behavior; do not assume a PostgreSQL-style partial unique constraint is enforced on this database.

### Q02 — High: A submission is saved across independent writes

**Evidence:** Both evaluation handlers create `Feedback`, invalidate report state, bulk-create answers, and, for students, update enrollment separately. There is no encompassing `transaction.atomic()`; request-wide transactions are disabled.

**Consequence:** A failure after the feedback insert can leave feedback without answers, stale totals, or enrollment status inconsistent with storage. Report approval/release state can change despite an incomplete submission. Four supervisor records currently lack answers; the failure path that produced them is unknown.

**Recommendation:** Make validation and all authoritative submission writes one transaction, synchronized with period closure and duplicate protection. Keep external notifications/cache operations after commit. Test injected failures after each write, not only successful submissions.

### Q03 — High: Questionnaire resolution can silently substitute another instrument

**Evidence:** `core/view_helpers/questionnaires.py:31` falls back from an assigned version with no usable questions to the highest published version. If none works, its final query selects every active question of that evaluator type, without restricting version or publication status. It does not itself reject an assigned draft. Mocked reproductions confirm all three behaviors.

**Consequence:** Misconfigured/legacy periods can show a different instrument or combine drafts and published questions. The normal local database currently has valid assignments, so this is a confirmed failure path rather than a claim that today's open period mixes versions. Empty final results also are not blocked by either POST handler; an empty answer list computes a score of zero.

**Recommendation:** Fail explicitly if the assigned published instrument is missing, empty, invalid, or incompatible. Never resolve “latest” when accepting an evaluation or reconstructing a historical report. Bootstrap/migration repair should be a separate administrative action.

### Q04 — High: Publishing accepts instruments the spreadsheet cannot represent

**Evidence:** `core/views_questionnaire.py:522` allows one or more active questions with unique display orders. `core/exports/set_detailed_rating.py:104` requires exactly 15 student questions, and its later code expects positions 1–15, maximum score 75, and sections split 6/5/4. Those assumptions are absent from publishing validation.

**Reproductions:** One question can be published; 14 questions are rejected by the detailed export; 15 uniquely numbered questions at positions 2–16 pass the export's count check but cause `KeyError` while producing rating rows. Other exports may still display a stored percentage, masking incompatibility.

**Recommendation:** Choose between a fixed approved instrument and genuinely dynamic reports. For the present workbook, validate exactly positions 1–15 and the approved section mapping before publishing/opening. Wording changes also need review because the spreadsheet layout/template is not generated from questionnaire wording. A new instrument structure requires a matching report schema/template.

### Q05 — High: The same SET/SEF scores can produce different final ratings

**Evidence:** `core/views.py:1586` computes SET × 0.60 + SEF × 0.40. `core/report_docx_exports.py:211` calculates `(SET + SEF) / 2`; a legacy document builder in `core/views.py:2327` also contains the latter formula. Actual visibility depends on the report route and template used.

**Example:** SET 90 and SEF 70 produce 82 with 60/40 and 80 with 50/50. The snapshot's one item-total mismatch is a separate issue; it is not evidence that this weighting discrepancy caused that row.

**Recommendation:** Have the academic office select the authoritative formula. Store a scoring-policy version with the period/instrument, calculate once, and reuse the result across dashboards, PDFs, DOCX, and spreadsheets. Include explicit rounding and missing-component rules.

### Q06 — High: Opening validation can be bypassed through period create/edit

**Evidence:** `EvaluationPeriodForm` exposes `is_open` (`core/forms.py:946`). Add/edit handlers save the form and ensure assignments without running `questionnaire_assignment_errors_for_period()`. Only `evaluation_period_toggle_open()` runs those checks (`core/views_superadmin/evaluation_periods.py:116`). The model's save logic does not supply the missing questionnaire readiness gate.

**Consequence:** A period can be opened through a different route despite incomplete instruments. Evaluation handlers primarily rely on `is_open`; they do not independently enforce start/end dates. Whether dates should schedule access or are informational is unspecified.

**Recommendation:** All open/close transitions must call one service that validates and locks the chosen versions atomically. Decide whether access is manual, scheduled, or both, then enforce that policy consistently.

### Q07 — High: Published immutability and assignment locks are application conventions

**Evidence:** Normal questionnaire views check draft status, which is useful. However, `core/admin.py:35` registers questions, responses, versions, and assignments with ordinary editable admin behavior. Models do not prevent published content edits, reassignment of a locked period, or answers linked to an incompatible version/type. Rating choices are not an explicit database check constraint.

**Consequence:** A privileged Django admin or maintenance script can rewrite historical meaning without creating a new version. This is an authorized-access integrity concern, not a claim of unauthenticated access.

**Recommendation:** Centralize lifecycle rules, make published content and historical answers read-only in admin, restrict maintenance paths, enforce viable database checks, and log controlled corrections. Ordinary `save()` validation alone does not protect bulk updates or direct SQL; application permissions and maintenance discipline still matter.

### Q08 — High: Legacy backfill can invent item answers

**Evidence:** `core/management/commands/backfill_set_questionnaire_responses.py:31` selects active student questions across every version. `_ratings_for_missing_questions()` constructs ratings using a deterministic pseudo-random distribution to fit a target total; `_target_total()` can default to 60. There is no provenance field on the saved answer identifying it as inferred.

**Consequence:** An aggregate score cannot establish the original answers. Generated rows can look like genuine item-level evaluations. With multiple active draft/published versions, the global question-count check can also fail. No evidence establishes that this command produced the current records, and it was not run during this audit.

**Recommendation:** Keep aggregate-only historical records explicitly marked as aggregate-only. Do not fabricate item answers for real reporting. Isolate synthetic data tools to demo environments and track provenance. If original answers exist elsewhere, import them with source evidence and the correct version mapping.

## 6. Workflow, governance, and questionnaire-quality findings

### Q09 — Medium: “Latest” and assignment behavior are difficult to predict

`latest_published_questionnaire_version()` means highest version number, not most recently published timestamp (`core/view_helpers/questionnaires.py:7`). Editing an unlocked, unused period can move its assignments to that highest version. A newly published version does not automatically replace a locked period's assignment. There is no explicit questionnaire selector in the period form.

Use visible, explicit SET/SEF selectors and show “Used by periods” / “Locked for period.” “Latest published” can be a convenient default during configuration; it should never be the instrument identity for an active or historical evaluation.

### Q10 — Medium: Draft discovery and navigation can strand work

`_selected_questionnaire_version()` accepts a `version` parameter only for published versions. The duplicate endpoint redirects to `?version=<draft>`, so selection falls back to published content instead of opening that draft. Draft editing works through `?draft=<id>&open_draft=1`, but the main version list contains only published versions. Existing drafts are not offered as a general list to resume. This helps explain why creating several drafts can feel loose.

Provide explicit Drafts, Published, and Archived lists with title, author, update time, and Resume/Preview actions. Redirect duplication to its actual editor. Preserve a durable draft link across validation errors. Archived status exists in the model, but a complete archive management flow was not found in these views.

Sources: `core/views_questionnaire.py:105`, `:159`, `:413`, `templates/admin/questionnaire_list.html:218`.

### Q11 — Medium: Per-question Save and Publish are separate operations

The draft editor has one form per question and a separate Publish form. Editing several visible text fields does not save them all; publishing submits only its own form. The server publishes saved database content, potentially different from the text currently visible on screen. Fields marked inactive are also forced back to active in add/edit handlers despite the form exposing `is_active`.

Use a single explicit Save Draft action or reliable autosave with visible completion status. Publish a saved preview and warn about unsaved edits. Choose a clear draft remove/disable policy and respect it. Normalize section definitions rather than repeating section names/descriptions on every question; `_group_questionnaire()` groups by both name and description, so tiny description differences split visually identical sections.

Sources: `templates/admin/questionnaire_list.html:398`, `core/views_questionnaire.py:288`, `:347`, `core/views.py:1500`.

### Q12 — Medium: Approval authority and scope are unspecified

Any primary-role secretary who can access these views can author and publish shared questionnaires; no separate reviewer, approval reason, source-document reference, or institution-level approval state is modeled. There are publisher timestamps but no complete content/assignment event history or parent-version link. `max(version_number)+1` and duplicate-order checks are not serialized, so simultaneous authors can cause conflicts. Multi-step draft creation/deletion is not consistently transactional.

Define whether the institution has one global instrument or approved college variants. For a global instrument, give authoring rights to designated staff and publication approval to an assigned owner. A separate reviewer is appropriate if institutional policy requires it; otherwise a deliberate owner approval with recorded reason can be sufficient. Add parent version, change summary, approval metadata, and event history. Serialize publishing/version allocation and edits against the same version record.

Sources: `core/views_questionnaire.py`, `core/view_helpers/questionnaires.py:162`, `:171`, `core/models.py:1021`.

### Q13 — Medium: The scale has two conflicting meanings in code

The evaluator templates describe frequency: Always/Often/Sometimes/Seldom/Never or Rarely manifested. `QuestionnaireResponse.RATING_CHOICES` describes agreement: Strongly Agree through Strongly Disagree (`core/models.py:1131`). Numeric storage is the same, but labels imply different respondent instructions, particularly in admin displays or future exports.

Store one approved scale definition with the instrument version and render its exact labels everywhere. Do not reinterpret old answers under new labels.

### Q14 — Policy decision: Item wording and unobserved behaviors need academic review

The default questions cover classroom management, content/pedagogy/technology, and commitment/transparency. Some combine several observations: the independent-learning/reflection/decision-making item and the learning-outcomes/expectations/grading/requirements item can be difficult to rate with one answer. Phrases such as “extensive and broad knowledge,” “immediate feedback,” or “appropriate” need a shared observation frame. This is a wording concern, not proof that an officially adopted instrument should be rewritten.

Both forms require every item to receive 1–5. Some students may not have used consultation hours; a supervisor may lack evidence for an item. There is no “not observed” path. Decide whether the approved instrument requires all ratings or permits a separate nonnumeric not-observed answer. If permitted, define minimum coverage and denominator rules; never convert not-observed to zero, neutral, or a fabricated score.

SEF displays suggested verification sources but does not store structured evidence per answer. Decide whether guidance alone is intended or whether reviewers must record an observation date/evidence note. Avoid collecting unnecessary student-identifying evidence.

For authorized wording revision, ask an academic reviewer to check one observable behavior per item, a stated evaluation period, neutral language, scale suitability, and consistent interpretation. Pilot revised wording with representative respondents before treating versions as comparable. This audit does not establish psychometric validity, reliability, or regulatory compliance.

### Q15 — Policy decision: Comments and confidentiality

Student comments are mandatory and placeholder comments are rejected; supervisor comments are optional and an empty one becomes “No additional comments.” Requiring a comment can encourage filler, which then enters sentiment processing. Decide whether comments should be optional, prompted, or required only in specific circumstances. An absence of commentary should not become synthetic substantive feedback.

Answers and comments link to identifiable evaluator accounts. They are not anonymous at the database level. Define who can see identities, raw comments, and aggregates, and when teacher reports become visible. This audit did not exhaustively verify all report permissions or confidentiality controls.

Sources: `core/views_student/evaluation.py:110`, `core/views_supervisor/evaluation.py:127`, `core/models.py:352`.

## 7. Recommended deployment logic

### Prefer a controlled instrument for the first deployment

| Design | Strength | Cost / risk |
| --- | --- | --- |
| Approved fixed SET/SEF structure with versioned wording | Fits the existing 15-item SET workbook; easier to approve, explain, and compare | Structural changes require an explicit new approved schema/export |
| Fully configurable survey builder | Supports different counts, sections, scales, weights, and question types | Requires dynamic exports, versioned scoring schemas, validation, compatibility rules, and much broader testing |

For this project, the first option is the more manageable starting point. Confirm the official SET and SEF structure before coding stricter rules; the existing 15-item defaults are implementation evidence, not proof of institutional approval. Do not build an unrestricted survey designer just to solve draft/version confusion.

### Proposed lifecycle

```mermaid
flowchart TD
    A[Create draft from approved version] --> B[Save all edits]
    B --> C[Preview exact evaluator form and report compatibility]
    C --> D[Approve and publish immutable version]
    D --> E[Select SET and SEF versions for configured period]
    E --> F[Validate and open period; freeze assignments]
    F --> G[Submit once in one transaction]
    G --> H[Close period and produce version-labeled reports]
    H --> I[Retain answers, wording, scoring policy, and history]
```

Publishing makes an instrument available. Opening a period activates the versions selected for that period. Publishing a newer instrument must not change an open or previously used period. After any submission, an instrument correction should produce a new version and a deliberate new evaluation cycle or an approved exceptional correction plan; never silently switch versions midway.

### Minimal authoritative data to add or formalize

- **Version:** evaluator type, approved template/schema ID, version number, parent version, title, status, scale definition, scoring-policy ID, change summary, content checksum, publication/approval metadata.
- **Sections/items:** stable item code, section ID, unique item position within version, wording, verification instructions, and inclusion/requiredness policy. Keep codes distinct from editable display text.
- **Period assignment:** explicitly selected version per evaluator type, activation/lock metadata, approving actor. A lock is a rule enforced by the service and admin permissions, not just a Boolean.
- **Submission:** direct assigned-version reference, assignment reference, evaluator/target/context, unique submission identity, timestamp, item count, total, maximum score, normalized score, scoring-policy ID, and provenance. An immutable version reference plus enforced version immutability usually suffices; a full text snapshot per submission is optional additional protection.
- **Answer:** submission, question from that same version, legal rating or separately modeled not-observed state. Enforce `(submission, question)` uniqueness and a numeric range check. Validate cross-table version/type consistency in the service because ordinary check constraints cannot generally express those joins.
- **Audit events:** actor, action, time, affected version/assignment, reason, and before/after metadata for approved lifecycle events. Preserve historical evidence instead of overwriting it.

### Submission contract

1. Recheck evaluator authorization, target scope, enrollment, period access policy, and duplicate status on POST.
2. Lock the authoritative enrollment/assignment/period records needed to coordinate submission with other submissions and period closure. Choose one consistent lock order.
3. Load the exact assigned immutable version. Reject missing, nonpublished, empty, or incompatible configuration.
4. Compare the form's version/content token with the assigned version and reject stale forms explicitly. A hidden token identifies the form; it is not trusted authorization.
5. Accept exactly the expected question IDs; reject missing, unexpected, duplicate-valued, or out-of-range answers. Handle not-observed only if policy allows it.
6. Compute totals server-side using the versioned scoring policy.
7. Save submission, all answers, submission status, and authoritative report invalidation in one transaction. Database uniqueness is the final duplicate safeguard.
8. Return a stable receipt/redirect. A retry of an already accepted submission should return its receipt or an already-submitted result, without inserting new feedback.

### Scoring and historical reporting

Current item percentage is `sum(ratings) / (5 × answered item count) × 100`. With all required ratings answered, 1 everywhere produces 20%, 3 produces 60%, and 5 produces 100%. This is a percent-of-maximum scale, not a zero-to-100 rescaling where the minimum equals zero. Keep or change it only with academic approval.

For the current 6/5/4 section split, equal item weights imply section influence of 40%, 33.33%, and 26.67%. Equal section weighting would be a different policy. Record the approved choice explicitly.

Choose 60/40 or 50/50 SET/SEF weighting, descriptive cutoffs, rounding, minimum response coverage, and treatment of a missing SET or SEF component. Do not silently interpret missing as a real zero or show a final rating as complete when a required component is absent. Compare results across instrument versions only under an explicitly documented compatibility policy.

Historical exports must resolve the submission's actual instrument and show version, scale, scoring policy, included/excluded counts, and exclusion reasons. The current detailed workbook skips incomplete feedback and records a count on its Integration Guide sheet; the HTTP response does not prominently warn the operator. Make exclusions visible before download and avoid presenting a subset as a complete cohort.

## 8. Implementation sequence and preservation of existing data

1. Agree on the official instrument, owner, SET/SEF uniqueness rules, final-score formula, and whether structural editing is allowed.
2. Preserve a backup and classify the existing duplicate groups, missing answers, and score mismatch. Distinguish real, demo, imported, and aggregate-only records. Do not automatically delete duplicates or regenerate answers.
3. Fix POST duplicate checks, atomic submission storage, strict questionnaire resolution, and every period-opening path. Add targeted failure/retry/concurrency tests.
4. Add direct submission-to-version linkage and scoring provenance. Backfill versions only when actual answer question IDs unambiguously establish the version. Do not infer a version merely from today's latest version or an assumed historical assignment.
5. Resolve duplicates through an approved reconciliation process, then add compatible database uniqueness/range constraints. Confirm transaction-capable tables and supported MySQL features.
6. Align publication checks with the approved report schema; unify scoring in one service; make admin honor immutability.
7. Improve draft discovery, Save Draft, preview, approval, assignment visibility, and audit history.
8. Rehearse migration and complete a full cycle on a staging database: configure, open, submit, close, approve/release, export, and inspect old periods after publishing a new version.

Keep legitimate existing comments/evaluations and their account links. Reconciliation must preserve an evidence trail and avoid reinterpreting old answers under new question wording.

## 9. Acceptance scenarios for the implementer

| Scenario | Required result |
| --- | --- |
| Publish empty/structurally invalid SET | Clear validation error; no publication |
| Publish a saved draft with one or more unsaved edits visible | Require save/review; publish exactly the reviewed content |
| Publish v2 while an open period uses v1 | Existing evaluators and historical reports continue to use v1 |
| Assigned version is absent, empty, draft, or wrong type | Block evaluation with an actionable configuration error; no fallback |
| GET form then assignment changes before POST | Explicit stale-form rejection; no partial submission |
| Submit invalid/missing/unexpected or repeated question values | Reject safely and retain entered answers for correction |
| Replay successful supervisor POST | No second record |
| Two student POSTs arrive simultaneously | One accepted submission and one stable duplicate result |
| Close period during submission | Defined, serialized outcome; no acceptance after closure has won the lock |
| Failure during answer insertion or enrollment update | No partially accepted feedback or report state |
| Change published content through Django admin | Denied or routed through approved version/correction procedure |
| Detailed SET positions are 2–16 or item count is 14/16 | Block incompatible publication/activation; never an export crash |
| Feedback lacks original item answers | Clearly labeled aggregate-only/incomplete; no invented answers |
| SET 90 and SEF 70 | All applicable views and exports agree with the chosen policy |
| Missing SET or SEF / insufficient observed answers | Clearly incomplete or explicitly handled under approved policy |
| Multiple secretaries edit/publish simultaneously | No duplicate version number, partial clone, or publish/edit race |
| Revisit a draft after leaving the page | Draft can be listed, resumed, and previewed |
| Publish newer questionnaires after closing an old period | Old report wording, item identity, counts, and scores stay reproducible |

## 10. Questions for the reviewer

1. Is there one approved institution-wide SET/SEF instrument, or can colleges maintain variants?
2. What source document defines exact wording, sections, scale, scoring weights, and descriptive cutoffs?
3. Who authors, reviews, publishes, selects versions, and opens a period?
4. Should each supervisor evaluate independently, or is one SEF allowed per teacher/course/period?
5. Must all items be observed? If not, what coverage and denominator rules apply?
6. Are student comments mandatory, and who may see respondent identities or raw comments?
7. Does publishing mean “available for selection,” or is an explicit next-period default needed?
8. Which report format is authoritative, and must new versions remain compatible with the current 15-item spreadsheet?
9. How should real legacy duplicate, incomplete, and aggregate-only data be retained and labeled?

## 11. Copyable handoff request

> Please review this questionnaire audit for a Django/MySQL faculty evaluation system. Propose a concrete deployment design that preserves historical responses and uses explicit immutable questionnaire versions per evaluation period. Prefer a controlled approved SET/SEF template unless our institutional requirements justify a general survey builder. Address duplicate submission rules, atomic storage, strict period assignment, publication/report compatibility, consistent scoring, draft recovery, and author/reviewer permissions. Separate confirmed code defects from academic policy decisions. Give a proposed schema, lifecycle, UI flow, migration plan for existing data, and acceptance tests. Do not assume that a “CMO” label proves the current instrument or scoring weights are officially approved, and do not reconstruct missing item answers from aggregate scores.

## 12. Reproduction and technical references

Run the included mocked behavior checks from the Django project directory:

```powershell
../.venv/Scripts/python.exe docs/audits/questionnaire_audit_checks.py
```

Expected audit result: eight current-behavior checks pass. Rework these into desired-behavior regression tests when implementing the fixes. Database snapshot counts were gathered separately using read-only ORM queries; this check file does not re-query or modify that data.

The transaction recommendation follows Django's documented `atomic()` and `on_commit()` behavior: [Database transactions](https://docs.djangoproject.com/en/6.0/topics/db/transactions/). Use database uniqueness/check constraints where supported, alongside service validation: [Constraints reference](https://docs.djangoproject.com/en/6.0/ref/models/constraints/). Coordinate concurrent writes using supported row locks inside a transaction, with tests on the actual MySQL engine: [QuerySet select_for_update](https://docs.djangoproject.com/en/6.0/ref/models/querysets/#select-for-update).

These references support the engineering mechanisms. They do not determine BISU's questionnaire wording, approval authority, or academic scoring policy.
