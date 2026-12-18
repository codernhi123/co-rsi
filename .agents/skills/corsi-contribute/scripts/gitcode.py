"""Manage Co-RSI issues and pull requests on GitCode. Python 3, standard library."""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


SKILL_DIR = Path(__file__).resolve().parents[1]


def _read_env_token(env_path):
    try:
        lines = env_path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return ""
    for line in lines:
        key, separator, value = line.partition("=")
        if separator and key.strip() == "GITCODE_TOKEN" and value.strip():
            return value.strip()
    return ""


def _main_worktree_skill_dir(skill_dir):
    if len(skill_dir.parents) < 3:
        return None
    repo_root = skill_dir.parents[2]
    dot_git = repo_root / ".git"
    if not dot_git.is_file():
        return None
    try:
        line = dot_git.read_text(encoding="utf-8").splitlines()[0].strip()
    except (OSError, IndexError):
        return None
    if not line.startswith("gitdir:"):
        return None
    raw_gitdir = line[len("gitdir:") :].strip()
    if not raw_gitdir:
        return None
    gitdir = Path(raw_gitdir)
    if not gitdir.is_absolute():
        gitdir = (repo_root / gitdir).resolve()
    commondir_file = gitdir / "commondir"
    if not commondir_file.is_file():
        return None
    try:
        raw_common = commondir_file.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not raw_common:
        return None
    common_dir = Path(raw_common)
    if not common_dir.is_absolute():
        common_dir = (gitdir / common_dir).resolve()
    if common_dir.name != ".git":
        return None
    main_skill_dir = common_dir.parent / skill_dir.relative_to(repo_root)
    if main_skill_dir.resolve() == skill_dir.resolve():
        return None
    return main_skill_dir


def load_token():
    token = os.environ.get("GITCODE_TOKEN", "").strip()
    if token:
        return token
    token = _read_env_token(SKILL_DIR / ".env")
    if token:
        return token
    main_skill_dir = _main_worktree_skill_dir(SKILL_DIR)
    if main_skill_dir is not None:
        token = _read_env_token(main_skill_dir / ".env")
        if token:
            return token
    raise ValueError(
        f"缺少 GITCODE_TOKEN。请设置环境变量，或将 {SKILL_DIR / '.env.example'} "
        "复制为同目录的 .env，在本地填入 Token 后重试 auth。"
    )


def api(method, path, payload=None):
    token = load_token()
    data = json.dumps(payload).encode() if payload is not None else None
    request = Request(
        "https://api.gitcode.com/api/v5/" + path,
        data=data,
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
        method=method,
    )
    with build_opener(NoRedirect()).open(request, timeout=30) as response:
        body = response.read()
    return json.loads(body) if body else None


def pages(path):
    separator = "&" if "?" in path else "?"
    page = 1
    while True:
        batch = api("GET", f"{path}{separator}page={page}&per_page=100")
        if not isinstance(batch, list):
            raise ValueError("Unexpected list response")
        yield from batch
        if len(batch) < 100:
            return
        page += 1


def repo_path(value):
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", value) or ".." in value:
        raise argparse.ArgumentTypeError("expected owner/repo")
    return value


PR_TEMPLATES = {
    "zh-CN": "PULL_REQUEST_TEMPLATE.zh-CN.md",
    "en": "PULL_REQUEST_TEMPLATE.en.md",
    "default": "PULL_REQUEST_TEMPLATE.md",
}


def markdown_comments(text):
    """Yield source line and literal comment, skipping fenced code examples."""
    token = re.compile(r"^ {0,3}(?P<fence>`{3,}|~{3,})(?P<info>[^\n]*)|<!--", re.M)
    offset = 0
    while match := token.search(text, offset):
        fence = match["fence"]
        if fence:
            offset = match.end()
            if fence.startswith("`") and "`" in match["info"]:
                continue
            closing = re.compile(r"^ {0,3}" + fence[0] + "{" + str(len(fence)) + r",}[ \t]*$", re.M)
            end = closing.search(text, offset)
            if end is None:
                return
            offset = end.end()
        else:
            end = text.find("-->", match.end())
            if end == -1:
                return
            offset = end + 3
            yield text.count("\n", 0, match.start()) + 1, text[match.start() : offset]


def check_pr_comments(body, template):
    path = SKILL_DIR.parents[2] / ".gitcode" / PR_TEMPLATES[template]
    draft = (comment for _, comment in markdown_comments(body))
    for line, expected in markdown_comments(path.read_text(encoding="utf-8")):
        if expected not in draft:
            preview = " ".join(expected[4:-3].split())[:60]
            raise ValueError(
                f"{path.name} 第 {line} 行的注释未按原文及顺序出现：{preview}。请检查注释顺序"
                "和编辑器是否清除了行尾空格。"
            )


def check_issue_section(body, issues):
    visible = re.sub(r"<!--.*?-->", "", body, flags=re.S)
    heading = "**Which issue(s) this PR fixes**:"
    sections = [i for i, line in enumerate(visible.splitlines()) if line.strip() == heading]
    if len(sections) != 1:
        raise ValueError(f"PR 正文需要一个 {heading} 栏目")
    refs = []
    for line in visible.splitlines()[sections[0] + 1 :]:
        line = line.strip()
        headings = ("**What scenarios were tested", "**Associated ST Report", "**Code review checklist")
        if line == "---" or line.startswith(headings):
            break
        if not line:
            continue
        match = re.fullmatch(r"(?:Fixes|Refs) #([1-9][0-9]*)", line)
        if not match:
            raise ValueError("Issue 栏每行填写 Fixes #编号（修复）或 Refs #编号（仅关联）")
        refs.append(match.group(1))
    if refs != issues or len(refs) != 1:
        raise ValueError("Issue 栏编号须与该 PR 唯一的 --issue 一致")


def check_message_language(message):
    subject = message.splitlines()[0].partition(":")[2]
    if not re.search(r"[A-Za-z]", subject) or any(char.isalpha() and not char.isascii() for char in message):
        raise ValueError("squash message 标题和正文请使用英文")


def _git_resolve_commit(root, rev):
    git = shutil.which("git")
    if not git:
        return None
    proc = subprocess.run(
        [git, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"],
        cwd=root,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip() if proc.returncode == 0 else None


def check_st_receipt(args):
    if getattr(args, "skip_st_check", False):
        return
    root = SKILL_DIR.parents[2]
    checker = root / "scripts/select_st.py"
    if not checker.is_file():
        return
    if _git_resolve_commit(root, args.sha) is None:
        if getattr(args, "operation", "preview") == "publish":
            raise ValueError(
                "本地仓库找不到候选提交 SHA，无法校验关联 ST 报告；请先拉取/切换提交，或确认豁免后传 --skip-st-check"
            )
        return
    candidates = [args.st_base] if getattr(args, "st_base", None) else [
        f"upstream/{args.base}",
        f"origin/{args.base}",
        args.base,
    ]
    base_ref = next((ref for ref in candidates if ref and _git_resolve_commit(root, ref) is not None), None)
    if base_ref is None:
        raise ValueError(
            f"本地仓库找不到基准分支 {args.base}，请先 git fetch、通过 --st-base 指定，或传 --skip-st-check 豁免"
        )
    proc = subprocess.run(
        [
            sys.executable,
            str(checker),
            "--verify-body",
            str(args.body_file),
            "--base",
            base_ref,
            "--head",
            args.sha,
        ],
        cwd=root,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        detail = (proc.stdout + proc.stderr).strip()
        raise ValueError(f"关联 ST 报告校验未通过：\n{detail}")


def prepare(args):
    message = args.message_file.read_text(encoding="utf-8").strip()
    footer = message.split("\n\n")[-1].splitlines()
    refs = []
    for line in footer:
        if line.startswith("Refs:"):
            for item in line[len("Refs:") :].split(","):
                match = re.fullmatch(r"#(\d+)", item.strip())
                if not match:
                    raise ValueError("Refs 格式示例：Refs: #123")
                refs.append(match.group(1))
    if not refs or sorted(refs) != sorted(args.issue) or not message.split("\n\n")[:-1]:
        raise ValueError("squash message 末段的 Refs: #编号 须与该 PR 唯一的 --issue 一致")
    check_message_language(message)
    body = args.body_file.read_text(encoding="utf-8").strip()
    check_issue_section(body, args.issue)
    check_pr_comments(body, args.template)
    if not body or not args.title.strip() or not re.fullmatch("[a-fA-F0-9]{40}", args.sha):
        raise ValueError("需要标题、正文和完整的源提交 SHA")
    check_st_receipt(args)
    head = args.head
    if args.source != args.repo:
        head = args.source.split("/")[0] + ":" + head
    payload = dict(
        title=args.title,
        body=body,
        base=args.base,
        head=head,
        squash=True,
        squash_commit_message=message,
        inner_issue_nums=";".join(args.issue),
        close_related_issue=args.close,
    )
    if args.source != args.repo:
        payload["fork_path"] = args.source
    return payload


def _commit_sha(obj):
    return obj.get("sha") or obj.get("id") if isinstance(obj, dict) else None


def publish(args, payload):
    repo = "repos/" + args.repo
    pulls = repo + "/pulls"
    for issue in args.issue:
        api("GET", repo + "/issues/" + issue)
    source = api("GET", "repos/" + args.source + "/branches/" + quote(args.head, safe=""))
    if _commit_sha(source.get("commit")) != args.sha:
        raise ValueError("源分支已变化，重新核对候选")
    matches = []
    for pr in pages(pulls + "?state=open"):
        head = pr["head"]
        if pr["base"]["ref"] != args.base or head["ref"] != args.head:
            continue
        source_repo = head.get("repo") or {}
        source_path = source_repo.get("full_path") or source_repo.get("full_name")
        if not source_path:
            raise ValueError(f"无法确认 PR !{pr['number']} 的源仓库，请核对后再发布")
        if source_path.casefold() == args.source.casefold():
            matches.append(pr)
    if len(matches) > 1:
        raise ValueError("发现多个相同源和目标的 PR，需要确认")
    if matches:
        number = matches[0]["number"]
        existing = {str(i["number"]) for i in pages(f"{pulls}/{number}/issues")}
        if existing - set(args.issue):
            raise ValueError("原 PR 已关联其他 Issue，请先核实")
        api(
            "PATCH",
            f"{pulls}/{number}",
            dict(title=args.title, body=payload["body"], squash_merge=True, close_related_issue=args.close),
        )
    else:
        number = api("POST", pulls, payload)["number"]
    path = f"{pulls}/{number}"
    print(f"https://gitcode.com/{args.repo}/merge_requests/{number}", flush=True)

    issues = link_issues(path, args.issue)
    actual = api("GET", path)
    print("已关联 Issue:", ", ".join(sorted(issues)))
    expected = {
        "title": args.title,
        "body": payload["body"],
        "close_related_issue": args.close,
        "squash_commit_message": payload["squash_commit_message"],
    }
    pending = [key for key, value in expected.items() if actual.get(key) != value]
    if actual.get("squash_merge", actual.get("squash")) is not True:
        pending.append("squash")
    if _commit_sha(actual.get("head")) != args.sha or (actual.get("base") or {}).get("ref") != args.base:
        pending.append("head/base")
    if set(args.issue) != issues:
        pending.append("Issue 关联")
    if pending:
        raise ValueError("请在原 PR 核对或补设：" + ", ".join(pending))


def link_issues(path, numbers):
    relation = path + "/issues"
    existing = {str(i["number"]) for i in pages(relation)}
    if existing - set(numbers):
        raise ValueError("原 PR 已关联其他 Issue，请先核实")
    missing = set(numbers) - existing
    if missing:
        api("POST", relation, sorted(missing))
        existing = {str(i["number"]) for i in pages(relation)}
        if set(numbers) != existing:
            raise ValueError("关联写入后的 Issue 与请求不一致")
    return existing


def number(value):
    if not re.fullmatch(r"[1-9][0-9]*", value):
        raise argparse.ArgumentTypeError("需要正整数编号")
    return value


def issue_material(args):
    title = args.title.strip()
    body = args.body_file.read_text(encoding="utf-8").strip()
    if not title or not body:
        raise ValueError("Issue 标题和正文不能为空")
    owner, repo = args.repo.split("/")
    payload = dict(repo=repo, title=title, body=body)
    if args.operation == "update":
        iid = args.number
        api("PATCH", f"repos/{owner}/issues/{iid}", payload)
    else:
        prefix, issue_type = {"bug": ("[Bug]: ", "Bug-Report"), "feature": ("[Feature]: ", "Feature")}[args.kind]
        if not title.startswith(prefix):
            payload["title"] = prefix + title
        payload.update(labels=args.kind, issue_type=issue_type)
        if args.operation == "preview":
            return payload
        created = api("POST", f"repos/{owner}/issues", payload)
        iid = created["number"]
    print(f"https://gitcode.com/{args.repo}/issues/{iid}", file=sys.stderr)
    actual = api("GET", f"repos/{args.repo}/issues/{iid}")
    if any(actual.get(k) != payload[k] for k in ("title", "body")):
        raise ValueError("Issue 已写入，回读标题或正文有差异")
    return actual


def resource_command(group, name, description):
    command = group.add_parser(name, help=description, description=description)
    command.add_argument("--repo", required=True, type=repo_path, help="目标仓库，格式 owner/repo")
    return command


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    resources = parser.add_subparsers(dest="resource", required=True)
    resources.add_parser("auth", help="核对当前账号", description="只读验证 Token，输出登录账号。")
    issue = resources.add_parser("issue", help="查找、起草或提交 Issue").add_subparsers(dest="operation", required=True)
    pr = resources.add_parser("pr", help="查找、发布或关联 PR").add_subparsers(dest="operation", required=True)
    for group, label in ((issue, "Issue"), (pr, "PR")):
        listing = resource_command(group, "list", f"只读查询目标仓库的 {label} 列表")
        listing.add_argument("--state", choices=("open", "closed", "all"), default="open", help="筛选状态，默认 open")
        listing.add_argument("--search", default="", help="按标题或正文筛选，默认返回所有匹配状态的记录")
        view = resource_command(group, "view", f"按编号读取一个 {label} 的详情")
        view.add_argument("--number", required=True, type=number, help=f"目标仓库内的 {label} 编号")
    for operation, description in (
        ("preview", "离线输出创建 Issue 的请求内容"),
        ("create", "创建 Issue 并回读标题和正文"),
        ("update", "更新指定 Issue 的标题和正文并回读"),
    ):
        sub = resource_command(issue, operation, description)
        sub.add_argument("--title", required=True, help="Issue 标题；创建时自动补类型前缀，更新时传完整标题")
        sub.add_argument("--body-file", required=True, type=Path, help="含完整 Issue 正文的 UTF-8 文件")
        if operation == "update":
            sub.add_argument("--number", required=True, type=number, help="要更新的 Issue 编号")
        else:
            sub.add_argument(
                "--kind", choices=("bug", "feature"), required=True, help="bug 为缺陷报告，feature 为功能建议"
            )
    for op, description in (("link", "补充缺少的 Issue 关联并回读"), ("linked-issues", "只读列出 PR 已关联的 Issue")):
        sub = resource_command(pr, op, description)
        sub.add_argument("--number", required=True, type=number, help="目标 PR 编号")
        if op == "link":
            sub.add_argument(
                "--issue",
                required=True,
                action="append",
                type=number,
                help="要关联的 Issue 编号（每个 PR 仅一个）",
            )
    for op, description in (
        ("preview", "离线校验并输出 PR 发布请求"),
        ("publish", "创建或更新同源同目标 PR，设置 squash、关联 Issue 并回读"),
    ):
        sub = resource_command(pr, op, description)
        sub.add_argument(
            "--template", choices=PR_TEMPLATES, default="zh-CN", help="用于校验正文注释的仓内 PR 模板，默认 zh-CN"
        )
        sub.add_argument("--source", required=True, type=repo_path, help="源仓库 owner/repo，跨仓时填 fork")
        sub.add_argument("--base", required=True, help="目标仓库的目标分支")
        sub.add_argument("--head", required=True, help="源仓库的分支名")
        sub.add_argument("--sha", required=True, help="已推送源提交的完整 40 位 SHA")
        sub.add_argument("--title", required=True, help="最终 PR 标题")
        sub.add_argument("--body-file", required=True, type=Path, help="含完整 PR 正文的 UTF-8 文件")
        sub.add_argument(
            "--message-file",
            required=True,
            type=Path,
            help="UTF-8 squash message 文件，末段 Refs 须对应该 PR 唯一的 --issue",
        )
        sub.add_argument(
            "--issue", required=True, action="append", type=number, help="关联 Issue 编号（每个 PR 仅一个）"
        )
        sub.add_argument("--close", action="store_true", help="合入后关闭关联 Issue；默认保持开放")
        sub.add_argument(
            "--st-base",
            default=None,
            help="本地 ST 校验基准 Git 引用，默认依次查找 upstream/<base>、origin/<base>、<base>",
        )
        sub.add_argument("--skip-st-check", action="store_true", help="跳过本地关联 ST 报告校验（仅限特殊豁免）")
    args = parser.parse_args()
    if hasattr(args, "issue") and len(args.issue) != 1:
        parser.error("每个 PR 只允许关联一个 Issue")
    if args.resource == "auth":
        print(api("GET", "user")["login"])
        return
    collection = "issues" if args.resource == "issue" else "pulls"
    path = f"repos/{args.repo}/{collection}"
    if args.operation == "list":
        key = args.search.casefold()
        result = [
            item
            for item in pages(path + "?state=" + args.state)
            if key in (item["title"] + " " + (item.get("body") or "")).casefold()
        ]
    elif args.operation == "view":
        result = api("GET", f"{path}/{args.number}")
    elif args.resource == "issue":
        result = issue_material(args)
    elif args.operation == "linked-issues":
        result = list(pages(f"{path}/{args.number}/issues"))
    elif args.operation == "link":
        result = sorted(link_issues(f"{path}/{args.number}", args.issue))
    else:
        result = prepare(args)
        if args.operation == "publish":
            publish(args, result)
            return
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    try:
        main()
    except (HTTPError, URLError, ValueError, OSError, KeyError) as exc:
        sys.exit(str(exc))
