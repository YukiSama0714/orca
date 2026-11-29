import { z } from 'zod'
import { lazyZodSchema } from '../schema/lazy-zod-schema'

export const VERDICTS = ['PASS', 'FAIL', 'INCONCLUSIVE'] as const

export type Verdict = (typeof VERDICTS)[number]

export const verdictSchema = lazyZodSchema(() => z.enum(VERDICTS))

export function isVerdict(value: unknown): value is Verdict {
  return value === 'PASS' || value === 'FAIL' || value === 'INCONCLUSIVE'
}

export function parseVerdict(value: string): Verdict {
  const normalized = value.trim().toUpperCase()
  if (isVerdict(normalized)) {
    return normalized
  }
  throw new Error(`Invalid verdict '${value}'; expected one of PASS, FAIL, INCONCLUSIVE`)
}

// Enforces INCONCLUSIVE > FAIL > PASS; empty evidence is fail-closed.
export function combineVerdicts(verdicts: readonly Verdict[]): Verdict {
  if (verdicts.length === 0) {
    return 'INCONCLUSIVE'
  }
  if (verdicts.includes('INCONCLUSIVE')) {
    return 'INCONCLUSIVE'
  }
  if (verdicts.includes('FAIL')) {
    return 'FAIL'
  }
  return 'PASS'
}

export function claimRequiresPinnedRevision(verdict: Verdict): boolean {
  return verdict === 'PASS'
}
