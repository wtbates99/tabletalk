# Releases

Publishing a GitHub release tagged `vX.Y.Z` runs `.github/workflows/publish.yml`.
That workflow checks that the tag matches `version` in `pyproject.toml`, builds
and inspects the wheel and source distribution, and publishes to PyPI.

## Checklist

- [ ] `make check` passes on a clean checkout.
- [ ] `make docs` builds with no warnings.
- [ ] `make demo`, `make replay`, and `make monitors` pass.
- [ ] `make screenshots` produces no unexpected image changes.
- [ ] Any path claimed as verified in the README was run against the real
      service for this release. Everything else stays under "Not verified".
- [ ] `version` is updated in `pyproject.toml` and `docs/conf.py`.
- [ ] The changelog's `Unreleased` section becomes the new version, with the
      date and any migration notes.
- [ ] The wheel installs in a fresh virtual environment, and
      `tabletalk --version` and `tabletalk --help` run.
- [ ] `LICENSE` and `LICENSE_HISTORY.md` agree. Legal questions go to an
      attorney, not to engineering review.
- [ ] The repository owner approves publication.

Versioned formats (`tabletalk.*/v1`) change only by adding optional fields. A
breaking change gets a new schema version and a migration note.

## Upgrading from releases before 0.6.0

1. Back up editable TableTalk resources.
2. Run `dbt parse` and `dbt docs generate`.
3. Run `tabletalk migrate` in the project root.
4. Run `tabletalk propose` to review the new agent and eval format.
5. Approve exact proposal bytes.
6. Run each regression suite.
7. Approve a new baseline only after every failure is resolved or recorded.

`tabletalk migrate` adds schema identifiers to compatible project, agent, eval,
and semantic YAML. It rejects removed pre-dbt agent formats. Immutable old
artifacts are not rewritten.
