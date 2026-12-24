"""GitHub Discussions automation for the CoViPeL community repository.

Reads event data directly from GITHUB_EVENT_PATH (standard in GitHub Actions)
and uses only the Python 3 standard library.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

API_URL = "https://api.github.com"
GRAPHQL_URL = f"{API_URL}/graphql"

WELCOME_CATEGORY = "Welcome to CoViPeL"
SKIP_AUTO_LABEL_CATEGORIES = {"announcements", "welcome to covipel", "polls"}
WELCOME_LABEL = "Welcome"
INACTIVE_LABEL = "inactive"
SOURCE_UI_LABEL = "source:ui"
SOURCE_OTHER_LABEL = "source:other"
FEEDBACK_LABELS = {"product feedback", "bug"}
GOVERNED_LABELS = ("more information needed", "in backlog", "fixed")
DISCUSSION_TYPES = {
    "product feedback": "Product Feedback",
    "question": "Question",
    "bug": "Bug",
    "show & tell": "Show & Tell",
    "general": "General",
}
BOT_LOGINS = {"github-actions", "github-actions[bot]"}

FEEDBACK_MARKER = "Thanks for sending this feedback to CoViPeL."
FEEDBACK_BODY = (
    f"{FEEDBACK_MARKER}\n\n"
    "Maintainers review feedback and bug reports as time allows, though we cannot reply "
    "individually to every thread. Other members may upvote or add context. If a fix or "
    "release addresses your post, we may mark that reply as the answer.\n\n"
    "Feel free to add steps to reproduce, versions, expected output, or screenshots "
    "(without secrets or private files).\n\n"
    "Links: https://covipel.dev | https://hf.covipel.dev | https://slack.covipel.dev"
)
NON_UI_CLOSE_BODY = (
    "Thanks for posting in CoViPeL Community. New threads must be created from a category "
    "form so they are labeled properly.\n\n"
    "Please repost from the matching category in the Discussions tab. This thread was "
    "closed automatically because it did not use a category form."
)
DUPLICATE_INTRO_BODY = (
    "We found an earlier introduction from you in {category}. CoViPeL keeps one intro "
    "thread per person (closed threads count too).\n\n"
    "Add updates as a reply on your original post, or start a thread in another category. "
    "This duplicate thread has been closed."
)
WELCOME_BODY = (
    "Welcome to the CoViPeL Community, @{user}. Thanks for opening your first thread.\n\n"
    "- Introductions: https://github.com/{owner}/{repo}/discussions/categories/welcome-to-covipel\n"
    "- Code of Conduct: https://github.com/{owner}/{repo}/blob/main/CODE_OF_CONDUCT.md\n"
    "- Links: https://hf.covipel.dev | https://slack.covipel.dev"
)
STALE_BODY = (
    "Checking in on this thread: we added `{label}` because this unanswered `Question` "
    "has had no activity for {dormant_days} days or more.\n\n"
    "- If solved, mark the helpful reply as the Answer.\n"
    "- If still open, reply with an update (any human reply removes `{label}`).\n"
    "- If no longer relevant, close the thread as outdated.\n\n"
    "Without a reply in the next {close_days} days, this thread will close automatically."
)


def env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes"}


def env_int(name: str, default: int, minimum: int = 1, maximum: int | None = None) -> int:
    try:
        value = int(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default
    value = max(minimum, value)
    return min(maximum, value) if maximum is not None else value


def is_bot(login: str) -> bool:
    name = login.strip().lower()
    return name in BOT_LOGINS or name.endswith("[bot]")


def parse_form_field(body: str, heading: str) -> str:
    """Return the first non-empty line under '### <heading>', or empty string."""
    target = heading.strip().lower()
    found = False
    for line in (body or "").splitlines():
        text = line.strip()
        if text.startswith("### "):
            found = text[4:].strip().lower() == target
            continue
        if found and text:
            return "" if text == "_No response_" else text
    return ""


def load_event() -> dict[str, Any]:
    path = os.environ.get("GITHUB_EVENT_PATH", "").strip()
    if not path:
        raise RuntimeError("GITHUB_EVENT_PATH is not set")
    return json.loads(Path(path).read_text(encoding="utf-8"))


class GitHubClient:
    """Minimal GitHub GraphQL/REST client backed by stdlib urllib."""

    def __init__(self, token: str, owner: str, repo: str) -> None:
        self.token = token
        self.owner = owner
        self.repo = repo
        self._labels: dict[str, str] | None = None

    def graphql(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        req = urllib.request.Request(
            GRAPHQL_URL,
            data=json.dumps({"query": query, "variables": variables or {}}).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "Content-Type": "application/json",
                "User-Agent": "covipel-community",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
            raise RuntimeError(f"GraphQL HTTP {exc.code}: {detail}") from exc
        if payload.get("errors"):
            msg = "; ".join(e.get("message", str(e)) for e in payload["errors"])
            raise RuntimeError(f"GraphQL error: {msg}")
        return payload["data"]

    def rest_get(self, path: str, token: str | None = None) -> tuple[int, Any]:
        req = urllib.request.Request(
            f"{API_URL}{path}",
            headers={
                "Authorization": f"Bearer {token or self.token}",
                "Accept": "application/vnd.github+json",
                "User-Agent": "covipel-community",
            },
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else None

    def is_org_member(self, username: str, org_token: str) -> bool:
        if not org_token or not username:
            return False
        org = urllib.parse.quote(self.owner, safe="")
        user = urllib.parse.quote(username, safe="")
        try:
            status, _ = self.rest_get(f"/orgs/{org}/members/{user}", token=org_token)
            return status == 204
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                print(f"Warning: org membership check returned HTTP {exc.code}")
            return False
        except urllib.error.URLError as exc:
            print(f"Warning: org membership check failed: {exc.reason}")
            return False

    def label_id(self, name: str) -> str | None:
        if self._labels is None:
            self._labels = {}
            cursor: str | None = None
            query = """
            query($owner: String!, $repo: String!, $after: String) {
              repository(owner: $owner, name: $repo) {
                labels(first: 100, after: $after) {
                  pageInfo { hasNextPage endCursor }
                  nodes { id name }
                }
              }
            }
            """
            while True:
                data = self.graphql(query, {"owner": self.owner, "repo": self.repo, "after": cursor})
                conn = data["repository"]["labels"]
                for node in conn["nodes"]:
                    self._labels[node["name"].strip().lower()] = node["id"]
                if not conn["pageInfo"]["hasNextPage"]:
                    break
                cursor = conn["pageInfo"]["endCursor"]
        return self._labels.get(name.strip().lower())

    def add_labels(self, node_id: str, names: list[str]) -> list[str]:
        ids: list[str] = []
        added: list[str] = []
        for name in names:
            lid = self.label_id(name)
            if lid:
                ids.append(lid)
                added.append(name)
            else:
                print(f"Warning: label '{name}' not found; skipping.")
        if ids:
            self.graphql(
                """
                mutation($id: ID!, $labels: [ID!]!) {
                  addLabelsToLabelable(input: {labelableId: $id, labelIds: $labels}) {
                    clientMutationId
                  }
                }
                """,
                {"id": node_id, "labels": ids},
            )
            print(f"Added labels: {added}")
        return added

    def remove_labels(self, node_id: str, names: list[str]) -> list[str]:
        ids: list[str] = []
        removed: list[str] = []
        for name in names:
            lid = self.label_id(name)
            if lid:
                ids.append(lid)
                removed.append(name)
        if ids:
            self.graphql(
                """
                mutation($id: ID!, $labels: [ID!]!) {
                  removeLabelsFromLabelable(input: {labelableId: $id, labelIds: $labels}) {
                    clientMutationId
                  }
                }
                """,
                {"id": node_id, "labels": ids},
            )
            print(f"Removed labels: {removed}")
        return removed

    def comment(self, node_id: str, body: str) -> None:
        self.graphql(
            """
            mutation($id: ID!, $body: String!) {
              addDiscussionComment(input: {discussionId: $id, body: $body}) {
                comment { id }
              }
            }
            """,
            {"id": node_id, "body": body},
        )

    def close(self, node_id: str, reason: str = "OUTDATED") -> None:
        self.graphql(
            """
            mutation($id: ID!, $reason: DiscussionCloseReason!) {
              closeDiscussion(input: {discussionId: $id, reason: $reason}) {
                discussion { closed }
              }
            }
            """,
            {"id": node_id, "reason": reason},
        )

    def search_discussions(self, query_text: str, limit: int | None = None) -> list[dict[str, Any]]:
        gql = """
        query($q: String!, $first: Int!, $after: String) {
          search(query: $q, type: DISCUSSION, first: $first, after: $after) {
            discussionCount
            pageInfo { hasNextPage endCursor }
            nodes {
              ... on Discussion {
                id
                number
                title
                url
                labels(first: 25) { nodes { name } }
                comments(last: 1) { nodes { author { login } } }
              }
            }
          }
        }
        """
        results: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            page_size = 100 if limit is None else min(100, limit - len(results))
            if page_size <= 0:
                break
            conn = self.graphql(gql, {"q": query_text, "first": page_size, "after": cursor})["search"]
            results.extend(node for node in conn["nodes"] if node and node.get("id"))
            if not conn["pageInfo"]["hasNextPage"] or (limit is not None and len(results) >= limit):
                break
            cursor = conn["pageInfo"]["endCursor"]
        return results

    def user_has_prior_discussion(self, username: str, current_number: int, category: str | None = None) -> bool | None:
        """Return True if user has another discussion, False if not, or None if search is inconclusive."""
        parts = [f"repo:{self.owner}/{self.repo}", f"author:{username}"]
        if category:
            escaped = category.replace('"', '\\"')
            parts.append(f'category:"{escaped}"')
        data = self.graphql(
            """
            query($q: String!) {
              search(query: $q, type: DISCUSSION, first: 2) {
                discussionCount
                nodes { ... on Discussion { number } }
              }
            }
            """,
            {"q": " ".join(parts)},
        )["search"]
        count = int(data.get("discussionCount") or 0)
        nodes = data.get("nodes") or []
        if count >= 2:
            return True
        if count == 1:
            num = nodes[0].get("number") if nodes else None
            return num is not None and num != current_number
        # GraphQL returned 0; check REST to avoid welcoming unsearchable/private users.
        q = urllib.parse.quote(f"repo:{self.owner}/{self.repo} type:discussions author:{username}")
        try:
            _, rest = self.rest_get(f"/search/issues?q={q}&per_page=1")
            return int((rest or {}).get("total_count") or 0) > 0
        except urllib.error.HTTPError:
            return None

    def has_feedback_comment(self, number: int) -> bool:
        data = self.graphql(
            """
            query($owner: String!, $repo: String!, $number: Int!) {
              repository(owner: $owner, name: $repo) {
                discussion(number: $number) {
                  comments(first: 100) { nodes { body } }
                }
              }
            }
            """,
            {"owner": self.owner, "repo": self.repo, "number": number},
        )
        disc = data["repository"]["discussion"]
        if not disc:
            return True
        return any(FEEDBACK_MARKER in (c.get("body") or "") for c in disc["comments"]["nodes"])


def label_names_from_event(discussion: dict[str, Any]) -> list[str]:
    return [item["name"] for item in (discussion.get("labels") or []) if item.get("name")]


def strip_governed_labels(client: GitHubClient, node_id: str, labels: list[str], actor: str, is_member: bool, has_org_token: bool) -> list[str]:
    enforce = has_org_token or env_bool("ENFORCE_GOVERNED_LABELS")
    if not enforce or is_member or is_bot(actor):
        return labels
    governed = {name.lower() for name in GOVERNED_LABELS}
    to_remove = [name for name in labels if name.strip().lower() in governed]
    if to_remove:
        client.remove_labels(node_id, to_remove)
    return [name for name in labels if name not in to_remove]


def apply_form_labels(client: GitHubClient, node_id: str, category: str, body: str) -> list[str]:
    if category.strip().lower() in SKIP_AUTO_LABEL_CATEGORIES:
        return []
    wanted: list[str] = []
    raw_type = parse_form_field(body, "Discussion Type").lower()
    if raw_type in DISCUSSION_TYPES:
        wanted.append(DISCUSSION_TYPES[raw_type])
    topic = parse_form_field(body, "Topic Area")
    if topic:
        wanted.append(topic)
    return client.add_labels(node_id, wanted) if wanted else []


def check_duplicate_intro(client: GitHubClient, disc: dict[str, Any], is_member: bool) -> bool:
    category = (disc.get("category") or {}).get("name", "")
    author = (disc.get("user") or {}).get("login", "")
    if category != WELCOME_CATEGORY or is_member or is_bot(author):
        return False
    prior = client.user_has_prior_discussion(author, int(disc["number"]), category=WELCOME_CATEGORY)
    if prior is True:
        client.comment(disc["node_id"], DUPLICATE_INTRO_BODY.format(category=WELCOME_CATEGORY))
        client.close(disc["node_id"], reason="DUPLICATE")
        print(f"Closed duplicate intro #{disc['number']} by {author}")
        return True
    return False


def cmd_on_created(client: GitHubClient, event: dict[str, Any]) -> None:
    disc = event["discussion"]
    node_id = disc["node_id"]
    number = int(disc["number"])
    category = (disc.get("category") or {}).get("name", "")
    author = (disc.get("user") or {}).get("login", "")
    body = disc.get("body") or ""
    org_token = os.environ.get("ORG_MEMBERS_TOKEN", "").strip()
    is_member = client.is_org_member(author, org_token)
    labels = label_names_from_event(disc)
    label_set = {lbl.lower() for lbl in labels}

    # 1. Remove governed labels if created by a non-member (when org token is configured).
    labels = strip_governed_labels(client, node_id, labels, author, is_member, bool(org_token))
    label_set = {lbl.lower() for lbl in labels}

    # 2. Check source:ui template usage.
    if SOURCE_UI_LABEL not in label_set:
        client.add_labels(node_id, [SOURCE_OTHER_LABEL])
        if not is_member and not is_bot(author) and env_bool("STRICT_SOURCE_UI"):
            client.comment(node_id, NON_UI_CLOSE_BODY)
            client.close(node_id, reason="OUTDATED")
            print(f"Closed non-UI discussion #{number} by {author}")
            return

    # 3. Enforce single introduction in Welcome category.
    if check_duplicate_intro(client, disc, is_member):
        return

    # 4. Auto-label from Discussion Type and Topic Area form dropdowns.
    added = apply_form_labels(client, node_id, category, body)
    label_set.update(name.lower() for name in added)

    # 5. Tag first-time non-member authors.
    if not is_member and not is_bot(author):
        prior = client.user_has_prior_discussion(author, number)
        if prior is False:
            client.add_labels(node_id, [WELCOME_LABEL])
            if env_bool("WELCOME_COMMENT"):
                client.comment(node_id, WELCOME_BODY.format(user=author, owner=client.owner, repo=client.repo))

    # 6. Post feedback acknowledgement once for Product Feedback or Bug threads.
    if label_set & FEEDBACK_LABELS and not client.has_feedback_comment(number):
        client.comment(node_id, FEEDBACK_BODY)
        print(f"Posted feedback reply on #{number}")


def cmd_on_updated(client: GitHubClient, event: dict[str, Any]) -> None:
    action = event.get("action", "")
    disc = event["discussion"]
    node_id = disc["node_id"]
    number = int(disc["number"])
    category = (disc.get("category") or {}).get("name", "")
    author = (disc.get("user") or {}).get("login", "")
    sender = (event.get("sender") or {}).get("login", "")
    org_token = os.environ.get("ORG_MEMBERS_TOKEN", "").strip()

    if action == "category_changed":
        is_member = client.is_org_member(author, org_token)
        if check_duplicate_intro(client, disc, is_member):
            return
        apply_form_labels(client, node_id, category, disc.get("body") or "")
        return

    if action == "labeled":
        is_member = client.is_org_member(sender, org_token)
        labels = label_names_from_event(disc)
        labels = strip_governed_labels(client, node_id, labels, sender, is_member, bool(org_token))
        if {lbl.lower() for lbl in labels} & FEEDBACK_LABELS and not client.has_feedback_comment(number):
            client.comment(node_id, FEEDBACK_BODY)
            print(f"Posted feedback reply on #{number}")


def cmd_on_comment(client: GitHubClient, event: dict[str, Any]) -> None:
    author = ((event.get("comment") or {}).get("user") or {}).get("login", "")
    if is_bot(author):
        print(f"Ignoring comment from bot '{author}'")
        return
    disc = event["discussion"]
    if any(lbl.lower() == INACTIVE_LABEL for lbl in label_names_from_event(disc)):
        client.remove_labels(disc["node_id"], [INACTIVE_LABEL])


def cmd_stale(client: GitHubClient, _event: dict[str, Any]) -> None:
    dormant_days = env_int("DORMANT_DAYS", 60)
    close_days = env_int("CLOSE_AFTER_INACTIVE_DAYS", 30)
    dry_run = env_bool("DRY_RUN")
    now = datetime.now(timezone.utc)

    # 1. Remind dormant unanswered Question threads.
    remind_cutoff = (now - timedelta(days=dormant_days)).strftime("%Y-%m-%d")
    remind_q = f"repo:{client.owner}/{client.repo} is:unanswered is:open is:unlocked updated:<{remind_cutoff} label:Question"
    to_remind = [
        d for d in client.search_discussions(remind_q)
        if not any(n["name"].lower() == INACTIVE_LABEL for n in d["labels"]["nodes"])
    ]
    print(f"Dormant threads to remind: {len(to_remind)} (cutoff={remind_cutoff}, dry_run={dry_run})")
    if to_remind and client.label_id(INACTIVE_LABEL):
        body = STALE_BODY.format(label=INACTIVE_LABEL, dormant_days=dormant_days, close_days=close_days)
        for disc in to_remind:
            print(f"  Remind #{disc['number']}: {disc['url']}")
            if not dry_run:
                client.comment(disc["id"], body)
                client.add_labels(disc["id"], [INACTIVE_LABEL])
    elif to_remind:
        print(f"Warning: label '{INACTIVE_LABEL}' not found; skipping reminders.")

    # 2. Close inactive Question threads whose latest comment is by a bot.
    close_cutoff = (now - timedelta(days=close_days)).strftime("%Y-%m-%d")
    close_q = (
        f"repo:{client.owner}/{client.repo} is:unanswered is:open is:unlocked "
        f"updated:<{close_cutoff} label:Question label:{INACTIVE_LABEL}"
    )
    to_close = []
    for disc in client.search_discussions(close_q):
        nodes = disc["comments"]["nodes"]
        last_author = ((nodes[-1].get("author") or {}).get("login") or "") if nodes else ""
        if is_bot(last_author):
            to_close.append(disc)
    print(f"Inactive threads to close: {len(to_close)} (cutoff={close_cutoff}, dry_run={dry_run})")
    for disc in to_close:
        print(f"  Close #{disc['number']}: {disc['url']}")
        if not dry_run:
            client.close(disc["id"], reason="OUTDATED")


def cmd_recategorize(client: GitHubClient, _event: dict[str, Any]) -> None:
    label = os.environ.get("TARGET_LABEL", "").strip()
    target = os.environ.get("TARGET_CATEGORY", "").strip()
    limit = env_int("MAX_TO_MOVE", 50, minimum=1, maximum=100)
    dry_run = env_bool("DRY_RUN", default=True)
    if not label or not target:
        raise RuntimeError("TARGET_LABEL and TARGET_CATEGORY are required")

    data = client.graphql(
        """
        query($owner: String!, $repo: String!) {
          repository(owner: $owner, name: $repo) {
            discussionCategories(first: 100) { nodes { id name } }
          }
        }
        """,
        {"owner": client.owner, "repo": client.repo},
    )
    cats = data["repository"]["discussionCategories"]["nodes"]
    match = next((c for c in cats if c["name"].strip().lower() == target.lower()), None)
    if not match:
        available = ", ".join(c["name"] for c in cats)
        raise RuntimeError(f"Category '{target}' not found. Available: {available}")

    escaped_label = label.replace('"', '\\"')
    escaped_cat = match["name"].replace('"', '\\"')
    query = f'repo:{client.owner}/{client.repo} label:"{escaped_label}" -category:"{escaped_cat}"'
    threads = client.search_discussions(query, limit=limit)
    print(f"Threads to move to '{match['name']}': {len(threads)} (dry_run={dry_run})")
    for disc in threads:
        print(f"  Move #{disc['number']}: {disc['url']}")
        if not dry_run:
            client.graphql(
                """
                mutation($id: ID!, $cat: ID!) {
                  updateDiscussion(input: {discussionId: $id, categoryId: $cat}) {
                    discussion { number }
                  }
                }
                """,
                {"id": disc["id"], "cat": match["id"]},
            )


COMMANDS = {
    "on-created": cmd_on_created,
    "on-updated": cmd_on_updated,
    "on-comment": cmd_on_comment,
    "stale": cmd_stale,
    "recategorize": cmd_recategorize,
}


def main() -> int:
    parser = argparse.ArgumentParser(description="CoViPeL community discussion automation.")
    parser.add_argument("command", choices=sorted(COMMANDS))
    args = parser.parse_args()

    token = os.environ.get("GITHUB_TOKEN", "").strip()
    full_repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if not token or "/" not in full_repo:
        raise RuntimeError("GITHUB_TOKEN and GITHUB_REPOSITORY (owner/repo) are required")
    owner, repo = full_repo.split("/", 1)

    client = GitHubClient(token, owner, repo)
    event = {} if args.command in {"stale", "recategorize"} else load_event()
    COMMANDS[args.command](client, event)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
