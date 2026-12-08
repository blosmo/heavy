"""GitHub PR heads and landing history for Factory."""


OPEN_QUERY = """
query($owner: String!, $repo: String!, $branch: String!, $after: String) {
  repository(owner: $owner, name: $repo) {
    pullRequests(states: OPEN, baseRefName: $branch, first: 100, after: $after) {
      nodes { number headRefOid }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""


QUERY = """
query($owner: String!, $repo: String!, $branch: String!, $ref: String!,
      $pullAfter: String, $commitAfter: String, $pulls: Boolean!, $commits: Boolean!) {
  repository(owner: $owner, name: $repo) {
    pullRequests(baseRefName: $branch, states: MERGED, first: 100, after: $pullAfter,
                 orderBy: {field: UPDATED_AT, direction: DESC}) @include(if: $pulls) {
      nodes {
        number title createdAt mergedAt updatedAt headRefName mergeCommit { oid }
      }
      pageInfo { hasNextPage endCursor }
    }
    object(expression: $ref) @include(if: $commits) {
      ... on Commit {
        oid
        history(first: 100, after: $commitAfter) {
          nodes {
            oid committedDate messageHeadline
            parents(first: 1) { nodes { oid } }
            associatedPullRequests(first: 5) { nodes { baseRefName mergedAt } }
          }
          pageInfo { hasNextPage endCursor }
        }
      }
    }
  }
}
"""


def open_snapshot(gh, repo, branch):
    owner, name = repo.split("/", 1)
    args = ["api", "graphql", "-f", "query=" + OPEN_QUERY, "-f", "owner=" + owner,
            "-f", "repo=" + name, "-f", "branch=" + branch]
    matches, cursor = {}, None
    while True:
        response = gh(args + (["-f", "after=" + cursor] if cursor else []))["data"]["repository"]["pullRequests"]
        for row in response.get("nodes", []):
            if row:
                matches.setdefault(row["headRefOid"], set()).add(row["number"])
        cursor = next_cursor(response)
        if not cursor:
            return {"heads": {sha: next(iter(prs)) for sha, prs in matches.items() if len(prs) == 1}}


def combine(sources, cache):
    snapshots = [cache.get(key, {}) for key in sources]
    if not any(snapshots):
        return None
    rows = {}
    for source in snapshots:
        for row in source.get("rows", ()):
            repo = source["repo"]
            key = (repo.lower(), row["number"], row["sha"] if row["number"] is None else None)
            rows[key] = dict(row, repo=repo)
    return {"rows": sorted(rows.values(), key=lambda row: row["mergedAt"], reverse=True),
            "at": min(source.get("at") or 0 for source in snapshots),
            "err": next((source["err"] for source in snapshots if source.get("err")), None)}


def next_cursor(connection):
    info = connection["pageInfo"]
    if not info["hasNextPage"]:
        return None
    if not info["endCursor"]:
        raise ValueError("missing GitHub page cursor")
    return info["endCursor"]


def pull_rows(connection, since, parse, clean):
    for row in connection["nodes"]:
        at = parse(row["mergedAt"])
        if at is not None and at >= since:
            yield {"number": row["number"], "title": clean(row["title"])[:120],
                   "createdAt": parse(row["createdAt"]), "mergedAt": at, "headRefName": row.get("headRefName"),
                   "sha": (row.get("mergeCommit") or {}).get("oid")}



def read(gh, repo, branch, cutoff, now, previous, parse, clean):
    """Fetch one project's missing history and return a complete snapshot for the window."""
    owner, name = repo.split("/", 1)
    usable = (previous.get("head") and previous.get("since", now) <= cutoff
              and cutoff <= previous.get("at", 0) <= now and isinstance(previous.get("rows"), list))
    anchor = previous["head"] if usable else None
    pull_since = max(cutoff, previous["at"] - 60) if usable else cutoff
    pulls = {row["number"]: row for row in previous["rows"]
             if row.get("number") is not None and row["mergedAt"] >= cutoff} if usable else {}
    direct = {}
    head = None
    first_parent = None
    reached_anchor = False
    commit_rows = {}
    pull_after = commit_after = None
    more_pulls = more_commits = True

    while more_pulls or more_commits:
        args = ["api", "graphql", "-f", "query=" + QUERY, "-f", "owner=" + owner, "-f", "repo=" + name,
                "-f", "branch=" + branch, "-f", "ref=" + (head or "refs/heads/" + branch),
                "-F", "pulls=" + str(more_pulls).lower(), "-F", "commits=" + str(more_commits).lower()]
        if more_pulls and pull_after:
            args += ["-f", "pullAfter=" + pull_after]
        if more_commits and commit_after:
            args += ["-f", "commitAfter=" + commit_after]
        data = gh(args)["data"]["repository"]

        if more_pulls:
            response = data["pullRequests"]
            pulls.update((row["number"], row) for row in pull_rows(response, pull_since, parse, clean))
            cursor = next_cursor(response)
            oldest = parse(response["nodes"][-1]["updatedAt"]) if response["nodes"] else None
            more_pulls = bool(cursor and oldest is not None and oldest >= pull_since)
            if more_pulls and cursor == pull_after:
                raise ValueError("repeated GitHub pull request cursor")
            pull_after = cursor

        if more_commits:
            target = data["object"]
            history = target["history"]
            if head is None:
                head = first_parent = target["oid"]
            elif head != target["oid"]:
                raise ValueError("GitHub branch head moved during pagination")
            commit_rows.update((row["oid"], row) for row in history["nodes"])
            while first_parent in commit_rows and first_parent != anchor:
                row = commit_rows.pop(first_parent)
                at = parse(row["committedDate"])
                if at < cutoff:
                    first_parent = None
                    break
                if not any(pr["mergedAt"] and pr["baseRefName"] == branch
                           for pr in row["associatedPullRequests"]["nodes"]):
                    direct[row["oid"]] = {"number": None, "sha": row["oid"], "createdAt": None,
                                           "title": clean(row["messageHeadline"])[:120], "mergedAt": at}
                parents = row["parents"]["nodes"]
                first_parent = parents[0]["oid"] if parents else None
            reached_anchor = bool(anchor and first_parent == anchor)
            cursor = next_cursor(history)
            more_commits = bool(first_parent and not reached_anchor)
            if more_commits and (not cursor or cursor == commit_after):
                raise ValueError("incomplete GitHub first-parent history")
            commit_after = cursor

    if reached_anchor:
        for row in previous["rows"]:
            if row.get("number") is None and row["mergedAt"] >= cutoff:
                direct.setdefault(row["sha"], row)
    merge_shas = {row["sha"] for row in pulls.values()}
    rows = [*pulls.values(), *(row for sha, row in direct.items() if sha not in merge_shas)]
    return {"head": head, "since": cutoff, "at": now,
            "rows": sorted(rows, key=lambda r: r["mergedAt"], reverse=True)}


def landing_request(kind, pull, asked):
    """When a merged PR asked to land, from the source of the top table's "ready → landed"; None when not known.
    pulls: the PR opened; ledger: the land request that landed; jobs: the land call of the landing commit."""
    if kind == "pulls":
        return pull.get("createdAt")
    if kind == "ledger":
        return (asked.get("ledger") or {}).get(pull["number"])
    if kind == "jobs":
        sha = (pull.get("sha") or "")[:12]
        return (asked.get("jobs") or {}).get(sha) if sha else None
    return None


def merge_row(line, repo, pr, title, merged, opened, sha, landing):
    opened = opened if opened is not None and opened <= merged else None
    if landing is not None and landing > merged:
        landing = None
    elif landing is not None and opened is not None:
        landing = max(landing, opened)
    return {"line": line, "repo": repo, "pr": pr, "title": title, "merged_at": merged,
            "opened_at": opened, "landing_at": landing, "sha": sha}


def merge_rows(now, cutoff, merged_prs, app, app_repo, ledger, titles, kinds=None, asked=None):
    kinds, asked, rows = kinds or {}, asked or {}, {}
    for line, history in merged_prs.items():
        for pull in history.get("rows", ()):
            pr, merged = pull["number"], pull["mergedAt"]
            if pr is None or not cutoff <= merged <= now:
                continue
            repo = pull.get("repo")
            rows[line, (repo or "").lower(), pr] = merge_row(
                line, repo, pr, pull["title"], merged, pull.get("createdAt"), pull.get("sha"),
                landing_request(kinds.get(line), pull, asked))
    for merged, pr, sha in ledger:
        if cutoff <= merged <= now:
            rows.setdefault((app, (app_repo or "").lower(), pr), merge_row(
                app, app_repo, pr, titles.get(pr) or "", merged, None, sha, (asked.get("ledger") or {}).get(pr)))
    return sorted(rows.values(), key=lambda row: (-row["merged_at"], row["line"], row["pr"]))
