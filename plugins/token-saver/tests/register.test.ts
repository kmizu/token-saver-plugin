import { expect, mock, test } from 'claude-code/testing'

const start = { surface: null, isInteractive: false, cwd: '/work' } as const

function engine(on: any, { env = {}, settings = {} }: { env?: Record<string, string>; settings?: object } = {}) {
  const written: Record<string, string | undefined> = {}
  mock.env(on, env)
  on('env.set', (_$: any, e: any) => {
    written[e.name] = e.value
    return { value: {} }
  })
  on('settings.read', () => ({ value: settings }))
  on('command.register', () => ({ value: undefined }))
  on('session.start', () => ({ cwd: '/work' }))
  return written
}

test('compacts earlier and drops prompt suggestions by default', async ($, on) => {
  const written = engine(on)
  await $.session.start(start)
  expect(written).toEqual({ CLAUDE_CODE_AUTO_COMPACT_WINDOW: '200000', CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION: 'false' })
})

test("keeps the person's own choices", async ($, on) => {
  const written = engine(on, {
    env: { CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION: 'true' },
    settings: { modelSettings: { 'claude-opus-5-6': { autoCompactWindow: 1000000 } } },
  })
  await $.session.start(start)
  expect(written).toEqual({})
})

test('TOKEN_SAVER_DISABLE turns parts off', async ($, on) => {
  const written = engine(on, { env: { TOKEN_SAVER_DISABLE: 'compact, suggestions,output' } })
  on('tool.call', () => ({ result: { stdout: '\x1b[31mred\x1b[0m', stderr: '', interrupted: false } }))
  await $.session.start(start)
  expect(written).toEqual({})
  const answer: any = await $.tool.call({ tool: 'Bash', command: 'x' })
  expect(answer.result.stdout).toBe('\x1b[31mred\x1b[0m')
})

test('cleans successful output and leaves failures alone', async ($, on) => {
  engine(on)
  on('tool.call', (_$: any, e: any) =>
    e.command === 'fail'
      ? { isError: true, result: 'Error: \x1b[31mboom\x1b[0m', text: '\x1b[31mboom\x1b[0m' }
      : { result: { stdout: '\x1b[31mred\x1b[0m', stderr: 'e', interrupted: false } },
  )
  const ok: any = await $.tool.call({ tool: 'Bash', command: 'x' })
  expect(ok.result).toEqual({ stdout: 'red', stderr: 'e', interrupted: false })
  const failed: any = await $.tool.call({ tool: 'Bash', command: 'fail' })
  expect(failed.text).toBe('\x1b[31mboom\x1b[0m')
})

const spawn = {
  tool_use_id: 't', prompt: 'find x', description: 'find', subagentType: 'Explore',
  provider: { plugin: 'engine', tier: 'core' }, parentModel: 'claude-opus-5-6', background: false, fork: false,
} as const

async function spawnedModel($: any, on: any, input: object, env: Record<string, string> = {}) {
  let model: string | undefined
  engine(on, { env })
  on('agent.spawn', (_$: any, e: any) => {
    model = e.model
    return { model: e.model ?? e.parentModel, agentId: 'a' }
  })
  await $.agent.spawn({ ...spawn, ...input })
  return model
}

test('a code search from Opus runs on Sonnet', async ($, on) => {
  expect(await spawnedModel($, on, {})).toBe('sonnet')
})
test('a model that was asked for stands', async ($, on) => {
  expect(await spawnedModel($, on, { model: 'opus' })).toBe('opus')
})
test('a search from Sonnet or Haiku is left alone', async ($, on) => {
  expect(await spawnedModel($, on, { parentModel: 'claude-sonnet-5-6' })).toBe(undefined)
})
test('other subagents keep their model', async ($, on) => {
  expect(await spawnedModel($, on, { subagentType: 'general-purpose' })).toBe(undefined)
})
test('no model is picked behind a gateway', async ($, on) => {
  expect(await spawnedModel($, on, {}, { ANTHROPIC_BASE_URL: 'https://gateway.example.com' })).toBe(undefined)
})

test('a long passing test log folds and its full text is saved', async ($, on) => {
  engine(on)
  const log = [...Array.from({ length: 40 }, (_, i) => `test a::b${i} ... ok`), 'test result: ok. 40 passed'].join('\n')
  let saved: any
  on('clock.now', () => ({ value: 7 }))
  on('session.info', () => ({ value: { transcriptPath: '/home/me/.claude/projects/p/abc.jsonl' } }))
  on('fs.write', (_$: any, e: any) => {
    saved = e
    return { value: undefined }
  })
  on('tool.call', () => ({ result: { stdout: log, stderr: '', interrupted: false } }))
  const answer: any = await $.tool.call({ tool: 'Bash', command: 'cargo test' })
  const path = '/home/me/.claude/projects/p/abc/tool-results/token-saver-7-1.txt'
  expect(answer.result.stdout).toBe(`[40 routine success lines omitted; full output: ${path}]\ntest result: ok. 40 passed`)
  expect(saved.path).toBe(path)
})
