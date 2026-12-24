"""Issue #505: dual-publish release builder targets tai-robot-releases.

These tests never build an EXE, create a real GitHub release, or call Discord.
"""

from __future__ import annotations

import subprocess

import build_release

RELEASES_REPO = "ericwu13/tai-robot-releases"
LEGACY_REPO = "ericwu13/tai-robot"


def _ok(cmd, stdout="https://example.invalid/release"):
    return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")


def test_create_github_release_defaults_to_releases_repo_without_target(
        monkeypatch):
    calls = []

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return _ok(cmd)

    monkeypatch.setattr(build_release.subprocess, "run", fake_run)
    ok = build_release.create_github_release(
        "dist/app.zip", "dist/app.zip.sha256", "abc123def0", "notes.md")
    assert ok is True
    assert len(calls) == 1
    cmd = calls[0]
    assert cmd[:3] == ["gh", "release", "create"]
    assert "--repo" in cmd
    assert cmd[cmd.index("--repo") + 1] == RELEASES_REPO
    assert "--target" not in cmd
    assert "dist/app.zip" in cmd
    assert "dist/app.zip.sha256" in cmd
    assert "--notes-file" in cmd
    assert cmd[cmd.index("--notes-file") + 1] == "notes.md"


def test_create_github_release_pins_target_only_for_code_repo(monkeypatch):
    calls = []

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return _ok(cmd)

    monkeypatch.setattr(build_release.subprocess, "run", fake_run)
    ok = build_release.create_github_release(
        "dist/app.zip", "dist/app.zip.sha256", "abc123def0", "notes.md",
        repo=LEGACY_REPO)
    assert ok is True
    cmd = calls[0]
    assert cmd[cmd.index("--repo") + 1] == LEGACY_REPO
    assert "--target" in cmd
    assert cmd[cmd.index("--target") + 1] == "abc123def0"


def test_also_publish_legacy_publishes_identical_assets_to_both_repos(
        monkeypatch):
    calls = []

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return _ok(cmd)

    monkeypatch.setattr(build_release.subprocess, "run", fake_run)
    ok = build_release.create_github_release(
        "dist/app.zip", "dist/app.zip.sha256", "abc123def0", "notes.md",
        also_publish_legacy=True)
    assert ok is True
    assert len(calls) == 2
    repos = [cmd[cmd.index("--repo") + 1] for cmd in calls]
    assert repos == [RELEASES_REPO, LEGACY_REPO]
    for cmd in calls:
        assert "dist/app.zip" in cmd
        assert "dist/app.zip.sha256" in cmd
        assert cmd[cmd.index("--notes-file") + 1] == "notes.md"
        assert cmd[3] == f"v{build_release.VERSION}"
    assert "--target" not in calls[0]
    assert calls[1][calls[1].index("--target") + 1] == "abc123def0"


def _already_exists(cmd):
    return subprocess.CompletedProcess(
        cmd, 1, stdout="",
        stderr="HTTP 422: Validation Failed (already exists)",
    )


def test_also_publish_legacy_retry_finishes_legacy_after_primary_exists(
        monkeypatch):
    """A retry must still publish the legacy repo if the first repo is done."""
    calls = []
    attempt = {"n": 0}

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        repo = cmd[cmd.index("--repo") + 1]
        attempt["n"] += 1
        if attempt["n"] == 1:
            assert repo == RELEASES_REPO
            return _ok(cmd)
        if attempt["n"] == 2:
            assert repo == LEGACY_REPO
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr="HTTP 502: Bad Gateway")
        if repo == RELEASES_REPO:
            return _already_exists(cmd)
        assert repo == LEGACY_REPO
        return _ok(cmd)

    monkeypatch.setattr(build_release.subprocess, "run", fake_run)
    first = build_release.create_github_release(
        "dist/app.zip", "dist/app.zip.sha256", "abc123def0", "notes.md",
        also_publish_legacy=True)
    assert first is False
    retry = build_release.create_github_release(
        "dist/app.zip", "dist/app.zip.sha256", "abc123def0", "notes.md",
        also_publish_legacy=True)
    assert retry is True
    retry_repos = [cmd[cmd.index("--repo") + 1] for cmd in calls[2:]]
    assert retry_repos == [RELEASES_REPO, LEGACY_REPO]


def test_already_exists_on_every_requested_repo_counts_as_done(monkeypatch):
    calls = []

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return _already_exists(cmd)

    monkeypatch.setattr(build_release.subprocess, "run", fake_run)
    ok = build_release.create_github_release(
        "dist/app.zip", "dist/app.zip.sha256", "abc123def0", "notes.md",
        also_publish_legacy=True)
    assert ok is True
    repos = [cmd[cmd.index("--repo") + 1] for cmd in calls]
    assert repos == [RELEASES_REPO, LEGACY_REPO]


def test_retry_primary_exists_legacy_fails_returns_false(monkeypatch):
    calls = []

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        repo = cmd[cmd.index("--repo") + 1]
        if repo == RELEASES_REPO:
            return _already_exists(cmd)
        assert repo == LEGACY_REPO
        return subprocess.CompletedProcess(
            cmd, 1, stdout="", stderr="HTTP 502: Bad Gateway")

    monkeypatch.setattr(build_release.subprocess, "run", fake_run)
    ok = build_release.create_github_release(
        "dist/app.zip", "dist/app.zip.sha256", "abc123def0", "notes.md",
        also_publish_legacy=True)
    assert ok is False
    repos = [cmd[cmd.index("--repo") + 1] for cmd in calls]
    assert repos == [RELEASES_REPO, LEGACY_REPO]


def test_single_repo_already_exists_returns_true(monkeypatch):
    calls = []

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return _already_exists(cmd)

    monkeypatch.setattr(build_release.subprocess, "run", fake_run)
    ok = build_release.create_github_release(
        "dist/app.zip", "dist/app.zip.sha256", "abc123def0", "notes.md")
    assert ok is True
    assert len(calls) == 1
    assert calls[0][calls[0].index("--repo") + 1] == RELEASES_REPO


def test_load_release_notes_looks_up_releases_repo(monkeypatch):
    calls = []

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return subprocess.CompletedProcess(
            cmd, 0, stdout="Published bilingual notes from GitHub.\n", stderr="")

    monkeypatch.setattr(build_release.subprocess, "run", fake_run)
    text = build_release._load_release_notes()
    assert text == "Published bilingual notes from GitHub."
    assert calls == [[
        "gh", "release", "view", f"v{build_release.VERSION}",
        "--repo", RELEASES_REPO,
        "--json", "body", "-q", ".body",
    ]]


def test_verify_github_release_exists_checks_releases_repo(monkeypatch):
    calls = []

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return subprocess.CompletedProcess(
            cmd, 0, stdout='{"isDraft": false}', stderr="")

    monkeypatch.setattr(build_release.subprocess, "run", fake_run)
    assert build_release.verify_github_release_exists() is True
    assert calls[0][calls[0].index("--repo") + 1] == RELEASES_REPO


def test_notify_release_discord_url_points_at_releases_repo(
        tmp_path, monkeypatch):
    posted = {}
    settings = tmp_path / "settings.yaml"
    settings.write_text(
        "notifications:\n"
        "  discord_bot_token: synthetic-test-token\n"
        "  discord_poster_channel_id: '1234567890'\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        build_release, "_settings_path", lambda: str(settings), raising=False)
    monkeypatch.setattr(build_release, "_load_release_notes", lambda: "notes")
    monkeypatch.chdir(tmp_path)
    (tmp_path / "dist").mkdir()

    class _Resp:
        status_code = 200
        text = "ok"

    def fake_post(url, json=None, headers=None, timeout=None):
        posted["url"] = url
        posted["content"] = (json or {}).get("content", "")
        return _Resp()

    monkeypatch.setattr(build_release, "_git", lambda *_a, **_k: (
        "https://github.com/ericwu13/tai-robot"))

    import httpx
    monkeypatch.setattr(httpx, "post", fake_post)
    # notify_release imports httpx inside the function.
    build_release.notify_release("abc123def0", force=True)
    assert f"https://github.com/{RELEASES_REPO}/releases/tag/v{build_release.VERSION}" in posted["content"]
    assert f"https://github.com/{LEGACY_REPO}/releases/tag/" not in posted["content"]


def test_main_also_publish_legacy_flag_reaches_create(tmp_path, monkeypatch):
    notes = tmp_path / "release-notes.md"
    notes.write_text(
        "Bilingual release notes: 繁體中文 and English.\n", encoding="utf-8")
    seen = {}

    monkeypatch.setattr(build_release, "git_commit_info", lambda: ("abc123def0", False))
    monkeypatch.setattr(build_release, "verify_bundle_matches_source", lambda: None)
    monkeypatch.setattr(build_release, "write_build_stamp", lambda *_a, **_k: None)
    monkeypatch.setattr(build_release, "package", lambda: "dist/x.zip")
    monkeypatch.setattr(build_release, "write_checksum", lambda _p: "dist/x.zip.sha256")
    monkeypatch.setattr(build_release, "verify_head_pushed", lambda: None)
    monkeypatch.setattr(build_release, "notify_release", lambda *_a, **_k: None)

    def create(zip_path, sha_path, sha, notes_file, **kwargs):
        seen["args"] = (zip_path, sha_path, sha, notes_file)
        seen["kwargs"] = kwargs
        return True

    monkeypatch.setattr(build_release, "create_github_release", create)
    build_release.main([
        "--skip-build", "--notes-file", str(notes), "--also-publish-legacy",
    ])
    assert seen["kwargs"].get("also_publish_legacy") is True
    assert seen["kwargs"].get("repo") == RELEASES_REPO
