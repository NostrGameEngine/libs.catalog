# NGE release train

Run the scheduler on a persistent host with Python 3.11+ and the GitHub CLI.
An authenticated read-only plan never dispatches, creates a branch or tag, or publishes.

```sh
python3 release_train.py 0.3.0 --dry-run
python3 release_train.py 0.3.0 --dry-run --version box2d4j=3.1.2
```

The manifest records audited internal dependencies of NG Engine Next 2, the
release branch of each repository, and the Maven coordinates to verify. Review
the graph whenever a repository adds or removes internal dependencies. The
scheduler derives edges from each consumed pin and its publishing repository;
`depends_on` adds dependencies not represented by a shared catalog pin. External
projects are not writable targets. The dry run also reads the exact Next 2
catalog and stops on an internal Maven or Gradle plugin alias whose publisher
is missing from the release graph or whose artifact is not checked. Add new
publishers to the audited manifest rather than letting catalog aliases silently
expand the set of writable repositories. Version families such as ANGLE and
Box2D have their own numbering; give them explicit overrides rather than
risking a downgrade.
Required Maven assets may be listed as `group:artifact`,
`group:artifact:extension`, or `group:artifact:extension:classifier`.
The train waits for every declared asset; for example, ANGLE needs all six
platform classifiers as well as its main JAR and POM.
An audited `historical_artifacts` entry applies only to checking an exact older
baseline version. New releases always require the full `artifacts` list,
including the implementation JAR and marker POM of each declared Gradle plugin.
The engine list covers public runtime modules (including World 2D and web),
not just the core. MokaVM includes its same-version compiler and runtime
dependencies, and Chicory includes the parent POM required by consumer builds.
An unchanged repository retains the version of its last published and available tag.
The dry run flags a missing or disabled workflow, a mismatched release branch
or tag, a missing artifact, or a target version which cannot be safely used.
It reads each participating repository's catalog at the planned commit and
checks its stable pins against the releases projected to precede it. Missing
pins and attempts to downgrade a local dependency block the train before dispatch.
Repositories whose dependency releases are blocked are marked as waiting rather
than checked against the obsolete catalog pins.
If an unchanged dependency's catalog pin is stale, reconcile it with the
verified, already published release before executing the train. A skipped
repository never publishes merely to refresh its catalog entry.

## Trust and deployment

* The server identity needs **Actions: write** on `libs.catalog` only, and the
  ability to read the public repository metadata and run status. Set the
  repository variable `RELEASE_TRAIN_SCHEDULER_ACTOR` to the exact login of that
  dedicated identity (including `[bot]` for an App). The relay rejects missing
  configuration, other actors, and reruns initiated by anyone else before
  opening the protected environment. It then validates the repository allowlist,
  branch and immutable SHA before dispatching just `release-train.yml`.
  It does not publish or edit code.
  GitHub does not offer a permission for one dispatch endpoint or one workflow;
  this scope also permits other Actions operations on `libs.catalog`. Keep its
  other workflows unprivileged or separately gated and grant no Contents write.
* `release-train-dispatch` in this repository uses a dedicated GitHub App
  installed on the selected repositories with **Actions: write** and
  **Contents: read**. Configure `RELEASE_DISPATCH_APP_CLIENT_ID` as a variable and
  `RELEASE_DISPATCH_APP_PRIVATE_KEY` as an environment secret. No private key goes
  on the scheduler.
* The target's `release-train-publish` environment uses its repository-scoped
  publisher App secret. Use credentials for an App installed only on that
  repository, not a shared organization-wide signing key. Grant Contents and
  Pull requests write, Actions and Checks read. Its token can create the narrow
  dependency-pin PR and publish the checked tag. Restrict the environment to the
  configured release branch. The known repository publisher still does the build,
  signing and Maven deployment using its existing secrets. Do not give the app
  a branch-protection bypass. Required PR checks and reviews still apply.
* The target's receipt job only sees the result of its known stable release
  workflow. `RELEASE_CATALOG_REPORT_TOKEN` must use a separate identity from
  the scheduler, with Actions write on this repository and no Contents write.
  The relay rejects the receipt identity even though both tokens can call the
  dispatch API. The recorder verifies the tag, commit and Central files before
  updating only the mapped stable keys. The scheduler retries reconciliation
  after Maven replication if the first receipt was early.
* The legacy all-repository Catalog refresh is separate from the train. If still
  needed, configure `NGE_CATALOG_REFRESH_ACTORS` with a JSON array of permitted
  maintainer logins and set a replacement `CATALOG_PROPAGATION_TOKEN` only in the
  protected `catalog-legacy-propagation` environment. Do not list the scheduler
  identity. Before issuing a server token with Actions write, revoke the old
  token and remove any repository- or organization-scoped copy of the legacy
  secret accessible to this repository. Do this even if propagation is disabled:
  old workflow revisions do not have the current environment and actor guards.
  If legacy refresh is no longer needed, do not create a replacement token.
  Its automatic push trigger additionally requires `NGE_PROPAGATE_CATALOG_ON_PUSH=true`;
  leave that off during rollout to avoid unrelated builds or snapshot deployments.
* Install wrapper files on the default branch and, if different, the configured
  release branch. The wrapper rejects other refs. Keep both the control workflows
  and their Python entry points under normal branch protection and review.
* Before enabling a repository, audit its existing publisher and verify the
  stable release reads the declared pins. A missing or nonstandard publication
  path remains a blocker, not a reason to bypass release safeguards.

## Starting and resuming a real train

Only after reviewing the plan and enabling every target, use `--execute`
and an explicit, durable `--state` file. The same arguments resume that train.
Keep it in an existing private directory on a persistent filesystem that supports
file and directory `fsync` and local file locking. The active process locks its
state file; run just one train at a time.

A dispatch intent is persisted before any write. If the response is lost,
the scheduler searches for the existing run by its unique train identifier
instead of dispatching it twice. If GitHub explicitly rejects the dispatch
with an authentication, permission, missing workflow, or validation error,
correct the cause and resume using the same state file. The train stops on a
failed publisher or unverified catalog update. Do not delete the state file
to retry a partial release:
inspect the existing tag, publication and run first. The next repository only
starts after both the exact Maven artifacts and the updated catalog pins exist.
The publisher must succeed for that exact tag and commit; a successful run for
a different release at the same commit is not enough.

Do not use the real mode to validate this repository. Use the dry run and the
unit tests instead:

```sh
python3 -m unittest -v
```
