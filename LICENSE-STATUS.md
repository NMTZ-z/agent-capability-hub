# Framework license and distribution scope

The framework uses the root `LICENSE` and SPDX expression `MIT`.

## What this covers

The first-party ACH framework code, original project documentation, self-authored
tests and demonstration examples are covered by the root MIT license, except
material carrying its own third-party notice or attribution. Preserve the MIT
copyright and permission notice in copies or substantial portions.

## External capability assets are separate

The root license does not relicense WorkBuddy or any other third-party Skill,
Expert, Workflow, Recipe, avatar, payload, imported source or user data. Such
material retains its original ownership, license, attribution and usage limits.
ACH admission and review do not grant copyright permissions. A source manifest,
recommendation, hash match or successful review is not redistribution permission.

In particular, legacy `library/`, external `sources/` and `staging/`, private
review packets and user-managed data roots are not an MIT asset bundle. Existing
third-party notices must remain intact. Referenced upstream licenses apply to
those materials, not automatically to the framework or every imported package.

The candidate wheel ships the framework, its review instructions and recommendation
metadata, plus the license notices. It does not ship third-party capability bodies,
avatars, dependencies, a preapproved Library or private review records. Third-party
Python dependencies are obtained separately and retain their own licenses.

This framework-only snapshot is prepared for review; it does not itself publish a release.
