import { join } from 'node:path'
import { PublicError } from '../../shared/ai-infra/public-error'
import { hardenSqliteDatabaseFiles } from '../sqlite/harden-database-files'
import SyncDatabase from '../sqlite/sync-database'
import {
  describeSafeStorageError,
  EXECUTION_PHASES,
  isSqliteCorruptionError,
  RUN_STORE_DEFAULT_BUSY_TIMEOUT_MS,
  RUN_STORE_FORMAT,
  RUN_STORE_INDEX_NAME
} from './run-store-validation'

const STATE_CHECK_SQL = EXECUTION_PHASES.map((phase) => `'${phase}'`).join(', ')

export const RUN_STORE_REQUIRED_TABLES = [
  'meta',
  'attempts',
  'records',
  'generation_inputs'
] as const

export const RUN_STORE_REQUIRED_TRIGGERS = [
  'records_no_update',
  'records_no_delete',
  'attempts_no_delete',
  'attempts_identity_fixed',
  'attempts_version_forward',
  'generation_inputs_no_update',
  'generation_inputs_no_delete',
  'generation_inputs_no_replace'
] as const

export const RUN_STORE_CORE_DDL: readonly string[] = [
  'CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)',
  `CREATE TABLE attempts (
    request_id TEXT PRIMARY KEY,
    attempt_id TEXT NOT NULL UNIQUE,
    attempt_hash TEXT NOT NULL UNIQUE,
    request_digest TEXT NOT NULL,
    run_id TEXT NOT NULL,
    owner_session TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN (${STATE_CHECK_SQL})),
    latest_record_version INTEGER,
    CHECK (request_id = attempt_id),
    FOREIGN KEY (attempt_id, latest_record_version)
      REFERENCES records (attempt_id, record_version)
  )`,
  `CREATE TABLE records (
    attempt_id TEXT NOT NULL REFERENCES attempts (attempt_id),
    record_version INTEGER NOT NULL CHECK (record_version >= 1),
    payload BLOB NOT NULL,
    sha256 TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    PRIMARY KEY (attempt_id, record_version)
  )`,
  "CREATE TRIGGER records_no_update BEFORE UPDATE ON records BEGIN SELECT RAISE(ABORT, 'records are append-only'); END",
  "CREATE TRIGGER records_no_delete BEFORE DELETE ON records BEGIN SELECT RAISE(ABORT, 'records are append-only'); END",
  "CREATE TRIGGER attempts_no_delete BEFORE DELETE ON attempts BEGIN SELECT RAISE(ABORT, 'registrations are retained'); END",
  "CREATE TRIGGER attempts_identity_fixed BEFORE UPDATE OF request_id, attempt_id, attempt_hash, request_digest, run_id, owner_session ON attempts BEGIN SELECT RAISE(ABORT, 'registered identity is immutable'); END",
  "CREATE TRIGGER attempts_version_forward BEFORE UPDATE OF latest_record_version ON attempts WHEN NEW.latest_record_version IS NULL OR (OLD.latest_record_version IS NOT NULL AND NEW.latest_record_version <= OLD.latest_record_version) BEGIN SELECT RAISE(ABORT, 'record versions only move forward'); END"
]

export const RUN_STORE_GENERATION_DDL: readonly string[] = [
  `CREATE TABLE IF NOT EXISTS generation_inputs (
    attempt_hash TEXT NOT NULL,
    role TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    data BLOB NOT NULL,
    descriptor BLOB,
    PRIMARY KEY (attempt_hash, role)
  )`,
  "CREATE TRIGGER IF NOT EXISTS generation_inputs_no_update BEFORE UPDATE ON generation_inputs BEGIN SELECT RAISE(ABORT, 'generation inputs are immutable'); END",
  "CREATE TRIGGER IF NOT EXISTS generation_inputs_no_delete BEFORE DELETE ON generation_inputs BEGIN SELECT RAISE(ABORT, 'generation inputs are append-only'); END",
  // BEFORE INSERT WHEN EXISTS blocks SQLite INSERT OR REPLACE, which bypasses DELETE triggers by default.
  "CREATE TRIGGER IF NOT EXISTS generation_inputs_no_replace BEFORE INSERT ON generation_inputs WHEN EXISTS (SELECT 1 FROM generation_inputs WHERE attempt_hash = NEW.attempt_hash AND role = NEW.role) BEGIN SELECT RAISE(ABORT, 'generation inputs are append-only'); END"
]

export function indexPathForRoot(storeRoot: string): string {
  return join(storeRoot, RUN_STORE_INDEX_NAME)
}

export function openRunStoreConnection(
  indexPath: string,
  options: { readonly readOnly: boolean; readonly busyTimeoutMs?: number }
): SyncDatabase {
  const timeout = options.busyTimeoutMs ?? RUN_STORE_DEFAULT_BUSY_TIMEOUT_MS
  let db: SyncDatabase | undefined
  try {
    db = new SyncDatabase(indexPath, {
      readonly: options.readOnly,
      fileMustExist: options.readOnly,
      timeout
    })
    db.exec('PRAGMA foreign_keys = ON;')
    if (!options.readOnly) {
      db.exec('PRAGMA synchronous = FULL;')
      db.exec('PRAGMA journal_mode = WAL;')
      hardenSqliteDatabaseFiles(indexPath)
    }
    db.exec(`PRAGMA busy_timeout = ${Math.max(0, Math.trunc(timeout))};`)
    const check = db.pragma('quick_check', { simple: true })
    if (check !== 'ok') {
      throw new PublicError('RecordIntegrityError', {
        stage: 'open',
        message: `RunStore SQLite integrity check failed (${String(check)}).`
      })
    }
    return db
  } catch (error) {
    db?.close()
    if (error instanceof PublicError) {
      throw error
    }
    if (isSqliteCorruptionError(error)) {
      throw new PublicError('RecordIntegrityError', {
        stage: 'open',
        message: `RunStore SQLite database is corrupted: ${describeSafeStorageError(error)}`
      })
    }
    throw error
  }
}

export function verifyRunStoreSchemaAndMeta(db: SyncDatabase, namespace: string): void {
  const metaRows = db.prepare('SELECT key, value FROM meta').all()
  const meta = new Map<string, string>()
  for (const row of metaRows) {
    if (typeof row.key !== 'string' || typeof row.value !== 'string') {
      throw new PublicError('RecordIntegrityError', {
        stage: 'open',
        message: 'RunStore meta table contains non-string rows.'
      })
    }
    meta.set(row.key, row.value)
  }
  if (
    meta.size !== 2 ||
    meta.get('format') !== RUN_STORE_FORMAT ||
    meta.get('namespace') !== namespace
  ) {
    throw new PublicError('InvalidRequest', {
      stage: 'open',
      message: 'RunStore root belongs to another namespace or format.'
    })
  }
  const objects = db
    .prepare("SELECT type, name FROM sqlite_master WHERE type IN ('table', 'trigger')")
    .all()
  const tables = new Set<string>()
  const triggers = new Set<string>()
  for (const entry of objects) {
    if (entry.type === 'table' && typeof entry.name === 'string') {
      tables.add(entry.name)
    } else if (entry.type === 'trigger' && typeof entry.name === 'string') {
      triggers.add(entry.name)
    }
  }
  for (const table of RUN_STORE_REQUIRED_TABLES) {
    if (!tables.has(table)) {
      throw new PublicError('RecordIntegrityError', {
        stage: 'open',
        message: `RunStore schema is missing required table '${table}'.`
      })
    }
  }
  for (const trigger of RUN_STORE_REQUIRED_TRIGGERS) {
    if (!triggers.has(trigger)) {
      throw new PublicError('RecordIntegrityError', {
        stage: 'open',
        message: `RunStore schema is missing required immutability trigger '${trigger}'.`
      })
    }
  }
}
