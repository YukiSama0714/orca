"""Stage roles, dependencies, capabilities and model routing for the coordinator."""
import json
import os
from pathlib import Path, PurePosixPath

ROLES = {
    "research": ("gemini", "research", {}, []),
    "metrics": ("sol", "metrics", {"research": "research"}, []),
    "plan": ("opus", "baseline-plan", {"research": "research", "metrics": "metrics"}, ["bench.py"]),
    "review": ("astra", "baseline-plan-review", {"plan": "plan"}, ["smoke-log.json"]),
    "baseline": ("sol", "baseline-execution", {"plan": "plan", "approval": "review"}, ["results.json"]),
    "replication": ("sol", "verification", {"plan": "plan", "approval": "review", "baseline": "baseline"}, ["results.json"]),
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

BASELINE_KINDS = ("research", "metrics", "plan", "review", "baseline", "replication")
FORK_CAPABILITY = "baseline_fork"
SWARM_DESIGN_CAPABILITY = "antigravity_swarm_design"
SWARM_DESIGN_GUIDE = "antigravity-swarm-design-guide.md"
SWARM_DESIGN_STAGES = ("plan", "design", "opus_draft")
IMPORTABLE_BASELINE_KINDS = frozenset((
    *BASELINE_KINDS, "baseline_analysis", "research_codebase", "research_external",
    "gemini_draft", "opus_draft", "design_arbiter", "deadlock_triage", "supplement",
))
POST_G2_KINDS = frozenset((
    "gemini_draft", "opus_draft", "design_arbiter", "design", "design_review", "implementation",
    "code_review", "candidate_verification", "assessment", "deadlock_triage", "meta_review",
))
ALLOWED_DIRECT_IMPORTED_PARENTS = {
    "design": frozenset(("baseline", "replication", "metrics", "baseline_analysis")),
    "design_arbiter": frozenset(("baseline", "replication", "metrics", "baseline_analysis")),
    "candidate_verification": frozenset(("baseline", "plan", "approval")),
    "meta_review": frozenset(("research", "research_codebase", "research_external", "metrics", "baseline_analysis")),
}
META_REVIEW_PARENTS = (
    "research", "research_codebase", "research_external", "metrics", "baseline_analysis",
    "deadlock_triage", "assessment", "candidate_verification", "supplement",
)
REVIEWED = {"design_review": "design", "code_review": "candidate"}
BUSINESS_REVIEWS = {"review": "plan", **REVIEWED}

FOLLOW_PREDECESSORS = {
    "facts": "previous_facts", "baseline_analysis": "previous_analysis",
    "plan": "previous_plan", "review": "previous_review",
    "design": "previous_design", "design_review": "previous_design_review",
    "implementation": "previous_candidate", "code_review": "previous_code_review",
    "candidate_verification": "previous_verification",
}

SCOUT_PARENTS = {"codebase": "research_codebase", "external": "research_external"}
DESIGN_CONTEXT_PARENTS = {"arbiter": "design_arbiter", "baseline_analysis": "baseline_analysis"}
OPTIONAL_PARENT_KINDS = {
    "research": SCOUT_PARENTS,
    "meta_review": {role: role for role in META_REVIEW_PARENTS},
    "plan": DESIGN_CONTEXT_PARENTS,
    "design": DESIGN_CONTEXT_PARENTS,
}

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


LEGACY_CAPABILITIES = {
    'amend_criteria': ('research-codebase',),
    'baseline_analysis': ('baseline-analysis',),
    'deadlock_triage': ('deadlock-triage',),
    'design_arbiter': ('design-arbiter',),
    'design_smoke': ('baseline-analysis',),
    'meta_review': ('meta-review',),
    'parallel_research': ('research-codebase', 'research-external'),
}
CAPABILITIES = sorted((*LEGACY_CAPABILITIES, 'baseline_analysis_followup', 'direct_g3_on_clean_pass',
                       'direct_scout_metrics', 'optional_text_evidence', 'single_workflow_copy',
                       'reference_guides', 'review_proof_basis', 'experiment_ledger', 'arbiter_pick_graft',
                       'inference_engine_guardrails'))

ENGINE_GUIDE = 'inference-engine-guide.md'
ENGINE_GUIDE_STAGES = ('design', 'design_review', 'implementation', 'code_review', 'candidate_verification')
ALL_REFERENCES = ('benchmark-checklist.md', 'review-evidence-guide.md', 'arbiter-graft-guide.md', ENGINE_GUIDE)
PROFILE_FILES = ('remote-profile.json', 'remote-profile-execution.json')
STAGE_REFERENCES = {
    'metrics': ('benchmark-checklist.md',),
    'plan': ('benchmark-checklist.md',),
    'review': ('benchmark-checklist.md', 'review-evidence-guide.md'),
    'baseline_analysis': ('benchmark-checklist.md',),
    'design': ('benchmark-checklist.md',),
    'design_review': ('benchmark-checklist.md', 'review-evidence-guide.md'),
    'code_review': ('review-evidence-guide.md',),
    'candidate_verification': ('benchmark-checklist.md',),
    'deadlock_triage': ('review-evidence-guide.md',),
    'design_arbiter': ('arbiter-graft-guide.md',),
}


def profile_claim_names(out_dir, manifest_paths=()):
    names = {name for name in manifest_paths if isinstance(name, str)
             and PurePosixPath(name).parts == (name,)}
    if not out_dir.is_symlink():
        try:
            with os.scandir(out_dir) as entries:
                names.update(entry.name for entry in entries)
        except OSError:
            pass
    return {name for name in names if name.casefold() in PROFILE_FILES}


def has_capability(lock_data, name):
    if 'capabilities' in lock_data:
        return name in lock_data['capabilities']
    roles = LEGACY_CAPABILITIES.get(name)
    return roles is not None and set(roles) <= lock_data['roles'].keys()


def research_dependencies(parents):
    if "research" in parents:
        require(not SCOUT_PARENTS.keys() & parents.keys(), "research and scout inputs cannot be mixed")
        return {"research": "research"}
    require(SCOUT_PARENTS.keys() <= parents.keys(), "requires both research scouts")
    return dict(SCOUT_PARENTS)


def required_stage_parents(kind, parents, target_phase=None):
    if kind == "design_arbiter" and target_phase == "design":
        required = dict(ROLES["design"][2])
        if "baseline_analysis" in parents:
            required["baseline_analysis"] = "baseline_analysis"
        return required
    if kind in ("metrics", "plan") or (kind == "design_arbiter" and target_phase == "plan"):
        required = research_dependencies(parents)
        if kind != "metrics":
            required["metrics"] = "metrics"
        return required
    return dict(ROLES[kind][2])


def stage_parent_bounds(kind, parents, lock_data, *, follow=None, repair=None, blind_proposals=None):
    target_phase = (blind_proposals or {}).get("target_phase")
    if kind == "design_arbiter":
        require(target_phase in ("plan", "design"), "missing blind proposals")
    required = required_stage_parents(kind, parents, target_phase)
    optional = OPTIONAL_PARENT_KINDS.get(kind, {})
    if kind in ("research", "meta_review", "metrics", "design_arbiter", "baseline_analysis"):
        allowed = set(required) | optional.keys()
        if kind == "baseline_analysis" and has_capability(lock_data, "baseline_analysis_followup"):
            allowed.add(FOLLOW_PREDECESSORS[kind])
        return required, allowed
    if kind == "deadlock_triage":
        return required, {"subject", "previous_subject", "review", "previous_review", "verification"}
    revision_roles = ("design", "design_review", "implementation", "code_review", "candidate_verification")
    allowed = {
        *ROLES[kind][2], *optional, "gemini_draft", "opus_draft", "assessment",
        *(FOLLOW_PREDECESSORS[role] for role in revision_roles),
    }
    if kind in ("facts", "plan", "review"):
        allowed.add(FOLLOW_PREDECESSORS[kind])
    if kind == "plan":
        allowed.update((*SCOUT_PARENTS, FOLLOW_PREDECESSORS["review"]))
        if follow or repair:
            allowed.update(("baseline", "replication", "supplement"))
    if kind in ("plan", "design", "implementation") and (follow or repair):
        allowed.add("triage")
    return required, allowed


def stage_parent_kinds(spec, parents):
    kind = spec["kind"]
    optional = OPTIONAL_PARENT_KINDS.get(kind, {})
    if kind == "meta_review":
        require(parents.keys() <= optional.keys(), "unapproved meta-review dependency")
    required = required_stage_parents(kind, parents, spec.get("blind_proposals", {}).get("target_phase"))
    return {
        **spec.get("requires", {}),
        **required,
        **{alias: optional[alias] for alias in optional if alias in parents},
    }


_MODEL_ROUTES = json.loads((Path(__file__).resolve().parent.parent / "model-routes.json").read_bytes())
MODELS = {route: (value["provider"], value["model"]) for route, value in _MODEL_ROUTES.items()}
OPUS_PROVIDERS = tuple(_MODEL_ROUTES["opus"]["providerRoutes"])


def opus_provider_config(meta):
    key = meta.get("opusProvider", _MODEL_ROUTES["opus"]["provider"])
    config = _MODEL_ROUTES["opus"]["providerRoutes"].get(key)
    if config is None:
        raise ValueError("Unrecognized Opus provider")
    return key, config


def design_swarm_enabled(meta):
    return bool(opus_provider_config(meta)[1].get("swarm"))


def model_effort(meta, route):
    if route == "opus":
        return opus_provider_config(meta)[1].get("effort")
    return _MODEL_ROUTES[route].get("effort")


def model_route(meta, route):
    provider, legacy_model = MODELS[route]
    if route != "opus":
        return provider, legacy_model
    key, config = opus_provider_config(meta)
    allowed = (config["model"], legacy_model) if key == "claude" else (config["model"],)
    default_model = legacy_model if key == "claude" else config["model"]
    selected = meta.get("opusModel", default_model)
    if selected not in allowed:
        raise ValueError("Unsupported Opus model selection")
    return config["provider"], selected
