import { join } from 'node:path'
import { parentPort } from 'node:worker_threads'
import { PublicError } from '../../shared/ai-infra/public-error'
import type { AiInfraRun } from '../../shared/ai-infra/workflow'
import type { AiInfraOfflineAssessmentSummary } from '../../shared/ai-infra/workflow-structured-gate'
import { installWorkerSendLedger } from '../worker-threads/worker-send-ledger'
import { sha256Hex } from './artifact-read-store'
import { readContainedRunFile } from './evaluation-assessment-store'
import type {
  AgentHandoffCriterionResult,
  AgentHandoffNarrative
} from './evaluation-narrative-audit'
import {
  evaluateStageOffline,
  freezeStructuredGateProtocol,
  latestOfflineAssessmentSummary,
  readFrozenProtocol,
  readOfflineAssessment,
  summarizePersistedAssessment,
  type EvaluationStageRole
} from './evaluation-orchestrator'
import type {
  EvaluationWorkerRequest,
  EvaluationWorkerResponse
} from './evaluation-worker-protocol'

installWorkerSendLedger('orca-ai-infra-evaluation')

function isEvaluationStageRole(role: string): role is EvaluationStageRole {
  return role === 'baseline' || role === 'replication' || role === 'candidate_verification'
}

function isPlainRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function toCriterionResult(record: Record<string, unknown>): AgentHandoffCriterionResult {
  return {
    id: typeof record.id === 'string' ? record.id : undefined,
    criterion_id: typeof record.criterion_id === 'string' ? record.criterion_id : undefined,
    status: typeof record.status === 'string' ? record.status : undefined,
    evidence_id: typeof record.evidence_id === 'string' ? record.evidence_id : undefined,
    observation: typeof record.observation === 'string' ? record.observation : undefined
  }
}

function parseHandoffNarrative(bytes: Uint8Array | null): AgentHandoffNarrative | null {
  if (!bytes) {
    return null
  }
  try {
    const parsed: unknown = JSON.parse(Buffer.from(bytes).toString('utf8'))
    if (!isPlainRecord(parsed)) {
      return null
    }
    let criterionResults: AgentHandoffNarrative['criterion_results']
    if (Array.isArray(parsed.criterion_results)) {
      criterionResults = parsed.criterion_results.filter(isPlainRecord).map(toCriterionResult)
    } else if (isPlainRecord(parsed.criterion_results)) {
      const mapped: Record<string, AgentHandoffCriterionResult> = {}
      for (const [key, value] of Object.entries(parsed.criterion_results)) {
        if (isPlainRecord(value)) {
          mapped[key] = toCriterionResult(value)
        }
      }
      criterionResults = mapped
    }
    return {
      verdict: typeof parsed.verdict === 'string' ? parsed.verdict : undefined,
      status: typeof parsed.status === 'string' ? parsed.status : undefined,
      criterion_results: criterionResults,
      evidence_ids: Array.isArray(parsed.evidence_ids)
        ? parsed.evidence_ids.filter((item): item is string => typeof item === 'string')
        : undefined
    }
  } catch {
    return null
  }
}

function extractEvidenceIds(bytes: Uint8Array | null): ReadonlySet<string> | undefined {
  if (!bytes) {
    return undefined
  }
  try {
    const parsed: unknown = JSON.parse(Buffer.from(bytes).toString('utf8'))
    if (!isPlainRecord(parsed) || !Array.isArray(parsed.items)) {
      return undefined
    }
    const ids = new Set<string>()
    for (const item of parsed.items) {
      if (isPlainRecord(item) && typeof item.id === 'string' && item.id.trim().length > 0) {
        ids.add(item.id.trim())
      }
    }
    return ids
  } catch {
    return undefined
  }
}

async function syncRunOfflineAssessment(
  runDir: string,
  run: AiInfraRun
): Promise<AiInfraOfflineAssessmentSummary | undefined> {
  const frozen = await readFrozenProtocol(runDir)
  if (!frozen) {
    return undefined
  }
  const reversedStages = run.stages.toReversed()
  const targetStage = reversedStages.find(
    (stage) => stage.status === 'sealed' && isEvaluationStageRole(stage.role)
  )
  const stageFilesDir = targetStage
    ? join(runDir, 'control', 'store', 'stages', targetStage.id, 'files')
    : null
  const resultsBytes = stageFilesDir
    ? await readContainedRunFile(runDir, join(stageFilesDir, 'results.json'))
    : null
  if (!targetStage || !isEvaluationStageRole(targetStage.role) || !stageFilesDir || !resultsBytes) {
    return latestOfflineAssessmentSummary(runDir)
  }
  const attemptId = `${targetStage.id}-${sha256Hex(resultsBytes).slice(0, 12)}`
  const existing = await readOfflineAssessment(runDir, targetStage.id, attemptId)
  if (existing) {
    return summarizePersistedAssessment(existing)
  }
  const baselineStage =
    targetStage.role === 'candidate_verification'
      ? reversedStages.find((stage) => stage.status === 'sealed' && stage.role === 'baseline')
      : undefined
  const [handoffBytes, evidenceBytes, baselineBytes] = await Promise.all([
    readContainedRunFile(runDir, join(stageFilesDir, 'handoff.json')),
    readContainedRunFile(runDir, join(stageFilesDir, 'evidence.json')),
    baselineStage
      ? readContainedRunFile(
          runDir,
          join(runDir, 'control', 'store', 'stages', baselineStage.id, 'files', 'results.json')
        )
      : Promise.resolve(null)
  ])
  const evaluated = await evaluateStageOffline({
    runDir,
    runId: run.id,
    stageId: targetStage.id,
    stageRole: targetStage.role,
    attemptId,
    frozenProtocol: frozen,
    results: resultsBytes,
    baselineResults: baselineBytes ?? undefined,
    handoff: parseHandoffNarrative(handoffBytes),
    verifiedEvidenceIds: extractEvidenceIds(evidenceBytes),
    hostKind: run.location === 'local' ? 'local' : 'remote_ssh'
  })
  return evaluated.summary
}

export async function handleEvaluationWorkerRequest(
  request: EvaluationWorkerRequest
): Promise<EvaluationWorkerResponse> {
  try {
    if (request.kind === 'freeze') {
      await freezeStructuredGateProtocol({
        runDir: request.runDir,
        runId: request.runId,
        structuredGate: request.structuredGate,
        workspaceRoot: request.workspaceRoot,
        hostKind: request.hostKind
      })
      return { id: request.id, ok: true }
    }
    const summary = await syncRunOfflineAssessment(request.runDir, request.run)
    return { id: request.id, ok: true, summary }
  } catch (error) {
    return {
      id: request.id,
      ok: false,
      error: error instanceof Error ? error.message : String(error),
      ...(error instanceof PublicError ? { code: error.code } : {})
    }
  }
}

const port = parentPort
if (port) {
  port.on('message', (request: EvaluationWorkerRequest) => {
    void handleEvaluationWorkerRequest(request).then((response) => {
      port.postMessage(response)
    })
  })
}
