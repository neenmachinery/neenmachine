import { expect, test } from 'bun:test'
import { act, createElement } from 'react'
import { createRoot } from 'react-dom/client'
import { createMemoryRouter, RouterProvider } from 'react-router'
import { UnknownWrite } from '../src/api'
import {
  type CommitmentRecord,
  completeCommitment,
  createCommitment,
  createPerson,
  deletePerson,
  MainRefusal,
  type PersonDetail,
  type PersonRecord,
  readPerson,
  updatePerson,
} from '../src/pages/agentMainApi'
import {
  buildCommitmentUpdatePatch,
  buildPersonUpdatePatch,
  cadenceStatus,
  commitmentScheduleInfo,
  commitmentToDraft,
  daysUntilBirthday,
  memoryUrl,
  parseMemoryView,
  personToDraft,
  RETAINED_STORES_SUMMARY,
  snoozeTargetDate,
  validateSnoozeDays,
} from '../src/pages/agentPeopleLogic'
import { AgentMemory } from '../src/pages/AgentMemory'
import { CommitmentForm, PersonForm, SnoozeForm } from '../src/pages/AgentPeopleForms'
import { replaceGlobals } from './globals'

// Minimal DOM harness (matching agent-improvements-pagination.test.tsx) so React 19 mounts real forms
// and views for risky write, date, CAS, and pagination flows without mock.module.
class FakeNode extends EventTarget {
  nodeType: number
  nodeName: string
  ownerDocument: FakeDocument
  parentNode: FakeElement | null = null
  childNodes: FakeNode[] = []

  constructor(nodeType: number, nodeName: string, doc: FakeDocument) {
    super()
    this.nodeType = nodeType
    this.nodeName = nodeName
    this.ownerDocument = doc
  }

  get firstChild(): FakeNode | null { return this.childNodes[0] ?? null }
  get lastChild(): FakeNode | null { return this.childNodes.at(-1) ?? null }
  get nextSibling(): FakeNode | null {
    if (!this.parentNode) return null
    const i = this.parentNode.childNodes.indexOf(this)
    return i >= 0 ? this.parentNode.childNodes[i + 1] ?? null : null
  }
  get previousSibling(): FakeNode | null {
    if (!this.parentNode) return null
    const i = this.parentNode.childNodes.indexOf(this)
    return i > 0 ? this.parentNode.childNodes[i - 1] ?? null : null
  }
  get isConnected(): boolean {
    let cur: FakeNode | null = this
    while (cur) {
      if (cur === this.ownerDocument.documentElement) return true
      cur = cur.parentNode
    }
    return false
  }
  get textContent(): string { return '' }
  set textContent(_: string) {}
}

class FakeText extends FakeNode {
  data: string
  constructor(data: string, doc: FakeDocument) {
    super(3, '#text', doc)
    this.data = data
  }
  get nodeValue(): string { return this.data }
  set nodeValue(value: string) { this.data = value }
  override get textContent(): string { return this.data }
  override set textContent(value: string) { this.data = value }
}

class FakeComment extends FakeNode {
  data: string
  constructor(data: string, doc: FakeDocument) {
    super(8, '#comment', doc)
    this.data = data
  }
}

class FakeElement extends FakeNode {
  tagName: string
  namespaceURI = 'http://www.w3.org/1999/xhtml'
  attrs = new Map<string, string>()
  style: Record<string, string> = {}
  tabIndex = 0
  disabled = false
  readOnly = false
  checked = false
  type = ''
  href = ''
  className = ''
  id = ''
  name = ''
  _value = ''

  constructor(tag: string, doc: FakeDocument) {
    const upper = tag.toUpperCase()
    super(1, upper, doc)
    this.tagName = upper
    if (upper === 'INPUT') this.type = 'text'
  }

  get value(): string { return this._value }
  set value(v: string) { this._value = String(v) }
  get defaultValue(): string { return this._value }
  set defaultValue(v: string) { this._value = String(v) }
  get length(): number { return this.tagName === 'SELECT' ? this.children.length : 0 }
  get options(): FakeElement[] { return this.tagName === 'SELECT' ? this.children : [] }
  selected = false
  defaultSelected = false
  selectionStart = 0
  selectionEnd = 0
  oninput: unknown = null
  onchange: unknown = null

  get children(): FakeElement[] {
    return this.childNodes.filter((n): n is FakeElement => n instanceof FakeElement)
  }

  override get textContent(): string {
    return this.childNodes.map((n) => n.textContent).join('')
  }
  override set textContent(value: string) {
    for (const child of this.childNodes) child.parentNode = null
    this.childNodes = value ? [new FakeText(value, this.ownerDocument)] : []
    if (this.childNodes[0]) this.childNodes[0].parentNode = this
  }

  appendChild<T extends FakeNode>(child: T): T {
    if (child.parentNode) child.parentNode.removeChild(child)
    child.parentNode = this
    this.childNodes.push(child)
    if (this.tagName === 'SELECT') this.syncSelectIndices()
    return child
  }

  private syncSelectIndices() {
    const opts = this.children
    for (let i = 0; i < opts.length; i++) (this as unknown as Record<number, FakeElement>)[i] = opts[i]
  }

  insertBefore<T extends FakeNode>(child: T, ref: FakeNode | null): T {
    if (!ref) return this.appendChild(child)
    if (child.parentNode) child.parentNode.removeChild(child)
    const idx = this.childNodes.indexOf(ref)
    if (idx < 0) return this.appendChild(child)
    child.parentNode = this
    this.childNodes.splice(idx, 0, child)
    return child
  }

  removeChild<T extends FakeNode>(child: T): T {
    const idx = this.childNodes.indexOf(child)
    if (idx >= 0) this.childNodes.splice(idx, 1)
    child.parentNode = null
    return child
  }

  setAttribute(name: string, value: string) {
    const s = String(value)
    this.attrs.set(name, s)
    if (name === 'id') this.id = s
    if (name === 'class') this.className = s
    if (name === 'href') this.href = s
    if (name === 'type') this.type = s
    if (name === 'name') this.name = s
    if (name === 'tabindex') this.tabIndex = Number(s)
    if (name === 'disabled') this.disabled = true
    if (name === 'readonly') this.readOnly = true
  }
  setAttributeNS(_ns: string | null, name: string, value: string) { this.setAttribute(name, value) }
  removeAttribute(name: string) {
    this.attrs.delete(name)
    if (name === 'id') this.id = ''
    if (name === 'class') this.className = ''
    if (name === 'disabled') this.disabled = false
    if (name === 'readonly') this.readOnly = false
  }
  getAttribute(name: string): string | null { return this.attrs.get(name) ?? null }
  hasAttribute(name: string): boolean { return this.attrs.has(name) }

  contains(other: FakeNode | null): boolean {
    let cur = other
    while (cur) {
      if (cur === this) return true
      cur = cur.parentNode
    }
    return false
  }

  focus() { this.ownerDocument.activeElement = this }
  blur() { if (this.ownerDocument.activeElement === this) this.ownerDocument.activeElement = this.ownerDocument.body }
  scrollIntoView() {}

  walk(): FakeElement[] {
    const out: FakeElement[] = []
    for (const child of this.children) out.push(child, ...child.walk())
    return out
  }

  querySelector(selector: string): FakeElement | null {
    if (selector === 'h1') return this.walk().find((el) => el.tagName === 'H1') ?? null
    if (selector === '[type="submit"]') return this.walk().find((el) => el.type === 'submit') ?? null
    return null
  }
  querySelectorAll(): FakeElement[] { return [] }

  dispatchBubbling(event: Event) {
    Object.defineProperty(event, 'target', { value: this, configurable: true })
    let cur: FakeNode | null = this
    while (cur) {
      Object.defineProperty(event, 'currentTarget', { value: cur, configurable: true })
      cur.dispatchEvent(event)
      cur = cur.parentNode
    }
  }

  click() {
    this.dispatchBubbling(new Event('click', { bubbles: true, cancelable: true }))
  }

  submit() {
    this.dispatchBubbling(new Event('submit', { bubbles: true, cancelable: true }))
  }

  attachEvent() {}
  detachEvent() {}

  setValueAndInput(next: string) {
    const prev = this._value
    const tracker = (this as unknown as { _valueTracker?: { setValue: (v: string) => void } })._valueTracker
    this.dispatchBubbling(new Event('focusin', { bubbles: true, cancelable: true }))
    this._value = next
    tracker?.setValue(prev)
    this.dispatchBubbling(new Event('input', { bubbles: true, cancelable: true }))
    this.dispatchBubbling(new Event('keyup', { bubbles: true, cancelable: true }))
    this.dispatchBubbling(new Event('change', { bubbles: true, cancelable: true }))
  }
}

class FakeDocument extends FakeNode {
  documentElement: FakeElement
  head: FakeElement
  body: FakeElement
  activeElement: FakeElement | null = null
  defaultView: Record<string, unknown> = {}
  oninput: unknown = null
  onchange: unknown = null

  constructor() {
    super(9, '#document', null as unknown as FakeDocument)
    this.ownerDocument = this
    this.documentElement = new FakeElement('html', this)
    this.head = new FakeElement('head', this)
    this.body = new FakeElement('body', this)
    this.documentElement.appendChild(this.head)
    this.documentElement.appendChild(this.body)
  }

  createElement(tag: string) { return new FakeElement(tag, this) }
  createElementNS(_ns: string, tag: string) { return new FakeElement(tag, this) }
  createTextNode(text: string) { return new FakeText(text, this) }
  createComment(text: string) { return new FakeComment(text, this) }
  getElementById(id: string) { return this.documentElement.walk().find((el) => el.id === id) ?? null }
  querySelector(selector: string) { return this.documentElement.querySelector(selector) }
  querySelectorAll() { return [] }
}

function setupDom(responder: (url: URL, init?: RequestInit) => Promise<Response>) {
  const doc = new FakeDocument()
  const container = doc.createElement('div')
  doc.body.appendChild(container)
  const win = Object.assign(new EventTarget(), {
    document: doc,
    Element: FakeElement,
    HTMLElement: FakeElement,
    HTMLInputElement: FakeElement,
    HTMLTextAreaElement: FakeElement,
    HTMLSelectElement: FakeElement,
    HTMLIFrameElement: class {},
    Node: FakeNode,
    CSS: { escape: (s: string) => s },
    location: new URL('http://localhost/agent?memory&view=people'),
    navigator: { onLine: true },
    getSelection: () => null,
    requestAnimationFrame: (cb: () => void) => setTimeout(cb, 0),
    cancelAnimationFrame: (id: ReturnType<typeof setTimeout>) => clearTimeout(id),
  })
  doc.defaultView = win
  const restore = replaceGlobals({
    window: win,
    document: doc,
    HTMLElement: FakeElement,
    HTMLInputElement: FakeElement,
    HTMLTextAreaElement: FakeElement,
    HTMLSelectElement: FakeElement,
    Element: FakeElement,
    Node: FakeNode,
    CSS: win.CSS,
    requestAnimationFrame: win.requestAnimationFrame,
    cancelAnimationFrame: win.cancelAnimationFrame,
    IS_REACT_ACT_ENVIRONMENT: true,
    fetch: (input: string, init?: RequestInit) => responder(new URL(input, 'http://localhost'), init),
  })
  const root = createRoot(container as unknown as Element)
  const flush = (ms = 15) => act(async () => { await new Promise((r) => setTimeout(r, ms)) })
  const buttonByText = (text: string) => {
    const found = container.walk().find((el) => el.tagName === 'BUTTON' && el.textContent.trim() === text)
    if (!found) throw new Error(`button not found: ${text}`)
    return found
  }
  const hasButton = (text: string) =>
    container.walk().some((el) => el.tagName === 'BUTTON' && el.textContent.trim() === text)
  return { doc, container, root, flush, buttonByText, hasButton, restore }
}

const samplePerson = (overrides: Partial<PersonRecord> = {}): PersonRecord => {
  const base: PersonRecord = {
    id: 'per_alpha001',
    display_name: 'Synth Alpha',
    aliases: ['Al'],
    birthday_month: 4,
    birthday_day: 12,
    birthday_year: null,
    last_contact_at: '2026-12-18T17:00:00.000+00:00',
    last_contact_date: '2026-12-18',
    last_contact_source: 'imessage',
    contact_interval_days: 30,
    active_commitments: 1,
    created_at: '2026-12-01T12:00:00.000+00:00',
    updated_at: '2026-12-18T17:00:00.000+00:00',
    version: 1,
    ...overrides,
  }
  if (overrides.last_contact_at === null && overrides.last_contact_date === undefined) {
    base.last_contact_date = null
  }
  return base
}

const sampleDetail = (overrides: Partial<PersonDetail> = {}): PersonDetail => ({
  ...samplePerson(overrides),
  commitments: [],
  commitments_truncated: false,
  today: '2026-12-21',
  ...overrides,
})

const sampleCommitment = (overrides: Partial<CommitmentRecord> = {}): CommitmentRecord => {
  const base: CommitmentRecord = {
    id: 'cmt_alpha001',
    person_id: 'per_alpha001',
    person_name: 'Synth Alpha',
    direction: 'operator_to_person',
    summary: 'Send the draft outline',
    due_at: null,
    due_date: null,
    due_time: null,
    review_on: '2026-12-22',
    status: 'active',
    source_channel: 'imessage',
    source_event_id: 'ev_101',
    completed_at: null,
    created_at: '2026-12-15T12:00:00.000+00:00',
    updated_at: '2026-12-15T12:00:00.000+00:00',
    version: 1,
    ...overrides,
  }
  if (overrides.due_at && overrides.due_date === undefined) {
    base.due_date = overrides.due_at.slice(0, 10)
    base.due_time = '12:00'
  }
  return base
}

const emptyDue = (today = '2026-12-21', totalPeople = 1, totalActiveCommitments = 1) => ({
  today,
  total_people: totalPeople,
  total_active_commitments: totalActiveCommitments,
  people_alerts: [],
  commitments: [],
})

// ---- Pure patch diffing, validation, and host-date schedule invariants -------------------------------------------

test('patch diffing preserves untouched last_contact_source, enforces undated review_on and birthday/control rules', () => {
  const person = samplePerson()
  const patchRes = buildPersonUpdatePatch({ ...personToDraft(person), displayName: 'Synth Alpha Updated' }, person)
  expect(patchRes.ok).toBe(true)
  if (patchRes.ok) {
    expect(patchRes.patch).toEqual({ display_name: 'Synth Alpha Updated' })
    expect('last_contact_at' in patchRes.patch).toBe(false)
    expect('last_contact_date' in patchRes.patch).toBe(false)
  }

  expect(buildPersonUpdatePatch({ ...personToDraft(person), birthdayMonth: '2', birthdayDay: '29', birthdayYear: '' }, person).ok).toBe(true)
  expect(buildPersonUpdatePatch({ ...personToDraft(person), birthdayMonth: '2', birthdayDay: '29', birthdayYear: '2001' }, person).ok).toBe(false)
  expect(buildPersonUpdatePatch({ ...personToDraft(person), birthdayMonth: '4', birthdayDay: '', birthdayYear: '' }, person).ok).toBe(false)
  expect(buildPersonUpdatePatch({ ...personToDraft(person), displayName: 'Bad\u200BName' }, person).ok).toBe(false)

  const undated = sampleCommitment({ due_at: null, due_date: null, due_time: null, review_on: '2026-12-22' })
  expect(buildCommitmentUpdatePatch({ ...commitmentToDraft(undated), reviewOn: '' }, undated).ok).toBe(false)
  const cancelUndated = buildCommitmentUpdatePatch({ ...commitmentToDraft(undated), reviewOn: '', cancel: true }, undated)
  expect(cancelUndated.ok).toBe(true)
  if (cancelUndated.ok) expect(cancelUndated.patch.status).toBe('canceled')

  expect(validateSnoozeDays('0').ok).toBe(false)
  expect(validateSnoozeDays('366').ok).toBe(false)
  expect(validateSnoozeDays('7')).toEqual({ ok: true, days: 7 })
})

test('host-date calendar schedule math, leap-day policy, cadence bounds, and URL routing are browser-TZ independent', () => {
  expect(parseMemoryView(new URLSearchParams('memory'))).toBe('saved')
  expect(parseMemoryView(new URLSearchParams('memory&view=people'))).toBe('people')
  expect(parseMemoryView(new URLSearchParams('memory=pipeline'))).toBe('pipeline')
  expect(parseMemoryView(new URLSearchParams('memory=prompt'))).toBe('pipeline')
  expect(memoryUrl({ view: 'saved', group: 'people' })).toBe('/agent?memory&group=people')
  expect(memoryUrl({ view: 'people', person: 'per_1', q: 'alex' })).toBe('/agent?memory&view=people&person=per_1&q=alex')

  expect(daysUntilBirthday(2, 29, '2026-02-28')).toBe(1)
  expect(snoozeTargetDate(7, '2026-12-21')).toBe('2026-12-28')
  expect(snoozeTargetDate(7, undefined)).toBe('')

  expect(cadenceStatus('2026-12-18', 7, '2026-12-21').state).toBe('ok')
  expect(cadenceStatus('2026-12-14', 7, '2026-12-21').state).toBe('lapsed')
  expect(cadenceStatus('2026-12-01', 25, '2026-12-21').state).toBe('soon')

  expect(commitmentScheduleInfo({ due_date: null, review_on: '2026-12-21', status: 'active' }, '2026-12-21').urgent).toBe(true)
  expect(commitmentScheduleInfo({ due_date: null, review_on: '2026-12-28', status: 'active' }, '2026-12-21').urgent).toBe(false)
})

// ---- Finding 1: UnknownWrite committed-but-response-lost regressions on both create families ---------------------

test('PersonForm create UnknownWrite after commit preserves draft, blocks duplicate create until authoritative refresh + check', async () => {
  const committed = samplePerson({ id: 'per_committed_1', display_name: 'Synth Committed', version: 1 })
  let postCount = 0
  let listCalls = 0
  let parentNotified = 0
  let openedExisting: PersonRecord | undefined

  const dom = setupDom(async (url, init) => {
    if (init?.method === 'POST' && url.pathname === '/agent/api/people') {
      postCount++
      return new Response('bad gateway', { status: 502 })
    }
    if ((!init?.method || init.method === 'GET') && url.pathname === '/agent/api/people') {
      listCalls++
      // First reconciliation refresh fails -> operator cannot distinguish, so create must stay blocked without unlock.
      if (listCalls === 1) return Response.json({ code: 'database_busy', detail: 'busy' }, { status: 503 })
      return Response.json({ people: [committed], total: 1, limit: 100, offset: 0, next_offset: null, today: '2026-12-21' })
    }
    throw new Error(`unexpected ${init?.method ?? 'GET'} ${url.pathname}`)
  })

  try {
    await act(async () => {
      dom.root.render(createElement(PersonForm, {
        mode: 'create',
        hostToday: '2026-12-21',
        onSaved: () => {},
        onUnknownWrite: () => { parentNotified++ },
        onOpenExisting: (existing) => { openedExisting = existing },
        onCancel: () => {},
      }))
    })
    await dom.flush()

    const nameInput = dom.container.walk().find((el) => el.tagName === 'INPUT' && el.type === 'text')!
    await act(async () => { nameInput.setValueAndInput('Synth Committed') })
    const form = dom.container.walk().find((el) => el.tagName === 'FORM')!
    await act(async () => { form.submit() })
    await dom.flush()

    // Draft preserved, parent notified, authoritative refresh attempted, submit disabled, NO unlock button while refresh failed.
    expect(postCount).toBe(1)
    expect(parentNotified).toBe(1)
    expect(listCalls).toBe(1)
    expect(nameInput.value).toBe('Synth Committed')
    const submitBtn = dom.container.walk().find((el) => el.tagName === 'BUTTON' && el.type === 'submit')!
    expect(submitBtn.disabled).toBe(true)
    expect(dom.hasButton('i checked people — allow new create')).toBe(false)
    expect(dom.hasButton('retry refresh')).toBe(true)

    // Re-submitting while refresh failed must NOT issue a duplicate POST.
    await act(async () => { form.submit() })
    await dom.flush()
    expect(postCount).toBe(1)

    // Retry authoritative refresh -> discovers the already-committed server record!
    await act(async () => { dom.buttonByText('retry refresh').click() })
    await dom.flush()

    expect(listCalls).toBe(2)
    expect(nameInput.value).toBe('Synth Committed')
    expect(dom.container.textContent).toContain('found 1 matching person already saved')
    expect(dom.container.textContent).toContain('Synth Committed')
    // Submit STILL disabled until operator explicitly acknowledges!
    expect(submitBtn.disabled).toBe(true)
    await act(async () => { form.submit() })
    await dom.flush()
    expect(postCount).toBe(1)

    // Operator can open the existing committed record directly without duplicating.
    await act(async () => { dom.buttonByText('open “Synth Committed”').click() })
    expect(openedExisting?.id).toBe(committed.id)

    // Explicit acknowledgement unlocks new create only after authoritative refresh succeeded.
    await act(async () => { dom.buttonByText('i checked people — allow new create').click() })
    await dom.flush()
    expect(submitBtn.disabled).toBe(false)
  } finally {
    await act(async () => dom.root.unmount())
    dom.restore()
  }
})

test('CommitmentForm create UnknownWrite after malformed 201 commit preserves draft, blocks duplicate POST, and reconciles commitments', async () => {
  const committed = sampleCommitment({ id: 'cmt_committed_1', summary: 'Follow up with vendor', version: 1 })
  let postCount = 0
  let listCalls = 0
  let parentNotified = 0

  const dom = setupDom(async (url, init) => {
    if (init?.method === 'POST' && url.pathname === '/agent/api/commitments') {
      postCount++
      // Committed on server, then response body was malformed (version 0 fails validation -> UnknownWrite).
      return Response.json({ ...committed, version: 0 }, { status: 201 })
    }
    if ((!init?.method || init.method === 'GET') && url.pathname === '/agent/api/commitments') {
      listCalls++
      if (listCalls === 1) return new Response('gateway timeout', { status: 504 })
      return Response.json({ commitments: [committed], total: 1, limit: 100, offset: 0, next_offset: null, today: '2026-12-21' })
    }
    throw new Error(`unexpected ${init?.method ?? 'GET'} ${url.pathname}`)
  })

  try {
    await act(async () => {
      dom.root.render(createElement(CommitmentForm, {
        mode: 'create',
        personId: committed.person_id,
        personName: committed.person_name,
        hostToday: '2026-12-21',
        onSaved: () => {},
        onUnknownWrite: () => { parentNotified++ },
        onCancel: () => {},
      }))
    })
    await dom.flush()

    const summaryField = dom.container.walk().find((el) => el.tagName === 'TEXTAREA')!
    await act(async () => { summaryField.setValueAndInput('Follow up with vendor') })
    const form = dom.container.walk().find((el) => el.tagName === 'FORM')!
    await act(async () => { form.submit() })
    await dom.flush()

    expect(postCount).toBe(1)
    expect(parentNotified).toBe(1)
    expect(listCalls).toBe(1)
    expect(summaryField.value).toBe('Follow up with vendor')
    const submitBtn = dom.container.walk().find((el) => el.tagName === 'BUTTON' && el.type === 'submit')!
    expect(submitBtn.disabled).toBe(true)
    expect(dom.hasButton('i checked commitments — allow new create')).toBe(false)

    // Re-submitting while unconfirmed must not send a duplicate POST.
    await act(async () => { form.submit() })
    await dom.flush()
    expect(postCount).toBe(1)

    // Retry refresh succeeds and reveals the already-committed commitment.
    await act(async () => { dom.buttonByText('retry refresh').click() })
    await dom.flush()
    expect(listCalls).toBe(2)
    expect(dom.container.textContent).toContain('found 1 matching commitment already saved')
    expect(dom.container.textContent).toContain('Follow up with vendor')
    expect(submitBtn.disabled).toBe(true)

    // Only explicit operator confirmation after refresh re-enables create.
    await act(async () => { dom.buttonByText('i checked commitments — allow new create').click() })
    await dom.flush()
    expect(submitBtn.disabled).toBe(false)
  } finally {
    await act(async () => dom.root.unmount())
    dom.restore()
  }
})

// ---- Finding 2: Host calendar dates across opposite cross-date browser timezones ---------------------------------

test('date-only person last contact and commitment due preserve selected host date across Kiritimati→NY and Honolulu→Auckland', async () => {
  const origTz = process.env.TZ

  const cases: { browserTz: string; hostToday: string; serverLastContactAt: string; serverLastContactDate: string }[] = [
    // Browser UTC+14 sees 2026-12-21T02:00Z as Dec 21, while host NY (UTC-5) sees Dec 20.
    { browserTz: 'Pacific/Kiritimati', hostToday: '2026-12-20', serverLastContactAt: '2026-12-21T02:00:00.000+00:00', serverLastContactDate: '2026-12-20' },
    // Browser UTC-10 sees 2026-12-21T12:00Z as Dec 21, while host Auckland (UTC+13) sees Dec 22.
    { browserTz: 'Pacific/Honolulu', hostToday: '2026-12-22', serverLastContactAt: '2026-12-21T12:00:00.000+00:00', serverLastContactDate: '2026-12-22' },
  ]

  try {
    for (const tc of cases) {
      process.env.TZ = tc.browserTz
      let personCreateBody: Record<string, unknown> | undefined
      let personPatchBody: Record<string, unknown> | undefined
      let cmtCreateBody: Record<string, unknown> | undefined

      const dom = setupDom(async (url, init) => {
        if (init?.method === 'POST' && url.pathname === '/agent/api/people') {
          personCreateBody = JSON.parse(String(init.body)) as Record<string, unknown>
          return Response.json(samplePerson({ last_contact_date: '2026-12-21' }), { status: 201 })
        }
        if (init?.method === 'PATCH' && url.pathname === '/agent/api/people/per_tz') {
          personPatchBody = JSON.parse(String(init.body)) as Record<string, unknown>
          return Response.json(samplePerson({ id: 'per_tz', version: 2, display_name: 'Renamed', last_contact_at: tc.serverLastContactAt, last_contact_date: tc.serverLastContactDate }))
        }
        if (init?.method === 'POST' && url.pathname === '/agent/api/commitments') {
          cmtCreateBody = JSON.parse(String(init.body)) as Record<string, unknown>
          return Response.json(sampleCommitment({ due_at: '2026-12-21T17:00:00.000+00:00', due_date: '2026-12-21', due_time: '12:00' }), { status: 201 })
        }
        throw new Error(`unexpected ${init?.method ?? 'GET'} ${url.pathname}`)
      })

      try {
        // 1. Person create sends explicit date-only last_contact_date (never browser-local noon ISO).
        await act(async () => {
          dom.root.render(createElement(PersonForm, { key: 'create-person', mode: 'create', hostToday: tc.hostToday, onSaved: () => {}, onCancel: () => {} }))
        })
        await dom.flush()
        const nameInput = dom.container.walk().find((el) => el.tagName === 'INPUT' && el.type === 'text')!
        const contactDateInput = dom.container.walk().find((el) => el.tagName === 'INPUT' && el.type === 'date')!
        await act(async () => { dom.buttonByText('today').click() })
        expect(contactDateInput.value).toBe(tc.hostToday)
        await act(async () => {
          nameInput.setValueAndInput('Date Check')
          contactDateInput.setValueAndInput('2026-12-21')
        })
        await act(async () => { dom.container.walk().find((el) => el.tagName === 'FORM')!.submit() })
        await dom.flush()
        expect(personCreateBody).toEqual({ display_name: 'Date Check', last_contact_date: '2026-12-21' })

        // 2. Person edit initializes from authoritative server last_contact_date and omits it when untouched.
        const existing = samplePerson({
          id: 'per_tz',
          display_name: 'Original',
          last_contact_at: tc.serverLastContactAt,
          last_contact_date: tc.serverLastContactDate,
          last_contact_source: 'imessage',
        })
        await act(async () => {
          dom.root.render(createElement(PersonForm, { key: 'edit-person', mode: 'edit', person: existing, hostToday: tc.hostToday, onSaved: () => {}, onCancel: () => {} }))
        })
        await dom.flush()
        const editDateInput = dom.container.walk().find((el) => el.tagName === 'INPUT' && el.type === 'date')!
        expect(editDateInput.value).toBe(tc.serverLastContactDate)
        const editNameInput = dom.container.walk().find((el) => el.tagName === 'INPUT' && el.value === 'Original')!
        await act(async () => { editNameInput.setValueAndInput('Renamed') })
        await act(async () => { dom.container.walk().find((el) => el.tagName === 'FORM')!.submit() })
        await dom.flush()
        expect(personPatchBody).toEqual({ expected_version: 1, display_name: 'Renamed' })

        // 3. Commitment create with date-only due sends explicit due_date (no due_time, no browser-local ISO).
        await act(async () => {
          dom.root.render(createElement(CommitmentForm, {
            mode: 'create',
            personId: 'per_alpha001',
            personName: 'Synth Alpha',
            hostToday: tc.hostToday,
            onSaved: () => {},
            onCancel: () => {},
          }))
        })
        await dom.flush()
        const summaryField = dom.container.walk().find((el) => el.tagName === 'TEXTAREA')!
        const dueDateInput = dom.container.walk().find((el) => el.tagName === 'INPUT' && el.type === 'date')!
        await act(async () => {
          summaryField.setValueAndInput('Submit quarterly packet')
          dueDateInput.setValueAndInput('2026-12-21')
        })
        await act(async () => { dom.container.walk().find((el) => el.tagName === 'FORM')!.submit() })
        await dom.flush()
        expect(cmtCreateBody).toEqual({
          person_id: 'per_alpha001',
          direction: 'operator_to_person',
          summary: 'Submit quarterly packet',
          due_date: '2026-12-21',
        })
      } finally {
        await act(async () => dom.root.unmount())
        dom.restore()
      }
    }
  } finally {
    if (origTz === undefined) delete process.env.TZ
    else process.env.TZ = origTz
  }
})

// ---- Finding 3: Due soon completeness past index 100 and never labeling partial/failed set complete --------------

test('PeopleOverview surfaces urgent person and commitment past index 100 via /people/due and never labels failed/partial set complete', async () => {
  const first100People = Array.from({ length: 100 }, (_, i) => samplePerson({
    id: `per_${String(i).padStart(3, '0')}`,
    display_name: `Person ${String(i).padStart(3, '0')}`,
    birthday_month: null,
    birthday_day: null,
    contact_interval_days: null,
    last_contact_at: null,
    last_contact_date: null,
    last_contact_source: null,
    active_commitments: 0,
  }))
  const lapsedPerson = samplePerson({
    id: 'per_104',
    display_name: 'Zoe Lapsed',
    birthday_month: null,
    birthday_day: null,
    last_contact_at: '2026-10-01T17:00:00.000+00:00',
    last_contact_date: '2026-10-01',
    last_contact_source: 'operator',
    contact_interval_days: 30,
    active_commitments: 0,
  })
  const first100Commitments = Array.from({ length: 100 }, (_, i) => sampleCommitment({
    id: `cmt_${String(i).padStart(3, '0')}`,
    summary: `Future item ${i}`,
    due_at: '2027-06-15T17:00:00.000+00:00',
    due_date: '2027-06-15',
    due_time: '12:00',
    review_on: null,
  }))
  const overdueCommitment = sampleCommitment({
    id: 'cmt_104',
    person_id: lapsedPerson.id,
    person_name: lapsedPerson.display_name,
    summary: 'Overdue review past index 100',
    due_at: null,
    due_date: null,
    due_time: null,
    review_on: '2026-12-19',
  })

  let failDue = false
  const dom = setupDom(async (url) => {
    if (url.pathname === '/agent/api/people/due') {
      if (failDue) return Response.json({ code: 'database_busy', detail: 'busy' }, { status: 503 })
      return Response.json({
        today: '2026-12-21',
        total_people: 105,
        total_active_commitments: 105,
        people_alerts: [{
          kind: 'cadence',
          days_until: -51,
          person_id: lapsedPerson.id,
          display_name: lapsedPerson.display_name,
          aliases: [],
          birthday_month: null,
          birthday_day: null,
          contact_interval_days: 30,
          last_contact_date: '2026-10-01',
        }],
        commitments: [overdueCommitment],
      })
    }
    if (url.pathname === '/agent/api/people') {
      return Response.json({ people: first100People, total: 105, limit: 100, offset: 0, next_offset: 100, today: '2026-12-21' })
    }
    if (url.pathname === '/agent/api/commitments') {
      return Response.json({ commitments: first100Commitments, total: 105, limit: 100, offset: 0, next_offset: 100, today: '2026-12-21' })
    }
    throw new Error(`unexpected GET ${url.pathname}`)
  })

  const router = createMemoryRouter(
    [{ path: '/agent', element: createElement(AgentMemory) }],
    { initialEntries: ['/agent?memory&view=people'] },
  )

  try {
    await act(async () => dom.root.render(createElement(RouterProvider, { router })))
    await dom.flush()

    const text = dom.container.textContent
    expect(text).toContain('Zoe Lapsed')
    expect(text).toContain('Overdue review past index 100')
    expect(text).not.toContain('nothing due soon across')
  } finally {
    await act(async () => dom.root.unmount())
    router.dispose()
    dom.restore()
  }

  // When /people/due fails while page-1 lists load, UI must surface an alert and never claim "nothing due soon".
  failDue = true
  const domFail = setupDom(async (url) => {
    if (url.pathname === '/agent/api/people/due') {
      return Response.json({ code: 'database_busy', detail: 'busy' }, { status: 503 })
    }
    if (url.pathname === '/agent/api/people') {
      return Response.json({ people: first100People.slice(0, 10), total: 10, limit: 100, offset: 0, next_offset: null, today: '2026-12-21' })
    }
    if (url.pathname === '/agent/api/commitments') {
      return Response.json({ commitments: first100Commitments, total: 105, limit: 100, offset: 0, next_offset: 100, today: '2026-12-21' })
    }
    throw new Error(`unexpected GET ${url.pathname}`)
  })
  const routerFail = createMemoryRouter(
    [{ path: '/agent', element: createElement(AgentMemory) }],
    { initialEntries: ['/agent?memory&view=people'] },
  )
  try {
    await act(async () => domFail.root.render(createElement(RouterProvider, { router: routerFail })))
    await domFail.flush()
    const text = domFail.container.textContent
    expect(text).not.toContain('nothing due soon across')
    expect(text).toContain('the local store is busy right now')
  } finally {
    await act(async () => domFail.root.unmount())
    routerFail.dispose()
    domFail.restore()
  }
})

// ---- Finding 4: Shared paged-read abort/generation guard + CAS conflict flows + store separation -----------------

test('PeopleOverview shared paginated read aborts delayed load-more when commitment filter changes', async () => {
  const delayedMore = Promise.withResolvers<Response>()
  let moreSignal: AbortSignal | undefined
  const active1 = sampleCommitment({ id: 'cmt_a1', summary: 'Active page 1', status: 'active' })
  const active2 = sampleCommitment({ id: 'cmt_a2', summary: 'Active stale page 2', status: 'active' })
  const completed1 = sampleCommitment({
    id: 'cmt_c1',
    summary: 'Completed only row',
    status: 'completed',
    completed_at: '2026-12-20T17:00:00.000+00:00',
  })

  const dom = setupDom(async (url, init) => {
    if (url.pathname === '/agent/api/people/due') return Response.json(emptyDue('2026-12-21', 1, 2))
    if (url.pathname === '/agent/api/people') {
      return Response.json({ people: [samplePerson()], total: 1, limit: 100, offset: 0, next_offset: null, today: '2026-12-21' })
    }
    if (url.pathname === '/agent/api/commitments') {
      const status = url.searchParams.get('status')
      const offset = Number(url.searchParams.get('offset') ?? '0')
      if (status === 'active' && offset === 0) {
        return Response.json({ commitments: [active1], total: 2, limit: 100, offset: 0, next_offset: 1, today: '2026-12-21' })
      }
      if (status === 'active' && offset === 1) {
        moreSignal = init?.signal ?? undefined
        return delayedMore.promise
      }
      if (status === 'completed' && offset === 0) {
        return Response.json({ commitments: [completed1], total: 1, limit: 100, offset: 0, next_offset: null, today: '2026-12-21' })
      }
    }
    throw new Error(`unexpected GET ${url.pathname}${url.search}`)
  })

  const router = createMemoryRouter(
    [{ path: '/agent', element: createElement(AgentMemory) }],
    { initialEntries: ['/agent?memory&view=people'] },
  )

  try {
    await act(async () => dom.root.render(createElement(RouterProvider, { router })))
    await dom.flush()

    // Start load-more on active commitments, then immediately switch filter to completed.
    await act(async () => { dom.buttonByText('load more commitments (1 of 2)').click() })
    await act(async () => { dom.buttonByText('completed').click() })
    await dom.flush()

    expect(moreSignal?.aborted).toBe(true)
    // Even if the stale promise resolves late, it must not contaminate completed commitments.
    delayedMore.resolve(Response.json({ commitments: [active2], total: 2, limit: 100, offset: 1, next_offset: null, today: '2026-12-21' }))
    await dom.flush()

    const text = dom.container.textContent
    expect(text).toContain('Completed only row')
    expect(text).not.toContain('Active stale page 2')
  } finally {
    await act(async () => dom.root.unmount())
    router.dispose()
    dom.restore()
  }
})

test('PersonForm CAS conflict reloads v2, preserves draft, retries with expected_version 2, and supports 404 gone recreate', async () => {
  const v1 = samplePerson({ version: 1, display_name: 'Synth Alpha', contact_interval_days: 30 })
  const v2 = samplePerson({ version: 2, display_name: 'Synth Alpha', contact_interval_days: 60 })
  const v3 = samplePerson({ version: 3, display_name: 'Synth Alpha Revised', contact_interval_days: 30 })
  const patchCalls: Record<string, unknown>[] = []
  let saved: PersonRecord | undefined

  const dom = setupDom(async (url, init) => {
    if (init?.method === 'PATCH' && url.pathname === `/agent/api/people/${v1.id}`) {
      const body = JSON.parse(String(init.body)) as Record<string, unknown>
      patchCalls.push(body)
      if (body.expected_version === 1) {
        return Response.json({ code: 'conflict', detail: 'Person record is at version 2; read it again.' }, { status: 409 })
      }
      return Response.json(v3)
    }
    if ((!init?.method || init.method === 'GET') && url.pathname === `/agent/api/people/${v1.id}`) {
      return Response.json(sampleDetail(v2))
    }
    throw new Error(`unexpected ${init?.method ?? 'GET'} ${url.pathname}`)
  })

  try {
    await act(async () => {
      dom.root.render(createElement(PersonForm, {
        mode: 'edit',
        person: v1,
        hostToday: '2026-12-21',
        onSaved: (record) => { saved = record },
        onCancel: () => {},
      }))
    })
    await dom.flush()

    const nameInput = dom.container.walk().find((el) => el.tagName === 'INPUT' && el.value === 'Synth Alpha')!
    await act(async () => { nameInput.setValueAndInput('Synth Alpha Revised') })
    const form = dom.container.walk().find((el) => el.tagName === 'FORM')!
    await act(async () => { form.submit() })
    await dom.flush()

    expect(nameInput.value).toBe('Synth Alpha Revised')
    expect(dom.container.textContent).toContain('now v2')
    expect(dom.buttonByText('save again')).toBeDefined()

    await act(async () => { form.submit() })
    await dom.flush()
    expect(patchCalls).toEqual([
      { expected_version: 1, display_name: 'Synth Alpha Revised' },
      { expected_version: 2, display_name: 'Synth Alpha Revised', contact_interval_days: 30 },
    ])
    expect(saved?.version).toBe(3)
  } finally {
    await act(async () => dom.root.unmount())
    dom.restore()
  }

  // 409 followed by 404 keeps draft and permits creating as a new person.
  let recreatedBody: Record<string, unknown> | undefined
  const domGone = setupDom(async (url, init) => {
    if (init?.method === 'PATCH' && url.pathname === `/agent/api/people/${v1.id}`) {
      return Response.json({ code: 'conflict', detail: 'conflict' }, { status: 409 })
    }
    if ((!init?.method || init.method === 'GET') && url.pathname === `/agent/api/people/${v1.id}`) {
      return Response.json({ code: 'not_found', detail: 'Person record not found.' }, { status: 404 })
    }
    if (init?.method === 'POST' && url.pathname === '/agent/api/people') {
      recreatedBody = JSON.parse(String(init.body)) as Record<string, unknown>
      return Response.json(samplePerson({ id: 'per_new', display_name: 'Synth Recreated' }), { status: 201 })
    }
    throw new Error(`unexpected ${init?.method ?? 'GET'} ${url.pathname}`)
  })
  try {
    await act(async () => {
      domGone.root.render(createElement(PersonForm, { mode: 'edit', person: v1, hostToday: '2026-12-21', onSaved: () => {}, onCancel: () => {} }))
    })
    await domGone.flush()
    const nameInput = domGone.container.walk().find((el) => el.tagName === 'INPUT' && el.value === 'Synth Alpha')!
    await act(async () => { nameInput.setValueAndInput('Synth Recreated') })
    const form = domGone.container.walk().find((el) => el.tagName === 'FORM')!
    await act(async () => { form.submit() })
    await domGone.flush()
    expect(domGone.buttonByText('create as new person')).toBeDefined()
    await act(async () => { form.submit() })
    await domGone.flush()
    expect(recreatedBody?.display_name).toBe('Synth Recreated')
  } finally {
    await act(async () => domGone.root.unmount())
    domGone.restore()
  }
})

test('CommitmentForm and SnoozeForm preserve draft on 409 CAS conflict, lock on concurrent completion, and retry at v2', async () => {
  // 1. Active 409 -> reload v2 -> retry PATCH with expected_version 2.
  const v1 = sampleCommitment({ version: 1, summary: 'Send outline', review_on: '2026-12-22' })
  const v2 = sampleCommitment({ version: 2, summary: 'Send outline', review_on: '2026-12-29' })
  const v3 = sampleCommitment({ version: 3, summary: 'Send final outline', review_on: '2026-12-22' })
  const patchCalls: Record<string, unknown>[] = []
  let saved: CommitmentRecord | undefined

  const domEdit = setupDom(async (url, init) => {
    if (init?.method === 'PATCH' && url.pathname === `/agent/api/commitments/${v1.id}`) {
      const body = JSON.parse(String(init.body)) as Record<string, unknown>
      patchCalls.push(body)
      if (body.expected_version === 1) return Response.json({ code: 'conflict', detail: 'stale' }, { status: 409 })
      return Response.json(v3)
    }
    if ((!init?.method || init.method === 'GET') && url.pathname === `/agent/api/commitments/${v1.id}`) {
      return Response.json(v2)
    }
    throw new Error(`unexpected ${init?.method ?? 'GET'} ${url.pathname}`)
  })
  try {
    await act(async () => {
      domEdit.root.render(createElement(CommitmentForm, {
        mode: 'edit',
        personId: v1.person_id,
        personName: v1.person_name,
        commitment: v1,
        hostToday: '2026-12-21',
        onSaved: (record) => { saved = record },
        onCancel: () => {},
      }))
    })
    await domEdit.flush()
    const summaryField = domEdit.container.walk().find((el) => el.tagName === 'TEXTAREA' && el.value === 'Send outline')!
    await act(async () => { summaryField.setValueAndInput('Send final outline') })
    const form = domEdit.container.walk().find((el) => el.tagName === 'FORM')!
    await act(async () => { form.submit() })
    await domEdit.flush()
    expect(summaryField.value).toBe('Send final outline')
    expect(domEdit.buttonByText('save again')).toBeDefined()
    await act(async () => { form.submit() })
    await domEdit.flush()
    expect(patchCalls).toEqual([
      { expected_version: 1, summary: 'Send final outline' },
      { expected_version: 2, summary: 'Send final outline', review_on: '2026-12-22' },
    ])
    expect(saved?.version).toBe(3)
  } finally {
    await act(async () => domEdit.root.unmount())
    domEdit.restore()
  }

  // 2. Concurrent completion locks edit submit while keeping draft visible.
  const v2Completed = sampleCommitment({ version: 2, status: 'completed', completed_at: '2026-12-21T16:00:00.000+00:00', summary: 'Send outline' })
  const domLock = setupDom(async (url, init) => {
    if (init?.method === 'PATCH' && url.pathname === `/agent/api/commitments/${v1.id}`) {
      return Response.json({ code: 'conflict', detail: 'stale' }, { status: 409 })
    }
    if ((!init?.method || init.method === 'GET') && url.pathname === `/agent/api/commitments/${v1.id}`) {
      return Response.json(v2Completed)
    }
    throw new Error(`unexpected ${init?.method ?? 'GET'} ${url.pathname}`)
  })
  try {
    await act(async () => {
      domLock.root.render(createElement(CommitmentForm, {
        mode: 'edit',
        personId: v1.person_id,
        personName: v1.person_name,
        commitment: v1,
        hostToday: '2026-12-21',
        onSaved: () => {},
        onCancel: () => {},
      }))
    })
    await domLock.flush()
    const summaryField = domLock.container.walk().find((el) => el.tagName === 'TEXTAREA' && el.value === 'Send outline')!
    await act(async () => { summaryField.setValueAndInput('Draft kept after lock') })
    await act(async () => { domLock.container.walk().find((el) => el.tagName === 'FORM')!.submit() })
    await domLock.flush()
    expect(summaryField.value).toBe('Draft kept after lock')
    expect(domLock.container.textContent).toContain('now completed (v2)')
    expect(domLock.container.walk().some((el) => el.tagName === 'BUTTON' && el.type === 'submit')).toBe(false)
  } finally {
    await act(async () => domLock.root.unmount())
    domLock.restore()
  }

  // 3. SnoozeForm preserves chosen days on 409 and previews hostToday + days.
  const snoozeCalls: Record<string, unknown>[] = []
  const domSnooze = setupDom(async (url, init) => {
    if (init?.method === 'PATCH' && url.pathname === `/agent/api/commitments/${v1.id}`) {
      const body = JSON.parse(String(init.body)) as Record<string, unknown>
      snoozeCalls.push(body)
      if (body.expected_version === 1) return Response.json({ code: 'conflict', detail: 'stale' }, { status: 409 })
      return Response.json(sampleCommitment({ version: 3, review_on: '2027-01-04' }))
    }
    if ((!init?.method || init.method === 'GET') && url.pathname === `/agent/api/commitments/${v1.id}`) {
      return Response.json(v2)
    }
    throw new Error(`unexpected ${init?.method ?? 'GET'} ${url.pathname}`)
  })
  try {
    await act(async () => {
      domSnooze.root.render(createElement(SnoozeForm, {
        commitment: v1,
        hostToday: '2026-12-21',
        onSaved: () => {},
        onCancel: () => {},
      }))
    })
    await domSnooze.flush()
    await act(async () => { domSnooze.buttonByText('+14d').click() })
    expect(domSnooze.container.textContent).toContain('Jan 4, 2027')
    const form = domSnooze.container.walk().find((el) => el.tagName === 'FORM')!
    await act(async () => { form.submit() })
    await domSnooze.flush()
    expect(domSnooze.buttonByText('snooze again')).toBeDefined()
    await act(async () => { form.submit() })
    await domSnooze.flush()
    expect(snoozeCalls).toEqual([
      { expected_version: 1, snooze_days: 14 },
      { expected_version: 2, snooze_days: 14 },
    ])
  } finally {
    await act(async () => domSnooze.root.unmount())
    domSnooze.restore()
  }
})

test('AgentMemory people view loads independently of zeta memory, renders store separation, and handles complete 409 CAS conflict', async () => {
  let memoryApiCalls = 0
  const p = samplePerson()
  const c1 = sampleCommitment({ version: 1, status: 'active' })
  const c2Completed = sampleCommitment({ version: 2, status: 'completed', completed_at: '2026-12-21T16:00:00.000+00:00' })
  let completed = false

  const dom = setupDom(async (url, init) => {
    if (url.pathname.startsWith('/agent/api/memory')) {
      memoryApiCalls++
      return Response.json({ code: 'engine_unavailable', detail: 'zeta offline' }, { status: 503 })
    }
    if (url.pathname === '/agent/api/people/due') return Response.json(emptyDue('2026-12-21', 1, completed ? 0 : 1))
    if (url.pathname === '/agent/api/people') {
      return Response.json({ people: [p], total: 1, limit: 100, offset: 0, next_offset: null, today: '2026-12-21' })
    }
    if (url.pathname === '/agent/api/commitments') {
      return Response.json({ commitments: completed ? [] : [c1], total: completed ? 0 : 1, limit: 100, offset: 0, next_offset: null, today: '2026-12-21' })
    }
    if (init?.method === 'POST' && url.pathname === `/agent/api/commitments/${c1.id}/complete`) {
      completed = true
      return Response.json({ code: 'conflict', detail: 'stale' }, { status: 409 })
    }
    if ((!init?.method || init.method === 'GET') && url.pathname === `/agent/api/commitments/${c1.id}`) {
      return Response.json(c2Completed)
    }
    throw new Error(`unexpected ${init?.method ?? 'GET'} ${url.pathname}`)
  })

  const router = createMemoryRouter(
    [{ path: '/agent', element: createElement(AgentMemory) }],
    { initialEntries: ['/agent?memory&view=people'] },
  )

  try {
    await act(async () => dom.root.render(createElement(RouterProvider, { router })))
    await dom.flush()

    expect(memoryApiCalls).toBe(0)
    const text = dom.container.textContent
    expect(text).toContain('reminders and dates')
    expect(text).toContain('Synth Alpha')
    expect(text).toContain('Send the draft outline')
    expect(text).not.toContain('erased everywhere')
    expect(RETAINED_STORES_SUMMARY).toContain('zeta saved memory')
    expect(RETAINED_STORES_SUMMARY).toContain('SQLite backups')
    const links = dom.container.walk().filter((el) => el.tagName === 'A').map((el) => el.href)
    expect(links).toContain('/agent?memory&group=people')
    expect(links).toContain('/agent?memory&group=commitments')

    await act(async () => { dom.buttonByText('complete').click() })
    await dom.flush()
    expect(dom.container.textContent).toContain('commitment is already completed (v2)')
  } finally {
    await act(async () => dom.root.unmount())
    router.dispose()
    dom.restore()
  }
})

test('personal manager API client separates 4xx refusals from UnknownWrite and rejects malformed shapes', async () => {
  const seen: { method: string; path: string; body: string | null }[] = []
  const person = samplePerson({ version: 2 })
  const detail = sampleDetail({ version: 2 })
  const cmt = sampleCommitment({ version: 2, status: 'completed', completed_at: '2026-12-21T16:00:00.000+00:00' })

  const restore = replaceGlobals({
    fetch: async (input: string, init?: RequestInit) => {
      const url = new URL(input, 'http://localhost')
      seen.push({ method: init?.method ?? 'GET', path: `${url.pathname}${url.search}`, body: init?.body ? String(init.body) : null })
      if (url.pathname === `/agent/api/people/${person.id}` && (!init?.method || init.method === 'GET')) return Response.json(detail)
      if (url.pathname === `/agent/api/people/${person.id}` && init?.method === 'PATCH') return Response.json(person)
      if (url.pathname === `/agent/api/people/${person.id}` && init?.method === 'DELETE') {
        return Response.json({
          deleted: true,
          id: person.id,
          deleted_commitments: 1,
          retained_stores: ['zeta_memory_history', 'transcript', 'message_outbox', 'activity_trace', 'sqlite_backups'],
          retention_note: 'Structured person deleted.',
        })
      }
      if (url.pathname === `/agent/api/commitments/${cmt.id}/complete` && init?.method === 'POST') return Response.json(cmt)
      throw new Error(`unexpected ${init?.method ?? 'GET'} ${url.pathname}`)
    },
  })

  try {
    expect((await readPerson(person.id, new AbortController().signal)).id).toBe(person.id)
    expect((await updatePerson(person.id, 1, { contact_interval_days: 45 })).version).toBe(2)
    expect((await completeCommitment(cmt.id, 1)).status).toBe('completed')
    expect((await deletePerson(person.id, 2)).deleted_commitments).toBe(1)
    expect(seen).toEqual([
      { method: 'GET', path: `/agent/api/people/${person.id}`, body: null },
      { method: 'PATCH', path: `/agent/api/people/${person.id}`, body: '{"expected_version":1,"contact_interval_days":45}' },
      { method: 'POST', path: `/agent/api/commitments/${cmt.id}/complete`, body: '{"expected_version":1}' },
      { method: 'DELETE', path: `/agent/api/people/${person.id}?expected_version=2`, body: null },
    ])
  } finally {
    restore()
  }

  // 422 -> MainRefusal (definitely not committed); 503/500/malformed 201 -> UnknownWrite (may have committed).
  const restoreRefusal = replaceGlobals({
    fetch: async () => Response.json({ code: 'prohibited_content', detail: 'prohibited' }, { status: 422 }),
  })
  try {
    await expect(createPerson({ display_name: 'Bad' })).rejects.toBeInstanceOf(MainRefusal)
  } finally {
    restoreRefusal()
  }

  const restore503 = replaceGlobals({
    fetch: async () => Response.json({ code: 'database_busy', detail: 'busy' }, { status: 503 }),
  })
  try {
    await expect(createPerson({ display_name: 'Busy' })).rejects.toBeInstanceOf(UnknownWrite)
  } finally {
    restore503()
  }

  const restoreBad201 = replaceGlobals({
    fetch: async () => Response.json({ ...cmt, version: 0 }, { status: 201 }),
  })
  try {
    await expect(createCommitment({ person_id: person.id, direction: 'operator_to_person', summary: 'Check' })).rejects.toBeInstanceOf(UnknownWrite)
  } finally {
    restoreBad201()
  }
})
