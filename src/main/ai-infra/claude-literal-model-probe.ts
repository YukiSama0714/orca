import { runProcess } from '@orca/process-host'
import { requireLegacyAgentSessionAccountHome } from '../../shared/agent-session/lifecycle/accounts/agent-session-account-home'
import { getClaudeProfileRouter } from '../claude-accounts/profiles/routing/claude-profile-installed-router'
import { claudeConfigDirEnvPatch } from '../claude/structured/launch/claude-config-dir-pin'
import {
  claudeDiscoveryArgs,
  claudeDiscoveryOptions
} from '../claude/structured/launch/claude-discovery-options'
import { prepareClaudeLaunchAccount } from '../claude/structured/launch/claude-launch-account'
import { resolveClaudeStructuredInvocation } from '../claude/structured/launch/claude-structured-launch-resolution'
import { record } from '../claude/structured/launch/claude-structured-model-catalog'
import { claudeListingDeps } from '../runtime/agent-session/model-catalog/structured-agent-model-catalog-discovery'
import type { OrcaRuntimeService } from '../runtime/orca-runtime'

export async function verifyClaudeLiteralModel(
  runtime: OrcaRuntimeService,
  workspace: string,
  model: string
): Promise<boolean> {
  const { deps, environment } = runtime.structuredModelProbeContext()
  const home = requireLegacyAgentSessionAccountHome(
    await runtime.resolveStructuredAgentAccountHome('claude', 'catalog')
  )
  const launch = await resolveClaudeStructuredInvocation({
    ...claudeListingDeps({ deps, environment }),
    resolveWorkingDirectory: () => workspace
  })
  const account = await prepareClaudeLaunchAccount(getClaudeProfileRouter(), launch.env, home.path)
  const configured = claudeDiscoveryOptions({
    configuredArgs: await deps.resolveLaunchArgs('claude')
  })
  Object.assign(configured.extraArgs, {
    model,
    tools: '',
    'mcp-config': '{"mcpServers":{}}',
    'strict-mcp-config': null,
    'disable-slash-commands': null,
    'no-session-persistence': null,
    'max-turns': '1',
    'output-format': 'stream-json',
    verbose: null,
    'system-prompt': 'Return OK.'
  })
  const result = await runProcess({
    program: launch.command,
    args: [...launch.prefixArgs, ...claudeDiscoveryArgs(configured), '--print', 'Return OK.'],
    cwd: workspace,
    env: { ...launch.env, ...claudeConfigDirEnvPatch(account.home, { env: launch.env }) },
    timeoutMs: 60_000,
    maxOutputBytes: 2 * 1024 * 1024,
    terminationBarrier: true
  })
  if (result.code !== 0) {
    return false
  }
  let toolsDisabled = false
  let assistant = false
  let usage = false
  for (const line of result.stdout.trim().split('\n')) {
    const frame = record(JSON.parse(line))
    if (frame?.type === 'system' && frame.subtype === 'init') {
      toolsDisabled =
        Array.isArray(frame.tools) &&
        frame.tools.length === 0 &&
        Array.isArray(frame.mcp_servers) &&
        frame.mcp_servers.length === 0
    }
    if (frame?.type === 'assistant') {
      if (record(frame.message)?.model !== model) {
        return false
      }
      assistant = true
    }
    if (frame?.type === 'result' && frame.subtype === 'success' && frame.is_error === false) {
      const billed = record(frame.modelUsage)
      const entry = record(billed?.[model])
      usage = typeof entry?.outputTokens === 'number' && entry.outputTokens > 0
    }
  }
  return toolsDisabled && assistant && usage
}
