"""Current baseline plan for a single coordinating dispatcher. Each predecessor has one immutable successor slot."""
import argparse
import json
from pathlib import Path
import sys
import tempfile

from admission import anchor_for, checked_parents, encode, hash_format, identity, publish, read, require, safe_file

ROLES = {"review", "baseline", "replication"}


def normalize(ref):
    return {"stage":identity(ref["stage"]), "sha256":hash_format(ref["sha256"])}


def load_anchor(store):
    record=read(store/"anchor"/"anchor.json")
    return anchor_for(store,record)


def confirm_plan(store, anchor, ref, **readers):
    record=checked_parents(store,{**anchor,"stage":":head-audit:", "parents":{"plan":ref}}, anchor=anchor, **readers)["plan"]
    require(record["kind"]=="plan","head must reference a frozen plan")
    return record


def slot_path(store, previous):
    return store/"plan-head"/("origin" if previous is None else previous["sha256"])


def chain(store,anchor, *, memo=None, file_digest=None, read_edge=None):
    read_edge = read_edge or Path.read_bytes
    refs=[]
    seen=set()
    previous=None
    while True:
        slot=slot_path(store,previous)
        if not slot.exists() and not slot.is_symlink():
            return refs
        edge=json.loads(read_edge(safe_file(store, (slot / "edge.json").relative_to(store).as_posix())))
        require(edge["run"]==anchor["run"] and edge["goal_sha256"]==anchor["goal_sha256"] and edge["previous"]==previous, "plan pointer does not match its predecessor, run or goal")
        ref=normalize(edge["next"])
        require(ref==edge["next"] and ref["sha256"] not in seen, "invalid or cyclic plan pointer")
        plan=confirm_plan(store,anchor,ref,memo=memo,file_digest=file_digest,read_file=read_edge)
        if previous:
            require(previous in plan["parents"].values(), "plan revision is missing its previous plan")
        refs.append(ref)
        seen.add(ref["sha256"])
        previous=ref


def advance(store, ref, previous=None):
    store=Path(store)
    marker = store / "anchor/baseline-fork.json"
    require(not (marker.exists() or marker.is_symlink()), "a fork cannot advance the frozen baseline plan")
    ref=normalize(ref)
    previous=normalize(previous) if previous is not None else None
    anchor=load_anchor(store)
    plan=confirm_plan(store,anchor,ref)
    if previous:
        require(previous in plan["parents"].values(),"candidate is not a direct revision of the supplied previous plan")
    refs=chain(store,anchor)
    edges=list(zip([None]+refs,refs))
    if (previous,ref) in edges:
        return {"status":"already_applied","current":refs[-1]}
    require(previous==(refs[-1] if refs else None),"revision starts from an outdated head")
    require(ref not in refs,"cannot rewind the current plan")
    target=slot_path(store,previous)
    target.parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent,prefix=".next-") as name:
        edgefolder=Path(name)/"edge"
        edgefolder.mkdir()
        edge=encode({**anchor,"previous":previous,"next":ref})
        (edgefolder/"edge.json").write_bytes(edge)
        if publish(edgefolder,target):
            status="advanced"
        else:
            require(safe_file(target,"edge.json").read_bytes()==edge,"a competing revision already advanced this head")
            status="already_applied"
    return {"status":status,"current":chain(store,anchor)[-1]}


def check(store,spec):
    if spec["kind"] not in ROLES:
        return {"status":"not_applicable"}
    store=Path(store)
    anchor=anchor_for(store,spec)
    refs=chain(store,anchor)
    require(refs and spec["parents"].get("plan")==refs[-1],"dispatch is not bound to the current plan")
    return {"status":"admitted","current":refs[-1]}


def main():
    cli=argparse.ArgumentParser(description=__doc__)
    cmds=cli.add_subparsers(dest="mode",required=True)
    advance_cmd=cmds.add_parser("advance")
    advance_cmd.add_argument("--ref",required=True,help="JSON stage and sha256")
    advance_cmd.add_argument("--previous",help="JSON stage and sha256")
    check_cmd=cmds.add_parser("check")
    check_cmd.add_argument("--spec",type=Path,required=True)
    for c in (advance_cmd,check_cmd):
        c.add_argument("--store",type=Path,required=True)
    a=cli.parse_args()
    try:
        if a.mode=="advance":
            out=advance(a.store,json.loads(a.ref),json.loads(a.previous) if a.previous else None)
        else:
            out=check(a.store,read(a.spec))
    except (ValueError,KeyError,TypeError,OSError) as e:
        print(json.dumps({"status":"rejected","reason":str(e)},ensure_ascii=False),file=sys.stderr)
        return 2
    print(json.dumps(out,ensure_ascii=False))
    return 0


if __name__=="__main__":
    raise SystemExit(main())
