import { join, resolve } from 'node:path'
import {
  preparedEvaluationSchema,
  protocolV1Schema,
  type ExpectedCandidate,
  type PreparedEvaluation,
  type PrepareRequest,
  type ProtocolResource,
  type ProtocolV1
} from '../../shared/ai-infra/benchmark-contracts'
import { prepareEvaluation, validatePrepared } from '../../shared/ai-infra/benchmark-preparation'
import { canonicalDecode, canonicalEncode } from '../../shared/ai-infra/canonical-json'
import type { ArtifactRef, PreparedRef } from '../../shared/ai-infra/execution-contract'
import { PublicError } from '../../shared/ai-infra/public-error'
import {
  aiInfraStructuredGate,
  type AiInfraStructuredGate
} from '../../shared/ai-infra/workflow-structured-gate'
import { getCompiledSchema } from '../schema-validation/zod-schema-compilation'
import { createArtifactReadStore, sha256Hex } from './artifact-read-store'
import { readContainedRunFile, writeAtomicVerifiedBytes } from './evaluation-assessment-store'
import { createStoreArtifactRef, RunStoreDatabase } from './run-store-database'
import { publishStoreObject } from './run-store-objects'
import {
  buildProtocolFromStructuredGate,
  EVALUATION_ENTRYPOINT,
  EVALUATION_ENTRYPOINT_REVISION,
  EVALUATION_RUNTIME_ROLE,
  EVALUATION_VALIDATION_SCOPE,
  EVALUATION_WORKER_ROLE
} from './structured-gate-protocol-spec'
import { captureWorkspaceSnapshot, type WorkspaceSnapshot } from './workspace-snapshot'

export { numberToCanonicalDecimal, toContractId } from './structured-gate-protocol-spec'

export const EVALUATION_DIR_NAME = 'evaluation'
export const EVALUATION_STORE_NAMESPACE = 'orca-eval'
export const EVALUATION_PROTOCOL_LOCATION = 'evaluation/protocol.json'
export const EVALUATION_PREPARED_LOCATION = 'evaluation/prepared.json'

export type EvaluationStageRole = 'baseline' | 'replication' | 'candidate_verification'

export type FreezeStructuredGateOptions = {
  readonly runDir: string
  readonly runId: string
  readonly structuredGate: AiInfraStructuredGate
  readonly workspaceRoot?: string
  readonly workspaceKind?: 'auto' | 'git-commit' | 'folder-tree'
  readonly hostKind?: 'local' | 'remote_ssh'
  readonly controlDomain?: string
  readonly expectedCandidate?: ExpectedCandidate | null
  readonly createdAt?: string
}

export type FrozenStructuredGateProtocol = {
  readonly protocol: ProtocolV1
  readonly prepared: PreparedEvaluation
  readonly preparedRef: PreparedRef
  readonly protocolBytes: Uint8Array
  readonly preparedBytes: Uint8Array
  readonly protocolDigest: string
  readonly preparedId: string
  readonly workspaceSnapshot: WorkspaceSnapshot | null
  readonly storeRoot: string
}

export function evaluationStoreRoot(runDir: string): string {
  return join(resolve(runDir), EVALUATION_DIR_NAME, 'run-store')
}

function serializeWorkspaceManifest(snapshot: WorkspaceSnapshot): Uint8Array {
  return canonicalEncode(
    snapshot.workspaceKind === 'git-commit'
      ? {
          schemaVersion: 1,
          workspaceKind: 'git-commit',
          headCommit: snapshot.headCommit,
          dirty: snapshot.dirty,
          statusDigest: snapshot.statusDigest,
          workspaceRevision: snapshot.workspaceRevision
        }
      : {
          schemaVersion: 1,
          workspaceKind: 'folder-tree',
          folderTreeSha256: snapshot.folderTreeSha256,
          fileCount: snapshot.fileCount,
          totalBytes: snapshot.totalBytes
        }
  )
}

export async function freezeStructuredGateProtocol(
  options: FreezeStructuredGateOptions
): Promise<FrozenStructuredGateProtocol> {
  const gate = getCompiledSchema(aiInfraStructuredGate).parse(options.structuredGate)
  const runDir = resolve(options.runDir)
  const storeRoot = evaluationStoreRoot(runDir)
  const store = await RunStoreDatabase.open(storeRoot, EVALUATION_STORE_NAMESPACE)

  const workspaceSnapshot = options.workspaceRoot
    ? await captureWorkspaceSnapshot(options.workspaceRoot, {
        preferredKind: options.workspaceKind ?? 'auto'
      })
    : null
  const candidateKind =
    workspaceSnapshot?.workspaceKind ??
    (options.workspaceKind === 'git-commit' ? 'git-commit' : 'folder-tree')
  const controlDomain =
    options.controlDomain ?? (options.hostKind === 'remote_ssh' ? 'remote-ssh' : 'local-host')

  const workerBytes = canonicalEncode({
    schemaVersion: 1,
    kind: EVALUATION_ENTRYPOINT,
    revision: EVALUATION_ENTRYPOINT_REVISION,
    runtimeRole: EVALUATION_RUNTIME_ROLE,
    validationScope: EVALUATION_VALIDATION_SCOPE
  })
  const workerRef = createStoreArtifactRef(
    EVALUATION_STORE_NAMESPACE,
    workerBytes,
    'application/json'
  )
  await publishStoreObject(store.storeRoot, workerRef, workerBytes)

  let baselineResource: ProtocolResource | null = null
  if (workspaceSnapshot) {
    const baselineBytes = serializeWorkspaceManifest(workspaceSnapshot)
    const baselineRef = createStoreArtifactRef(
      EVALUATION_STORE_NAMESPACE,
      baselineBytes,
      'application/json'
    )
    await publishStoreObject(store.storeRoot, baselineRef, baselineBytes)
    baselineResource = {
      role: 'baseline-workspace',
      artifact: baselineRef,
      formatSchema: { name: 'orca-workspace-snapshot', revision: '1' },
      requiredFor: ['prepare', 'assess']
    }
  }

  const protocol = buildProtocolFromStructuredGate({
    runId: options.runId,
    gate,
    candidateKind,
    controlDomain,
    workerRef,
    baselineResource,
    workspaceSnapshot
  })

  const request: PrepareRequest | undefined =
    options.expectedCandidate !== undefined
      ? {
          schemaVersion: 1,
          task: protocol.task,
          operation: 'evaluate',
          validationScope: protocol.validationScope,
          inputPins: [],
          taskParameters: protocol.taskParameters,
          comparisonConditions: {},
          expectedCandidate: options.expectedCandidate,
          budgetPolicyRefs: []
        }
      : undefined

  const readStore = createArtifactReadStore({ runRoot: runDir, runStores: [store] })
  const outcome = await prepareEvaluation({
    protocol,
    request,
    workerRole: EVALUATION_WORKER_ROLE,
    artifactPort: readStore,
    sha256Hex,
    createdAt: options.createdAt ?? new Date().toISOString(),
    protocolLocation: EVALUATION_PROTOCOL_LOCATION
  })
  if (!outcome.ok) {
    throw new PublicError(outcome.error.code, {
      stage: outcome.error.stage,
      message: outcome.error.message,
      fieldErrors: outcome.error.fieldErrors
    })
  }

  const { prepared, protocolBytes } = outcome
  const preparedBytes = canonicalEncode(prepared)
  const protocolStoreRef: ArtifactRef = createStoreArtifactRef(
    EVALUATION_STORE_NAMESPACE,
    protocolBytes,
    'application/json'
  )
  const preparedStoreRef: ArtifactRef = createStoreArtifactRef(
    EVALUATION_STORE_NAMESPACE,
    preparedBytes,
    'application/json'
  )
  await publishStoreObject(store.storeRoot, protocolStoreRef, protocolBytes)
  await publishStoreObject(store.storeRoot, preparedStoreRef, preparedBytes)
  await writeAtomicVerifiedBytes(join(runDir, EVALUATION_PROTOCOL_LOCATION), protocolBytes, runDir)
  await writeAtomicVerifiedBytes(join(runDir, EVALUATION_PREPARED_LOCATION), preparedBytes, runDir)

  return {
    protocol: getCompiledSchema(protocolV1Schema).parse(canonicalDecode(protocolBytes)),
    prepared,
    preparedRef: { schemaVersion: 1, preparedId: prepared.preparedId, artifact: preparedStoreRef },
    protocolBytes,
    preparedBytes,
    protocolDigest: prepared.protocolDigest,
    preparedId: prepared.preparedId,
    workspaceSnapshot,
    storeRoot
  }
}

export async function readFrozenProtocol(
  runDir: string
): Promise<FrozenStructuredGateProtocol | null> {
  const resolvedRunDir = resolve(runDir)
  const [preparedBytes, protocolBytes] = await Promise.all([
    readContainedRunFile(resolvedRunDir, join(resolvedRunDir, EVALUATION_PREPARED_LOCATION)),
    readContainedRunFile(resolvedRunDir, join(resolvedRunDir, EVALUATION_PROTOCOL_LOCATION))
  ])
  if (preparedBytes === null && protocolBytes === null) {
    return null
  }
  if (preparedBytes === null || protocolBytes === null) {
    throw new PublicError('RecordIntegrityError', {
      stage: 'prepare',
      message: 'Frozen protocol state is incomplete under the run directory.'
    })
  }
  const prepared = getCompiledSchema(preparedEvaluationSchema).parse(canonicalDecode(preparedBytes))
  validatePrepared(prepared, protocolBytes, sha256Hex)
  const protocol = getCompiledSchema(protocolV1Schema).parse(canonicalDecode(protocolBytes))
  const preparedStoreRef = createStoreArtifactRef(
    EVALUATION_STORE_NAMESPACE,
    preparedBytes,
    'application/json'
  )
  return {
    protocol,
    prepared,
    preparedRef: { schemaVersion: 1, preparedId: prepared.preparedId, artifact: preparedStoreRef },
    protocolBytes,
    preparedBytes,
    protocolDigest: prepared.protocolDigest,
    preparedId: prepared.preparedId,
    workspaceSnapshot: null,
    storeRoot: evaluationStoreRoot(resolvedRunDir)
  }
}
