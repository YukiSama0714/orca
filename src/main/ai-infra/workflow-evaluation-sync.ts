import { lstat } from 'node:fs/promises'
import { join } from 'node:path'
import type { AiInfraDecision, AiInfraRun } from '../../shared/ai-infra/workflow'
import { latestOfflineAssessmentSummary, readContainedRunFile } from './evaluation-assessment-store'
import { getEvaluationWorkerClient } from './evaluation-worker-client'
import { resolveContainedProfileDirectory } from './profile-file-store'
import type { WorkflowAdmission } from './workflow-admission-record'
import { runSegments } from './workflow-engine'

async function resolveExistingWorkspaceRoot(
  admission: WorkflowAdmission,
  inputRepository?: string
): Promise<string | undefined> {
  const candidate =
    inputRepository ??
    (admission.kind === 'fork'
      ? admission.record.workspace
      : admission.kind === 'creation' && typeof admission.record.workspace === 'string'
        ? admission.record.workspace
        : undefined)
  if (!candidate) {
    return undefined
  }
  const stats = await lstat(candidate).catch(() => null)
  return stats?.isDirectory() && !stats.isSymbolicLink() ? candidate : undefined
}

export async function freezeWorkflowDecisionProtocol(
  id: string,
  admission: WorkflowAdmission,
  input: AiInfraDecision,
  run: AiInfraRun
): Promise<void> {
  if (
    !input.structuredGate ||
    !((input.gate === 'G1' && input.decision === 'approve') || input.decision === 'amend_criteria')
  ) {
    return
  }
  const directory = await resolveContainedProfileDirectory(runSegments(id))
  const workspaceRoot = await resolveExistingWorkspaceRoot(admission, input.repository)
  await getEvaluationWorkerClient().freeze({
    runDir: directory.path,
    runId: run.id,
    structuredGate: input.structuredGate,
    workspaceRoot,
    hostKind: run.location === 'local' ? 'local' : 'remote_ssh'
  })
}

export async function syncWorkflowOfflineAssessment(
  id: string,
  run: AiInfraRun
): Promise<AiInfraRun> {
  const directory = await resolveContainedProfileDirectory(runSegments(id)).catch(() => null)
  if (!directory) {
    return run
  }
  // Fast exit for legacy prose-only runs without spawning the evaluation worker thread.
  const preparedBytes = await readContainedRunFile(
    directory.path,
    join(directory.path, 'evaluation', 'prepared.json')
  ).catch(() => null)
  if (!preparedBytes) {
    return run
  }
  const summary = await getEvaluationWorkerClient().sync(directory.path, run)
  return summary ? { ...run, offlineAssessment: summary } : run
}

export async function attachPersistedOfflineAssessment(
  id: string,
  run: AiInfraRun
): Promise<AiInfraRun> {
  if (run.offlineAssessment) {
    return run
  }
  const directory = await resolveContainedProfileDirectory(runSegments(id)).catch(() => null)
  const latest = directory
    ? await latestOfflineAssessmentSummary(directory.path).catch(() => undefined)
    : undefined
  return latest ? { ...run, offlineAssessment: latest } : run
}
