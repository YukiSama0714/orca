"""Development and independent design stages share the baseline admission protocol."""

import json
import re
import subprocess
from pathlib import Path

import review_verdict
from admission import require, safe_file, validate_proposed_amendment

META_REVIEW_PARENTS = ("research", "metrics", "baseline_analysis", "deadlock_triage", "assessment", "supplement")
ROLES = {
    "facts": ("gemini", "facts", {}, []),
    "research_codebase": ("sol", "research-codebase", {}, []),
    "research_external": ("gemini", "research-external", {}, []),
    "meta_review": ("gemini", "meta-review", {}, []),
    "gemini_draft": ("gemini", "independent-proposal", {}, []),
    "opus_draft": ("opus", "independent-proposal", {}, []),
    "design_arbiter": ("astra", "design-arbiter", {}, []),
    "baseline_analysis": (
        "astra", "baseline-analysis",
        {"plan": "plan", "baseline": "baseline", "replication": "replication", "metrics": "metrics"}, [],
    ),
    "design": (
        "opus",
        "implementation-plan",
        {"baseline": "baseline", "replication": "replication", "metrics": "metrics"},
        ["verify.py"],
    ),
    "design_review": ("astra", "implementation-plan-review", {"design": "design"}, []),
    "implementation": (
        "sol",
        "implementation",
        {"design": "design", "approval": "design_review"},
        ["candidate.patch"],
    ),
    "code_review": (
        "astra",
        "code-review",
        {
            "candidate": "implementation",
            "design": "design",
            "approval": "design_review",
        },
        [],
    ),
    "candidate_verification": (
        "sol",
        "candidate-verification",
        {
            "candidate": "implementation",
            "baseline": "baseline",
            "plan": "plan",
            "approval": "review",
            "design": "design",
            "design_approval": "design_review",
        },
        [],
    ),
    "assessment": (
        "astra",
        "assessment",
        {
            "candidate": "implementation",
            "code_review": "code_review",
            "verification": "candidate_verification",
        },
        [],
    ),
    "supplement": (
        "astra",
        "assessment",
        {"baseline": "baseline", "replication": "replication", "metrics": "metrics"},
        [],
    ),
    "deadlock_triage": ("gemini", "deadlock-triage", {}, []),
}
REQUIRED = {kind: () for kind in ROLES}
REQUIRED["implementation"] = ("candidate-patch",)
REQUIRED["candidate_verification"] = ("verification-log",)
REVIEWED = {"design_review": "design", "code_review": "candidate"}
BUSINESS_REVIEWS = {"review": "plan", **REVIEWED}
INSTRUCTIONS = {
    "facts": "根据用户目标、已有材料和最近一次答复，按 inputs/role.md 交付共享事实草稿和单独的澄清问题。",
    "research_codebase": "只读核查本地源码，从真实入口追踪调用者、开关与限制。在 handoff.json 提交 verified_paths 和 bottlenecks。",
    "research_external": "只读调研外部框架、论文与系统机制，按冻结目标筛选可迁移方向。在 handoff.json 提交 candidate_directions。",
    "metrics": "区分调研建议与已批准指标，逐项列出阈值、来源、单位、分母和取舍。report.md 必须含 G1 前提审计章节，列出未经证实的前提、混杂因素和能排除它们的检查。",
    "meta_review": "根据本 Run 的目标、冻结事实、签署决定与封存报告提炼可复用经验。在 handoff.json 写 lessons 和 summary。",
    "gemini_draft": "仅根据冻结的中性事实与已批目标独立起草。给出假设、备选办法、可证伪预测、取舍与实验。原稿放入 report.md。",
    "opus_draft": "仅根据冻结的中性事实与已批目标独立起草。给出假设、备选办法、可证伪预测、取舍与实验。原稿放入 report.md。",
    "design_arbiter": "仅根据获派的两份匿名提议与冻结证据比较取舍。报告明确采纳项，按角色卡填写 handoff.json。",
    "baseline_analysis": "比较基线与独立复验，按角色卡诊断可重复性并给出 G2 建议。不启动新的测量。",
    "design": "撰写可实现、可验证的方案，并提供 out/verify.py，由独立方案审核者一起审核。脚本以 ORCA_SOURCE_ROOT 为候选目录，接受与基线一样的 --facts、--mode、--out、--run、--task、--dispatch，写含 status、mode、identity 及实际验证数据的 JSON。若有两份封存草稿，列出采纳和舍弃的提议。对 previous_design_review 中每个未结 ID 在 responses 写 {id,response}。",
    "implementation": "在指定的独立 checkout 上实施获批方案并创建本地提交。handoff 的 candidate_sha 写完整提交，base_sha 写指定基线，candidate_tree 写 git rev-parse HEAD^{tree}。将 git diff --binary --full-index BASE HEAD 的原字节写到 out/candidate.patch 并登记 candidate-patch。不要修改原始项目。返工按每个未结审码 ID 在 responses 写 {id,response}。",
    "candidate_verification": "独立验证同一候选的正确性与批准的指标和允许退化，登记 verification-log；handoff 写 candidate_sha 和 verdict，取值 passed、failed、inconclusive；报告区分实测、缺测和噪声。检查独立 checkout 的 HEAD 和源文件。按 inputs/criteria.json 的每个 id 交 criterion_results，包含 id、status（met、missed、inconclusive）、evidence_id（指向 evidence.json）和 observation。",
    "assessment": "按批准的口径对照基线、代码审核、独立验证以及证据，对功能、指标、代价和剩余不确定性逐项给出结论。",
    "supplement": "依据 G2 的补证问题和已有测量，补充分析可重复性、退化和取舍。需要新测量或改预算时说明尚缺哪些数据，向用户提交新实验请求。",
    "deadlock_triage": "对照两轮审核、两版交付和已批准条件，逐项说明分歧、根因和可执行的修订方向。按角色卡填写 deadlock_kind、root_cause、recommended_action 和 summary。",
}
for kind, subject in REVIEWED.items():
    INSTRUCTIONS[kind] = (
        "逐项独立审核，handoff 写 subject_sha256 为 assignment.parents."
        + subject
        + ".sha256。verdict 为 approved 或 changes_requested，findings 为数组，每条包括 id、"
        "severity(blocker/suggestion)、trigger、consequence、recheck。复审为原问题填写 resolutions "
        "[{id,status,reason}]，status 为 closed、still_open 或 reopened。"
    )
INSTRUCTIONS["code_review"] += (
    " 另写 candidate_sha 为 inputs/candidate/handoff.json 的完整提交号。"
)
for kind in (*REVIEWED, "deadlock_triage", "baseline_analysis"):
    INSTRUCTIONS[kind] += " 若证据支持修改已批验收口径，可在 handoff.json 写 proposed_amendment（最多 4000 字符）。"


def git(path, *args):
    result = subprocess.run(
        ["git", "-C", str(path), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=120,
    )
    if result.returncode:
        raise ValueError(
            result.stderr.decode(errors="replace").strip() or "Git command failed"
        )
    return result.stdout


def commit(path, value):
    require(
        isinstance(value, str) and re.fullmatch("[0-9a-f]{40}|[0-9a-f]{64}", value),
        "expected a full Git commit",
    )
    require(
        git(path, "rev-parse", "--verify", value + "^{commit}").decode().strip()
        == value,
        "commit is unavailable",
    )
    return value


def checkout(path, source, revision, *, preserve_candidates=()):
    if path.exists():
        require(
            path.is_dir() and not path.is_symlink() and (path / ".git").is_dir(),
            "invalid existing checkout",
        )
        require(
            Path(git(path, "remote", "get-url", "origin").decode().strip()).resolve()
            == source.resolve(),
            "private checkout belongs to another source",
        )
        commit(path, revision)
        if preserve_candidates:
            for prior in preserve_candidates:
                commit(path, prior)
                git(path, "update-ref", "refs/orca/candidates/" + prior, prior)
            if git(path, "status", "--porcelain", "--untracked-files=normal"):
                git(path, "-c", "user.name=Orca", "-c", "user.email=orca@localhost",
                    "stash", "push", "--include-untracked", "-m", "Before Orca design revision")
            git(path, "checkout", "--detach", revision)
        return
    from tempfile import TemporaryDirectory

    with TemporaryDirectory(dir=path.parent) as tmp:
        clone = Path(tmp) / "repo"
        git(source, "clone", "--local", "--no-checkout", "--", str(source), str(clone))
        git(clone, "checkout", "--detach", revision)
        clone.rename(path)


def validate(spec, work, done, store):
    """Check development receipts against the same immutable candidate and actual author."""
    kind = spec["kind"]
    if kind not in ROLES:
        return {}
    hand = json.loads(safe_file(work, "handoff.json").read_bytes())
    if kind in (*REVIEWED, "deadlock_triage", "baseline_analysis"):
        validate_proposed_amendment(hand)
    if kind == "research_codebase":
        paths = hand.get("verified_paths")
        require(isinstance(paths, list) and len(paths) <= 100 and all(
            isinstance(path, str) and path.strip() and not path.startswith("/")
            and ".." not in path.split("/")
            and "\\" not in path and "\x00" not in path and not re.match(r"^[A-Za-z]:", path)
            for path in paths
        ), "verified_paths must list at most 100 relative paths")
    list_field = {
        "research_codebase": "bottlenecks",
        "research_external": "candidate_directions",
        "meta_review": "lessons",
    }.get(kind)
    if list_field:
        items = hand.get(list_field)
        require(isinstance(items, list) and items
                and all(isinstance(item, str) and item.strip() for item in items),
                list_field + " must list nonblank strings")
        if kind == "meta_review":
            require(len(items) <= 8 and all(len(item) <= 400 for item in items),
                    "submit up to 8 lessons of at most 400 characters each")
            summary = hand.get("summary")
            require(isinstance(summary, str) and summary.strip() and len(summary) <= 2000,
                    "meta-review summary must be nonblank and at most 2000 characters")
        return {}
    if kind == "facts":
        brief = safe_file(work, "report.md").read_bytes().decode("utf-8")
        questions = hand.get("questions", "")
        require(len(brief) <= 120000, "shared facts exceed the brief size limit")
        require(isinstance(questions, str) and len(questions) <= 24000,
                "questions must be a short text field in handoff.json")
        return {}
    if spec.get("blind_draft"):
        identities = [value.encode() for value in (
            "gemini_draft", "opus_draft", done["task"], done["dispatch"], done["session"]
        )]
        evidence = json.loads(safe_file(work, "evidence.json").read_bytes())
        for name in ("report.md", *(item["path"] for item in evidence["items"])):
            content = safe_file(work, name).read_bytes()
            require(not any(value in name.encode() or value in content for value in identities),
                    "draft report and evidence must omit author identity")

    def parent(key):
        ref = spec["parents"][key]
        folder = store / "stages" / ref["stage"]
        return json.loads(safe_file(folder, "receipt.json").read_bytes()), json.loads(
            safe_file(folder / "files", "handoff.json").read_bytes()
        )

    def previous_states(key):
        if key not in spec["parents"]:
            return {}
        return parent(key)[0]["blocker_states"]

    if kind == "design_arbiter":
        blind = spec.get("blind_proposals")
        phase = hand.get("target_phase")
        require(blind and phase in ("plan", "design") and phase == blind["target_phase"],
                "arbitration must match the assigned target phase")
        preferred = hand.get("preferred")
        require(preferred in ("proposal_a", "proposal_b", "hybrid"), "invalid preferred proposal")
        for key, required in (("adopted_from_a", preferred != "proposal_b"),
                              ("adopted_from_b", preferred != "proposal_a"),
                              ("key_divergences", True)):
            items = hand.get(key)
            require(isinstance(items, list) and (items or not required)
                    and all(isinstance(item, str) and item.strip() for item in items),
                    key + " must list the relevant nonblank points")
        rationale = hand.get("rationale")
        require(isinstance(rationale, str) and rationale.strip() and len(rationale) <= 4000,
                "arbitration rationale must be nonblank and at most 4000 characters")
    if kind == "baseline_analysis":
        refs = spec["parents"]
        baseline, _ = parent("baseline")
        replication, _ = parent("replication")
        require(baseline["parents"]["plan"] == replication["parents"]["plan"] == refs["plan"]
                and replication["parents"]["baseline"] == refs["baseline"],
                "analysis requires matching baseline and replication")
        require(done["session"] not in (baseline["done"]["session"], replication["done"]["session"]),
                "baseline analysis requires an independent session")
        require(hand.get("reproducibility") in ("consistent", "noisy", "contradictory"),
                "invalid baseline reproducibility")
        require(hand.get("recommendation") in ("develop", "replan_baseline", "supplement", "stop"),
                "invalid baseline recommendation")
        summary = hand.get("summary")
        require(isinstance(summary, str) and summary.strip() and len(summary) <= 4000,
                "baseline analysis summary must be nonblank and at most 4000 characters")
    if kind in ("design", "design_review") and spec.get("checkout"):
        binding = spec["checkout"]
        repo = Path(binding["path"])
        require(git(repo, "rev-parse", "HEAD").decode().strip() == binding["base"],
                "smoke checkout no longer points to the frozen base")
        require(not git(repo, "diff", "--no-ext-diff", "--name-only", "HEAD", "--"),
                "smoke changed tracked base source")

    if kind in REVIEWED:
        key = REVIEWED[kind]
        submitted, _ = parent(key)
        require(
            done["session"] != submitted["done"]["session"],
            "author cannot review this version",
        )
        require(
            hand.get("subject_sha256") == spec["parents"][key]["sha256"],
            "review targets a different version",
        )
        states = review_verdict.blocker_states(
            hand, previous_states("previous_" + kind)
        )
        decision = {
            "subject_sha256": hand["subject_sha256"],
            "verdict": hand["verdict"],
        }
        addition = {"decision": decision, "blocker_states": states}
    else:
        addition = {}
    if kind in ("design", "implementation"):
        key = "previous_design_review" if kind == "design" else "previous_code_review"
        if key in spec["parents"]:
            states = previous_states(key)
            if review_verdict.open_ids(states):
                review_verdict.author_responses(hand, states)
            else:
                require(hand.get("responses", []) == [], "no open blockers to respond to")
    if kind == "deadlock_triage":
        refs = spec["parents"]
        require({"subject", "previous_subject", "review", "previous_review"} <= refs.keys(),
                "triage requires both author and review rounds")
        subject, _ = parent("subject")
        prior_subject, _ = parent("previous_subject")
        review, _ = parent("review")
        prior_review, _ = parent("previous_review")
        review_kind = review["kind"]
        subject_key = BUSINESS_REVIEWS.get(review_kind)
        deadlock_kind = subject["kind"]
        require(
            subject_key is not None
            and deadlock_kind == ("implementation" if review_kind == "code_review" else subject_key)
            and hand.get("deadlock_kind") == prior_subject["kind"] == deadlock_kind
            and prior_review["kind"] == review_kind,
            "triage must match the author and review roles in both rounds",
        )
        require(
            review["parents"][subject_key] == refs["subject"]
            and prior_review["parents"][subject_key] == refs["previous_subject"]
            and review["parents"]["previous_" + review_kind] == refs["previous_review"]
            and all(r["decision"]["verdict"] == "changes_requested" for r in (review, prior_review)),
            "triage requires two consecutive returns of the assigned versions",
        )
        require(
            done["session"] not in (subject["done"]["session"], review["done"]["session"]),
            "triage requires an independent session",
        )
        if "verification" in refs:
            verification, _ = parent("verification")
            require(
                deadlock_kind == "implementation"
                and verification["kind"] == "candidate_verification"
                and verification["parents"]["candidate"] == refs["subject"],
                "triage verification must target the returned candidate",
            )
        require(hand.get("root_cause") in (
            "author_incomplete", "reviewer_overreach", "upstream_ambiguity", "design_flaw", "mixed"
        ), "invalid triage root cause")
        choices = ("revise", "revise_design", "stop") if deadlock_kind == "implementation" else ("revise", "stop")
        require(hand.get("recommended_action") in choices, "invalid triage recommendation")
        summary = hand.get("summary")
        require(isinstance(summary, str) and summary.strip() and len(summary) <= 4000,
                "triage summary must be nonblank and at most 4000 characters")
    if kind in ("implementation", "code_review"):
        approved, _ = parent("approval")
        require(
            approved.get("decision")
            == {
                "verdict": "approved",
                "subject_sha256": spec["parents"]["design"]["sha256"],
            },
            "implementation requires approval of this specific design",
        )
    if kind == "implementation":
        binding = spec["checkout"]
        repo = Path(binding["path"])
        base = commit(repo, binding["base"])
        candidate = commit(repo, hand.get("candidate_sha"))
        require(
            git(repo, "rev-parse", candidate + "^{tree}").decode().strip()
            == hand.get("candidate_tree"),
            "candidate tree differs",
        )
        require(
            hand.get("base_sha") == base and candidate != base,
            "candidate must differ from the approved base",
        )
        if "previous_candidate" in spec["parents"]:
            _, previous = parent("previous_candidate")
            require(
                candidate != previous["candidate_sha"],
                "a revised candidate must identify a new commit",
            )
        git(repo, "merge-base", "--is-ancestor", base, candidate)
        patch = git(
            repo,
            "diff",
            "--binary",
            "--full-index",
            "--no-ext-diff",
            "--no-textconv",
            base,
            candidate,
            "--",
        )
        require(
            bool(patch) and patch == safe_file(work, "candidate.patch").read_bytes(),
            "patch differs from the candidate commit",
        )
    if kind == "candidate_verification":
        approved, _ = parent("design_approval")
        require(
            approved.get("decision")
            == {
                "verdict": "approved",
                "subject_sha256": spec["parents"]["design"]["sha256"],
            },
            "candidate verification requires approval of this exact validation script",
        )
    if kind in ("candidate_verification", "code_review"):
        author, candidate = parent("candidate")
        require(
            done["session"] != author["done"]["session"],
            "candidate author cannot review or verify",
        )
        require(
            hand.get("candidate_sha") == candidate["candidate_sha"],
            "wrong candidate commit",
        )
        checkout_path = Path(spec["checkout"]["path"])
        require(
            git(checkout_path, "rev-parse", "HEAD").decode().strip()
            == candidate["candidate_sha"],
            "review checkout changed before completion",
        )
        require(
            not git(
                checkout_path, "diff", "--no-ext-diff", "--name-only", "HEAD", "--"
            ),
            "reviewer changed tracked candidate source",
        )
        if kind == "candidate_verification" and spec.get("execution_target_sha256"):
            baseline, _ = parent("baseline")
            measured = json.loads(safe_file(work, "remote-execution.json").read_bytes())
            expected = baseline.get("remote_execution", {})
            require(
                all(
                    measured.get(key) and measured[key] == expected.get(key)
                    for key in (
                        "target_sha256",
                        "host",
                        "machine",
                        "python",
                        "python_version",
                    )
                ),
                "candidate and baseline used different remote execution environments",
            )
        if kind == "candidate_verification":
            require(
                hand.get("verdict") in ("passed", "failed", "inconclusive"),
                "missing verification verdict",
            )
    if kind == "candidate_verification":
        criteria = review_verdict.indexed(
            hand.get("criterion_results"), "criterion_results"
        )
        require(
            criteria.keys() == set(spec["criteria_ids"]),
            "verification must address every approved criterion",
        )
        manifest = json.loads(safe_file(work, "evidence.json").read_bytes())
        ids = {e["id"] for e in manifest["items"]}
        for result in criteria.values():
            require(
                result.get("status") in ("met", "missed", "inconclusive")
                and result.get("evidence_id") in ids,
                "criterion requires a result and a frozen evidence ID",
            )
            review_verdict.text_fields(result, ("observation",))
        states = {r["status"] for r in criteria.values()}
        expected = (
            "failed"
            if "missed" in states
            else "inconclusive"
            if "inconclusive" in states
            else "passed"
        )
        require(
            hand["verdict"] == expected,
            "candidate verdict conflicts with the approved criteria results",
        )
    if kind == "assessment":
        one, _ = parent("code_review")
        two, _ = parent("verification")
        require(
            one["done"]["session"] != two["done"]["session"],
            "use distinct review and verification sessions",
        )
        require(
            one["parents"]["candidate"]
            == two["parents"]["candidate"]
            == spec["parents"]["candidate"],
            "candidate changed between reviews",
        )
    return addition
