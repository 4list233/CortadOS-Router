import { test, expect } from 'claude-code/testing'
import { register, runRouteCommand, ROUTE_TIMEOUT_MS } from './register'

// /route against the server's REAL answer (provider/route_options.collect(core, "R3"), captured 2026-12-03 from this
// checkout's tables with an empty home). route.test.ts's short fixture leaves out readings, reference, face_floor, ids,
// index, ceiling, short_of, below_face_floor, below_band, not_served, api_credit and, per route, provider, account,
// reserve, window, resets_at and left_usd. Route states other than `unread` and the API credit row are as
// tests/test_route_options.py asserts them. No network.
const route = (o: any = {}) => ({ provider: 'claude-cli', lane: 'claude', account: 'A', reserve: false, state: 'unread',
  left_pct: null, window: null, resets_at: null, ...o })
const model = (id: string, name: string, routes: any, o: any = {}) => ({ id, ids: [id], name,
  index: { general: 99.8, code: 100.0, 'capture/log': 76.4 }, ceiling: true, short_of: [], below_face_floor: false, routes, ...o })
const CODEX = route({ provider: 'codex-cli', lane: 'codex', account: null })
const real = (models: any) => ({ version: 1, band: 'R3', as_of: 1796336613.988, readings: 'cached only (no vendor CLI opened)',
  errors: [], cloud: { reference: { general: 79.6, code: 66.2 }, face_floor: 50.0, models,
    below_band: [{ id: 'gpt-6-sol', name: 'GPT-6 Sol', general: 73.6 }],
    not_served: { count: 1, models: ['claude-sonnet-5-5'], why: 'only on lanes this endpoint never runs' },
    api_credit: { on: true } } })
const OPUS = model('claude-opus-5-5', 'Claude Opus 5.5', [
  route({ state: 'ok', left_pct: 62.0, window: 'week (all models)', resets_at: '2026-11-30 00:53 UTC' }),
  route({ provider: 'claude-cli#b', lane: 'claude#b', account: 'B', reserve: true, state: 'spent', left_pct: 0.0,
    window: 'week (all models)', resets_at: '2026-12-01 00:00 UTC' }),
  route({ provider: 'anthropic-api', lane: 'anthropic-api', account: null, state: 'ok', left_usd: 142.32 })])
const SOL = model('gpt-6.1-sol', 'GPT-6.1 Sol', [CODEX], { ceiling: false, short_of: ['code'] })

function world(answer: any, status = 200) {
  const handlers: any = {}, fetches: any[] = []
  const on: any = (ev: string, a: any, b: any) => {
    handlers[ev === 'command.run' ? a.command : ev] = b ?? a
    return { catch() {} }
  }
  register(on, { providerUrl: 'http://provider.test', providerToken: 'secret-token', officeView: false } as any)
  const $: any = {
    http: { fetch: async (url: string, init: any) => {
      fetches.push({ url, init })
      if (answer instanceof Error) throw answer
      return { ok: status === 200, status, text: typeof answer === 'string' ? answer : JSON.stringify(answer) }
    } },
  }
  return { fetches, $, run: (args = '') => handlers.route($, { args }) }
}

test('the real response shape: every account and lane, its state, and the notes on a model', async () => {
  const r = await world(real([OPUS, SOL])).run()
  const lines = r.text.split('\n')
  expect(lines).toContain('- Claude Opus 5.5 (claude-opus-5-5): claude A 62% left; claude B spent, resets 2026-12-01 00:00 UTC (reserve); API credit $142.32 left')
  expect(lines).toContain('- GPT-6.1 Sol (gpt-6.1-sol): codex unread [short of R3 for code]')
  expect(r.text).not.toContain('gpt-6-sol')                 // below_band is not the band's list
  expect(r.text).toContain('not switched')
})

test('an unread route never shows a number; a null lane falls back to the provider; an empty band says so', async () => {
  const r = await world(real([model('m', 'M', [route({ left_pct: 55 }), route({ lane: null, account: null })])])).run()
  expect(r.text).toContain('- M (m): claude A unread; claude-cli unread')
  expect(r.text).not.toContain('55')
  const refusing = await world(real([model('m', 'M', [route({ state: 'refusing' })], { below_face_floor: true })])).run()
  expect(refusing.text).toContain('claude A refusing [below the interactive floor]')
  expect((await world(real([])).run()).text).toContain('no model clears R3')
})

test('a failed cloud section, another band or version, and malformed rows are one-line failures', async () => {
  const good = real([OPUS])
  const bad = [{ ...good, cloud: null, errors: [{ source: 'cloud', error: 'ValueError' }] }, { ...good, band: 'R4' },
    { ...good, version: 2 }, { ...good, errors: [{ source: 'cloud' }] }, { ...good, cloud: { models: {} } },
    real([OPUS, { ...SOL, routes: null }]), real([OPUS, { ...SOL, id: '\u0000' }]), real([model('m', 'M', [null])]),
    real([model('m', 'M', [route({ state: 'switch to me' })])]), real([model('m', 'M', [route({ state: 'toString' })])]),
    real([model('m', 'M', [route({ state: 'ok', left_pct: 'x' })])]),
    real([model('m', 'M', [route({ state: 'ok', left_pct: 101 })])]), real([model('m', 'M', [route({ lane: 7, provider: 7 })])]),
    [], 'null']
  for (const b of bad as any[]) {
    const r = await world(b).run()
    expect(r.text).toBe('/route: the provider sent an unreadable route list')
  }
})

test('HTTP failures name the status only; error text, the URL and the token stay out', async () => {
  for (const status of [400, 401, 403, 500, 503]) {
    const r = await world({ error: { message: 'boom secret-token http://provider.test' } }, status).run()
    expect(r.text).toBe(`/route: the provider answered HTTP ${status}`)
  }
  const err = new Error('http://provider.test?secret-token')
  err.name = 'secret-token http://provider.test'
  expect((await world(err).run()).text).toBe('/route: cannot reach the provider')
})

test('a hanging provider times out; a missing URL or token is said and nothing is fetched', async () => {
  const w = world(real([OPUS]))
  w.$.http.fetch = () => new Promise(() => {})
  expect((await w.run()).text).toBe(`/route: the provider did not answer within ${ROUTE_TIMEOUT_MS / 1000} s`)
  for (const o of [{ providerUrl: 'ftp://secret-host' }, { providerToken: '', providerTokenFile: '/nope/secret-path' }]) {
    const f: string[] = []
    const $: any = { fs: { read: async () => { throw new Error('/nope/secret-path') } },
      http: { fetch: async (u: string) => { f.push(u) } } }
    const text = await runRouteCommand($, { providerUrl: 'http://provider.test', providerToken: 'secret-token', ...o } as any, '')
    expect(text).toMatch(/^\/route: no usable provider (URL|token)$/)
    expect(f.length).toBe(0)
  }
})

test('secrets are scrubbed whole: across stripped characters and at the cut', async () => {
  for (const name of ['secret-​token', 'secret-\u001b[31mtoken', 'secret-‮\ntoken', 'x'.repeat(40) + 'secret-token',
    'Bearer abcdefgh12345', 'sk-ant-api03-abcdefgh', 'owner@example.invalid', 'http://provider.test:8432/x']) {
    const r = await world(real([model('m', name, [CODEX])])).run()
    expect(r.text).not.toMatch(/secret-|token|abcdefgh|example\.invalid|provider\.test/)
    expect(r.text).toContain('***')
  }
})

test('many models and long fields stay under the bound, with the rest counted and the advice kept', async () => {
  const many = Array.from({ length: 20 }, (_, i) => model(`model-${i}`, `Name ${i} ${'‮⁦z'.repeat(300)}`,
    Array.from({ length: 10 }, () => route({ lane: 'l'.repeat(300), account: 'a'.repeat(300) }))))
  const body = JSON.stringify(real(many))
  expect(body.length).toBeLessThan(262144)
  const r = await world(body).run()
  expect(r.text.length).toBeLessThan(2000)
  expect(r.text).toMatch(/^… \d+ more/m)
  expect(r.text).toContain('--route')
  expect(r.text).not.toMatch(/[‪-‮⁦-⁩]/)
})

test('a hostile label does not stall the command', async () => {
  const t = Date.now()
  await world(real([model('m', 'a'.repeat(120_000), [CODEX]), model('n', '@sk-Bearer \u001b['.repeat(3_000), [CODEX])])).run()
  expect(Date.now() - t).toBeLessThan(2000)
})

test('every other argument is refused with the usage line and no request; blank is no argument', async () => {
  for (const a of ['R4', 'local', 'R3:*', '--route R3', 'status', '?band=R4']) {
    const w = world(real([OPUS]))
    expect((await w.run(a)).text).toBe('usage: /route (no arguments)')
    expect(w.fetches.length).toBe(0)
  }
  expect((await world(real([OPUS])).run('  ')).text).toContain('read-only')
})
