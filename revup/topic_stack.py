from __future__ import annotations

import asyncio
import difflib
import logging
import re
import subprocess
from collections import defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import TypeVar

from rich import get_console
from rich.markup import escape

from revup import git
from revup.core_types import (
    GitCommitHash,
    GitConflictException,
    GitTreeHash,
    RevupConflictException,
    RevupUsageException,
)
from revup.forge import MAX_COMMENTS_TO_QUERY, Forge, PrComment, PrInfo, PrUpdate

# Since topic name is incorporated into the branch name, we must ensure that it matches
# the character set that forges support. It's possible to have other characters if they're
# properly escaped but we don't want to deal with that for now.
# https://docs.github.com/en/get-started/using-git/dealing-with-special-characters-in-branch-and-tag-names
RE_BRANCH_ALLOWED = re.compile(r"^[\w\d_\.\/-]+$")


def clean_topic_word(word: str) -> str:
    """
    Reduce a word to the characters git allows in a branch component, dropping dot and
    slash placements it rejects.
    """
    word = re.sub(r"[^\w./-]", "", word.lower())
    word = re.sub(r"\.{2,}", ".", word)
    word = re.sub(r"/+", "/", word)
    word = re.sub(r"(^|/)\.+", r"\1", word)
    word = re.sub(r"\.+(/|$)", r"\1", word).strip("/")
    while word.endswith(".lock"):
        word = word[: -len(".lock")]
    return word if re.search(r"\w", word) else ""


def auto_topic_name(title: str) -> str:
    """
    Derive a topic name from the first five words of a title that is always a valid branch
    component, keeping letters in any script.
    """
    words = [w for w in map(clean_topic_word, title.split()) if w]
    if not words:
        raise RevupUsageException(f"Can't derive a topic name from title '{title}'")
    return "_".join(words[:5])


BRANCH_FORMAT_STRATEGIES = {
    "user+branch": "{uploader}/revup/{base_branch}/{topic}",
    "user": "{uploader}/revup/{topic}",
    "branch": "revup/{base_branch}/{topic}",
    "none": "revup/{topic}",
}


def format_remote_branch(uploader: str, base_branch: str, topic: str, branch_format: str) -> str:
    """
    Branches are named so that it is clear that they are made by revup
    and can be force pushed at any time, and to minimize collision with
    manually created branches.
    """
    return BRANCH_FORMAT_STRATEGIES[branch_format].format(
        uploader=uploader, base_branch=base_branch, topic=topic
    )


RE_TAGS = re.compile(r"^(?P<tagname>[a-zA-Z\-]+):(?P<tagvalue>.*)$", re.MULTILINE)

# Github team references use the form "org/team-slug". Anything with a "/" is treated as a team.
RE_TEAM = re.compile(r"^(?P<org>[A-Za-z0-9][A-Za-z0-9-]*)/(?P<slug>[A-Za-z0-9_.-]+)$")


def is_team(name: str) -> bool:
    return RE_TEAM.match(name) is not None


TAG_REVIEWER = "reviewer"
TAG_ASSIGNEE = "assignee"
TAG_BRANCH = "branch"
TAG_LABEL = "label"
TAG_TOPIC = "topic"
TAG_RELATIVE = "relative"
TAG_OPTIMIZED_RELATIVE = "optimized-relative"
TAG_RELATIVE_BRANCH = "relative-branch"
TAG_UPLOADER = "uploader"
TAG_UPDATE_PR_BODY = "update-pr-body"
TAG_BRANCH_FORMAT = "branch-format"
TAG_DRAFT = "draft"
VALID_TAGS = {
    TAG_BRANCH,
    TAG_LABEL,
    TAG_RELATIVE,
    TAG_OPTIMIZED_RELATIVE,
    TAG_RELATIVE_BRANCH,
    TAG_REVIEWER,
    TAG_ASSIGNEE,
    TAG_TOPIC,
    TAG_UPLOADER,
    TAG_UPDATE_PR_BODY,
    TAG_BRANCH_FORMAT,
    TAG_DRAFT,
}
# Tags that don't determine which pr a commit belongs to, so a cherry-picked commit still
# reaches the same pr without them.
NONIDENTIFYING_TAGS = {
    TAG_OPTIMIZED_RELATIVE,
    TAG_LABEL,
    TAG_REVIEWER,
    TAG_ASSIGNEE,
    TAG_UPDATE_PR_BODY,
    TAG_DRAFT,
}

RE_COMMIT_LABEL = re.compile(r"^(?P<label1>[a-zA-Z\-_0-9]+):.*|^\[(?P<label2>[a-zA-Z\-_0-9]+)\].*")

PATCHSETS_FIRST_LINE = "| # | head | base | diff | date | summary |\r\n| - | - | - | - | - | - |"
RE_PATCHSET_HEAD = re.compile(r"\[[0-9a-f]+\]\(/[^/)]+/[^/)]+/commit/([0-9a-f]+)\)")


def patchsets_last_head(text: str) -> GitCommitHash | None:
    """
    Return the head commit recorded by the last row of a patchsets comment, if any.
    """
    match = RE_PATCHSET_HEAD.search(text.rsplit("\r\n", maxsplit=1)[-1])
    return GitCommitHash(match.group(1)) if match else None


REVIEW_GRAPH_FIRST_LINE = "Reviews in this chain:\r\n"
# Indentation used under a last child in the review graph
GRAPH_INDENT = "\u3000"

T = TypeVar("T")


def format_graph(root: T, label: Callable[[T], str], children: Callable[[T], list[T]]) -> str:
    """
    Render a tree in the style of the review graph comment: one node per line with box-drawing
    connectors, each line newline-terminated.
    """
    lines: list[str] = []

    def helper(node: T, back: str, prefix: str) -> None:
        lines.append(f"{back}{prefix}{label(node)}\n")
        kids = children(node)
        for i, child in enumerate(kids):
            helper(
                child,
                back + (GRAPH_INDENT if prefix == "└" else "│"),
                "└" if i == len(kids) - 1 else "├",
            )

    helper(root, "", "└")
    return "".join(lines)


def match_commit_tag(line: str) -> tuple[str, set[str]] | None:
    """
    Return the tag name and values of a line containing a valid tag, or None if the line
    isn't one.
    """
    m = RE_TAGS.match(line)
    if m is None:
        return None
    tag = m.group("tagname").lower().strip()
    if (
        not tag.startswith(TAG_RELATIVE)
        and not tag.startswith(TAG_RELATIVE_BRANCH)
        and not tag.startswith(TAG_TOPIC)
        and not tag.startswith(TAG_UPLOADER)
    ):
        # That's right, plurals don't even have to be grammatically correct
        if tag.endswith("ees"):
            tag = tag[:-1]
        elif tag.endswith("es"):
            tag = tag[:-2]
        elif tag.endswith("s"):
            tag = tag[:-1]
    if tag not in VALID_TAGS:
        return None
    val = {s.strip() for s in m.group("tagvalue").split(",")}
    val.discard("")  # Discards any whitespace only values, since it was stripped prior
    return tag, val


def strip_tag_lines(commit_msg: str, should_strip: Callable[[str, set[str]], bool]) -> str:
    """
    Return a version of the message without the tag lines whose name and values match.
    """
    ret = []
    for ln in commit_msg.split("\n"):
        matched = match_commit_tag(ln)
        if matched is not None and should_strip(*matched):
            continue
        ret.append(ln)
    return "\n".join(ret).strip()


def trim_nonidentifying_tags(commit_msg: str) -> str:
    """
    Return a version of the message with nonidentifying and valueless tags removed.
    """
    return strip_tag_lines(commit_msg, lambda tag, val: tag in NONIDENTIFYING_TAGS or not val)


def get_bool_tag(tags: dict[str, set[str]], tag: str, default: bool = False) -> bool:
    """
    Return the value of a tag that accepts the same boolean values as config options,
    or the default if the tag isn't given.
    """
    if not tags.get(tag):
        return default
    value = min(tags[tag]).lower()
    if len(tags[tag]) > 1 or value not in ("true", "false"):
        raise RevupUsageException(f"Invalid tags for {tag}: {tags[tag]}")
    return value == "true"


def single_tag(topic: Topic, what: str, values: set[str]) -> str | None:
    """
    Return the only value of a tag that allows at most one per topic, or None if unset.
    """
    if len(values) > 1:
        raise RevupUsageException(
            f"Can't specify more than 1 {what} per topic! Got {values} for topic {topic.name}"
        )
    return min(values) if values else None


def relative_tags(topic: Topic) -> set[str]:
    """
    Return the relative topic values in effect. Optimized-Relative is written by
    "revup optimize-stack" and takes precedence over Relative so that topics can be
    inserted into an existing chain.
    """
    return topic.tags[TAG_OPTIMIZED_RELATIVE] or topic.tags[TAG_RELATIVE]


def add_tags(original: dict[str, set[str]], new: dict[str, set[str]]) -> None:
    """
    Update original with tags from new.
    """
    for tag, val in new.items():
        original[tag].update(val)


def translate_if_exists(names: set[str], translation: dict[str, str]) -> set[str]:
    """
    Return the translation entry for each name, only if it exists.
    """
    return {translation[name] for name in names if name in translation}


class PrBodySource(Enum):
    FIRST_COMMIT = "first-commit"
    SQUASHED = "squashed"
    TEMPLATE = "template"

    def __str__(self) -> str:
        return self.value


# Which tags to remove from commit messages before pushing them.
class TrimTags(Enum):
    NONE = "false"
    # Trims NONIDENTIFYING_TAGS as well as tags with no value
    NONIDENTIFYING = "nonidentifying"
    ALL = "true"

    def __str__(self) -> str:
        return self.value


# The current state of each review on the forge.
class PrStatus(Enum):
    NEW = "new"  # needs to be created, or was just created
    UPDATED = "updated"  # forge data needs to be modified (title, reviewers, labels, etc)
    NOCHANGE = "no change"  # no forge mutations are necessary
    MERGED = "already merged"  # change has already merged (and no mutations are possible)


# The status of the git branch
class PushStatus(Enum):
    PUSHED = "pushed"  # commit hash for the branch changed and will or has been pushed
    REBASE = "rebase"  # branch is not being pushed because it is a rebase
    NOCHANGE = "no change"  # branch is not being pushed because it has not changed at all


@dataclass
class Review:
    """
    Represents a single pull request. Uniquely keyed by topic name and base branch.
    """

    # Reference to the enclosing topic object
    topic: Topic

    # The local base ref that is the parent of all commits in new_commits
    base_ref: GitCommitHash | None = None

    # The commits actually used for the review. These may have been created
    # by cherry-picking. The last commit is the one that will be pushed to the
    # remote ref.
    new_commits: list[GitCommitHash] = field(default_factory=list)

    # Name for the remote head ref. Will be based on topic name + base branch
    remote_head: str = ""

    # Name for the remote base ref. One of a base branch / relative branch / another topic's head
    remote_base: str = ""

    # Name of a relative branch if it exists
    relative_branch: str = ""

    # List of commits the remote has for this review
    remote_commits: list[git.CommitHeader] = field(default_factory=list)

    # Existing PR details for this review. None if no PR currently exists
    pr_info: PrInfo | None = None

    # PR update argument for this review
    pr_update: PrUpdate = field(default_factory=PrUpdate)

    # Whether this review was newly created (as opposed to updated)
    status: PrStatus = PrStatus.NOCHANGE

    # Whether the review is a pure rebase of the remote changes.
    is_pure_rebase: bool = False

    # Whether refs needed to be git pushed.
    push_status: PushStatus = PushStatus.PUSHED

    # Other reviews that have marked this one as relative.
    children: list[Review] = field(default_factory=list)

    # Whether a PR is a draft
    is_draft: bool = False

    # Position of this review in its relative chain, where the first review is 1
    depth: int = 1

    # Comment indexes identify a matching comment for the given feature to update.
    # If greater than len(pr_info.comments), identifies a new comment.
    review_graph_index: int | None = None
    patchsets_index: int | None = None


@dataclass
class Topic:
    """
    Represents a series of commits that could be relative to another topic.
    It can have multiple reviews -- one for each base branch.
    """

    # Name of the topic
    name: str

    # The local topic that this topic is relative to
    relative_topic: Topic | None = None

    # Original commits included in this topic
    original_commits: list[git.CommitHeader] = field(default_factory=list)

    # Tags for this topic (union of all tags for commits in the topic)
    tags: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))

    # Reviews for this topic, keyed by base branch
    reviews: dict[str, Review] = field(default_factory=dict)

    def depth_first_iter(self) -> Iterator[Topic]:
        def depth_first_iter_helper(topic: Topic, seen: set[str]) -> Iterator[Topic]:
            if topic.name in seen:
                raise RevupUsageException(
                    f'Unexpected relative topic cycle at "{topic.name}" chain includes {seen}'
                )
            seen.add(topic.name)
            if topic.relative_topic:
                yield from depth_first_iter_helper(topic.relative_topic, seen)
            yield topic

        return depth_first_iter_helper(self, set())


@dataclass
class TopicStack:
    """
    Constructs and manages data related to topics and reviews.
    """

    # Git context
    git_ctx: git.Git

    # Default base branch for topics that don't specify one
    base_branch: str

    # Branch / review that current reviews are relative to
    relative_branch: str

    # Forge interface for PR operations
    forge: Forge | None = None

    # Commit at the head of the branch to be uploaded
    head: str = "HEAD"

    # Original list of relevant commits given to the submitter
    commits: list[git.CommitHeader] = field(default_factory=list)

    # Topic names to topic info
    topics: dict[str, Topic] = field(default_factory=dict)

    # Forge node id of the repo
    repo_id: str | None = None

    # Forge node ids of users (reviewer/assignee)
    names_to_ids: dict[str, str] | None = None

    # Full login names of users
    names_to_logins: dict[str, str] | None = None

    # Forge node ids of labels
    labels_to_ids: dict[str, str] | None = None

    # Forge node ids of teams, keyed by "org/slug"
    teams_to_ids: dict[str, str] | None = None

    # Team member logins keyed by "org/slug". None means the team is too large to
    # enumerate fully, and membership should be treated as unknown.
    teams_to_members: dict[str, set[str] | None] | None = None

    # Relative branch names to pr_info for those branches
    relative_infos: dict[str, PrInfo] = field(default_factory=dict)

    # All virtual diff targets for the current upload are chained into a dummy branch
    last_virtual_diff_target: GitCommitHash | None = None

    # Whether populate() was successfully called
    populated: bool = False

    # Whether to work around forge issues with reordering by pushing a dummy commit
    use_reordering_workaround = False

    def all_reviews_iter(self) -> Iterator[tuple[str, Topic, str, Review]]:
        """
        One liner for common iteration pattern to reduce indentation a bit.
        """
        for name, topic in self.topological_topics():
            for base_branch, review in topic.reviews.items():
                yield name, topic, base_branch, review

    def topological_topics(self) -> Iterator[tuple[str, Topic]]:
        """
        Iterate through all topics one at a time with the requirement that any topic must always
        come after a topic it is relative to.
        """
        seen: set[str] = set()
        for topic in self.topics.values():
            for t in topic.depth_first_iter():
                if t.name in seen:
                    continue
                seen.add(t.name)
                yield t.name, t

    def parse_commit_tags(self, commit_msg: str) -> tuple[dict[str, set[str]], str]:
        """
        Parse all commit tags in the commit message and return them in a dict, as well as
        a version of the message with commit tags removed.
        Tag parsing is fairly generous, tags can appear in any case and can accept plural forms
        Values are comma separated, and if a tag appears multiple times its values get combined
        """
        ret = defaultdict(set)
        trimmed_msg = []
        for ln in commit_msg.split("\n"):
            matched = match_commit_tag(ln)
            if matched is not None:
                tag, val = matched
                if tag in (TAG_BRANCH, TAG_RELATIVE_BRANCH):
                    val = {self.git_ctx.ensure_branch_prefix(b) for b in val}
                # A valueless tag is treated as absent
                if val:
                    ret[tag].update(val)
            else:
                trimmed_msg.append(ln)
        return ret, "\n".join(trimmed_msg).strip()

    async def create_patchsets_comment(
        self, review: Review, orig: PrComment | None
    ) -> PrComment | None:
        if (
            review.status == PrStatus.MERGED
            or not self.forge
            or review.pr_info is None
            or review.pr_info.headRefOid is None
            or review.base_ref is None
        ):
            return None

        # A branch that isn't being pushed still needs a row if the last upload pushed it
        # but never got to update the comment
        recovering = None
        if review.push_status != PushStatus.PUSHED:
            recovering = patchsets_last_head(orig.text) if orig else None
            if recovering is None or recovering == review.pr_info.headRefOid:
                return None

        if not orig:
            # No PR yet or no comment yet, add the initial header.
            ret = PATCHSETS_FIRST_LINE
            number = 0
        elif not orig.text.startswith(PATCHSETS_FIRST_LINE):
            # First comment isn't a revup patchsets comment, so don't try to modify it.
            return None
        else:
            # Parse the patch number from the previous patch
            ret = orig.text
            last_line = ret.split("\r\n")[-1].split("|")
            if len(last_line) < 2:
                return None
            try:
                number = int(last_line[1]) + 1
            except ValueError:
                return None

        head = review.new_commits[-1]
        if recovering is not None:
            diff_base = recovering
            summary = (
                await self.git_ctx.get_diff_summary(diff_base, head)
                if await self.git_ctx.is_branch_or_commit(diff_base)
                else "unknown"
            )
            diff = (
                f"[diff](/{self.forge.repo_owner}/{self.forge.repo_name}/compare/"
                f"{diff_base}..{head})"
            )
        elif not review.is_pure_rebase:
            if review.status == PrStatus.NEW:
                # New PR, diff against base to show full diff
                diff_base = review.base_ref
            elif review.base_ref != review.remote_commits[0].parents[0]:
                # Rebased review, make a virtual diff target
                if self.last_virtual_diff_target is None:
                    self.last_virtual_diff_target = GitCommitHash(self.base_branch)
                self.last_virtual_diff_target = await self.git_ctx.make_virtual_diff_target(
                    review.remote_commits[0].parents[0],
                    GitCommitHash(review.pr_info.headRefOid),
                    review.base_ref,
                    review.new_commits[-1],
                    self.last_virtual_diff_target,
                )
                diff_base = self.last_virtual_diff_target
            else:
                # Non rebase push, diff against previous version of the branch
                diff_base = GitCommitHash(review.pr_info.headRefOid)
            diff = (
                f"[diff](/{self.forge.repo_owner}/{self.forge.repo_name}/compare/"
                f"{diff_base}..{head})"
            )
            summary = await self.git_ctx.get_diff_summary(diff_base, head)
            if not summary:
                summary = "0 files changed"
        else:
            # Skip the effort of making a virtual diff target since we already know this is a rebase
            diff = "rebase"
            summary = "0 files changed"

        d = datetime.now()
        ret += (
            f"\r\n| {number} | [{head[:8]}]"
            f"(/{self.forge.repo_owner}/{self.forge.repo_name}/commit/{head}) "
            f"| [{review.base_ref[:8]}]"
            f"(/{self.forge.repo_owner}/{self.forge.repo_name}/commit/{review.base_ref}) "
            f"| {diff} | {d:%b} {d.day} {d.hour}:{d.minute:02} {d:%p} | {summary} |"
        )
        return PrComment(ret, orig.id if orig else None)

    async def populate_topics(
        self,
        auto_topic: bool = False,
        trim_tags: TrimTags = TrimTags.NONE,
        raise_on_invalid: bool = False,
    ) -> None:
        """
        Parse all commits and sort them into individual topics.
        """
        if self.populated:
            return
        if self.head != "HEAD":
            await self.git_ctx.verify_branch_or_commit(self.head)
        if self.base_branch:
            self.base_branch = self.git_ctx.ensure_branch_prefix(self.base_branch)
            await self.git_ctx.verify_branch_or_commit(self.base_branch)
        else:
            # Base branch can be autodetected if not specified
            self.base_branch = await self.git_ctx.get_best_base_branch(self.head, True)

        if self.relative_branch:
            self.relative_branch = self.git_ctx.ensure_branch_prefix(self.relative_branch)
            await self.git_ctx.verify_branch_or_commit(self.relative_branch)
        else:
            # If relative branch is not specified, its just the base branch
            self.relative_branch = self.base_branch

        branch_point = await self.git_ctx.fork_point(self.head, self.relative_branch)
        if self.base_branch != self.relative_branch:
            base_branch_point = await self.git_ctx.fork_point(self.head, self.base_branch)
            if raise_on_invalid and not await self.git_ctx.is_ancestor(
                base_branch_point, branch_point
            ):
                # Our model expects relative branch to be forked off base branch, and head
                # to be forked off relative branch.
                raise RevupUsageException(
                    f"Relative branch structure is invalid: {self.head} is closer to"
                    f" {self.base_branch} than {self.relative_branch}."
                    f"Specifically we expect the fork point with {self.base_branch} "
                    f"({base_branch_point}) to be an ancestor of the fork point with "
                    f"{self.relative_branch} ({branch_point})."
                )

        self.commits = git.parse_rev_list(
            await self.git_ctx.rev_list(self.head, branch_point, header=True, first_parent=True)
        )

        # Parse tags and add each commit to appropriate topics
        for c in self.commits:
            parsed_tags, trimmed_msg = self.parse_commit_tags(c.commit_msg)
            if not parsed_tags[TAG_TOPIC]:
                if auto_topic:
                    parsed_tags[TAG_TOPIC].add(
                        auto_topic_name(trimmed_msg.split("\n", maxsplit=1)[0])
                    )
                else:
                    # No topic tags, not a revup commit
                    continue

            if len(parsed_tags[TAG_TOPIC]) > 1:
                if raise_on_invalid:
                    raise RevupUsageException(
                        f"Can't specify more than one topic for a commit!\n\n{c.commit_msg}"
                    )
            else:
                if trim_tags == TrimTags.ALL:
                    c.commit_msg = trimmed_msg
                elif trim_tags == TrimTags.NONIDENTIFYING:
                    c.commit_msg = trim_nonidentifying_tags(c.commit_msg)
                name = min(parsed_tags[TAG_TOPIC])
                if raise_on_invalid and not RE_BRANCH_ALLOWED.match(name):
                    raise RevupUsageException(f"Invalid characters in topic name '{name}'")
                if name not in self.topics:
                    self.topics[name] = Topic(name)
                self.topics[name].original_commits.append(c)
                add_tags(self.topics[name].tags, parsed_tags)
        self.populated = True

    def relative_in_stack(self, relative: str | None, topic_name: str = "") -> str:
        """
        Return the given relative topic name if it's in the stack, otherwise "" since a missing
        relative topic is assumed to have been merged. Raise if the missing name is close to
        another topic in the stack, since that is far more likely a typo than a merged topic.
        """
        if relative is None:
            return ""
        if relative not in self.topics:
            candidates = [name for name in self.topics if name != topic_name]
            matches = difflib.get_close_matches(relative, candidates, n=1, cutoff=0.8)
            if matches:
                raise RevupUsageException(
                    f"Relative topic '{relative}' not found in stack. Did you mean"
                    f" '{matches[0]}'? (If '{relative}' already merged, remove the Relative tag.)"
                )
            logging.warning(
                f"Relative topic '{relative}' not found in stack, assuming it was merged"
            )
            return ""
        return relative

    def relative_ancestors(self, limit_topics: list[str]) -> set[str]:
        """
        Return the given topics along with topics they are transitively relative to, which
        must also be uploaded so that their branches exist and are up to date.
        """
        ret = set(limit_topics)
        for name in limit_topics:
            topic = self.topics.get(name)
            while topic is not None and len(relative_tags(topic)) == 1:
                relative_name = min(relative_tags(topic))
                if relative_name in ret:
                    break
                ret.add(relative_name)
                topic = self.topics.get(relative_name)
        return ret

    async def populate_reviews(
        self,
        force_relative_chain: bool = False,
        labels: str | None = None,
        user_aliases: str = "",
        auto_add_users: str = "",
        self_authored_only: bool = False,
        limit_topics: list[str] | None = None,
    ) -> None:
        """
        Populate reviews for already-parsed topics. Verify base branch and relative topic info to
        ensure it is valid.
        """
        last_topic = None
        upload_topics = self.relative_ancestors(limit_topics) if limit_topics else set()
        # Copy topics before iterating so it's safe to delete from the original dict
        for name, topic in list(self.topics.items()):
            if upload_topics:
                if name not in upload_topics:
                    # If an explicit list was specified, don't upload other topics
                    del self.topics[name]
                    continue
                # Disable the self authored check if this topic was explicitly given
                self_authored_only = False

            if self_authored_only:
                # Don't upload if this topic doesn't have commits authored by the current user
                # Do this early so we don't throw errors for changes that won't be uploaded
                has_self_authored = False
                for c in topic.original_commits:
                    if c.author_email.lower() == self.git_ctx.email:
                        has_self_authored = True
                if not has_self_authored:
                    logging.info(
                        f"Skipping topic '{name}' since it has no self-authored commits,"
                        " pass '--no-self-authored-only' to override"
                    )
                    del self.topics[name]
                    continue

            if len(topic.tags[TAG_UPLOADER]) > 1:
                raise RevupUsageException(f"Can't specify more than one uploader for topic {name}!")

            # Validate boolean tags now so that errors are reported before uploading
            for bool_tag in (TAG_UPDATE_PR_BODY, TAG_DRAFT):
                get_bool_tag(topic.tags, bool_tag)

            if TAG_BRANCH_FORMAT in topic.tags and (
                len(topic.tags[TAG_BRANCH_FORMAT]) > 1
                or min(topic.tags[TAG_BRANCH_FORMAT]).lower() not in BRANCH_FORMAT_STRATEGIES
            ):
                raise RevupUsageException(
                    f"Invalid tags for branch-format: {topic.tags[TAG_BRANCH_FORMAT]}"
                )

            if force_relative_chain and last_topic is not None:
                relative_topic = last_topic
            else:
                # Each topic can have at most 1 relative topic.
                # If the topic doesn't specify base branches, it will automatically get
                # all the base branches for the relative topic. However it can't specify
                # any base branches the relative topic doesn't have.
                relative_topic = self.relative_in_stack(
                    single_tag(topic, "relative topic", relative_tags(topic)), name
                )

            if self.forge and self.forge.is_fork:
                if len(topic.tags[TAG_RELATIVE_BRANCH]) > 1:
                    raise RevupUsageException(
                        "Can't use 'Relative-Branch' across forks due to forge limitations!"
                    )
                if relative_topic:
                    logging.warning(
                        f"Skipping topic '{name}' since the forge does not allow relative reviews"
                        f" across forks. It will be uploaded when '{relative_topic}' merges."
                    )
                    del self.topics[name]
                    continue

            if relative_topic:
                topic.relative_topic = self.topics[relative_topic]

            if labels is not None:
                topic.tags[TAG_LABEL].update([label.lower() for label in labels.split(",")])

            for c in topic.original_commits:
                m = RE_COMMIT_LABEL.match(c.commit_msg)
                if m:
                    extra_label = m.group("label1") or m.group("label2") or None
                    if extra_label:
                        topic.tags[TAG_LABEL].add(extra_label.lower())

            if user_aliases is not None:
                for mapping in user_aliases.split(","):
                    # Map usernames from alias -> user_target
                    alias, _, user_target = mapping.partition(":")
                    for tag in [TAG_REVIEWER, TAG_ASSIGNEE]:
                        if alias in topic.tags[tag]:
                            topic.tags[tag].remove(alias)
                            topic.tags[tag].add(user_target)

            if auto_add_users in ("r2a", "both"):
                topic.tags[TAG_ASSIGNEE].update(
                    r for r in topic.tags[TAG_REVIEWER] if not is_team(r)
                )
            if auto_add_users in ("a2r", "both"):
                topic.tags[TAG_REVIEWER].update(topic.tags[TAG_ASSIGNEE])

            # Teams are not supported as assignees, so reject any team-style entries
            # up front rather than silently ignoring them.
            team_assignees = {a for a in topic.tags[TAG_ASSIGNEE] if is_team(a)}
            if team_assignees:
                raise RevupUsageException(
                    f"Topic '{name}' has team(s) listed as assignees, but only users are allowed:"
                    f"  {sorted(team_assignees)}"
                )

            # Track the last actually used topic for the relative-chain feature
            last_topic = name

        if limit_topics:
            for name in limit_topics:
                if name not in self.topics:
                    logging.warning(f"Couldn't find any topic named {name}")

    async def populate_relative_reviews(
        self, uploader: str, branch_format: str, deep_stack_draft: int
    ) -> None:
        for name, topic in self.topological_topics():
            if topic.relative_topic:
                if len(topic.tags[TAG_BRANCH]) == 0:
                    topic.tags[TAG_BRANCH].update(topic.relative_topic.tags[TAG_BRANCH])
                elif not topic.tags[TAG_BRANCH].issubset(topic.relative_topic.tags[TAG_BRANCH]):
                    raise RevupUsageException(
                        f"Topic {name} has branches"
                        f" {topic.tags[TAG_BRANCH] - topic.relative_topic.tags[TAG_BRANCH]} not in"
                        f" relative topic {topic.relative_topic.name}"
                    )

                if len(topic.tags[TAG_RELATIVE_BRANCH]) == 0:
                    topic.tags[TAG_RELATIVE_BRANCH].update(
                        topic.relative_topic.tags[TAG_RELATIVE_BRANCH]
                    )
                elif (
                    topic.tags[TAG_RELATIVE_BRANCH]
                    != topic.relative_topic.tags[TAG_RELATIVE_BRANCH]
                ):
                    raise RevupUsageException(
                        f"Topic {name} and relative topic {topic.relative_topic.name} have "
                        f"differing relative branches, {topic.tags[TAG_RELATIVE_BRANCH]} vs "
                        f"{topic.relative_topic.tags[TAG_RELATIVE_BRANCH]}"
                    )
            # No relative topic specified. Base ref is just the branch(es)
            elif len(topic.tags[TAG_BRANCH]) == 0:
                topic.tags[TAG_BRANCH].add(self.base_branch)
                if len(topic.tags[TAG_RELATIVE_BRANCH]) == 0:
                    # Only add the default relative branch if the review is using the default
                    # branch. If the user manually specified the default branch, it indicates
                    # they don't want the default relative branch.
                    topic.tags[TAG_RELATIVE_BRANCH].add(self.relative_branch)
                else:
                    # User has specified a relative branch without a base branch. We'll allow
                    # this for now but if it generally results in confusion since the base
                    # branch will be set to the default and not autodetected, we'll raise.
                    pass

            # Each topic can have at most 1 relative branch.
            # If there is a relative branch, only one base branch can be specified, and all
            # topics in the same chain must use the same relative branch and base branch.
            single_tag(topic, "relative branch", topic.tags[TAG_RELATIVE_BRANCH])
            if topic.tags[TAG_RELATIVE_BRANCH] and len(topic.tags[TAG_BRANCH]) > 1:
                raise RevupUsageException(
                    "Can't specify more than one base branch when there is a relative branch! Got"
                    f" {topic.tags[TAG_BRANCH]} for topic {name}"
                )

            topic_uploader = min(topic.tags[TAG_UPLOADER]) if topic.tags[TAG_UPLOADER] else uploader
            topic_branch_format = (
                min(topic.tags[TAG_BRANCH_FORMAT]).lower()
                if TAG_BRANCH_FORMAT in topic.tags
                else branch_format
            )
            if "branch" not in topic_branch_format and len(topic.tags[TAG_BRANCH]) > 1:
                raise RevupUsageException(
                    "Cannot use multiple branches if Branch-Format: does not "
                    'include "branch", try overriding it for this topic'
                )
            for branch in topic.tags[TAG_BRANCH]:
                review = Review(topic)
                # Track whether we need to query for the relative pr
                review.relative_branch = (
                    min(topic.tags[TAG_RELATIVE_BRANCH]) if topic.tags[TAG_RELATIVE_BRANCH] else ""
                )
                # Don't query if relative and base branch are the same
                if review.relative_branch == branch:
                    review.relative_branch = ""
                relative_branch = review.relative_branch or branch
                base_branch = self.git_ctx.remove_branch_prefix(branch)

                if topic.relative_topic is not None:
                    topic.relative_topic.reviews[branch].children.append(review)

                    review.depth = topic.relative_topic.reviews[branch].depth + 1
                    review.remote_base = topic.relative_topic.reviews[branch].remote_head
                    # Base ref is empty since it doesn't exist until create_commits()
                else:
                    if relative_branch == self.relative_branch:
                        review.base_ref = self.commits[0].parents[0]
                    else:
                        review.base_ref = await self.git_ctx.to_commit_hash(relative_branch)
                    review.remote_base = self.git_ctx.remove_branch_prefix(relative_branch)

                review.remote_head = format_remote_branch(
                    topic_uploader, base_branch, name, topic_branch_format
                )

                topic.reviews[branch] = review

                review.is_draft = get_bool_tag(
                    topic.tags,
                    TAG_DRAFT,
                    0 < deep_stack_draft <= review.depth,
                )

    async def mark_rebases(self, skip_rebase: bool) -> None:
        """
        Scan all topics and compare local commits to remote commits. Appropriately mark any
        changes that are already merged, or where push can be skipped due to being rebases or
        being identical.
        """
        num_reordered_changes = 0
        for _, topic, base_branch, review in self.all_reviews_iter():
            # If the relative branch already merged, reset the remote base directly to the base
            # branch.
            if review.relative_branch:
                relative_br = self.git_ctx.remove_branch_prefix(review.relative_branch)
                if relative_br not in self.relative_infos:
                    # If we wanted to be stricter we could enforce that a PR must exist for the
                    # relative branch, but for now we don't. The side effect is that we could
                    # get an error upon PR creation if the branch doesn't exist.
                    logging.warning(f"Failed to look up relative PR for branch {relative_br}")
                elif self.relative_infos[relative_br].state == "MERGED":
                    review.relative_branch = ""

                    if topic.relative_topic is None:
                        # Only the first review in a chain needs to be reset
                        if base_branch == self.base_branch:
                            review.base_ref = self.commits[0].parents[0]
                        else:
                            review.base_ref = await self.git_ctx.to_commit_hash(base_branch)
                        review.remote_base = self.git_ctx.remove_branch_prefix(base_branch)

            # If the relative topic was already merged, reset to the base branch.
            # We know at this point that any relative branch would have already merged.
            if (
                topic.relative_topic is not None
                and topic.relative_topic.reviews[base_branch].status == PrStatus.MERGED
            ):
                review.remote_base = self.git_ctx.remove_branch_prefix(base_branch)

            # At this point we should have resolved the correct base branch. If the review
            # was actually merged into a different branch, warn and try to create it again.
            if (
                review.status == PrStatus.MERGED
                and review.pr_info is not None
                and self.git_ctx.remove_branch_prefix(base_branch) != review.pr_info.baseRef
            ):
                logging.warning(
                    f"Branch {review.remote_head} was merged into {review.pr_info.baseRef} "
                    f"instead of {base_branch} as expected!"
                )
                # NOTE: This may not iteract well with the check at the end of create_commits
                # but they are both corner cases and the worst that could happen is we fail to
                # recreate the pr (but warn anyway).
                review.status = PrStatus.NEW
                review.pr_info = None

            if review.pr_info and (not review.pr_info.headRefOid or not review.pr_info.numCommits):
                logging.warning(f"Branch {review.remote_head} was merged but has no commits!")
                review.status = PrStatus.NEW
                review.pr_info = None

            if review.pr_info is not None and review.remote_base != review.pr_info.baseRef:
                logging.debug(
                    f"Retargeting pr {review.remote_head} from {review.pr_info.baseRef}"
                    f" to {review.remote_base}"
                )
                num_reordered_changes += 1
                if num_reordered_changes > 1:
                    # The logic for correctly detecting whether changes have been reordered can be
                    # complex. To simplify, we'll apply the workaround if at least 2 PRs had a base
                    # change. This is relatively rare, and the only cost is another 1s spent on an
                    # extra git push operation.
                    self.use_reordering_workaround = True

            if review.pr_info is None:
                # This is a new pr, no need to check for rebase
                review.is_pure_rebase = False
            else:
                assert review.pr_info.headRefOid is not None
                # Forges list a pr's commits in the order they were associated with it, which isn't
                # topological, so we can't identify the base commit from that list. Instead walk
                # back from the head by however many commits the pr claims to have.
                review.remote_commits = git.parse_rev_list(
                    await self.git_ctx.rev_list(
                        review.pr_info.headRefOid,
                        header=True,
                        first_parent=True,
                        max_revs=review.pr_info.numCommits,
                    )
                )

                # Check rebase by applying each local commit onto the remote parent
                # and comparing the resulting tree to the remote tree.
                is_rebase = len(review.remote_commits) == len(topic.original_commits) and all(
                    await asyncio.gather(
                        *(
                            self.git_ctx.commits_are_equivalent(local, remote)
                            for local, remote in zip(topic.original_commits, review.remote_commits)
                        )
                    )
                )
                # This review is a "complete rebase" iff all commit diffs and metadata match
                review.is_pure_rebase = is_rebase and all(
                    git.commits_match(local_commit, remote_commit)
                    for local_commit, remote_commit in zip(
                        topic.original_commits, review.remote_commits
                    )
                )
                logging.debug(
                    f"Review {base_branch}/{topic.name} is rebase {is_rebase} pure"
                    f" {review.is_pure_rebase}"
                )

                if is_rebase and not review.is_pure_rebase:
                    if review.status == PrStatus.MERGED:
                        # Commit messages changed but there is no way to update because the PR
                        # has already merged. User will lose these changes on next pull, so
                        # warn them here.
                        logging.warning(
                            f"Review for {topic.name} was reworded but has already been merged"
                        )
                        review.is_pure_rebase = True
                    else:
                        # TODO: We can do more optimization by reusing the remote trees.
                        # We wouldn't benefit as much from skipping the push, but we'd save time
                        # on creating commits.
                        pass

            if review.is_pure_rebase and review.pr_info is not None:
                if topic.relative_topic is None:
                    if not review.base_ref:
                        raise RuntimeError("Review doesn't have a base ref!")
                    remote_parent = review.remote_commits[0].parents[0]
                    if review.relative_branch:
                        # A relative branch is someone else's work that this review is stacked
                        # on, so the review has to sit exactly on it, same as a relative series.
                        # Anything else makes the forge show their commits as part of this review.
                        is_on_correct_base = remote_parent == review.base_ref
                    else:
                        # For non-relative reviews, the base is correct if the remote base commit
                        # is a first-parent ancestor of the local remote base.
                        is_on_correct_base = await self.git_ctx.is_ancestor(
                            remote_parent, review.base_ref
                        )
                else:
                    # For a relative series of reviews, revup will only ever upload them directly
                    # on top of each other. If this relationship is ever broken, we always reupload
                    # This ensures predictable and consistent CI behavior between the branches.
                    relative_review = topic.relative_topic.reviews[base_branch]
                    if relative_review.pr_info is None:
                        is_on_correct_base = True
                    elif not relative_review.remote_commits:
                        # We can't verify the relationship so reupload
                        is_on_correct_base = False
                    else:
                        is_on_correct_base = (
                            review.remote_commits[0].parents[0]
                            == relative_review.remote_commits[-1].commit_id
                        )

                relative_topic_is_nochange = (
                    topic.relative_topic is not None
                    and topic.relative_topic.reviews[base_branch].push_status == PushStatus.NOCHANGE
                )
                relative_topic_is_skippable = (
                    topic.relative_topic is None
                    or topic.relative_topic.reviews[base_branch].push_status != PushStatus.PUSHED
                )
                logging.debug(
                    f"Review {base_branch}/{topic.name} is correct base {is_on_correct_base}"
                    f" relative nochange {relative_topic_is_nochange} skippable"
                    f" {relative_topic_is_skippable}"
                )

                if review.base_ref == review.remote_commits[0].parents[0] or (
                    relative_topic_is_nochange and is_on_correct_base
                ):
                    # This is a rebase and the parent is the same, so there must be no change.
                    # Alternatively, it is relative to a topic with no change.
                    review.push_status = PushStatus.NOCHANGE
                elif review.status == PrStatus.MERGED or (
                    skip_rebase and is_on_correct_base and relative_topic_is_skippable
                ):
                    # Never push merged changes.
                    # Also don't push if the user asked to skip pushing rebases, but only if the
                    # relative base is correct and relative topic won't be pushed.
                    review.push_status = PushStatus.REBASE

                if review.push_status == PushStatus.NOCHANGE:
                    # If there was no change, we copy the remote commit ids so that future
                    # topics can cherry-pick on that point. We don't have to do this in any
                    # other case, since they'll be made if status is PUSHED, and they'll either
                    # be skipped or marked as push if status is REBASE.
                    review.new_commits = [c.commit_id for c in review.remote_commits]
            elif review.status == PrStatus.MERGED:
                # This PR was "merged" but isn't a rebase, meaning there is actually new
                # content that should be in a new PR.
                review.status = PrStatus.NEW

            if review.push_status == PushStatus.PUSHED:
                # If this change must be pushed, then all changes it depends on cannot be
                # skipped due to rebase (although can be due to nochange), otherwise the
                # forge will show the wrong commit diff between the two reviews
                cur_topic = topic.relative_topic
                while cur_topic is not None:
                    cur_review = cur_topic.reviews[base_branch]
                    if cur_review.push_status == PushStatus.REBASE:
                        cur_review.push_status = PushStatus.PUSHED
                        if cur_review.status == PrStatus.MERGED:
                            # User has changed the base of an already merged commit, but hasn't
                            # moved forward enough such that the commit would be dropped. There
                            # isn't any way for us to handle this that wouldn't potentially
                            # generate a conflict or show the incorrect commit diff. We settle
                            # with showing the wrong diff and warning the user.
                            # This should be relatively uncommon
                            logging.warning(
                                f"Attempted to rebase an already merged PR {cur_topic.name}"
                            )
                            logging.warning("'git pull' and upload again to fix this.")

                        cur_topic = cur_topic.relative_topic
                    else:
                        break

    async def create_commits(
        self, trim_tags: TrimTags, skip_empty_first_commit: bool = False
    ) -> None:
        """
        Populate new_commits for all reviews by cherry-picking to the base ref if necessary.
        """
        for name, topic, base_branch, review in self.all_reviews_iter():
            if review.push_status != PushStatus.PUSHED:
                # Don't need to create branches if we're not pushing them.
                continue

            if topic.relative_topic is not None:
                if not topic.relative_topic.reviews[base_branch].new_commits:
                    raise RuntimeError(
                        f"Bug! Relative topic {topic.relative_topic.name} is missing commits "
                        f"(status {topic.relative_topic.reviews[base_branch].push_status})"
                    )
                # The base ref for this topic is the last commit in the relative topic
                review.base_ref = topic.relative_topic.reviews[base_branch].new_commits[-1]

            if not review.base_ref:
                raise RuntimeError("Bug! review doesn't have a base ref")

            next_parent = review.base_ref
            for i, commit in enumerate(topic.original_commits):
                if (
                    skip_empty_first_commit
                    and i == 0
                    and commit.tree == await self.git_ctx.to_tree(commit.parents[0])
                ):
                    continue
                if commit.parents[0] == next_parent and trim_tags == TrimTags.NONE:
                    # If the intended parent is the same as the actual parent, skip the
                    # cherry-pick process (unless the commit msg needs to change).
                    review.new_commits.append(commit.commit_id)
                    next_parent = commit.commit_id
                else:
                    # TODO: Potential optimization here: if remote_base_oid and base_ref are
                    # the same, we can use trees to pick the first N commits where the
                    # local commit is equivalent to the remote commit
                    # TODO: We can parallelize independent chains of commit creation
                    try:
                        next_parent = await self.git_ctx.synthetic_cherry_pick_from_commit(
                            commit, next_parent
                        )
                    except GitConflictException as exc:
                        parent_info = (
                            "the same topic"
                            if next_parent != review.base_ref
                            else (
                                f'relative topic "{topic.relative_topic.name}"'
                                if topic.relative_topic
                                else f'base branch "{base_branch}"'
                            )
                        )
                        await self.git_ctx.dump_conflict(exc)
                        raise RevupConflictException(
                            commit,
                            next_parent,
                            "You must specify relative branches to prevent this conflict!",
                            f' in topic "{name}"',
                            f" in {parent_info}",
                        ) from exc
                    review.new_commits.append(next_parent)

            if review.pr_info is not None and review.pr_info.headRefOid == review.new_commits[-1]:
                # There are a few cases where we might not know a review is no change until after
                # creating commits:
                # 1. The relative PR was closed without merging after being uploaded. We don't look
                # at closed PRs, so we don't know whether that branch has changed. However actually
                # building both branches could reveal that the resulting commit is the same.
                review.push_status = PushStatus.NOCHANGE
                if review.status == PrStatus.NEW:
                    # A PR marked as new but with a pr_info must have previously been merged, but
                    # marked as new when checking rebases. Return it to merged.
                    review.status = PrStatus.MERGED

    async def fetch_git_refs(self) -> None:
        """
        Fetch base and head refs so later logic can properly handle rebases and merged changes.
        These would normally exist locally, but might not due to running a git gc, or user
        switching to a different machine.
        """
        assert self.forge

        to_fetch = set()
        for _, _, _, review in self.all_reviews_iter():
            if (
                review.pr_info is not None
                and review.pr_info.headRefOid is not None
                and not await self.git_ctx.is_branch_or_commit(review.pr_info.headRefOid)
            ):
                to_fetch.add(review.pr_info.headRefOid)

        if to_fetch:
            fetch_args = [
                "fetch",
                "--no-write-fetch-head",
                "--no-auto-maintenance",
                "--quiet" if self.git_ctx.sh.quiet else "--verbose",
                self.git_ctx.remote_name,
                *to_fetch,
            ]
            await self.git_ctx.git(*fetch_args)

    async def retarget_orphaned_prs(self) -> None:
        """
        Detect PRs whose previous target branch is no longer being pushed in this run.
        Retarget them to the base branch as a safe intermediate before pushing.
        This works around an issue where orphaning a change and rebasing will temporarily
        cause the forge to see the entire upstream history in the PR diff, and mistakenly thrashes
        a bunch of stuff like CODEOWNERS.
        """
        if not self.forge:
            return

        # Collect the set of branches we're pushing this run
        pushing_branches: set[str] = set()
        for _, _, _, review in self.all_reviews_iter():
            if review.push_status == PushStatus.PUSHED and review.status != PrStatus.MERGED:
                pushing_branches.add(review.remote_head)

        orphaned_updates: list[PrUpdate] = []
        for _, _, base_branch, review in self.all_reviews_iter():
            if not review.pr_info or review.status == PrStatus.MERGED:
                continue
            old_target = review.pr_info.baseRef
            new_target = review.remote_base
            if (
                old_target != new_target
                and old_target not in pushing_branches
                and old_target != self.git_ctx.remove_branch_prefix(base_branch)
            ):
                base = self.git_ctx.remove_branch_prefix(base_branch)
                logging.debug(
                    f"Orphaned PR {review.remote_head}: old target {old_target} not being"
                    f" pushed, retargeting to {base} before push"
                )
                update = PrUpdate()
                update.id = review.pr_info.id
                update.baseRef = base
                orphaned_updates.append(update)
                # Update cached state so update_prs() sees the new base and
                # retargets to the final desired branch if different.
                review.pr_info.baseRef = base

        if orphaned_updates:
            await self.forge.update_pull_requests(orphaned_updates)

    def get_pushed_ref_args(self) -> list[str]:
        """
        Return "baseSHA:headSHA:baserefname:headrefname" for each ref that will be pushed.
        """
        ret = []
        for _, _, _, review in self.all_reviews_iter():
            if review.push_status != PushStatus.PUSHED or review.status == PrStatus.MERGED:
                continue
            ret.append(
                f"{review.base_ref}:{review.new_commits[-1]}:"
                f"{review.remote_base}:{review.remote_head}"
            )
        return ret

    async def push_git_refs(self, uploader: str, create_local_branches: bool) -> None:
        """
        Push all refs to their branch on the remote.
        """
        assert self.forge

        push_targets = []
        for _, _, _, review in self.all_reviews_iter():
            if review.push_status != PushStatus.PUSHED or review.status == PrStatus.MERGED:
                continue

            commit_to_push = review.new_commits[-1]
            if self.use_reordering_workaround:
                # When reordering a relative series of PRs, the forge isn't able to handle the
                # push, which happens via git, atomically with the api update, which happens
                # through http. As a result the forge always sees the push happen first with the
                # old relative structure. When reordering, a PR that is being moved forward might
                # briefly look like it contains no new commits, causing it to be marked merged or
                # closed. To prevent this, we add an empty dummy commit onto the branch before
                # pushing, do the update, then push once more to remove the dummy commit. This
                # only happens when we detect that it is needed, so does not add much overhead.
                dummy_commit = git.CommitHeader(
                    GitTreeHash(f"{commit_to_push}^{{tree}}"), [commit_to_push]
                )
                dummy_commit.commit_msg = "Revup dummy commit to work around reordering issues"
                commit_to_push = await self.git_ctx.commit_tree(dummy_commit)

            push_targets.append(f"{commit_to_push}:refs/heads/{review.remote_head}")

            if create_local_branches:
                await self.git_ctx.git(
                    "update-ref",
                    "-m",
                    "revup: update local branch",
                    review.remote_head,
                    review.new_commits[-1],
                )

        if self.last_virtual_diff_target is not None:
            virtual_diff_branch = f"{uploader}/revup/virtual_diff_targets"
            push_targets.append(f"{self.last_virtual_diff_target}:refs/heads/{virtual_diff_branch}")

        # It's much faster to push all refs in one command
        if push_targets:
            push_args = [
                "push",
                "--force",
                "--no-verify",
                "--atomic",
                "--quiet" if self.git_ctx.sh.quiet else "--verbose",
                self.git_ctx.remote_name,
                *push_targets,
            ]
            await self.git_ctx.git(
                *push_args,
                stdout=subprocess.STDOUT,
                stderr=subprocess.STDOUT,
                # Hide the remote output that says "Create a pull request for '' on GitHub"
                output_transform=lambda line: (
                    b"" if (line.startswith(b"remote: ") and self.git_ctx.sh.quiet) else line
                ),
            )

    async def query(self, draft_on_create_only: bool = False) -> None:
        """
        Query pr and reviewer/label info from the forge
        """
        if not self.topics:
            return
        assert self.forge

        pr_targets = []
        user_ids = set()
        team_refs: set[str] = set()
        labels = set()
        for _, topic, base_branch, review in self.all_reviews_iter():
            pr_targets.append(review.remote_head)
            for name in topic.tags[TAG_REVIEWER]:
                if is_team(name):
                    team_refs.add(name)
                else:
                    user_ids.add(name)
            user_ids |= topic.tags[TAG_ASSIGNEE]
            labels |= topic.tags[TAG_LABEL]
            labels.add(self.git_ctx.remove_branch_prefix(base_branch))

        team_tuples = []
        for team_ref in team_refs:
            m = RE_TEAM.match(team_ref)
            if m:
                team_tuples.append((m.group("org"), m.group("slug")))

        relative_targets = set()
        # Add queries for relative branches at the end
        for _, _topic, _, review in self.all_reviews_iter():
            if review.relative_branch:
                relative_targets.add(self.git_ctx.remove_branch_prefix(review.relative_branch))
        pr_targets.extend(relative_targets)

        # Queries currently cannot be mixed with mutations. However we can save
        # time by querying everything we need in one call.
        (
            self.repo_id,
            prs,
            self.names_to_ids,
            self.names_to_logins,
            self.labels_to_ids,
            self.teams_to_ids,
            self.teams_to_members,
        ) = await self.forge.query_everything(
            pr_targets,
            list(user_ids),
            list(labels),
            team_tuples,
        )

        i = 0
        for _, _, _, review in self.all_reviews_iter():
            review.pr_info = prs[i]
            if review.pr_info is None:
                review.status = PrStatus.NEW
            else:
                if review.pr_info.state == "MERGED":
                    review.status = PrStatus.MERGED
                if draft_on_create_only and not review.pr_info.is_draft:
                    # Draft status can only be cleared after creation, never reapplied, since
                    # the user may have marked the pr ready in the forge. Resolve it here so
                    # that status output shows the state the pr will actually be left in.
                    review.is_draft = False
            i += 1

        while i < len(pr_targets):
            pr_info = prs[i]
            if pr_info is not None:
                self.relative_infos[pr_targets[i]] = pr_info
            i += 1

    def _get_pr_body_and_title(self, topic: Topic, pr_body_source: PrBodySource) -> tuple[str, str]:
        first_msg = topic.original_commits[0].commit_msg
        title = first_msg.split("\n", 1)[0]

        if pr_body_source == PrBodySource.SQUASHED:
            bodies = []
            for commit in topic.original_commits:
                _, trimmed = self.parse_commit_tags(commit.commit_msg)
                if trimmed:
                    bodies.append(trimmed)
            body = "\n\n".join(bodies)
            # Use first line of merged text as title, rest as body
            lines = body.split("\n", 1)
            title = lines[0]
            body = lines[1].strip() if len(lines) > 1 else ""
        elif pr_body_source == PrBodySource.TEMPLATE:
            repo = Path(self.git_ctx.repo_root)
            body = ""
            for candidate in [
                repo / ".github" / "PULL_REQUEST_TEMPLATE.md",
                repo / "PULL_REQUEST_TEMPLATE.md",
                repo / "docs" / "PULL_REQUEST_TEMPLATE.md",
            ]:
                if candidate.is_file():
                    body = candidate.read_text().strip()
                    break
        else:
            body = "\n".join(first_msg.split("\n")[1:]).strip()

        return body, title

    def populate_update_info(
        self,
        update_pr_body_arg: bool,
        force_reviewers: bool = False,
        pr_body_source: PrBodySource = PrBodySource.FIRST_COMMIT,
    ) -> None:
        """
        Populate information necessary to do PR creation / update on the forge.
        """
        if not self.topics:
            return
        if (
            self.names_to_ids is None
            or self.names_to_logins is None
            or self.labels_to_ids is None
            or self.teams_to_ids is None
            or self.teams_to_members is None
        ):
            raise RuntimeError("Need to query before updating")

        for topic in self.topics.values():
            body, title = self._get_pr_body_and_title(topic, pr_body_source)
            for branch, review in topic.reviews.items():
                if review.status == PrStatus.NEW:
                    if not review.base_ref:
                        raise RuntimeError(
                            f"Bug! review {review.topic.name} {review.remote_base} doesn't have a"
                            " base ref"
                        )
                    review.pr_info = PrInfo(
                        baseRef=review.remote_base,
                        headRef=review.remote_head,
                        headRefOid=review.new_commits[-1],
                        numCommits=len(review.new_commits),
                        body=body,
                        title=title,
                        is_draft=review.is_draft,
                    )

                if not review.pr_info or review.status == PrStatus.MERGED:
                    continue

                for i in range(MAX_COMMENTS_TO_QUERY):
                    # Match comment indexes for various features (they will be populated later)
                    if i >= len(review.pr_info.comments):
                        if review.review_graph_index is None:
                            review.review_graph_index = i
                        elif review.patchsets_index is None:
                            review.patchsets_index = i
                    elif review.pr_info.comments[i].text.startswith(REVIEW_GRAPH_FIRST_LINE):
                        review.review_graph_index = i
                    elif review.pr_info.comments[i].text.startswith(PATCHSETS_FIRST_LINE):
                        review.patchsets_index = i

                labels = set(topic.tags[TAG_LABEL])
                base_branch_name = self.git_ctx.remove_branch_prefix(branch)
                if base_branch_name in self.labels_to_ids:
                    # Add the base branch name as a tag which can show all changes on that branch
                    labels.add(base_branch_name)

                label_ids = translate_if_exists(labels, self.labels_to_ids).difference(
                    review.pr_info.label_ids
                )
                valid_labels = {label for label in labels if label in self.labels_to_ids}

                # Don't request reviewers that are already added, otherwise the request will clear
                # the "reviewed" status in the UI.
                user_reviewer_tags = {r for r in topic.tags[TAG_REVIEWER] if not is_team(r)}
                team_reviewer_tags = {r for r in topic.tags[TAG_REVIEWER] if is_team(r)}
                reviewer_ids = translate_if_exists(
                    user_reviewer_tags, self.names_to_ids
                ).difference(review.pr_info.reviewer_ids)
                reviewer_logins = translate_if_exists(
                    user_reviewer_tags, self.names_to_logins
                ).difference(review.pr_info.reviewers)

                # A team may have been "resolved" by code review auto-assignment (the team
                # gets dropped from reviewRequests and individuals get added). Re-requesting
                # the team would trigger auto-assignment again, so skip teams whose members
                # are already among the existing reviewers.
                teams_to_request = set()
                for team_ref in team_reviewer_tags:
                    if team_ref not in self.teams_to_ids:
                        continue
                    if team_ref in review.pr_info.reviewer_teams:
                        # Team is still pending on the PR; nothing to do.
                        continue
                    members = self.teams_to_members.get(team_ref) if self.teams_to_members else None
                    if members is not None and members & review.pr_info.reviewers:
                        overlap = sorted(members & review.pr_info.reviewers)
                        logging.warning(
                            f"Not re-requesting team '{team_ref}' on "
                            f"{review.pr_info.url or review.remote_head} because existing "
                            f"reviewer(s) {overlap} are members of it. Re-requesting would trigger"
                            " code review auto-assignment again."
                        )
                        continue
                    teams_to_request.add(team_ref)
                reviewer_team_ids = translate_if_exists(teams_to_request, self.teams_to_ids)
                reviewer_team_refs = teams_to_request

                assignee_ids = translate_if_exists(
                    topic.tags[TAG_ASSIGNEE], self.names_to_ids
                ).difference(review.pr_info.assignee_ids)
                assignee_logins = translate_if_exists(
                    topic.tags[TAG_ASSIGNEE], self.names_to_logins
                ).difference(review.pr_info.assignees)

                if not force_reviewers:
                    removed = reviewer_logins & review.pr_info.removed_reviewers
                    if removed:
                        logging.warning(f"Skipping removed reviewer(s) {removed} for {topic.name}")
                        reviewer_logins -= removed
                        reviewer_ids -= review.pr_info.removed_reviewer_ids

                    removed = assignee_logins & review.pr_info.removed_assignees
                    if removed:
                        logging.warning(f"Skipping removed assignee(s) {removed} for {topic.name}")
                        assignee_logins -= removed
                        assignee_ids -= review.pr_info.removed_assignee_ids

                update_pr_body = get_bool_tag(topic.tags, TAG_UPDATE_PR_BODY, update_pr_body_arg)

                if review.pr_info.baseRef != review.remote_base:
                    review.pr_update.baseRef = review.remote_base
                if update_pr_body and review.pr_info.body != body:
                    review.pr_update.body = body
                if update_pr_body and review.pr_info.title != title:
                    review.pr_update.title = title
                if review.pr_info.is_draft != review.is_draft:
                    review.pr_update.is_draft = review.is_draft
                review.pr_update.label_ids = label_ids
                review.pr_update.reviewer_ids = reviewer_ids
                review.pr_update.reviewer_team_ids = reviewer_team_ids
                review.pr_update.assignee_ids = assignee_ids

                review.pr_info.reviewers |= reviewer_logins
                review.pr_info.reviewer_teams |= reviewer_team_refs
                review.pr_info.assignees |= assignee_logins
                review.pr_info.labels |= valid_labels

    def create_review_graph(self) -> dict[str, list[str]]:
        """
        Return a dict of remote branch names to a string containing a graph-formatted
        representation of the entire relative review structure in that chain.
        """
        ret: dict[str, list[str]] = {}

        def label(review: Review) -> str:
            assert review.pr_info is not None
            return f"{review.pr_info.url} {review.pr_update.title or review.pr_info.title}"

        def children(review: Review) -> list[Review]:
            return [c for c in review.children if c.pr_info is not None]

        for _, topic, _, review in self.all_reviews_iter():
            if topic.relative_topic is None:
                # Uses a single element list so all members of the chain reference the same string.
                graph = [format_graph(review, label, children) if review.pr_info else ""]
                pending = [review]
                while pending:
                    member = pending.pop()
                    ret[member.remote_head] = graph
                    if member.pr_info is not None:
                        pending.extend(member.children)

        return ret

    def populate_review_graph(self) -> None:
        # Create the review graph after populating PrInfos for new topics
        review_graph = self.create_review_graph()
        for _, topic, base_branch, review in self.all_reviews_iter():
            if (
                review.review_graph_index is None
                or not review.pr_info
                or review.status == PrStatus.MERGED
            ):
                continue
            review_title = review.pr_update.title or review.pr_info.title

            # Build the graph for the current branch
            current_graph = review_graph[review.remote_head][0].replace(
                f"{review.pr_info.url} {review_title}",
                f"**{review.pr_info.url} {review_title}**",
            )
            branch_label = self.git_ctx.remove_branch_prefix(base_branch)
            has_other_branches = len(topic.reviews) > 1

            if has_other_branches:
                review_graph_text = f"{REVIEW_GRAPH_FIRST_LINE}**{branch_label}:**\n{current_graph}"
            else:
                review_graph_text = REVIEW_GRAPH_FIRST_LINE + current_graph

            # Append graphs from other branches this topic also targets
            for other_branch, other_review in topic.reviews.items():
                if other_branch == base_branch:
                    continue
                if other_review.remote_head not in review_graph:
                    continue
                other_label = self.git_ctx.remove_branch_prefix(other_branch)
                review_graph_text += (
                    f"\n**{other_label}:**\n{review_graph[other_review.remote_head][0]}"
                )

            if len(review.pr_info.comments) > review.review_graph_index:
                if review_graph_text != review.pr_info.comments[review.review_graph_index].text:
                    # edit existing comment
                    review.pr_update.comments.append(
                        PrComment(
                            review_graph_text,
                            review.pr_info.comments[review.review_graph_index].id,
                        )
                    )
            else:
                # Try to make review graph the first comment
                review.pr_update.comments.insert(0, PrComment(review_graph_text, None))

    async def populate_patchsets(self) -> None:
        for _, _, _, review in self.all_reviews_iter():
            if (
                review.patchsets_index is None
                or not review.pr_info
                or review.status == PrStatus.MERGED
            ):
                continue
            patchsets_comment = await self.create_patchsets_comment(
                review,
                (
                    review.pr_info.comments[review.patchsets_index]
                    if len(review.pr_info.comments) > review.patchsets_index
                    else None
                ),
            )
            if patchsets_comment:
                review.pr_update.comments.append(patchsets_comment)

    async def create_prs(self) -> None:
        """
        Actually perform the PR creation on the forge
        """
        if not self.topics:
            return
        assert self.forge and self.repo_id

        prs_to_create = []
        for _, _, _, review in self.all_reviews_iter():
            if review.status == PrStatus.NEW and review.pr_info is not None:
                prs_to_create.append(review.pr_info)

        if prs_to_create:
            # Create all prs in one request. These will most likely end up being modified
            # later since its not possible to add labels or reviewers at creation time.
            await self.forge.create_pull_requests(self.repo_id, prs_to_create)

    async def update_prs(self) -> None:
        """
        Actually perform the PR updates on the forge
        """
        if not self.topics:
            return
        assert self.forge and self.repo_id

        prs_to_update = []
        for _, _, _, review in self.all_reviews_iter():
            if not review.pr_info:
                continue
            if (
                review.pr_update.baseRef is not None
                or review.pr_update.body is not None
                or review.pr_update.title is not None
                or review.pr_update.reviewer_ids
                or review.pr_update.reviewer_team_ids
                or review.pr_update.assignee_ids
                or review.pr_update.label_ids
                or review.pr_update.is_draft is not None
                or review.pr_update.comments
            ):
                review.pr_update.id = review.pr_info.id
                prs_to_update.append(review.pr_update)
                if review.status != PrStatus.NEW:
                    review.status = PrStatus.UPDATED

        if prs_to_update:
            await self.forge.update_pull_requests(prs_to_update)

    def num_reviews_changed(self) -> int:
        """
        Return the number of reviews that require some action (push / create / update).
        This is similar to the logic that hides reviews in print() but different in some cases,
        for example we take no action for merged prs but still print them out.
        """
        ret = 0
        for _, _, _, review in self.all_reviews_iter():
            if (
                review.status in (PrStatus.NOCHANGE, PrStatus.MERGED)
                and review.push_status != PushStatus.PUSHED
            ):
                continue
            ret += 1
        return ret

    def print(self, skip_empty: bool) -> None:
        """
        Output a formatted version of whatever fields are currently populated.
        """
        if skip_empty and self.num_reviews_changed() == 0:
            get_console().print("Nothing to upload! :rocket:")
            return

        for name, topic in reversed(self.topics.items()):
            for base, review in topic.reviews.items():
                if (
                    skip_empty
                    and review.status == PrStatus.NOCHANGE
                    and review.push_status != PushStatus.PUSHED
                ):
                    continue

                get_console().print("")

                maybe_relative_topic = ""
                if topic.relative_topic is not None:
                    maybe_ellipses = (
                        "… → " if topic.relative_topic.relative_topic is not None else ""
                    )
                    maybe_relative_topic = (
                        f"[bold yellow]{topic.relative_topic.name}[/] → {maybe_ellipses}"
                    )
                maybe_relative_branch = ""
                if review.relative_branch:
                    maybe_relative_branch = f"[bold magenta]{review.relative_branch}[/] → "
                maybe_draft = " (draft)" if review.is_draft else ""

                get_console().print(
                    f"[green]Topic:[/] [bold cyan]{name}[/]{maybe_draft} →"
                    f" {maybe_relative_topic}{maybe_relative_branch}[bold"
                    f" red]{self.git_ctx.remove_branch_prefix(base)}[/]"
                )
                logging.debug(f"Base rev: {review.base_ref}")
                if review.new_commits:
                    logging.debug(f"New head: {review.new_commits[-1]}")

                reviewers = set(topic.tags[TAG_REVIEWER])
                assignees = topic.tags[TAG_ASSIGNEE]
                labels = topic.tags[TAG_LABEL]
                if review.pr_info:
                    reviewers = review.pr_info.reviewers | review.pr_info.reviewer_teams
                    assignees = review.pr_info.assignees
                    labels = review.pr_info.labels
                if reviewers:
                    get_console().print(f"[green]Reviewers:[/] {', '.join(reviewers)}")
                if assignees:
                    get_console().print(f"[green]Assignees:[/] {', '.join(assignees)}")
                if labels:
                    get_console().print(f"[green]Labels:[/] {', '.join(labels)}")
                get_console().print("[green]Commits:[/]")
                for i, commit in enumerate(topic.original_commits):
                    title = commit.commit_msg.split("\n")[0]
                    if i == 0:
                        # Highlight the PR title
                        get_console().print(f"  [bold green]{escape(title)}[/]")
                    else:
                        get_console().print(f"  {escape(title)}")
                if review.pr_info:
                    status_str = f"({review.status.value})"
                    if review.push_status != PushStatus.NOCHANGE:
                        # Push status is redundant if there's no change.
                        status_str += f" ({review.push_status.value})"
                    forge_name = self.forge.name if self.forge else "PR"
                    get_console().print(f"[green]{forge_name} URL:[/]")
                    get_console().print(f"  [underline]{review.pr_info.url}[/] {status_str}")
