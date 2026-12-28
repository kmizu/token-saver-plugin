// Pure text functions: no side effects, no mods API. Every rule either loses nothing the model
// could use, or says in place what it left out.

const ANSI = /\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\^_])/g

// Lines that only report that something routine went well.
const ROUTINE = [
  /^\s*test \S.* \.\.\. ok$/, // cargo test
  /^\S+::\S.* PASSED(\s+\[\s*\d+%\])?$/, // pytest -v
  /^\s*(=== (RUN|PAUSE|CONT)\s|--- PASS: )/, // go test -v
  /^\s*[✓✔√] /, // jest, vitest, mocha
  /^\s*(Compiling|Downloading|Downloaded|Checking|Fetching|Fresh|Unpacking) \S+/, // cargo, apt
  /^\s*(Collecting|Requirement already satisfied:|Using cached) ?\S+/, // pip
]
const MIN_ROUTINE_RUN = 10
const MIN_REPEAT_RUN = 4

/** Text as a terminal would leave it: no colour codes, and only the last redraw of a progress line. */
export function stripTerminal(text) {
  if (!/[\x1b\r]/.test(text)) return text
  return text
    .replace(ANSI, '')
    .replace(/\r+\n/g, '\n')
    .split('\n')
    .map((line) => (line.includes('\r') ? (line.split('\r').filter(Boolean).at(-1) ?? '') : line))
    .join('\n')
}

/** Runs of one identical line become that line and a count. */
export function collapseRepeats(text) {
  const lines = text.split('\n')
  const out = []
  for (let i = 0; i < lines.length; ) {
    let end = i + 1
    while (end < lines.length && lines[end] === lines[i]) end++
    const run = end - i
    const marker = `[previous line repeated ${run - 1} more times]`
    if (run >= MIN_REPEAT_RUN && (lines[i].length + 1) * (run - 1) > marker.length + 1) out.push(lines[i], marker)
    else out.push(...lines.slice(i, end))
    i = end
  }
  return out.join('\n')
}

/** Long runs of routine success lines become a count that points at the full text. */
export function foldRoutine(text, fullPath) {
  const out = []
  let run = []
  const flush = () => {
    const marker = `[${run.length} routine success lines omitted; full output: ${fullPath}]`
    if (run.length >= MIN_ROUTINE_RUN && run.join('\n').length > marker.length) out.push(marker)
    else out.push(...run)
    run = []
  }
  for (const line of text.split('\n')) {
    if (ROUTINE.some((pattern) => pattern.test(line))) run.push(line)
    else {
      flush()
      out.push(line)
    }
  }
  flush()
  return out.join('\n')
}

/** Pretty-printed JSON without its layout. Works on the text, so numbers and key order stay exact. */
export function minifyJson(text) {
  if (!/^\s*[[{]/.test(text) || !text.includes('\n')) return text
  try {
    JSON.parse(text)
  } catch {
    return text
  }
  return text.replace(/("(?:[^"\\]|\\.)*")|\s+/g, '$1')
}

/** Whether a command prints an API response, whose layout nobody needs to match in an edit. */
export function printsApiJson(command) {
  return /^\s*(gh|curl|kubectl|aws|gcloud|az|docker)\s/.test(command)
}
