import { test, expect } from 'claude-code/testing'
import { register } from './register'

const body = { version: 1, band: 'R3', as_of: 1, errors: [], cloud: { models: [
  { id: 'model', name: 'Model', routes: [{ lane: 'claude#A', state: 'unread', left_pct: null }] },
] } }
function world(answer: any = body, status = 200) {
  const handlers: any = {}, commands: any[] = [], fetches: any[] = []
  const on: any = (ev: string, a: any, b: any) => {
    handlers[ev === 'command.run' ? a.command : ev] = b ?? a
    return { catch() {} }
  }
  register(on, { providerUrl: 'http://provider.test', providerToken: 'secret-token', officeView: false } as any)
  const $: any = {
    http: { fetch: async (url: string, init: any) => {
      fetches.push({url, init})
      if (answer instanceof Error) throw answer
      return { ok: status === 200, status, text: typeof answer === 'string' ? answer : JSON.stringify(answer) }
    } },
    command: { register: async (c: any) => commands.push(c) },
    clock: { sleep: () => new Promise(() => {}) },
    fs: { glob: async () => [] }, ui: { log() {}, toast() {}, status() {} },
  }
  return { handlers, commands, fetches, $, run: (args = '') => handlers.route($, { args }) }
}
test('/route is registered at session start and returns text only, without switching', async () => {
  const w = world()
  await w.handlers['session.start'](w.$, {}, async () => ({}))
  expect(w.commands.some(c => c.name === 'route' && c.immediate)).toBe(true)
  const r = await w.run()
  expect(Object.keys(r)).toEqual(['text'])
  expect(r.text).toContain('Model')
  expect(r.text).toContain('unread')
  expect(r.text).toContain('--route')
  expect(r.text).toContain('read-only')
  expect(w.fetches.length).toBe(1)
  expect(w.fetches[0].url).toBe('http://provider.test/v1/cortados/route-options?band=R3')
  expect(w.fetches[0].init.method).toBe('GET')
  expect(w.fetches[0].init.headers['x-api-key']).toBe('secret-token')
  expect(r.text).not.toContain('secret-token')
})
test('failures are one clear line without endpoint text or stale options', async () => {
  for (const [answer, status] of [[new Error('secret-token'), 200], [body, 401], ['{', 200],
    ['x'.repeat(262145), 200], [{...body, cloud: null}, 200], [{...body, cloud: {models: [{}]}}, 200]] as any[]) {
    const w = world(answer, status)
    const r = await w.run()
    expect(r.text).toMatch(/^\/route: /)
    expect(r.text.split('\n').length).toBe(1)
    expect(r.text).not.toContain('secret-token')
    expect(r.text).not.toContain('Model')
  }
})
test('endpoint labels are bounded, control-free and scrubbed before truncation', async () => {
  const w = world({...body, cloud: {models: [{...body.cloud.models[0],
    name: '\u001b[31m\nsecret-token‮' + 'z'.repeat(500)}]}})
  const r = await w.run()
  expect(r.text).not.toContain('secret-token')
  expect(r.text).not.toMatch(/[\x00-\x08\x0b-\x1f\x7f-\x9f‮]/)
  expect(r.text.length).toBeLessThan(2000)
})
test('arguments cannot switch models or send arbitrary query text', async () => {
  const w = world()
  expect((await w.run('switch opus')).text).toContain('usage:')
  expect(w.fetches.length).toBe(0)
})
