"""Bind a worker's authored handoff to the mounted task and its native identity."""
import argparse,json
from pathlib import Path
p=argparse.ArgumentParser()
for key in ('task','dispatch'):p.add_argument('--'+key,required=True)
p.add_argument('--data',type=Path)
a=p.parse_args();root=Path(__file__).resolve().parent
s=json.loads((root/'assignment.json').read_bytes())
h=json.loads(a.data.read_bytes()) if a.data else {}
h.update({k:s[k] for k in ('run','stage','kind','goal_sha256','parents')},task=a.task,dispatch=a.dispatch)
(root/'out/handoff.json').write_text(json.dumps(h,ensure_ascii=False,indent=2)+'\n')
