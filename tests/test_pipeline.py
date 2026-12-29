import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from review_watcher import rubric
from review_watcher.auth import AuthChecker
from review_watcher.config import Config
from review_watcher.github import GitHubError
from review_watcher.launcher import CommandLauncher
from review_watcher.models import CiCheck, ReviewSummary
from review_watcher.pipeline import ERROR_TITLE, Action, Pipeline
from review_watcher.state import ReviewStatus, StateStore
from tests.fakes import (
    GIT,
    FakeContextFetcher,
    FakeGitHub,
    FakeNotifier,
    FakeRepoCache,
    FakeReviewer,
    LocalRepo,
    commit_files,
    diff_between,
    empty_draft,
    git,
    make_config,
    make_local_repo,
    make_pr,
    publish,
)

BASE_FILES = {"README.md": "readme\n", "src/app.py": "a = 1\n"}


@dataclass
class Clock:
    now: datetime

    def __call__(self) -> datetime:
        return self.now


@dataclass
class World:
    repo: LocalRepo
    base: str
    head: str
    clock: Clock
    state: StateStore
    notifier: FakeNotifier
    reviewer: FakeReviewer
    github: FakeGitHub
    context: FakeContextFetcher = field(default_factory=FakeContextFetcher)
    approval_launcher: CommandLauncher | None = None

    def pipeline(self, config: Config, *, dry_run: bool = False) -> Pipeline:
        repos = FakeRepoCache(
            git_binary=Path(GIT),
            bare_root=self.repo.bare_root,
            worktree_root=self.repo.bare_root.parent / "wt",
            related_root=self.repo.bare_root.parent / "related",
        )
        return Pipeline(
            config=config,
            github=self.github,
            repos=repos,
            reviewer=self.reviewer,
            notifier=self.notifier,
            state=self.state,
            auth=AuthChecker(state=self.state, notifier=self.notifier, launcher=None),
            context=self.context,
            approval_launcher=self.approval_launcher,
            clock=self.clock,
            dry_run=dry_run,
        )


def _world(
    tmp_path: Path,
    *,
    head_files: dict[str, str] | None = None,
    prs: list[int] | None = None,
    fail_for: set[int] | None = None,
) -> World:
    repo = make_local_repo(tmp_path)
    (tmp_path / "wt").mkdir()
    base = commit_files(repo, BASE_FILES)
    head = commit_files(repo, head_files or BASE_FILES)
    publish(repo)
    pull_requests = [make_pr(number, head, base) for number in prs or [1]]
    clock = Clock(now=datetime(2026, 11, 5, 12, 0, tzinfo=UTC))
    return World(
        repo=repo,
        base=base,
        head=head,
        clock=clock,
        state=StateStore(tmp_path / "state.db", clock=clock),
        notifier=FakeNotifier(),
        reviewer=FakeReviewer(draft=empty_draft(), fail_for=fail_for or set()),
        github=FakeGitHub(pull_requests, diff_between(repo, base, head)),
    )


async def test_same_sha_is_reviewed_once(tmp_path: Path) -> None:
    world = _world(tmp_path)
    config = make_config()

    await world.pipeline(config).run()
    second = await world.pipeline(config).run()

    assert len(world.reviewer.contexts) == 1
    assert len(world.github.created) == 1
    assert second.outcomes[0].action == Action.ALREADY_HANDLED


async def test_new_push_is_reviewed_again(tmp_path: Path) -> None:
    world = _world(tmp_path)
    config = make_config()
    await world.pipeline(config).run()

    new_head = commit_files(world.repo, {**BASE_FILES, "src/app.py": "a = 2\n"})
    publish(world.repo)
    world.github.prs = [make_pr(1, new_head, world.base)]
    world.github.diff_text = diff_between(world.repo, world.base, new_head)
    await world.pipeline(config).run()

    assert len(world.reviewer.contexts) == 2
    assert len(world.github.created) == 2


async def test_debounce_waits_for_quiet_period(tmp_path: Path) -> None:
    world = _world(tmp_path)
    config = make_config(debounce_minutes=5)

    await world.pipeline(config).run()
    assert world.reviewer.contexts == []
    record = world.state.get("acme/app", 1, world.head)
    assert record is not None
    assert record.status == ReviewStatus.PENDING_DEBOUNCE

    world.clock.now += timedelta(minutes=4)
    await world.pipeline(config).run()
    assert world.reviewer.contexts == []

    world.clock.now += timedelta(minutes=1)
    await world.pipeline(config).run()
    assert len(world.reviewer.contexts) == 1
    assert len(world.github.created) == 1


async def test_dry_run_posts_nothing(tmp_path: Path) -> None:
    world = _world(tmp_path)

    summary = await world.pipeline(make_config(), dry_run=True).run()

    assert summary.outcomes[0].action == Action.DRY_RUN
    assert len(world.reviewer.contexts) == 1
    assert world.github.created == []
    assert world.notifier.sent[0].title.startswith("(dry run)")

    summary = await world.pipeline(make_config()).run()

    assert summary.outcomes[0].action == Action.POSTED
    assert len(world.github.created) == 1


async def test_reviewer_failure_fails_only_that_pr(tmp_path: Path) -> None:
    world = _world(tmp_path, prs=[1, 2], fail_for={1})

    summary = await world.pipeline(make_config()).run()

    actions = {outcome.slug: outcome.action for outcome in summary.outcomes}
    assert actions == {"acme/app#1": Action.FAILED, "acme/app#2": Action.POSTED}
    failed = world.state.get("acme/app", 1, world.head)
    assert failed is not None
    assert failed.status == ReviewStatus.FAILED
    assert failed.attempts == 1
    assert any(item.title == ERROR_TITLE for item in world.notifier.sent)


async def test_existing_pending_review_is_skipped_by_default(tmp_path: Path) -> None:
    world = _world(tmp_path)
    world.github.reviews[1] = [
        ReviewSummary(review_id=9, state="PENDING", author="octocat", body="old draft")
    ]

    summary = await world.pipeline(make_config()).run()

    assert summary.outcomes[0].action == Action.SKIPPED_EXISTING_PENDING
    assert world.github.created == []


async def test_guidance_change_adds_banner_floor_and_title(tmp_path: Path) -> None:
    head_files = {**BASE_FILES, ".claude/settings.json": '{"hooks": {}}\n'}
    world = _world(tmp_path, head_files=head_files)
    world.reviewer.draft = empty_draft(
        guidance_change_assessment="Adds a settings file that may configure hooks.",
    )

    await world.pipeline(make_config()).run()

    posted = world.github.created[0]
    assert posted.risk.value == "high"
    assert "Warning: this PR modifies review or agent configuration" in posted.body
    notification = world.notifier.sent[0]
    assert notification.title.startswith("CONFIG CHANGED")
    record = world.state.get("acme/app", 1, world.head)
    assert record is not None
    assert record.guidance_changed


async def test_timeouts_back_off_exponentially_and_never_exhaust_retries(
    tmp_path: Path,
) -> None:
    world = _world(tmp_path)
    world.reviewer.timeout_for = {1}
    config = make_config(max_attempts=1, interval_minutes=10)
    actions: list[Action] = []

    for _ in range(5):
        summary = await world.pipeline(config).run()
        actions.append(summary.outcomes[0].action)
        world.clock.now += timedelta(minutes=10)

    assert actions == [
        Action.FAILED,
        Action.FAILED,
        Action.TIMEOUT_BACKOFF,
        Action.FAILED,
        Action.TIMEOUT_BACKOFF,
    ]
    record = world.state.get("acme/app", 1, world.head)
    assert record is not None
    assert record.attempts == 0
    assert record.timeouts == 3


async def test_stacked_pr_gets_full_default_branch_diff_as_context(tmp_path: Path) -> None:
    repo = make_local_repo(tmp_path)
    (tmp_path / "wt").mkdir()
    base = commit_files(repo, BASE_FILES)
    publish(repo)
    parent_head = commit_files(repo, {**BASE_FILES, "src/lower.py": "lower = 1\n"})
    head = commit_files(
        repo, {**BASE_FILES, "src/lower.py": "lower = 1\n", "src/upper.py": "upper = 2\n"}
    )
    git(repo.work, "push", "-q", str(repo.bare), "HEAD:refs/heads/feature-2")
    git(repo.bare, "update-ref", "refs/rw/base/main", base)
    parent = make_pr(1, parent_head, base, head_ref="feature-1")
    pr = make_pr(2, head, parent_head, head_ref="feature-2", base_ref="feature-1")
    clock = Clock(now=datetime(2026, 11, 5, 12, 0, tzinfo=UTC))
    github = FakeGitHub([pr], diff_between(repo, parent_head, head))
    github.open_by_head["feature-1"] = [parent]
    world = World(
        repo=repo,
        base=base,
        head=head,
        clock=clock,
        state=StateStore(tmp_path / "state.db", clock=clock),
        notifier=FakeNotifier(),
        reviewer=FakeReviewer(draft=empty_draft()),
        github=github,
    )

    await world.pipeline(make_config()).run()

    ctx = world.reviewer.contexts[0]
    assert "src/upper.py" in ctx.diff_text
    assert "src/lower.py" not in ctx.diff_text
    assert ctx.stack is not None
    assert [ancestor.number for ancestor in ctx.stack.ancestors] == [1]
    assert "src/lower.py" in ctx.stack.diff_text
    assert "src/upper.py" in ctx.stack.diff_text
    assert "Stacked PR: merges into `feature-1` on top of #1" in github.created[0].body

    release: dict[str, object] = {"name": "acme/app", "base_branches": ["feature-1"]}
    await world.pipeline(make_config(repos=[release])).review_one(pr, force=True)
    github.open_by_head.clear()
    await world.pipeline(make_config()).review_one(pr, force=True)

    assert world.reviewer.contexts[1].stack is None
    assert world.reviewer.contexts[2].stack is None
    assert "Stacked PR" not in github.created[2].body


async def test_review_cancelled_by_run_deadline_backs_off(tmp_path: Path) -> None:
    world = _world(tmp_path)
    world.reviewer.hang_for = {1}
    config = make_config(interval_minutes=10)

    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.5):
            await world.pipeline(config).run()
    summary = await world.pipeline(config).run()

    assert summary.outcomes[0].action == Action.TIMEOUT_BACKOFF
    record = world.state.get("acme/app", 1, world.head)
    assert record is not None
    assert record.status == ReviewStatus.FAILED
    assert record.timeouts == 1
    assert record.attempts == 0


async def test_repo_instructions_reach_the_review_prompt(tmp_path: Path) -> None:
    world = _world(tmp_path, head_files={**BASE_FILES, "src/app.py": "a = 2\n"})
    config = make_config(repos=[{"name": "acme/app", "instructions": ["Check the migrations."]}])

    await world.pipeline(config).run()

    ctx = world.reviewer.contexts[0]
    prompt = rubric.build_system_prompt(ctx, nonce="n", max_inline_comments=5)
    lens_prompt = rubric.build_lens_system_prompt(
        ctx, ctx.lenses[0], nonce="n", max_inline_comments=2
    )
    assert "- Check the migrations." in prompt
    assert "- Check the migrations." in lens_prompt


async def test_ci_results_and_description_reach_the_review_prompt(tmp_path: Path) -> None:
    world = _world(tmp_path)
    world.github.prs = [make_pr(1, world.head, world.base, body="Deploy after #41 lands.")]
    world.github.ci_checks = [
        CiCheck(name="unit-tests", state="failure", detail="3 tests failed"),
        CiCheck(name="atlantis/plan", state="success", detail=None),
    ]

    await world.pipeline(make_config()).run()

    prompt = rubric.build_user_prompt(world.reviewer.contexts[0], nonce="n")
    assert "Deploy after #41 lands." in prompt
    assert "- unit-tests: failure (3 tests failed)" in prompt
    assert "- atlantis/plan: success" in prompt


async def test_ci_failure_does_not_block_the_review(tmp_path: Path) -> None:
    world = _world(tmp_path)
    world.github.ci_error = GitHubError("gh api returned non-JSON output")

    await world.pipeline(make_config()).run()

    assert len(world.github.created) == 1
    prompt = rubric.build_user_prompt(world.reviewer.contexts[0], nonce="n")
    assert "CI results are unavailable, not checked: gh api returned non-JSON output" in prompt


async def test_reviews_wait_for_auth_and_resume_with_context_once_it_passes(
    tmp_path: Path,
) -> None:
    world = _world(tmp_path)
    authed = tmp_path / "authed"
    config = make_config(
        repos=[{"name": "acme/app", "context": ["prod-logs"]}],
        auth=[{"name": "gcloud", "check": ["/bin/test", "-e", str(authed)], "hint": "Log in"}],
        context={
            "prod-logs": {
                "kind": "gcloud_logs",
                "auth": "gcloud",
                "project": "prod",
                "filter": "severity>=ERROR",
            }
        },
    )

    actions = [(await world.pipeline(config).run()).outcomes[0].action for _ in range(2)]
    authed.touch()
    actions.append((await world.pipeline(config).run()).outcomes[0].action)

    assert actions == [Action.AWAITING_AUTH, Action.AWAITING_AUTH, Action.POSTED]
    assert [n.title for n in world.notifier.sent].count("Auth needed: gcloud") == 1
    assert [r.name for r in world.reviewer.contexts[0].operational_context] == ["prod-logs"]
    assert "> Operational context: `prod-logs`" in world.github.created[0].body


async def test_gated_author_waits_for_approval_of_each_head(tmp_path: Path) -> None:
    world = _world(tmp_path)
    world.approval_launcher = CommandLauncher(
        directory=tmp_path / "approvals", program=tmp_path / "rw", config_path=tmp_path / "c.toml"
    )
    config = make_config(approval_required_authors=["OctoCat"])

    actions = [(await world.pipeline(config).run()).outcomes[0].action for _ in range(2)]
    world.state.approve("acme/app", 1, world.head)
    actions.append((await world.pipeline(config).run()).outcomes[0].action)

    new_head = commit_files(world.repo, {**BASE_FILES, "src/app.py": "a = 2\n"})
    publish(world.repo)
    world.github.prs = [make_pr(1, new_head, world.base)]
    world.github.diff_text = diff_between(world.repo, world.base, new_head)
    actions.append((await world.pipeline(config).run()).outcomes[0].action)

    assert actions == [
        Action.AWAITING_APPROVAL,
        Action.AWAITING_APPROVAL,
        Action.POSTED,
        Action.AWAITING_APPROVAL,
    ]
    assert len(world.reviewer.contexts) == 1
    prompts = [n for n in world.notifier.sent if n.title == "Approve review? acme/app#1"]
    assert [n.open_url for n in prompts] == [
        (tmp_path / "approvals" / "approve-acme-app-1.command").as_uri()
    ] * 2


async def test_manual_review_bypasses_approval_and_others_are_not_gated(tmp_path: Path) -> None:
    world = _world(tmp_path)
    pr = world.github.prs[0]

    gated = await world.pipeline(make_config(approval_required_authors=["octocat"])).review_one(
        pr, force=False
    )
    ungated = await world.pipeline(make_config(approval_required_authors=["someone"])).run()

    assert gated.action == Action.POSTED
    assert ungated.outcomes[0].action == Action.ALREADY_HANDLED


async def test_daily_limit_throttles_an_author_until_the_window_frees(tmp_path: Path) -> None:
    world = _world(tmp_path, prs=[1, 2, 3])
    config = make_config(daily_review_limits={"OctoCat": 2})

    first = await world.pipeline(config).run()
    world.clock.now += timedelta(hours=23)
    second = await world.pipeline(config).run()
    world.clock.now += timedelta(hours=1)
    third = await world.pipeline(config).run()

    assert sorted(o.action for o in first.outcomes) == sorted(
        [Action.POSTED, Action.POSTED, Action.THROTTLED]
    )
    assert [o.action for o in second.outcomes if o.action != Action.ALREADY_HANDLED] == [
        Action.THROTTLED
    ]
    assert [o.action for o in third.outcomes if o.action != Action.ALREADY_HANDLED] == [
        Action.POSTED
    ]
    assert len(world.github.created) == 3
    assert not [n for n in world.notifier.sent if "limit" in n.title.lower()]


def _finding(severity: str, title: str) -> dict[str, object]:
    return {
        "severity": severity,
        "category": "reliability",
        "path": "src/app.py",
        "line": 1,
        "side": "RIGHT",
        "start_line": None,
        "title": title,
        "body": "details",
        "evidence": "read it",
        "quote": {"path": "src/app.py", "text": "fetch(url, timeout=None)"},
        "confidence": "high",
    }


def _lens_world(tmp_path: Path, head_files: dict[str, str]) -> World:
    world = _world(tmp_path, head_files=head_files)
    world.reviewer.draft = empty_draft(findings=[_finding("minor", "main title")])
    world.reviewer.lens_draft = empty_draft(
        summary="Unbounded wait.",
        proposed_risk="high",
        findings=[_finding("major", "lens title")],
    )
    return world


async def test_lens_pass_findings_are_merged_into_one_posted_review(tmp_path: Path) -> None:
    world = _lens_world(tmp_path, {**BASE_FILES, "src/app.py": "fetch(url, timeout=None)\n"})

    await world.pipeline(make_config()).run()

    review = world.github.created[0]
    posted = review.body + "".join(comment.body for comment in review.inline_comments)
    assert world.reviewer.lens_calls == ["sre"]
    assert "lens title" in posted
    assert "main title" not in posted
    assert "sre pass: Unbounded wait." in review.body
    assert "> Review passes: `main`, `sre`" in review.body
    assert review.risk == "high"


async def test_failed_lens_pass_still_posts_the_main_review(tmp_path: Path) -> None:
    world = _lens_world(tmp_path, {**BASE_FILES, "src/app.py": "fetch(url, timeout=None)\n"})
    world.reviewer.lens_fail_for = {1}

    summary = await world.pipeline(make_config()).run()

    review = world.github.created[0]
    posted = review.body + "".join(comment.body for comment in review.inline_comments)
    assert summary.outcomes[0].action == Action.POSTED
    assert "main title" in posted
    assert "`sre` (**not assessed**: failed, see logs)" in review.body
    assert "exploded" not in review.body


async def test_docs_only_change_skips_the_lens_pass(tmp_path: Path) -> None:
    world = _lens_world(tmp_path, {**BASE_FILES, "README.md": "new readme\n"})

    await world.pipeline(make_config()).run()

    assert world.reviewer.lens_calls == []
    assert world.reviewer.contexts[0].lenses == []
    assert "`sre` (skipped: docs and tests only)" in world.github.created[0].body
