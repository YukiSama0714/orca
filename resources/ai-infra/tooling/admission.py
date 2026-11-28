"""Preflight and freeze handoffs for an Orca run. The coordinator owns the store and supplies verified native completion events."""
import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sys
import tempfile

import evidence
import dispatch_lineage
import review_verdict

SMOKE_AUTHORS = {"plan": "bench.py", "design": "verify.py"}
SMOKE_REVIEWERS = {"review": "plan", "design_review": "design"}
MEASUREMENT_KINDS = ("baseline", "replication", "candidate_verification")


def remote_kind(kind, design_smoke):
    return kind in ("plan", "review", *MEASUREMENT_KINDS) or (
        design_smoke and kind in ("design", "design_review")
    )


class Rejected(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise Rejected(message)


def validate_proposed_amendment(handoff):
    proposal = handoff.get("proposed_amendment")
    require(proposal is None or (isinstance(proposal, str) and proposal.strip() and len(proposal) <= 4000),
            "proposed_amendment must be nonblank and at most 4000 characters")


def encode(obj):
    return (json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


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


def publish(temp, target):
    try:
        os.rename(temp, target)
    except OSError:
        if not target.is_dir():
            raise
        return False
    return True


def init(store, run, goal, workflow=None, execution_target=None):
    identity(run)
    store.mkdir(parents=True, exist_ok=True)
    anchor = store/"anchor"
    contents = goal.read_bytes()
    record = {"run":run, "goal_sha256":digest(contents)}
    if workflow is not None:
        require(isinstance(workflow,bytes) and bool(workflow.strip()), "invalid workflow rules")
        record.update(workflow_version="1.9",workflow_sha256=digest(workflow))
    if execution_target is not None:
        require(workflow is not None, "SSH target requires bound workflow rules")
        record["execution_target_sha256"] = digest(execution_target)
    with tempfile.TemporaryDirectory(dir=store, prefix=".init-") as tmp:
        new = Path(tmp)/"anchor"
        new.mkdir()
        (new/"goal.md").write_bytes(contents)
        if workflow is not None:
            (new/"workflow.md").write_bytes(workflow)
        if execution_target is not None:
            (new/"execution-target.json").write_bytes(execution_target)
        (new/"anchor.json").write_bytes(encode(record))
        publish(new, anchor)
    require(read(anchor/"anchor.json") == record and (anchor/"goal.md").read_bytes() == contents, "store already bound to a different goal/run")
    if workflow is not None:
        require(safe_file(anchor,"workflow.md").read_bytes()==workflow,"frozen workflow rules changed")
    if execution_target is not None:
        require(safe_file(anchor,"execution-target.json").read_bytes()==execution_target,"frozen SSH target changed")
    (store/"stages").mkdir(exist_ok=True)
    return record


def anchor_for(store, spec):
    anchor = store/"anchor"
    record = read(anchor/"anchor.json")
    expected = {"run":identity(spec["run"]), "goal_sha256":hash_format(spec["goal_sha256"])}
    if record.get("workflow_version") == "1.9":
        require(spec.get("workflow_version")=="1.9", "assignment workflow version differs from the Run")
        expected.update(workflow_version="1.9",workflow_sha256=hash_format(spec.get("workflow_sha256")))
        require(digest(safe_file(anchor,"workflow.md").read_bytes())==record.get("workflow_sha256"), "frozen workflow rules changed")
    else:
        require(spec.get("workflow_version") in (None,"1.7","1.8") and "workflow_sha256" not in spec,
                "legacy Run cannot accept this workflow contract")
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
        if spec.get("workflow_version") == "1.9":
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
    kinds = dict(spec.get("requires",{}))
    if spec["kind"] == "review":
        kinds["plan"] = "plan"
    if spec["kind"] in ("baseline", "replication"):
        kinds.update(plan="plan", approval="review")
    if spec["kind"] == "replication":
        kinds["baseline"] = "baseline"
    if spec["kind"] == "research":
        for alias in ("codebase", "external"):
            if alias in parents:
                kinds[alias] = "research_" + alias
    if spec["kind"] == "meta_review":
        from development import META_REVIEW_PARENTS
        require(set(parents) <= set(META_REVIEW_PARENTS), "unapproved meta-review dependency")
        kinds.update({alias: alias for alias in parents})
    if spec["kind"] in ("plan", "design"):
        for alias, kind in (("arbiter", "design_arbiter"), ("baseline_analysis", "baseline_analysis")):
            if alias in parents:
                kinds[alias] = kind
    for name,kind in kinds.items():
        require(name in parents and parents[name]["kind"] == kind, "missing or wrong dependency: "+name)
    if spec.get("workflow_version") == "1.9":
        previous = parents.get("previous_review")
        if previous and spec["kind"] in ("review", "plan"):
            predecessor = "previous_plan" if spec["kind"] == "plan" else "previous_review"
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


def freeze(store, spec, work, done):
    fields=("run","stage","task","dispatch","session","outcome","message_id","completed")
    require(all(done.get(k) for k in fields), "native completion missing identity or evidence")
    require(done["completed"] is True and done["outcome"] == "succeeded", "native task did not complete successfully")
    require((done["run"], done["stage"]) == (spec["run"],spec["stage"]), "native completion is for another stage/run")
    preflight(store, spec, done["session"], require_reserved=True)
    if spec.get("workflow_version") == "1.9" and "technical_repair" in spec:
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
        new.mkdir()
        files={}
        required_evidence=evidence.contract(spec)
        entries={}
        if required_evidence is not None:
            # Derive the copy list from the exact manifest bytes we publish.
            indexed=safe_file(work,evidence.MANIFEST).read_bytes()
            entries=evidence.items_from_bytes(indexed,required_evidence)
            names=sorted(set(names) | {item["path"] for item in entries.values()})
            require(len({n.casefold() for n in names})==len(names), "case-colliding artifact names")
            (new/"files").mkdir()
            (new/"files"/evidence.MANIFEST).write_bytes(indexed)
            files[evidence.MANIFEST]=digest(indexed)
        remote = None
        kind = spec["kind"]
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
        if "continue_from" in spec:
            prev=read(store/"stages"/spec["parents"][spec["continue_from"]]["stage"]/"receipt.json")["done"]
            require(done.get("follow_up_of") == prev["dispatch"] and done["task"] != prev["task"] and done["dispatch"] != prev["dispatch"], "follow-up does not reference the original dispatch")
        decision=None
        if spec["kind"]=="review":
            validate_proposed_amendment(handoff)
            decision={k:handoff.get(k) for k in ("subject_sha256","verdict")}
            require(decision["verdict"] in ("approved","changes_requested") and decision["subject_sha256"] == spec["parents"]["plan"]["sha256"], "review verdict or subject mismatch")
        canonical_done={k:done[k] for k in fields}
        for field in ("model","provider","resolvedModel"):
            if done.get(field):
                canonical_done[field]=done[field]
        if done.get("remote_environment"):
            canonical_done.update(remote_environment=done["remote_environment"],remote_run=done["remote_run"],model=done["model"])
        if done.get("follow_up_of"):
            canonical_done["follow_up_of"]=done["follow_up_of"]
        record={"run":spec["run"],"stage":spec["stage"],"kind":spec["kind"],"goal_sha256":spec["goal_sha256"],"parents":spec["parents"],"done":canonical_done,"decision":decision,"files":files}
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
        if spec.get("workflow_version") == "1.9":
            record["workflow_sha256"] = spec["workflow_sha256"]
            previous = spec["parents"].get("previous_review")
            if spec["kind"] in ("plan", "review"):
                states = {}
                if previous:
                    source = safe_file(store/"stages"/previous["stage"], "receipt.json").read_bytes()
                    require(digest(source) == previous["sha256"], "previous review changed")
                    states = json.loads(source)["blocker_states"]
                if spec["kind"] == "review":
                    record["blocker_states"] = review_verdict.blocker_states(handoff, states)
                elif previous:
                    if review_verdict.open_ids(states):
                        review_verdict.author_responses(handoff, states)
                    else:
                        require(handoff.get("responses", []) == [], "no open blockers to respond to")
        if required_evidence is not None:
            evidence.verify(new/"files",entries,files,spec,handoff,done)
            record["workflow_version"]=spec["workflow_version"]
            record["evidence_required"]=sorted(required_evidence)
            record["evidence"]=entries
            if "role_sha256" in spec:
                record["role_sha256"]=hash_format(spec["role_sha256"])
            for field in ("technical_repair", "measurement_source"):
                if field in spec:
                    record[field]=spec[field]
        if spec["kind"] not in ("research","metrics","plan","review","baseline","replication"):
            import development
            record.update(development.validate(spec,new/"files",done,store))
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
            result=init(args.store,args.run,args.goal)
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
