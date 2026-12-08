const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const test = require('node:test')
const ts = require('typescript')

function load(filename) {
  const source = fs.readFileSync(filename, 'utf-8')
  const code = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS } }).outputText
  const exports = {}
  new Function('require', 'exports', code)(
    (name) => name.startsWith('.') ? load(path.join(path.dirname(filename), `${name}.ts`)) : require(name),
    exports,
  )
  return exports
}

const root = process.env.FORGEFLOW_FRONTEND_ROOT || path.join(__dirname, '..')
const { detailToStages } = load(path.join(root, 'src/views/runs/realRun.ts'))
const invocations = [
  { step_id: 'run:0:0', tool: 'docs.parse', summary: '旧尝试', latency_ms: 8, executed: true },
  { step_id: 'run:1:0', tool: 'docs.parse', summary: '实际结果', latency_ms: 31, executed: true },
]

test('an indexed step uses evidence from its own replan attempt', () => {
  const [stage] = detailToStages({
    run_id: 'run',
    steps: [{ step_id: 'run:1:0', index: 0, status: 'ok', tool: 'docs.parse' }],
    tool_invocations: invocations,
  })
  assert.equal(stage.summary, '实际结果')
  assert.equal(stage.durationMs, 31)
})

test('a legacy step without an ID never guesses between attempts', () => {
  const details = {
    run_id: 'run',
    steps: [{ index: 0, note: '仅显示记录的步骤描述', status: 'ok', tool: 'docs.parse' }],
  }
  const [ambiguous] = detailToStages({ ...details, tool_invocations: invocations })
  const [unique] = detailToStages({ ...details, tool_invocations: [invocations[1]] })
  assert.equal(ambiguous.summary, '仅显示记录的步骤描述')
  assert.equal(ambiguous.durationMs, null)
  assert.equal(unique.summary, '实际结果')
})
