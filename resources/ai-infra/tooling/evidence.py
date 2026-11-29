"""Create or verify the evidence index for one role's delivery."""
import argparse
from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
import re
from urllib.parse import unquote, urlsplit, quote

MANIFEST = "evidence.json"
REQUIRED = {
    "research": (), "metrics": (), "plan": ("author-smoke", "command-check"),
    "review": ("reviewer-smoke",), "baseline": ("raw-results", "run-checksums"),
    "replication": ("raw-results", "run-checksums"),
    "facts": (), "research_codebase": (), "research_external": (), "meta_review": (),
    "gemini_draft": (), "opus_draft": (), "design_arbiter": (), "baseline_analysis": (),
    "design": (), "design_review": (), "code_review": (), "assessment": (),
    "supplement": (), "deadlock_triage": (),
    "implementation": ("candidate-patch",),
    "candidate_verification": ("verification-log",),
}
ID = re.compile(r"[a-z][a-z0-9-]{0,63}\Z")
SHA = re.compile(r"[0-9a-f]{64}\Z")
TARGET = r'(?:<([^<>\n]+)>|([^\s<>\)]+))'
TITLE = r'(?:[ \t]+(?:"([^"\n]*)"|\x27([^\x27\n]*)\x27))?'
INLINE = re.compile(r'\]\(\s*'+TARGET+TITLE+r'\s*\)')
DEFINITION = re.compile(r'^ {0,3}\[[^\]]+\]:[ \t]*'+TARGET+TITLE+r'\s*$',re.M)

def need(ok, message):
    if not ok:
        raise ValueError(message)

def required_ids(kind):
    need(kind in REQUIRED, f"unknown pilot role {kind}")
    return list(REQUIRED[kind])

def contract(spec):
    version = spec.get("workflow_version")
    need(version == "1.9", f"unsupported workflow version {version!r}")
    ids = spec.get("evidence_required")
    need(isinstance(ids, list) and all(isinstance(i, str) and ID.fullmatch(i) for i in ids),
         "missing or invalid coordinator evidence_required")
    need(len(set(ids)) == len(ids), "duplicate coordinator evidence IDs")
    need(set(required_ids(spec["kind"])) <= set(ids), "required role evidence omitted from assignment")
    if spec.get("design_smoke"):
        if spec["kind"] == "design":
            need("author-smoke" in ids, "design smoke evidence omitted from assignment")
        elif spec["kind"] == "design_review":
            need("reviewer-smoke" in ids and "smoke-log.json" in spec["files"],
                 "design review smoke evidence omitted from assignment")
    need(not ids or MANIFEST in spec["files"], "assignment must include evidence.json")
    return set(ids)

def path_name(name):
    need(isinstance(name, str) and bool(name), "empty evidence path")
    path = PurePosixPath(name)
    need(str(path) == name and not path.is_absolute() and ".." not in path.parts
         and path.parts and not re.search(r'[\\:\x00-\x1f\x7f]', name),
         f"invalid relative evidence path: {name!r}")
    return name

def source_file(root, name):
    path = root
    need(not path.is_symlink(), "symlink output directory")
    for component in PurePosixPath(path_name(name)).parts:
        path = path / component
        need(not path.is_symlink(), "symlink evidence: "+name)
    need(path.is_file(), "missing evidence file: "+name)
    return path

def items_from_bytes(data, required):
    obj = json.loads(data)
    need(isinstance(obj, dict) and set(obj) == {"version","items"}
         and type(obj["version"]) is int and obj["version"] == 1
         and isinstance(obj["items"],list), "invalid evidence index")
    items = {}
    for item in obj["items"]:
        need(isinstance(item,dict) and set(item) == {"id","path","sha256"}, "malformed evidence item")
        ident, name, sha = item["id"], path_name(item["path"]), item["sha256"]
        need(isinstance(ident,str) and ID.fullmatch(ident) and ident not in items, "invalid or duplicate evidence ID")
        need(name not in (MANIFEST, "handoff.json", "report.md"), f"evidence cannot cite a control artifact: {name}")
        need(isinstance(sha,str) and SHA.fullmatch(sha), "invalid evidence SHA-256 for "+ident)
        items[ident] = item
    missing = sorted(required - items.keys())
    need(not missing, "missing required evidence IDs: "+", ".join(missing))
    return items

def report_links(text):
    """Handle one-line inline links and reference definitions; ignore code examples."""
    rows = []
    fence = ""
    for line in text.splitlines():
        token = re.match(r'^ {0,3}(`{3,}|~{3,})',line)
        if token:
            mark=token[1]
            if not fence:
                fence=mark
                continue
            if mark[0]==fence[0] and len(mark)>=len(fence) and not line[token.end():].strip():
                fence=""
                continue
        if not fence and not line.startswith(("    ", "\t")):
            rows.append(re.sub(r'(`+)(?!`).*?\1(?!`)', '', line))
    plain = re.sub(r'<!--.*?(?:-->|$)', '', '\n'.join(rows), flags=re.S)
    for link in re.finditer(r'(?<!\\)(!?)\[([^\[\]\n]*)\]\(',plain):
        match = INLINE.match(plain,link.end()-2)
        need(match is not None, "use a single-line Markdown attachment link; angle-bracket complex paths")
        yield match, bool(link[2].strip()) and not link[1]
    for line in plain.splitlines():
        if re.match(r'^ {0,3}\[[^\]]+\]:',line):
            match = DEFINITION.fullmatch(line)
            need(match is not None,"unsupported reference-link definition; use a single-line Markdown link")
            yield match, False

def check_citations(report, items, files):
    cited = set()
    for match, visible_inline in report_links(report):
        address = match[1] or match[2]
        title = match[3] or match[4] or ""
        ident = title.removeprefix("evidence:") if title.startswith("evidence:") else None
        if address.startswith("#"):
            need(ident is None, "formal evidence must point to a frozen artifact")
            continue
        url = urlsplit(address)
        if url.scheme in ("http","https","mailto") and ident is None:
            continue
        need(not url.scheme and not url.netloc and not url.query, f"unsupported local evidence target: {address}")
        name=path_name(unquote(url.path).removeprefix("./"))
        need(name in files, "report links to an undelivered file: "+name)
        if ident is not None:
            need(visible_inline, "formal evidence needs a visible, labeled inline Markdown link")
            need(ident in items and items[ident]["path"] == name, "unregistered or mismatched evidence citation: "+ident)
            cited.add(ident)
    need(set(items) == cited, "missing report citations: "+", ".join(sorted(items.keys()-cited)))

def check_run_checksums(root, items, files):
    manifest=PurePosixPath(items["run-checksums"]["path"])
    raw=items["raw-results"]["path"]
    need(str(manifest)!=raw, "raw results and checksum list must be distinct files")
    checked=set()
    for line in (root/manifest).read_text().splitlines():
        entry=re.fullmatch(r'([0-9a-f]{64}) [ *](.+)',line)
        need(entry is not None,"invalid SHA256SUMS entry")
        name=(manifest.parent / path_name(entry[2])).as_posix()
        need(name != str(manifest) and name not in checked and files.get(name)==entry[1],
             "checksum file names duplicate, missing, or different bytes: "+name)
        checked.add(name)
    need(raw in checked, "checksum list does not cover raw results: "+raw)

def _smoke_command_pairs(log) -> tuple[tuple[str, int], ...]:
    commands = log.get("commands", [])
    need(isinstance(commands,list), "invalid reviewer smoke list")
    compact=log.get("status") in ("passed","failed")
    if compact:
        commands=[log]
    pairs = []
    for cmd in commands:
        if not isinstance(cmd,dict):
            continue
        command, rc = cmd.get("command"), cmd.get("rc")
        if not isinstance(command, str) or not command.strip() or type(rc) is not int:
            continue
        if not re.search(r'--mode(?:=|\s+)smoke(?:\s|$)', command):
            continue
        if not compact or (log["status"] == "passed") == (rc == 0):
            pairs.append((command, rc))
    return tuple(pairs)

def observed_smoke_commands(root, item) -> tuple[tuple[str, int], ...]:
    log = json.loads((root / item["path"]).read_bytes())
    need(isinstance(log, dict), "reviewer smoke must be a JSON record")
    return () if log.get("status") == "not_run" else _smoke_command_pairs(log)

def check_smoke(root, item, verdict):
    log=json.loads((root/item["path"]).read_bytes())
    need(isinstance(log,dict), "reviewer smoke must be a JSON record")
    expected=(verdict=="approved")
    if any(rc == 0 or not expected for _, rc in _smoke_command_pairs(log)):
        return
    if not expected and log.get("status")=="not_run" and isinstance(log.get("reason"),str) and log["reason"].strip():
        return
    raise ValueError("approved review lacks a successful smoke command and rc=0" if expected else
                     "changes_requested needs an observed smoke result or a not_run reason")

def check_measurement(root, items, spec, done):
    source=done
    prior=spec.get("technical_repair")
    if prior is not None or "measurement_source" in spec:
        source=spec.get("measurement_source")
        need(isinstance(prior,dict) and isinstance(source,dict), "measurement source is valid only for a verified attachment repair")
        need(source.get("run")==done["run"] and source.get("session")==prior.get("session")==done["session"]
             and done.get("follow_up_of")==prior.get("dispatch") and bool(done.get("follow_up_of"))
             and all(prior.get(k) and done[k]!=prior[k] for k in ("task","dispatch","stage")),
             "technical attachment repair does not match original author and dispatch")
        need(prior.get("files",{}).get("results.json")==items["raw-results"]["sha256"],
             "technical attachment repair changed the captured raw bytes")
    raw=json.loads((root/items["raw-results"]["path"]).read_bytes())
    need(isinstance(raw,dict) and raw.get("status")=="complete" and raw.get("mode")=="full",
         "measurement requires a completed full run")
    check_unprofiled(spec, raw)
    expected={k:source[k] for k in ("run","task","dispatch")}
    need(raw.get("identity")==expected, "raw results identify a different measurement task")


def check_unprofiled(spec, raw):
    if spec.get("inference_engine_guardrails") is True:
        need(isinstance(raw, dict) and raw.get("profiled") is not True, "formal measurement was profiled")


def verify(root, items, files, spec, handoff, done):
    for ident, item in items.items():
        name=item["path"]
        need(files.get(name)==item["sha256"], f"wrong frozen bytes for evidence {ident}: {name}")
        need((root/name).stat().st_size>0, f"empty evidence file: {name}")
    check_citations((root/'report.md').read_text(),items,files)
    if "report_sha256" in handoff:
        need(handoff["report_sha256"]==files["report.md"], "handoff report digest differs from frozen report")
    if spec['kind'] in ('baseline','replication'):
        if "results.json" in spec["files"]:
            need(items["raw-results"]["sha256"]==files["results.json"], "raw-results differs from the assigned results.json")
        check_run_checksums(root,items,files)
        check_measurement(root,items,spec,done)
    if spec["kind"] == "candidate_verification" and spec.get("inference_engine_guardrails") is True and "results.json" in files:
        check_unprofiled(spec, json.loads((root/"results.json").read_bytes()))
    if spec['kind'] in ('review','design_review') and 'reviewer-smoke' in items:
        if "smoke-log.json" in spec["files"]:
            need(items["reviewer-smoke"]["sha256"]==files["smoke-log.json"], "reviewer-smoke differs from the assigned smoke-log.json")
        check_smoke(root,items['reviewer-smoke'],handoff['verdict'])

def create(work, pairs):
    items=[]
    for pair in pairs:
        ident,sep,name=pair.partition('=')
        need(bool(sep), "use --item ID=PATH")
        path=source_file(work,name)
        items.append(dict(id=ident,path=name,sha256=sha256(path.read_bytes()).hexdigest()))
    data=(json.dumps({'version':1,'items':items},ensure_ascii=False,indent=2)+'\n').encode()
    items_from_bytes(data,set())
    target=work/MANIFEST
    need(not target.is_symlink(), "symlink evidence manifest")
    target.write_bytes(data)
    for item in items:
        print(f'[{item["id"]}]({quote(item["path"],safe="/")} "evidence:{item["id"]}")')

if __name__ == "__main__":
    cli=argparse.ArgumentParser(description=__doc__)
    op=cli.add_subparsers(dest="command",required=True).add_parser("create")
    op.add_argument("--work",type=Path,required=True)
    op.add_argument("--item",action="append",default=[])
    a=cli.parse_args()
    try:
        create(a.work,a.item)
    except (ValueError,OSError,TypeError) as err:
        cli.exit(2,str(err)+'\n')
