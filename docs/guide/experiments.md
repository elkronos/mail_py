# Experiments: methodology

Randomly assigning people to different message versions is the most reliable
way to learn what works, whether that's a subject line, a salutation, a
sender, or the length of an appeal. This tool implements the design side
carefully, so that the analysis side is straightforward. The
[experiment walkthrough](../tutorials/survey-experiment.md) shows it end to end.

## How assignment works

`assign_variants` (used by `mail_merge(..., seed=...)` and `--seed`) does:

1. **Find the units.** A unit is a person's normalized address, or their
   participant id with `--id-field`, or their cluster with `--cluster-field`.
   Rows that share a unit get one arm, so a person on two rows can't be sent
   both versions.
2. **Stratify:** group the units by the values of the `strata` columns.
3. **Order units reproducibly:** within each stratum, sort the units by
   SHA-256 of the seed and the unit key. This makes the assignment
   independent of the row order in your file.
4. **Fix arm sizes:** each arm gets the whole part of its exact share,
   *n* × weight / total, computed with fractions, so `[1, 3]`, `[0.1, 0.3]`
   and `["1", "3"]` are the same design. The places left over go to arms by
   systematic sampling over the fractional parts, in an order drawn at
   random, so each arm's expected size is exactly its share at every stratum
   size. Under 2:1 weights the only person in a stratum lands in the first
   arm two times in three, not always.
5. **Deal the labels:** sort the arm labels by numbers from a generator
   seeded with the algorithm name, the seed, the block and the stratum
   values, and deal them to the ordered units.

The result is **complete randomization within strata** (a blocked design):
every arm's size in every stratum is the floor or the ceiling of its target,
and every assignment with those sizes is equally likely.

### Why not flip a coin for each person?

Independent coin flips (Bernoulli assignment) are also random, but the arm
sizes vary by chance. With 40 people, a 25/15 split isn't unusual, which costs
statistical power and invites doubts about balance. Fixing the arm sizes
avoids both problems (Gerber & Green, 2012, ch. 3–4).

### Why stratify?

If a characteristic strongly predicts the outcome (for example, past
participation predicts survey response), randomizing within its levels
guarantees the arms are balanced on it. That removes a source of chance
imbalance and makes the estimate more precise (Gerber & Green, 2012, §4.4).
Stratify on a few important, pre-treatment variables, not on everything: each
stratum should contain at least as many people as there are arms, ideally many
more.

Before sending, a warning names strata with fewer units than the arms (or the
weights) need, where some arms get nobody, and values of a strata column that
differ only in case or spaces (`Biology` and `biology `), which make separate
strata. The preview prints the arm counts in every stratum, and
`MergeReport.balance()` returns them.

### What determines the assignment

The same inputs always give the same assignment, on any machine and Python
version. The inputs are:

- the seed, as text without surrounding spaces: `--seed 2024`, `seed=2024`
  and `seed=" 2024 "` agree;
- the unit keys (normalized addresses, ids or clusters) and which stratum
  each is in;
- the strata columns, in order, and their values as written;
- the arm names **in order**: the order of the `-t` options or of the
  templates passed to `mail_merge`, with a holdout last;
- the weights, as a ratio;
- the block: 1, or a later number for people added to an existing table;
- the algorithm, `assign-v2`.

It uses only SHA-256 and `random.Random(text).random()`, which Python keeps
stable across versions and which `PYTHONHASHSEED` does not affect. Version
0.2.0 used another algorithm, so the same seed gives other arms now; a table
written by 0.2.0 is reused as it is (see below).

**Record the seed before sending**, ideally in a pre-registration (for
example on OSF). A seed chosen after looking at several candidate assignments
defeats the purpose. The PRNG is Mersenne Twister, which is appropriate for
experimental assignment but not for secrets. Assignments are predictable to
anyone who knows the seed, so don't publish the seed before the study if
participants could exploit knowing their arm.

Options that would have no effect are errors, so a typo can't turn an
experiment off silently: `--seed` with one template and no holdout,
`--strata`, `--weights`, `--assignments`, `--holdout-weight`,
`--cluster-field` or `--exclude-before-assignment` without `--seed`, and a
number of weights other than the number of templates.

## The assignment table

`--assignments FILE` (`assignments_path=`) writes one row per person (one per
id with `--id-field`):

| Column | Holds |
| --- | --- |
| `address` or `id` | The person: their normalized address, or their id with `--id-field` (the table then holds no addresses). |
| `cluster` | Their cluster, with `--cluster-field`. |
| `variant` | Their arm. |
| one per stratum | Their stratum values, in the order of `--strata`. |
| `seed` | The seed. |
| `block` | 1, or the block they were added in. |
| `status` | How far contact got (below). |

A strata column can't have one of these names (or `address_key`); rename it
in the data. The table is written once every message has been validated,
after the send log checks and before the first message goes out, on dry runs
too. A run that stops on an error leaves no table behind.

The `status` column starts as `not_sent`, or `holdout` for the holdout arm,
and real sends update it when the run ends or stops: `sent`, `uncertain` (the
connection dropped after the message was sent, so it may have arrived),
`failed`, `bounced` and `excluded` (an exclusion list skipped the person).
`sent` and `uncertain` are final; a later run's outcome replaces the others.
Dry runs change nothing.

Cells that start with `=`, `+`, `-`, `@`, TAB or CR get a leading `'`, so a
spreadsheet shows them as text instead of running them as a formula; an
address such as `=1+1@example.org` is valid. `read_assignments()` gives the
table back as dicts without the `'`, so analysis scripts should read it with
that rather than with `csv`. `write_assignments(..., excel_safe=False)` writes
cells as they are.

Next to the table, `FILE.json` is the **design record**: the algorithm, the
seed and its SHA-256, the arms in order, the weights, the strata, the unit,
the id and cluster columns, whether exclusions came before assignment, a
SHA-256 fingerprint of each template, and for each block when it was made,
with which versions of the tool and Python, how many units, and how many in
each stratum and arm. Keep it with the table: it is what lets someone else
check the design. `design_path(FILE)` names it.

## Freezing the assignment

An existing table is reused. Everyone in it keeps their arm, whatever the
seed would give them now, so the arms survive a second run, a resumed run, a
re-sorted file, a fixed typo in a stratum value, and an upgrade of this tool.
Before reusing it, the run checks that the table was made with the same seed,
arms in the same order, the same weights (as a ratio), the same strata, the
same unit and the same cluster column. A difference stops the run and names
it; use the same settings, or a new file for a new experiment. A changed
template only gives a warning. A table from version 0.2.0 has no design
record: its seed and strata columns are checked, its arms are kept, a warning
says its weights could not be checked, and the record is written.

People who are not in the table are randomized as a **new block**, with the
next block number, and added to it; a warning names the block. Include
`block` in the analysis, for example as a stratum. A new member of a cluster
already in the table takes the cluster's arm.

A resumed run also compares each row's arm with the `variant` the send log
records for that address, and stops before sending if one differs. That
catches a run that lost its table: pass the original table as
`--assignments` or `--variants-from`.

### Reminders that follow the arms

`--variants-from FILE` (`variants_from=`) takes each row's arm from a table
and never writes it. `--variant-map ARM=TEMPLATE` (`variant_map=`) says which
template each arm gets in this run, and `ARM=` sends an arm nothing. The map
must name every arm of the table, and every row must be in the table. A
reminder in the arm's own wording:

```bash
email-merge -t reminder_a.txt -t reminder_b.txt -d panel.csv --from lab@example.org \
    --exclude responded.txt --variants-from assignments.csv \
    --variant-map control=reminder_a --variant-map personalized=reminder_b \
    --send --log reminder.jsonl
```

The log records the reminder's template name as `variant`, so use a new log
for each wave.

## Holdout arm and pilot-then-winner

`--holdout-weight W` (`holdout_weight=`) adds a no-contact arm named
`holdout`, with weight W next to the templates' weights. Its people are
validated, assigned and recorded in the table with status `holdout`, and
never sent anything: they are skipped with "holdout: the no-contact arm" and
don't count toward `--limit`. Comparing an arm with the holdout measures the
effect of sending at all. With a holdout, `--seed` works with one template.

A pilot that tests two texts on part of the list and then sends the better
one to the rest:

```bash
# Phase 1: a and b to a quarter each, half held back
email-merge -t a.txt -t b.txt -d panel.csv --from lab@example.org \
    --seed 7 --holdout-weight 2 --assignments pilot.csv --send --log pilot.jsonl

# Phase 2: the winner to the people held back, nothing to a and b
email-merge -t winner.txt -d panel.csv --from lab@example.org --variants-from pilot.csv \
    --variant-map a= --variant-map b= --variant-map holdout=winner --send --log phase2.jsonl
```

Analyze the pilot from `pilot.csv` alone: phase 2 is not randomized.

## Clusters

When people talk to each other, such as colleagues in one team or members of
one household, a message to one can reach the others, and the arms
contaminate each other. Randomize whole clusters instead: put a cluster id in
a column and pass `--cluster-field COLUMN` (`cluster_field=`). Every row of a
cluster gets the same arm, arm sizes and the small-strata warning count
clusters, and a cluster whose rows are in different strata is an error. The
table gets a `cluster` column. Analyze clustered designs with standard errors
clustered by that column; with few clusters, the effective sample size is
closer to the number of clusters than to the number of people.

## Pseudonymous ids

With `--id-field COLUMN` (`id_field=`), a participant id is the unit instead
of the address. Rows with one id get one arm, a person keeps their arm when
their address changes, and the table holds ids and no addresses, so it can be
shared for analysis under a data-use agreement without contact details. The
id is also written to every log record of the row and to `Result.id`, in any
run, experiment or not. An empty id is an error.

## Excluding before assignment

By default, people on an exclusion list are assigned like everyone else and
skipped when sending; the table records them as `excluded`. When the list is
an eligibility screen, such as people who already took part in a pilot,
`--exclude-before-assignment` (`exclude_before_assignment=True`) leaves them
out of the assignment and the table, so the arms are balanced among the
people who are contacted. It needs `--seed` and `--exclude`.

## Designing a good message experiment

- **Change one thing** between arms (or use a factorial design and analyze it
  as one). If the personalized version is also shorter, you can't tell which
  change mattered.
- **Define the outcome in advance**: responded within *N* days, clicked, or
  replied. Open tracking is unreliable (privacy proxies such as Apple Mail
  Privacy Protection pre-fetch images), so prefer outcomes you observe
  directly, like survey completion.
- **Keep units independent.** If colleagues forward messages to each other,
  arms contaminate each other. Randomize by team or household with
  `--cluster-field` (see [Clusters](#clusters)) if that's a concern.
- **Get ethics or IRB approval** that covers the experiment, where required.
  Experiments on communications with people are human-subjects research in
  many settings.

## Sample size

A quick normal-approximation formula for comparing two proportions *p₁*
and *p₂* with equal arms, two-sided α = 0.05 and 80% power:

*n per arm ≈ 7.85 × [p₁(1−p₁) + p₂(1−p₂)] / (p₁ − p₂)²*

| Baseline rate | Detectable lift | n per arm |
| --- | --- | --- |
| 40% | +5 points (to 45%) | ≈ 1,530 |
| 40% | +10 points (to 50%) | ≈ 385 |
| 10% | +3 points (to 13%) | ≈ 1,770 |

Small lists can only detect large effects. If yours is small, run the
experiment anyway only if a noisy answer is still useful, and report the
confidence interval rather than a significance verdict. Stratification
typically makes these numbers somewhat conservative.

## Analysis

Read the table with `read_assignments()`, join it to your outcome data by
address (or id), and compare rates between arms.
`examples/03_survey_experiment/analyze.py` reports the rates per stratum, the
pooled difference in proportions with Newcombe's (1998) hybrid score
interval, which is more accurate than the simple Wald interval in small
samples, and a stratum-weighted difference: the differences within strata,
weighted by stratum size, over the strata where both arms have people. For
stratified designs, a regression of the outcome on the arm with stratum fixed
effects (or a stratified estimator like this one) is standard (Gerber &
Green, 2012); add `block` to the strata when the table has more than one.

Leave out people the table records as `excluded`, who were never contacted,
and analyze everyone else as randomized (intention to treat), including
people whose message bounced or failed.

## References

- Dillman, D. A., Smyth, J. D., & Christian, L. M. (2014). *Internet, Phone, Mail, and Mixed-Mode Surveys: The Tailored Design Method* (4th ed.). Wiley.
- Gerber, A. S., & Green, D. P. (2012). *Field Experiments: Design, Analysis, and Interpretation*. W. W. Norton.
- Heerwegh, D. (2005). Effects of personal salutations in e-mail invitations to participate in a web survey. *Public Opinion Quarterly, 69*(4), 588–598.
- Joinson, A. N., & Reips, U.-D. (2007). Personalized salutation, power of sender and response rates to Web-based surveys. *Computers in Human Behavior, 23*(3), 1372–1383.
- Kohavi, R., Tang, D., & Xu, Y. (2020). *Trustworthy Online Controlled Experiments: A Practical Guide to A/B Testing*. Cambridge University Press.
- Newcombe, R. G. (1998). Interval estimation for the difference between independent proportions: comparison of eleven methods. *Statistics in Medicine, 17*(8), 873–890.
