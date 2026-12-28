import { expect, test } from 'claude-code/testing'
import { collapseRepeats, foldRoutine, minifyJson, printsApiJson, stripTerminal } from '../hooks/clean.js'

test('terminal codes and progress redraws go, visible text stays', () => {
  expect(stripTerminal('\x1b[31mred\x1b[0m\r\n 10%\r 50%\r100% done\nend')).toBe('red\n100% done\nend')
  expect(stripTerminal('plain\n  text')).toBe('plain\n  text')
})

test('a long run of one line becomes a count, a short one stays', () => {
  const warning = 'warning: something deprecated was used here'
  expect(collapseRepeats(['a', ...Array(50).fill(warning), 'b'].join('\n'))).toBe(
    ['a', warning, '[previous line repeated 49 more times]', 'b'].join('\n'),
  )
  expect(collapseRepeats('}\n}\n}\n}\n}')).toBe('}\n}\n}\n}\n}')
})

test('passing tests fold, failures and totals stay', () => {
  const passes = Array.from({ length: 40 }, (_, i) => `test module::case_${i} ... ok`)
  const log = [...passes, 'test module::broken ... FAILED', 'test result: FAILED. 40 passed; 1 failed'].join('\n')
  expect(foldRoutine(log, '/tmp/full.log')).toBe(
    [
      '[40 routine success lines omitted; full output: /tmp/full.log]',
      'test module::broken ... FAILED',
      'test result: FAILED. 40 passed; 1 failed',
    ].join('\n'),
  )
  expect(foldRoutine(passes.slice(0, 9).join('\n'), '/tmp/full.log')).toBe(passes.slice(0, 9).join('\n'))
})

test('JSON loses its layout and nothing else', () => {
  const pretty = '{\n  "id": 12345678901234567890,\n  "ratio": 1.0,\n  "text": "two  spaces \\" {\\n }"\n}'
  expect(minifyJson(pretty)).toBe('{"id":12345678901234567890,"ratio":1.0,"text":"two  spaces \\" {\\n }"}')
  expect(minifyJson('{\n not json }')).toBe('{\n not json }')
})

test('only API clients count as printing API JSON', () => {
  expect(printsApiJson('gh api repos/a/b')).toBe(true)
  expect(printsApiJson('cat package.json')).toBe(false)
})
