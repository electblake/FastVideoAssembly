---
name: release-this
description: Build, publish, and verify a FastVideoAssembly Windows release on GitHub when the user asks to ship a version. Exclude review-only, changelog-only, and build-only requests.
---

# Release This

Work in PowerShell from the repository root. Follow [AGENTS.md](../../../AGENTS.md) for regression and retest rules and [the installer guide](../../../docs/installer.md) for build and release commands. Use the `gh-cli` skill at `~/.skills-manager/skills/gh-cli/SKILL.md` and `gh` for release operations. A release request authorizes publication through verification without further approval.

## Determine the release scope

- Check the branch, working tree, and origin with `git status --short --branch` and `git remote -v`. Identify the latest published stable tag and any prepared draft with `gh release list --repo electblake/FastVideoAssembly`. Fetch tags with `git fetch origin --tags`.
- Compare the published commit with the remote release branch on GitHub. Review the local log and diff since that tag, including staged, unstaged, and relevant untracked files. Keep unrelated changes out of the build and commit.
- Honor the requested version or bump. Otherwise choose the highest applicable SemVer bump from the stable tag and explain it using the changes. Use patch for compatible fixes, minor for compatible features, and major for breaking changes. Set `$releaseVersion` to the bare version and use `v$releaseVersion` for the tag. Before building or pushing, stop if that version is already published.

## Prepare and build

1. Complete the required pytest and Ruff checks and resolve failures before release. Record the test count and elapsed suite time.
2. Reconcile [CHANGELOG.md](../../../CHANGELOG.md) with the reviewed changes. Add missing user-visible entries under the existing categories, then move the Unreleased entries into `## [X.Y.Z] - YYYY-MM-DD` immediately below the retained `## [Unreleased]` heading. Use the local release date.
3. Update the project version in [pyproject.toml](../../../pyproject.toml) and [uv.lock](../../../uv.lock). Run the guide's locked sync and Inno Setup build commands. Check that the package includes new runtime modules and dependencies.
4. Confirm the embedded product version matches `$releaseVersion` and the checksum line matches both the computed SHA-256 and installer filename.

```powershell
$setup = "dist/installer/FastVideoAssembly-$releaseVersion-windows-amd64-Setup.exe"
(Get-Item $setup).VersionInfo.ProductVersion
Get-FileHash $setup -Algorithm SHA256
Get-Content "$setup.sha256"
```

## Publish and verify

1. Stage only intended release changes. Review `git diff --cached` and `git diff --cached --check`, commit, and push the release branch to origin. Confirm the remote branch points to the full `git rev-parse HEAD` SHA.
2. Write the new changelog section's body as UTF-8 Markdown to `build/release-$releaseVersion.md`. Keep generated notes and installer outputs outside the commit.
3. Use the [release commands](../../../docs/installer.md#release) with the selected version and full pushed SHA. For a prepared draft of the same tag, confirm the target and notes, upload missing assets with `gh release upload`, and verify both files before publishing the draft. Stop before modifying a draft whose target conflicts with the pushed SHA.
4. Run the guide's `gh release view` check. Confirm `isDraft=false` and compare both uploaded names and sizes with the local files. Verify that `gh release view --json tagName --jq .tagName` returns `v$releaseVersion` and that `gh api "repos/electblake/FastVideoAssembly/commits/v$releaseVersion" --jq .sha` returns the pushed SHA.
5. Report the release URL, version, commit, installer, checksum, checks performed, test count, suite time, and any changes from `git status --short`.
