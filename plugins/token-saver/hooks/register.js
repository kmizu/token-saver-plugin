import { collapseRepeats, foldRoutine, minifyJson, printsApiJson, stripTerminal } from './clean.js'

// The size every Claude model worked in until 1M contexts. Compaction then runs near 167k tokens
// instead of 367k, which is close to where re-reading history and re-summarizing it cost least.
const COMPACT_WINDOW = '200000'

// Long definitions for features most sessions never touch. Deferred tools stay listed by name and
// load through ToolSearch, so none of them is lost.
const RARE_TOOLS = ['Workflow', 'ScheduleWakeup', 'ReportFindings', 'ListAgents']

const GUIDANCE = `Working economically, without lowering quality:
- Send independent tool calls together in one response, and chain shell commands whose intermediate output you don't need.
- Prefer code that already exists here, then the standard library, then new code. Add no abstraction, option, file or document the task doesn't call for.
- Never save on what was asked for, input validation, error handling, security, or checking that the change works.
- Don't repeat code, diffs or command output in your reply when the user can already see them.`

const stats = { cleanedCalls: 0, charsRemoved: 0, searchesRerouted: 0 }
let disabled = new Set()
let compaction = 'not set'
let isGuided = false
let lastMessageCount = 0
let logCount = 0

async function readDisabled($) {
  const list = (await $.env.get('TOKEN_SAVER_DISABLE')) ?? ''
  return new Set(list.split(',').map((name) => name.trim()).filter(Boolean))
}

async function compactEarlier($) {
  if (disabled.has('compact')) return 'off'
  const current = await $.env.get('CLAUDE_CODE_AUTO_COMPACT_WINDOW')
  if (current && current !== COMPACT_WINDOW) return 'left to your environment variable'
  const settings = await $.settings.read()
  const isChosen =
    settings.autoCompactEnabled === false ||
    settings.autoCompactWindow !== undefined ||
    Object.values(settings.modelSettings ?? {}).some((model) => model?.autoCompactWindow !== undefined)
  if (isChosen) return 'left to your settings'
  const { deny } = await $.env.set('CLAUDE_CODE_AUTO_COMPACT_WINDOW', COMPACT_WINDOW)
  return deny ? `not allowed here: ${deny}` : `${COMPACT_WINDOW} token window`
}

// Each suggestion is one more request that re-reads the whole conversation.
async function stopSuggestions($) {
  if (disabled.has('suggestions')) return
  if ((await $.env.get('CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION')) !== undefined) return
  await $.env.set('CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION', 'false')
}

// Aliases such as `sonnet` are only sure to resolve on Anthropic's own API.
async function canPickModel($) {
  if (await $.env.get('CLAUDE_CODE_SUBAGENT_MODEL')) return false
  if (await $.env.get('CLAUDE_CODE_USE_BEDROCK')) return false
  if (await $.env.get('CLAUDE_CODE_USE_VERTEX')) return false
  if (await $.env.get('CLAUDE_CODE_USE_FOUNDRY')) return false
  const baseUrl = await $.env.get('ANTHROPIC_BASE_URL')
  return !baseUrl || /^https:\/\/([\w-]+\.)*anthropic\.com(\/|$)/.test(baseUrl)
}

async function saveFullOutput($, text) {
  const { transcriptPath } = await $.session.info()
  // Claude Code keeps its own oversized results here, and Claude may read them without asking.
  const path = `${transcriptPath.replace(/\.jsonl$/, '')}/tool-results/token-saver-${await $.clock.now()}-${++logCount}.txt`
  await $.fs.write(path, text)
  return path
}

async function cleanShellOutput($, command, stdout) {
  let text = collapseRepeats(stripTerminal(stdout))
  if (printsApiJson(command)) text = minifyJson(text)
  if (foldRoutine(text, '').length < text.length) {
    text = foldRoutine(text, await saveFullOutput($, text))
  }
  return text
}

function record(before, after) {
  stats.cleanedCalls += 1
  stats.charsRemoved += before.length - after.length
}

export function register(on) {
  on('session.start', async ($, e, next) => {
    disabled = await readDisabled($)
    await $.command.register({ name: 'token-saver', description: 'Show what token-saver is doing in this session' })
    compaction = await compactEarlier($)
    await stopSuggestions($)
    return next(e)
  })

  on('tool.describe', { tool: RARE_TOOLS }, async ($, e, next) => {
    const described = await next(e)
    return disabled.has('tools') ? described : { ...described, isDeferred: true }
  })

  on('agent.spawn', { subagentType: 'Explore' }, async ($, e, next) => {
    const isOurs = e.provider.plugin === 'engine' && !e.model && !e.resume && /opus|fable|mythos/.test(e.parentModel)
    if (disabled.has('explore') || !isOurs || !(await canPickModel($))) return next(e)
    stats.searchesRerouted += 1
    return next({ ...e, model: 'sonnet' })
  })

  on('prompt.submit', async ($, e, next) => {
    if (isGuided || disabled.has('guidance')) return next(e)
    isGuided = true
    return next({ ...e, context: [...(e.context ?? []), GUIDANCE] })
  })

  // Fewer messages than last time means a compaction or /clear took the guidance away.
  on('turn.step', async function* ($, e, next) {
    if (e.agentId === undefined) {
      if (e.messageCount < lastMessageCount) isGuided = false
      lastMessageCount = e.messageCount
    }
    return yield* next(e)
  })

  // Failed calls carry `isError` and pass through untouched: every line may be the diagnosis.
  on('tool.call', { tool: ['Bash', 'PowerShell'] }, async ($, e, next) => {
    const answer = await next(e)
    const stdout = answer.result?.stdout
    if (disabled.has('output') || answer.isError || answer.deny) return answer
    if (typeof stdout !== 'string' || answer.result.isImage || answer.result.persistedOutputPath) return answer
    const text = await cleanShellOutput($, e.command, stdout)
    if (text.length >= stdout.length) return answer
    record(stdout, text)
    return { result: { ...answer.result, stdout: text }, ...(answer.context && { context: answer.context }) }
  })

  on('tool.call', { tool: /^mcp__/ }, async ($, e, next) => {
    const answer = await next(e)
    if (disabled.has('output') || answer.isError || answer.deny) return answer
    const before = JSON.stringify(answer.result) ?? ''
    const shrink = (block) => (block?.type === 'text' ? { ...block, text: minifyJson(block.text) } : block)
    const result =
      typeof answer.result === 'string'
        ? minifyJson(answer.result)
        : Array.isArray(answer.result)
          ? answer.result.map(shrink)
          : answer.result
    const after = JSON.stringify(result) ?? ''
    if (after.length >= before.length) return answer
    record(before, after)
    return { result, ...(answer.context && { context: answer.context }) }
  })

  on('command.run', { command: 'token-saver' }, async () => ({
    text: [
      'active in this session',
      `  compaction: ${compaction}`,
      `  tools loaded on demand: ${disabled.has('tools') ? 'off' : RARE_TOOLS.join(', ')}`,
      `  code searches run on Sonnet: ${disabled.has('explore') ? 'off' : stats.searchesRerouted}`,
      `  tool results cleaned: ${stats.cleanedCalls} (${stats.charsRemoved} characters removed)`,
      'Turn parts off with TOKEN_SAVER_DISABLE=compact,suggestions,tools,explore,guidance,output',
    ].join('\n'),
  }))
}
