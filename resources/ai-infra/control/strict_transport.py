"""Route the two sealed draft slots to the attested environments for their pair."""

import json

from materials import digest
from native_driver import NativeDriver, load, save


class DraftRouter:
    def __init__(self, pilot):
        self.pilot = pilot
        self.local = NativeDriver(pilot.control)

    def marker(self, stage):
        return self.pilot.control / "strict-routing" / (stage + ".json")

    def context(self, stage):
        entry = load(self.marker(stage))
        folder = self.pilot.control / "strict" / entry["pair"]
        config = (folder / "config.json").read_bytes()
        proof = (folder / "attestation.json").read_bytes()
        if digest(config) != entry["configSha"] or digest(proof) != entry["proofSha"]:
            raise ValueError(
                "Strict author placement no longer matches its attestation"
            )
        return {**entry, "isolationProof": json.loads(proof)}, json.loads(config)

    def dispatch(self, stage, route, prompt, dependencies, follow=None):
        if not self.marker(stage).is_file():
            # Remote author IDs belong to foreign Orca stores. Pilot already verified their sealed parent receipts.
            return self.local.dispatch(
                stage,
                route,
                prompt,
                [s for s in dependencies if not self.marker(s).is_file()],
                follow,
            )
        import strict_pair

        row, config = self.context(stage)
        first = self.local.file(stage, "start")
        if first.is_file():
            return load(first)
        result = strict_pair.dispatch(
            self.pilot.root,
            config,
            row,
            self.pilot.spec_file(stage),
            prompt,
            self.pilot.work / "jobs" / stage,
        )
        if not result.get("dispatchId") or not result.get("taskId"):
            raise ValueError("Strict author has no recoverable dispatch identity")
        save(first, result)
        return result

    def status(self, stage):
        if not self.marker(stage).is_file():
            return self.local.status(stage)
        path = self.local.file(stage, "done")
        if path.is_file():
            return load(path)
        import strict_pair

        row, config = self.context(stage)
        result = strict_pair.collect(
            self.pilot.root, config, row, self.pilot.work / "jobs" / stage
        )
        if result.get("state"):
            return result
        began = load(self.local.file(stage, "start"))
        if (result.get("task"), result.get("dispatch")) != (
            began["taskId"],
            began["dispatchId"],
        ):
            raise ValueError(
                "Strict completion does not identify its original remote dispatch"
            )
        if (
            not result.get("remote_run")
            or not result.get("remote_environment")
            or result.get("model") != row["model"]
            or not result.get("session")
            or not result.get("mail_id")
        ):
            raise ValueError(
                "Strict author has no verified environment, model or session receipt"
            )
        save(path, result)
        return result
