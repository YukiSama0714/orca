import type { AiInfraRun } from '../../shared/ai-infra/workflow'
import type {
  AiInfraOfflineAssessmentSummary,
  AiInfraStructuredGate
} from '../../shared/ai-infra/workflow-structured-gate'

export type EvaluationWorkerRequest =
  | {
      readonly id: number
      readonly kind: 'freeze'
      readonly runDir: string
      readonly runId: string
      readonly structuredGate: AiInfraStructuredGate
      readonly workspaceRoot?: string
      readonly hostKind?: 'local' | 'remote_ssh'
    }
  | {
      readonly id: number
      readonly kind: 'sync'
      readonly runDir: string
      readonly run: AiInfraRun
    }

export type EvaluationWorkerResponse =
  | {
      readonly id: number
      readonly ok: true
      readonly summary?: AiInfraOfflineAssessmentSummary
    }
  | {
      readonly id: number
      readonly ok: false
      readonly error: string
      readonly code?: string
    }
