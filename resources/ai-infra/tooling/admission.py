"""Preflight and freeze handoffs for an Orca run. The coordinator owns the store and supplies verified native completion events."""
import argparse
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sys
import tempfile

import evidence
import dispatch_lineage
from materials import digest, immutable
import review_verdict
from stage_catalog import (
    BASELINE_KINDS, FOLLOW_PREDECESSORS, MEASUREMENT_KINDS, META_REVIEW_PARENTS,
    PROFILE_FILES, SMOKE_AUTHORS, SMOKE_REVIEWERS, Rejected, profile_claim_names, remote_kind, require, research_dependencies,
    stage_parent_kinds,
)


def encode(obj):
    return (json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode()


def read(path):
    return json.loads(path.read_bytes())


def identity(value):
    require(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value), "invalid stage/run identifier")
    return value


def hash_format(value):
    require(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value), "invalid SHA-256")
    return value


def safe_file(root, name):
    require(isinstance(name,str) and name and "\\" not in name, "invalid artifact name")
    rel = PurePosixPath(name)
    require(not rel.is_absolute() and str(rel) == name and not any(p in ("..", ".") for p in rel.parts), "artifact escapes stage")
    node = root
    for part in rel.parts:
        node = node / part
        require(not node.is_symlink(), "symlink artifact: "+name)
    require(node.is_file(), "missing regular artifact: "+name)
    return node


def sealed_handoff(store, ref):
    stage = safe_file(store, "stages/" + identity(ref["stage"]) + "/receipt.json")
    raw = stage.read_bytes()
    require(digest(raw) == ref["sha256"], "sealed handoff receipt changed")
    handoff = safe_file(stage.parent, "files/handoff.json").read_bytes()
    require(digest(handoff) == json.loads(raw)["files"]["handoff.json"], "sealed handoff changed")
    return json.loads(handoff)


def validate_profile_budget(budget, criteria_ids):
    keys = {"enabled", "max_seconds", "criterion_id"}
    require(isinstance(budget, dict) and type(budget.get("enabled")) is bool and budget.keys() <= keys,
            "invalid diagnostic profile budget")
    if budget["enabled"]:
        cap = budget.get("max_seconds")
        require(budget.keys() == keys and type(cap) is int and 1 <= cap <= 600
                and budget["criterion_id"] in criteria_ids, "profile budget requires a frozen criterion and cap of 1–600 seconds")


def profile_proof(store, spec, files, original):
    from remote_experiment import receipt_bytes

    checkpoint = read(safe_file(store, "remote-verifications/" + spec["stage"] + ".profile.json"))
    proof = checkpoint["receipt"]
    expected_id = {k: original[k] for k in ("run", "task", "dispatch")}
    require(checkpoint["assignment_sha256"] == digest(encode(spec))
            and proof.get("mode") == "profile" and proof.get("guardrails") is True
            and proof.get("identity") == expected_id and proof.get("kind") == spec["kind"]
            and proof.get("target_sha256") == spec["execution_target_sha256"]
            and proof.get("bench_sha256") == spec["execution_bench_sha256"]
            and proof.get("profile_timeout_seconds") == spec["profile_max_seconds"]
            and proof.get("raw_sha256") == files[PROFILE_FILES[0]]
            and checkpoint["receipt_sha256"] == files[PROFILE_FILES[1]] == digest(receipt_bytes(proof)),
            "profile evidence differs from independently collected bytes or assignment")
    return proof


def publish(temp, target):
    try:
        os.rename(temp, target)
    except OSError:
        if not target.is_dir():
            raise
        return False
    return True


def init(store, run, goal, workflow, execution_target=None, *, restore_missing=False):
    identity(run)
    store.mkdir(parents=True, exist_ok=True)
    anchor = store/"anchor"
    contents = goal.read_bytes()
    require(isinstance(workflow, bytes) and bool(workflow.strip()), "invalid workflow rules")
    record = dict(run=run, goal_sha256=digest(contents), workflow_version="1.9", workflow_sha256=digest(workflow))
    files = {"goal.md": contents, "workflow.md": workflow}
    if execution_target is not None:
        record["execution_target_sha256"] = digest(execution_target)
        files["execution-target.json"] = execution_target
    files["anchor.json"] = encode(record)
    with tempfile.TemporaryDirectory(dir=store, prefix=".init-") as tmp:
        new = Path(tmp)/"anchor"
        new.mkdir()
        for name, raw in files.items():
            (new/name).write_bytes(raw)
        if not publish(new, anchor):
            require(not anchor.is_symlink(), "store anchor cannot be a symlink")
            missing = []
            for name, raw in files.items():
                path = anchor/name
                if restore_missing and not (path.exists() or path.is_symlink()):
                    missing.append(name)
                    continue
                existing = safe_file(store, "anchor/"+name).read_bytes()
                matches = json.loads(existing) == record if name == "anchor.json" else existing == raw
                require(matches, "store already bound to a different goal/run" if name in ("anchor.json", "goal.md")
                        else "frozen workflow rules changed" if name == "workflow.md" else "frozen SSH target changed")
            for name in missing:
                immutable(anchor/name, files[name])
    (store/"stages").mkdir(exist_ok=True)
    return record


def anchor_for(store, spec):
    anchor = store/"anchor"
    record = read(anchor/"anchor.json")
    expected = {"run":identity(spec["run"]), "goal_sha256":hash_format(spec["goal_sha256"])}
    require(record.get("workflow_version") == spec.get("workflow_version") == "1.9",
            "unsupported workflow version")
    expected.update(workflow_version="1.9", workflow_sha256=hash_format(spec.get("workflow_sha256")))
    require(digest(safe_file(anchor, "workflow.md").read_bytes()) == record.get("workflow_sha256"),
            "frozen workflow rules changed")
    require(spec.get("execution_target_sha256") == record.get("execution_target_sha256"), "SSH target differs from Run anchor")
    if "execution_target_sha256" in record:
        expected["execution_target_sha256"] = digest(safe_file(anchor, "execution-target.json").read_bytes())
    require(record == expected, "wrong run, goal or workflow rules")
    require(digest((anchor/"goal.md").read_bytes()) == record["goal_sha256"], "frozen goal changed")
    return record


def checked_parents(store, spec):
    verified = {}
    active = set()

    def inspect(ref):
        stage = identity(ref["stage"])
        sha = hash_format(ref["sha256"])
        path = store/"stages"/stage
        if stage in verified:
            require(verified[stage][0] == sha, "conflicting ancestry: "+stage)
            return verified[stage][1]
        require(stage not in active and stage != spec["stage"], "cyclic ancestry")
        active.add(stage)
        body = safe_file(path,"receipt.json").read_bytes()
        require(digest(body)==sha,"stale or substituted parent: "+stage)
        record = json.loads(body)
        require((record["stage"], record["run"], record["goal_sha256"]) == (stage, spec["run"], spec["goal_sha256"]), "parent identity or goal mismatch: "+stage)
        require(record.get("workflow_version") == "1.9" and record.get("workflow_sha256") == spec["workflow_sha256"],
                "parent workflow rules differ: " + stage)
        require(record.get("execution_target_sha256") == spec.get("execution_target_sha256"), "parent execution target differs: "+stage)
        for name, expected in record["files"].items():
            require(digest(safe_file(path/"files",name).read_bytes()) == expected, "frozen artifact changed: "+stage+"/"+name)
        for ancestor in record["parents"].values():
            inspect(ancestor)
        active.remove(stage)
        verified[stage] = (sha, record)
        return record

    require(isinstance(spec["parents"],dict), "parents must be named refs")
    return {name:inspect(ref) for name,ref in spec["parents"].items()}


def check_plan_revision(refs, parents):
    prior, review = parents.get("previous_plan"), parents.get("previous_review")
    ref = refs.get("previous_plan")
    require(prior and prior["kind"] == "plan" and review and review["kind"] == "review"
            and review["parents"]["plan"] == ref
            and review["decision"]["subject_sha256"] == ref["sha256"],
            "revision must bind the previous plan and its review")
    verdict = review["decision"]["verdict"]
    require(verdict == "changes_requested" or (verdict == "approved" and all(
        (parent := parents.get(kind)) and parent["kind"] == kind and parent["parents"].get("plan") == ref
        for kind in ("baseline", "replication")
    )), "approved plan revision requires baseline and replication of that plan")


def preflight(store, spec, session=None, *, require_reserved=False):
    identity(spec["stage"])
    evidence.contract(spec)
    anchor_for(store,spec)
    require(spec["kind"] and isinstance(spec["kind"], str), "missing stage kind")
    parents = checked_parents(store,spec)
    kinds = stage_parent_kinds(spec, parents)
    for name,kind in kinds.items():
        require(name in parents and parents[name]["kind"] == kind, "missing or wrong dependency: "+name)
    previous = parents.get("previous_review")
    if previous and spec["kind"] in ("review", "plan"):
        predecessor = FOLLOW_PREDECESSORS[spec["kind"]]
        route = "revision_predecessor" if "technical_repair" in spec else "continue_from"
        require(spec.get(route) == predecessor, "revision must keep its original follow-up chain")
    if spec["kind"] == "plan" and (previous or "previous_plan" in parents):
        check_plan_revision(spec["parents"], parents)
        require(not session or session == parents["previous_plan"]["done"]["session"], "revision lost original author")
    if spec["kind"] == "review":
        require(parents["plan"]["parents"].get("previous_review") == spec["parents"].get("previous_review"),
                "rereview must bind the previous review of this plan revision")
        if previous:
            require(previous["kind"] == "review" and (not session or session == previous["done"]["session"]),
                    "rereview lost original reviewer")
    if spec["kind"] == "review" and session:
        require(session != parents["plan"]["done"]["session"], "reviewer is the author")
    if spec["kind"] in ("baseline", "replication"):
        plan = spec["parents"]["plan"]
        review = parents["approval"]
        require(review["parents"]["plan"] == plan and review["decision"] == {"verdict":"approved","subject_sha256":plan["sha256"]}, "approval is not for this frozen plan")
        require(review["done"]["session"] != parents["plan"]["done"]["session"], "author approved own plan")
        if session:
            require(session not in (parents["plan"]["done"]["session"], review["done"]["session"]), "measurement needs its own session")
    if spec["kind"] == "replication":
        baseline = parents["baseline"]
        require(all(baseline["parents"].get(key) == spec["parents"][key] for key in ("plan","approval")), "replication binds a different plan or approval than the baseline")
        if session:
            require(session != baseline["done"]["session"], "replication must have a different session from the baseline runner")
    if "continue_from" in spec:
        key = spec["continue_from"]
        require(key in parents and parents[key]["kind"] == spec["kind"], "continuation points at wrong role")
        if session:
            require(session == parents[key]["done"]["session"], "follow-up lost original session")
    dispatch_lineage.check(store,spec,require_reserved=require_reserved)
    return {"stage":spec["stage"], "kind":spec["kind"], "status":"admitted", "checked_parents":sorted(parents)}


def freeze(store, spec, work, done, *, stage_validator=None):
    if spec["kind"] not in BASELINE_KINDS:
        require(stage_validator is not None, "missing stage validator for " + spec["kind"])

    fields=("run","stage","task","dispatch","session","outcome","message_id","completed")
    require(all(done.get(k) for k in fields), "native completion missing identity or evidence")
    require(done["completed"] is True and done["outcome"] == "succeeded", "native task did not complete successfully")
    require((done["run"], done["stage"]) == (spec["run"],spec["stage"]), "native completion is for another stage/run")
    preflight(store, spec, done["session"], require_reserved=True)
    if "technical_repair" in spec:
        returned = spec["technical_repair"]
        require(isinstance(returned, dict) and returned.get("session") == done["session"]
                and returned.get("dispatch") and done.get("follow_up_of") == returned["dispatch"]
                and all(returned.get(k) and returned[k] != done[k] for k in ("stage","task","dispatch")),
                "technical repair must bind the original author and a new Task and Dispatch")
    names=spec["files"]
    require(isinstance(names,list) and all(isinstance(n,str) for n in names) and len({n.casefold() for n in names})==len(names), "invalid or duplicate artifacts")
    require({"report.md","handoff.json"} <= set(names),"report.md and handoff.json must be declared")
    with tempfile.TemporaryDirectory(dir=store/"stages",prefix=".freeze-") as tmp:
        new=Path(tmp)/"package"
        (new/"files").mkdir(parents=True)
        files={}
        required_evidence=evidence.contract(spec)
        entries={}
        manifest = work/evidence.MANIFEST
        if evidence.MANIFEST in names or manifest.exists() or manifest.is_symlink():
            indexed=safe_file(work,evidence.MANIFEST).read_bytes()
            entries=evidence.items_from_bytes(indexed,required_evidence)
            names=sorted(set(names) | {evidence.MANIFEST} | {item["path"] for item in entries.values()})
            require(len({n.casefold() for n in names})==len(names), "case-colliding artifact names")
            (new/"files"/evidence.MANIFEST).write_bytes(indexed)
            files[evidence.MANIFEST]=digest(indexed)
        remote = None
        kind = spec["kind"]
        guarded = spec.get("inference_engine_guardrails") is True
        claimed_profile = profile_claim_names(work, names) if guarded else set()
        if claimed_profile:
            require(not work.is_symlink() and spec.get("profile_enabled") is True and claimed_profile <= set(PROFILE_FILES),
                    "profile files require an approved profile assignment and canonical names")
            names = sorted(set(names) | set(PROFILE_FILES))
        if spec.get("execution_target_sha256") and remote_kind(kind, spec.get("design_smoke")):
            # The copied handoff determines whether a review requires positive smoke proof.
            hand = safe_file(work, "handoff.json").read_bytes()
            (new/"files"/"handoff.json").write_bytes(hand)
            files["handoff.json"] = digest(hand)
            if kind not in SMOKE_REVIEWERS or json.loads(hand).get("verdict") != "changes_requested":
                remote = read(safe_file(store/"remote-verifications", spec["stage"]+".json"))
                require(remote["assignment_sha256"] == digest(encode(spec)), "remote confirmation belongs to another assignment")
                smoke = kind in SMOKE_AUTHORS or kind in SMOKE_REVIEWERS
                raw_name, proof_name = (("remote-smoke.json","remote-smoke-execution.json") if smoke
                                        else ("results.json","remote-execution.json"))
                names = sorted(set(names) | {raw_name, proof_name})
        for name in sorted(names):
            if name in files:
                continue
            source=safe_file(work,name)
            dest=new/"files"/name
            dest.parent.mkdir(parents=True,exist_ok=True)
            shutil.copyfile(source,dest)
            files[name]=digest(dest.read_bytes())
        handoff=read(new/"files"/"handoff.json")
        for key in ("run","stage","goal_sha256","parents"):
            require(handoff.get(key)==spec[key], "handoff differs from assignment: "+key)
        for key in ("task","dispatch"):
            require(handoff.get(key)==done[key], "handoff does not match native event: "+key)
        if "session" in handoff:
            require(handoff["session"]==done["session"],"handoff session differs from completion")
        if guarded:
            criteria_ids = spec.get("criteria_ids", [])
            if kind == "plan" and "profile_budget" in handoff:
                budget = handoff["profile_budget"]
                validate_profile_budget(budget, criteria_ids)
                require(not budget["enabled"] or (spec.get("template") == "vllm" and spec.get("execution_target_sha256")),
                        "an enabled profile budget requires the SSH vllm template")
            if kind == "review" and "profile_budget_approved" in handoff:
                budget = handoff["profile_budget_approved"]
                validate_profile_budget(budget, criteria_ids)
                plan = sealed_handoff(store, spec["parents"]["plan"])
                require(handoff.get("verdict") == "approved" and plan.get("profile_budget") == budget,
                        "profile approval must match the approved plan budget")
            if kind in MEASUREMENT_KINDS and "results.json" in files:
                raw = read(new/"files"/"results.json")
                require(isinstance(raw, dict) and raw.get("profiled") is not True, "formal measurement was profiled")
        if "continue_from" in spec:
            prev=read(store/"stages"/spec["parents"][spec["continue_from"]]["stage"]/"receipt.json")["done"]
            require(done.get("follow_up_of") == prev["dispatch"] and done["task"] != prev["task"] and done["dispatch"] != prev["dispatch"], "follow-up does not reference the original dispatch")
        canonical_done={k:done[k] for k in fields}
        for field in ("model","provider","resolvedModel"):
            if done.get(field):
                canonical_done[field]=done[field]
        if done.get("remote_environment"):
            canonical_done.update(remote_environment=done["remote_environment"],remote_run=done["remote_run"],model=done["model"])
        if done.get("follow_up_of"):
            canonical_done["follow_up_of"]=done["follow_up_of"]
        record={"run":spec["run"],"stage":spec["stage"],"kind":spec["kind"],"goal_sha256":spec["goal_sha256"],"parents":spec["parents"],"done":canonical_done,"decision":None,"files":files}
        if spec.get("execution_target_sha256"):
            record["execution_target_sha256"] = spec["execution_target_sha256"]
        if remote:
            proof = remote["receipt"]
            require(remote["receipt_sha256"] == files[proof_name] and proof["raw_sha256"] == files[raw_name]
                    and proof["target_sha256"] == spec["execution_target_sha256"],
                    "remote result or execution receipt differs from independently collected bytes")
            require(proof["bench_sha256"] == (files.get(SMOKE_AUTHORS[kind]) if kind in SMOKE_AUTHORS
                    else spec["execution_bench_sha256"]), "remote execution used a different script")
            if spec.get("design_smoke"):
                require(proof.get("source_base") == spec["source_base"], "remote smoke used a different base commit")
            record["remote_execution"] = proof
        if claimed_profile:
            from remote_experiment import validate_profile_result

            original = done
            if "technical_repair" in spec or "profile_source" in spec:
                original = spec.get("profile_source")
                require(isinstance(original, dict) and "technical_repair" in spec
                        and original.get("session") == done["session"] and original.get("run") == done["run"]
                        and original.get("files") == {name: files[name] for name in PROFILE_FILES},
                        "technical repair changed the original profile identity or bytes")
                record["profile_source"] = original
            proof = profile_proof(store, spec, files, original)
            validate_profile_result(read(new/"files"/PROFILE_FILES[0]), proof["identity"])
            record["remote_profile"] = proof
        if kind in ("plan", "review"):
            states = {}
            previous = spec["parents"].get("previous_review")
            if previous:
                source = safe_file(store/"stages"/previous["stage"], "receipt.json").read_bytes()
                require(digest(source) == previous["sha256"], "previous review changed")
                states = json.loads(source)["blocker_states"]
            if kind == "review":
                plan = spec["parents"]["plan"]
                author = read(safe_file(store/"stages"/plan["stage"], "receipt.json"))["done"]["session"]
                require_basis = spec.get("review_proof_basis", False)
                commands = None
                if require_basis and "reviewer-smoke" in entries:
                    commands = {"reviewer-smoke": evidence.observed_smoke_commands(new/"files", entries["reviewer-smoke"])}
                record.update(review_verdict.validate_review_delivery(
                    handoff, plan["sha256"], states, author, done["session"],
                    require_basis=require_basis, evidence_ids=entries, evidence_commands=commands,
                ))
            elif previous:
                review_verdict.check_author_responses(handoff, states)
        evidence.verify(new/"files", entries, files, spec, handoff, done)
        record.update(workflow_version=spec["workflow_version"], workflow_sha256=spec["workflow_sha256"],
                      evidence_required=sorted(required_evidence), evidence=entries)
        if "role_sha256" in spec:
            record["role_sha256"]=hash_format(spec["role_sha256"])
        for field in ("technical_repair", "measurement_source"):
            if field in spec:
                record[field]=spec[field]
        if kind not in BASELINE_KINDS:
            record.update(stage_validator(spec, new / "files", done, store))
        data=encode(record)
        (new/"receipt.json").write_bytes(data)
        target=store/"stages"/spec["stage"]
        created=publish(new,target)
        require(safe_file(target,"receipt.json").read_bytes()==data,"stage already frozen with different bytes or identity")
        for name,expected in files.items():
            require(digest(safe_file(target/"files",name).read_bytes())==expected,"frozen content corrupt: "+name)
    return {"stage":spec["stage"],"sha256":digest(data),"path":str(target),"status":"created" if created else "already_frozen"}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    sub=p.add_subparsers(dest="command",required=True)
    init_cmd=sub.add_parser("init")
    init_cmd.add_argument("--run",required=True)
    init_cmd.add_argument("--goal",required=True,type=Path)
    init_cmd.add_argument("--workflow", type=Path, default=Path(__file__).resolve().parents[1]/"AGENTS.md")
    pre=sub.add_parser("preflight")
    pre.add_argument("--session")
    fr=sub.add_parser("freeze")
    for cmd in (init_cmd,pre,fr):
        cmd.add_argument("--store",type=Path,required=True)
    for cmd in (pre,fr):
        cmd.add_argument("--spec",type=Path,required=True)
    fr.add_argument("--work",type=Path,required=True)
    fr.add_argument("--done",type=Path,required=True)
    args=p.parse_args()
    try:
        if args.command=="init":
            result=init(args.store,args.run,args.goal,args.workflow.read_bytes())
        elif args.command=="preflight":
            result=preflight(args.store,read(args.spec),args.session)
        else:
            result=freeze(args.store,read(args.spec),args.work,read(args.done))
    except (KeyError,ValueError,OSError,TypeError) as exc:
        print(json.dumps({"status":"rejected","reason":str(exc)},ensure_ascii=False),file=sys.stderr)
        return 2
    print(json.dumps(result,ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
