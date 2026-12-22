import { expect, test } from 'bun:test'
import { act, createElement } from 'react'
import { createRoot } from 'react-dom/client'
import { createMemoryRouter, RouterProvider } from 'react-router'
import {
  type CommitmentRecord,
  completeCommitment,
  deletePerson,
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
  validateSnoozeDays,
} from '../src/pages/agentPeopleLogic'
import { AgentMemory } from '../src/pages/AgentMemory'
import { CommitmentForm, PersonForm, SnoozeForm } from '../src/pages/AgentPeopleForms'
import { replaceGlobals } from './globals'

// Minimal DOM harness (matching agent-improvements-pagination.test.tsx) so React 19 mounts real forms
// and dispatches input/submit/click events for risky mutation and CAS conflict flows without mock.module.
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
  }
  setAttributeNS(_ns: string | null, name: string, value: string) { this.setAttribute(name, value) }
  removeAttribute(name: string) {
    this.attrs.delete(name)
    if (name === 'id') this.id = ''
    if (name === 'class') this.className = ''
  }
  getAttribute(name: string): string | null { return this.attrs.get(name) ?? null }
  hasAttribute(name: string): boolean { return this.attrs.has(name) }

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
  const flush = () => act(async () => { await new Promise((r) => setTimeout(r, 15)) })
  const buttonByText = (text: string) => {
    const found = container.walk().find((el) => el.tagName === 'BUTTON' && el.textContent.trim() === text)
    if (!found) throw new Error(`button not found: ${text}`)
    return found
  }
  return { doc, container, root, flush, buttonByText, restore }
}

const samplePerson = (overrides: Partial<PersonRecord> = {}): PersonRecord => ({
  id: 'per_alpha001',
  display_name: 'Synth Alpha',
  aliases: ['Al'],
  birthday_month: 4,
  birthday_day: 12,
  birthday_year: null,
  last_contact_at: '2026-12-18T17:00:00.000+00:00',
  last_contact_source: 'imessage',
  contact_interval_days: 30,
  active_commitments: 1,
  created_at: '2026-12-01T12:00:00.000+00:00',
  updated_at: '2026-12-18T17:00:00.000+00:00',
  version: 1,
  ...overrides,
})

const sampleDetail = (overrides: Partial<PersonDetail> = {}): PersonDetail => ({
  ...samplePerson(overrides),
  commitments: [],
  commitments_truncated: false,
  ...overrides,
})

const sampleCommitment = (overrides: Partial<CommitmentRecord> = {}): CommitmentRecord => ({
  id: 'cmt_alpha001',
  person_id: 'per_alpha001',
  person_name: 'Synth Alpha',
  direction: 'operator_to_person',
  summary: 'Send the draft outline',
  due_at: null,
  review_on: '2026-12-22',
  status: 'active',
  source_channel: 'imessage',
  source_event_id: 'ev_101',
  completed_at: null,
  created_at: '2026-12-15T12:00:00.000+00:00',
  updated_at: '2026-12-15T12:00:00.000+00:00',
  version: 1,
  ...overrides,
})

// ---- Pure mutation diffing, validation, and schedule invariants --------------------------------------------------

test('buildPersonUpdatePatch preserves last_contact_source by omitting untouched last_contact_at and handles birthday rules', () => {
  const person = samplePerson()
  const draft = { ...personToDraft(person), displayName: 'Synth Alpha Updated' }
  const res = buildPersonUpdatePatch(draft, person)
  expect(res.ok).toBe(true)
  if (res.ok) {
    expect(res.patch).toEqual({ display_name: 'Synth Alpha Updated' })
    expect('last_contact_at' in res.patch).toBe(false)
  }

  // Feb 29 allowed without year, rejected for non-leap year 2001, and partial month/day rejected.
  const feb29NoYear = buildPersonUpdatePatch({ ...personToDraft(person), birthdayMonth: '2', birthdayDay: '29', birthdayYear: '' }, person)
  expect(feb29NoYear.ok).toBe(true)
  const feb29BadYear = buildPersonUpdatePatch({ ...personToDraft(person), birthdayMonth: '2', birthdayDay: '29', birthdayYear: '2001' }, person)
  expect(feb29BadYear.ok).toBe(false)
  const partialBday = buildPersonUpdatePatch({ ...personToDraft(person), birthdayMonth: '4', birthdayDay: '', birthdayYear: '' }, person)
  expect(partialBday.ok).toBe(false)

  // Control characters rejected cleanly.
  const ctrl = buildPersonUpdatePatch({ ...personToDraft(person), displayName: 'Bad\u200BName' }, person)
  expect(ctrl.ok).toBe(false)
})

test('buildCommitmentUpdatePatch rejects clearing review_on on active undated commitment and snooze validates 1..365', () => {
  const undated = sampleCommitment({ due_at: null, review_on: '2026-12-22' })
  const clearReview = buildCommitmentUpdatePatch({ ...commitmentToDraft(undated), reviewOn: '' }, undated)
  expect(clearReview.ok).toBe(false)

  // Canceling allows clearing review_on.
  const cancelUndated = buildCommitmentUpdatePatch({ ...commitmentToDraft(undated), reviewOn: '', cancel: true }, undated)
  expect(cancelUndated.ok).toBe(true)
  if (cancelUndated.ok) expect(cancelUndated.patch.status).toBe('canceled')

  expect(validateSnoozeDays('0').ok).toBe(false)
  expect(validateSnoozeDays('366').ok).toBe(false)
  expect(validateSnoozeDays('7')).toEqual({ ok: true, days: 7 })
})

test('URL view routing, leap-day birthday policy, cadence bounds, and undated snooze urgency behave deterministically', () => {
  expect(parseMemoryView(new URLSearchParams('memory'))).toBe('saved')
  expect(parseMemoryView(new URLSearchParams('memory&view=people'))).toBe('people')
  expect(parseMemoryView(new URLSearchParams('memory=pipeline'))).toBe('pipeline')
  expect(parseMemoryView(new URLSearchParams('memory=prompt'))).toBe('pipeline')
  expect(memoryUrl({ view: 'saved', group: 'people' })).toBe('/agent?memory&group=people')
  expect(memoryUrl({ view: 'people', person: 'per_1', q: 'alex' })).toBe('/agent?memory&view=people&person=per_1&q=alex')

  // Feb 29 maps to March 1 in non-leap year 2026.
  const feb28NonLeap = new Date(2026, 1, 28, 12, 0, 0)
  expect(daysUntilBirthday(2, 29, feb28NonLeap)).toBe(1)

  // 7-day cadence has no 7d advance warning before lapse; >7d cadence warns at 7d.
  const now = new Date(2026, 11, 21, 12, 0, 0)
  expect(cadenceStatus('2026-12-18T17:00:00.000+00:00', 7, now).state).toBe('ok')
  expect(cadenceStatus('2026-12-14T17:00:00.000+00:00', 7, now).state).toBe('lapsed')
  expect(cadenceStatus('2026-12-01T17:00:00.000+00:00', 25, now).state).toBe('soon')

  // Snoozing an undated commitment +7d removes it from urgent due-soon.
  expect(commitmentScheduleInfo({ due_at: null, review_on: '2026-12-21', status: 'active' }, now).urgent).toBe(true)
  expect(commitmentScheduleInfo({ due_at: null, review_on: '2026-12-28', status: 'active' }, now).urgent).toBe(false)
})

// ---- Real component CAS conflict preservation & retry tests ------------------------------------------------------

test('PersonForm preserves user draft on 409 CAS conflict, reloads current v2, and retries PATCH with expected_version 2', async () => {
  const v1 = samplePerson({ version: 1, display_name: 'Synth Alpha', contact_interval_days: 30 })
  const v2 = samplePerson({ version: 2, display_name: 'Synth Alpha', contact_interval_days: 60 })
  const v3 = samplePerson({ version: 3, display_name: 'Synth Alpha Revised', contact_interval_days: 30 })
  const patchCalls: Record<string, unknown>[] = []
  let reloaded: PersonRecord | undefined
  let saved: PersonRecord | undefined

  const dom = setupDom(async (url, init) => {
    if (init?.method === 'PATCH' && url.pathname === `/agent/api/people/${v1.id}`) {
      const body = JSON.parse(String(init.body)) as Record<string, unknown>
      patchCalls.push(body)
      if (body.expected_version === 1) {
        return Response.json({ code: 'conflict', detail: 'Person record is at version 2; read it again.' }, { status: 409 })
      }
      if (body.expected_version === 2) return Response.json(v3)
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
        onSaved: (record) => { saved = record },
        onReloaded: (fresh) => { reloaded = fresh },
        onCancel: () => {},
      }))
    })
    await dom.flush()

    const nameInput = dom.container.walk().find((el) => el.tagName === 'INPUT' && el.value === 'Synth Alpha')!
    await act(async () => { nameInput.setValueAndInput('Synth Alpha Revised') })

    // First submit at v1 -> hits 409 conflict and reloads v2.
    const form = dom.container.walk().find((el) => el.tagName === 'FORM')!
    await act(async () => { form.submit() })
    await dom.flush()

    expect(patchCalls).toHaveLength(1)
    expect(patchCalls[0]).toEqual({ expected_version: 1, display_name: 'Synth Alpha Revised' })
    expect(reloaded?.version).toBe(2)
    // User draft is preserved untouched after conflict reload.
    expect(nameInput.value).toBe('Synth Alpha Revised')
    const alert = dom.container.walk().find((el) => el.getAttribute('role') === 'alert')
    expect(alert?.textContent).toContain('now v2')
    expect(alert?.textContent).toContain('cadence: every 60 days')
    expect(alert?.textContent).toContain('your draft is kept below')

    // Second submit ("save again") retries against v2 and succeeds.
    expect(dom.buttonByText('save again')).toBeDefined()
    await act(async () => { form.submit() })
    await dom.flush()

    expect(patchCalls).toHaveLength(2)
    expect(patchCalls[1]).toEqual({ expected_version: 2, display_name: 'Synth Alpha Revised', contact_interval_days: 30 })
    expect(saved?.version).toBe(3)
  } finally {
    await act(async () => dom.root.unmount())
    dom.restore()
  }
})

test('PersonForm preserves draft when 409 conflict reload returns 404 and allows creating as a new person', async () => {
  const v1 = samplePerson({ version: 1, display_name: 'Synth Alpha' })
  const created = samplePerson({ id: 'per_alpha002', version: 1, display_name: 'Synth Alpha Recreated' })
  let postBody: Record<string, unknown> | undefined
  let savedResult: { record: PersonRecord; created: boolean } | undefined

  const dom = setupDom(async (url, init) => {
    if (init?.method === 'PATCH' && url.pathname === `/agent/api/people/${v1.id}`) {
      return Response.json({ code: 'conflict', detail: 'conflict' }, { status: 409 })
    }
    if ((!init?.method || init.method === 'GET') && url.pathname === `/agent/api/people/${v1.id}`) {
      return Response.json({ code: 'not_found', detail: 'Person record not found.' }, { status: 404 })
    }
    if (init?.method === 'POST' && url.pathname === '/agent/api/people') {
      postBody = JSON.parse(String(init.body)) as Record<string, unknown>
      return Response.json(created, { status: 201 })
    }
    throw new Error(`unexpected ${init?.method ?? 'GET'} ${url.pathname}`)
  })

  try {
    await act(async () => {
      dom.root.render(createElement(PersonForm, {
        mode: 'edit',
        person: v1,
        onSaved: (record, isNew) => { savedResult = { record, created: isNew } },
        onCancel: () => {},
      }))
    })
    await dom.flush()

    const nameInput = dom.container.walk().find((el) => el.tagName === 'INPUT' && el.value === 'Synth Alpha')!
    await act(async () => { nameInput.setValueAndInput('Synth Alpha Recreated') })
    const form = dom.container.walk().find((el) => el.tagName === 'FORM')!
    await act(async () => { form.submit() })
    await dom.flush()

    expect(nameInput.value).toBe('Synth Alpha Recreated')
    expect(dom.buttonByText('create as new person')).toBeDefined()

    await act(async () => { form.submit() })
    await dom.flush()

    expect(postBody?.display_name).toBe('Synth Alpha Recreated')
    expect(savedResult).toEqual({ record: created, created: true })
  } finally {
    await act(async () => dom.root.unmount())
    dom.restore()
  }
})

test('CommitmentForm preserves draft and locks save when 409 conflict reloads a concurrently completed commitment', async () => {
  const v1 = sampleCommitment({ version: 1, status: 'active', summary: 'Send outline' })
  const v2Completed = sampleCommitment({
    version: 2,
    status: 'completed',
    completed_at: '2026-12-21T16:00:00.000+00:00',
    summary: 'Send outline',
  })
  let reloaded: CommitmentRecord | undefined

  const dom = setupDom(async (url, init) => {
    if (init?.method === 'PATCH' && url.pathname === `/agent/api/commitments/${v1.id}`) {
      return Response.json({ code: 'conflict', detail: 'Commitment record is at version 2; read it again.' }, { status: 409 })
    }
    if ((!init?.method || init.method === 'GET') && url.pathname === `/agent/api/commitments/${v1.id}`) {
      return Response.json(v2Completed)
    }
    throw new Error(`unexpected ${init?.method ?? 'GET'} ${url.pathname}`)
  })

  try {
    await act(async () => {
      dom.root.render(createElement(CommitmentForm, {
        mode: 'edit',
        personId: v1.person_id,
        personName: v1.person_name,
        commitment: v1,
        onSaved: () => {},
        onReloaded: (fresh) => { reloaded = fresh },
        onCancel: () => {},
      }))
    })
    await dom.flush()

    const summaryField = dom.container.walk().find((el) => el.tagName === 'TEXTAREA' && el.value === 'Send outline')!
    await act(async () => { summaryField.setValueAndInput('Send revised outline with appendix') })

    const form = dom.container.walk().find((el) => el.tagName === 'FORM')!
    await act(async () => { form.submit() })
    await dom.flush()

    expect(reloaded?.status).toBe('completed')
    // Draft stays preserved for copy/reference, while editing submit is locked out.
    expect(summaryField.value).toBe('Send revised outline with appendix')
    const alert = dom.container.walk().find((el) => el.getAttribute('role') === 'alert')
    expect(alert?.textContent).toContain('now completed (v2)')
    expect(dom.container.walk().some((el) => el.tagName === 'BUTTON' && el.type === 'submit')).toBe(false)
    expect(dom.buttonByText('close')).toBeDefined()
  } finally {
    await act(async () => dom.root.unmount())
    dom.restore()
  }
})

test('CommitmentForm preserves draft on active 409 CAS conflict, reloads v2, and retries PATCH with expected_version 2', async () => {
  const v1 = sampleCommitment({ version: 1, summary: 'Send outline', review_on: '2026-12-22' })
  const v2 = sampleCommitment({ version: 2, summary: 'Send outline', review_on: '2026-12-29' })
  const v3 = sampleCommitment({ version: 3, summary: 'Send final outline', review_on: '2026-12-22' })
  const patchCalls: Record<string, unknown>[] = []
  let saved: CommitmentRecord | undefined

  const dom = setupDom(async (url, init) => {
    if (init?.method === 'PATCH' && url.pathname === `/agent/api/commitments/${v1.id}`) {
      const body = JSON.parse(String(init.body)) as Record<string, unknown>
      patchCalls.push(body)
      if (body.expected_version === 1) {
        return Response.json({ code: 'conflict', detail: 'Commitment record is at version 2; read it again.' }, { status: 409 })
      }
      return Response.json(v3)
    }
    if ((!init?.method || init.method === 'GET') && url.pathname === `/agent/api/commitments/${v1.id}`) {
      return Response.json(v2)
    }
    throw new Error(`unexpected ${init?.method ?? 'GET'} ${url.pathname}`)
  })

  try {
    await act(async () => {
      dom.root.render(createElement(CommitmentForm, {
        mode: 'edit',
        personId: v1.person_id,
        personName: v1.person_name,
        commitment: v1,
        onSaved: (record) => { saved = record },
        onCancel: () => {},
      }))
    })
    await dom.flush()

    const summaryField = dom.container.walk().find((el) => el.tagName === 'TEXTAREA' && el.value === 'Send outline')!
    await act(async () => { summaryField.setValueAndInput('Send final outline') })
    const form = dom.container.walk().find((el) => el.tagName === 'FORM')!
    await act(async () => { form.submit() })
    await dom.flush()

    expect(summaryField.value).toBe('Send final outline')
    expect(dom.buttonByText('save again')).toBeDefined()

    await act(async () => { form.submit() })
    await dom.flush()

    expect(patchCalls).toEqual([
      { expected_version: 1, summary: 'Send final outline' },
      { expected_version: 2, summary: 'Send final outline', review_on: '2026-12-22' },
    ])
    expect(saved?.version).toBe(3)
  } finally {
    await act(async () => dom.root.unmount())
    dom.restore()
  }
})

test('AgentMemory people view handles complete-commitment 409 CAS conflict by reloading current status', async () => {
  const p = samplePerson()
  const c1 = sampleCommitment({ version: 1, status: 'active' })
  const c2Completed = sampleCommitment({
    version: 2,
    status: 'completed',
    completed_at: '2026-12-21T16:00:00.000+00:00',
  })
  let completed = false

  const dom = setupDom(async (url, init) => {
    if (url.pathname === '/agent/api/people') {
      return Response.json({ people: [p], total: 1, limit: 100, offset: 0, next_offset: null })
    }
    if (url.pathname === '/agent/api/commitments') {
      return Response.json({ commitments: completed ? [] : [c1], total: completed ? 0 : 1, limit: 100, offset: 0, next_offset: null })
    }
    if (init?.method === 'POST' && url.pathname === `/agent/api/commitments/${c1.id}/complete`) {
      completed = true
      return Response.json({ code: 'conflict', detail: 'Commitment record is at version 2; read it again.' }, { status: 409 })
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

    await act(async () => { dom.buttonByText('complete').click() })
    await dom.flush()

    expect(dom.container.textContent).toContain('commitment is already completed (v2)')
  } finally {
    await act(async () => dom.root.unmount())
    router.dispose()
    dom.restore()
  }
})

test('SnoozeForm preserves chosen snooze days on 409 conflict, reloads v2, and retries with expected_version 2', async () => {
  const v1 = sampleCommitment({ version: 1, review_on: '2026-12-21' })
  const v2 = sampleCommitment({ version: 2, review_on: '2026-12-23' })
  const v3 = sampleCommitment({ version: 3, review_on: '2027-01-04' })
  const calls: Record<string, unknown>[] = []
  let saved: CommitmentRecord | undefined

  const dom = setupDom(async (url, init) => {
    if (init?.method === 'PATCH' && url.pathname === `/agent/api/commitments/${v1.id}`) {
      const body = JSON.parse(String(init.body)) as Record<string, unknown>
      calls.push(body)
      if (body.expected_version === 1) {
        return Response.json({ code: 'conflict', detail: 'Commitment record is at version 2; read it again.' }, { status: 409 })
      }
      return Response.json(v3)
    }
    if ((!init?.method || init.method === 'GET') && url.pathname === `/agent/api/commitments/${v1.id}`) {
      return Response.json(v2)
    }
    throw new Error(`unexpected ${init?.method ?? 'GET'} ${url.pathname}`)
  })

  try {
    await act(async () => {
      dom.root.render(createElement(SnoozeForm, {
        commitment: v1,
        onSaved: (updated) => { saved = updated },
        onCancel: () => {},
      }))
    })
    await dom.flush()

    await act(async () => { dom.buttonByText('+14d').click() })
    const form = dom.container.walk().find((el) => el.tagName === 'FORM')!
    await act(async () => { form.submit() })
    await dom.flush()

    const daysInput = dom.container.walk().find((el) => el.tagName === 'INPUT' && el.type === 'number')!
    expect(daysInput.value).toBe('14')
    expect(dom.buttonByText('snooze again')).toBeDefined()

    await act(async () => { form.submit() })
    await dom.flush()

    expect(calls).toEqual([
      { expected_version: 1, snooze_days: 14 },
      { expected_version: 2, snooze_days: 14 },
    ])
    expect(saved?.version).toBe(3)
  } finally {
    await act(async () => dom.root.unmount())
    dom.restore()
  }
})

test('AgentMemory people view loads independently of zeta /agent/api/memory and renders store-separation links', async () => {
  let memoryApiCalls = 0
  const p = samplePerson()
  const c = sampleCommitment()

  const dom = setupDom(async (url) => {
    if (url.pathname.startsWith('/agent/api/memory')) {
      memoryApiCalls++
      return Response.json({ code: 'engine_unavailable', detail: 'zeta offline' }, { status: 503 })
    }
    if (url.pathname === '/agent/api/people') {
      return Response.json({ people: [p], total: 1, limit: 100, offset: 0, next_offset: null })
    }
    if (url.pathname === '/agent/api/commitments') {
      return Response.json({ commitments: [c], total: 1, limit: 100, offset: 0, next_offset: null })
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
  } finally {
    await act(async () => dom.root.unmount())
    router.dispose()
    dom.restore()
  }
})

test('personal manager API client sends exact CAS methods and rejects malformed server shapes', async () => {
  const seen: { method: string; path: string; body: string | null }[] = []
  const person = samplePerson({ version: 2 })
  const detail = sampleDetail({ version: 2 })
  const cmt = sampleCommitment({ version: 2, status: 'completed', completed_at: '2026-12-21T16:00:00.000+00:00' })

  const restore = replaceGlobals({
    fetch: async (input: string, init?: RequestInit) => {
      const url = new URL(input, 'http://localhost')
      seen.push({ method: init?.method ?? 'GET', path: `${url.pathname}${url.search}`, body: init?.body ? String(init.body) : null })
      if (url.pathname === `/agent/api/people/${person.id}` && (!init?.method || init.method === 'GET')) {
        return Response.json(detail)
      }
      if (url.pathname === `/agent/api/people/${person.id}` && init?.method === 'PATCH') {
        return Response.json(person)
      }
      if (url.pathname === `/agent/api/people/${person.id}` && init?.method === 'DELETE') {
        return Response.json({
          deleted: true,
          id: person.id,
          deleted_commitments: 1,
          retained_stores: ['zeta_memory_history', 'transcript', 'message_outbox', 'activity_trace', 'sqlite_backups'],
          retention_note: 'Structured person deleted.',
        })
      }
      if (url.pathname === `/agent/api/commitments/${cmt.id}/complete` && init?.method === 'POST') {
        return Response.json(cmt)
      }
      throw new Error(`unexpected ${init?.method ?? 'GET'} ${url.pathname}`)
    },
  })

  try {
    const got = await readPerson(person.id, new AbortController().signal)
    expect(got.id).toBe(person.id)
    const updated = await updatePerson(person.id, 1, { contact_interval_days: 45 })
    expect(updated.version).toBe(2)
    const done = await completeCommitment(cmt.id, 1)
    expect(done.status).toBe('completed')
    const del = await deletePerson(person.id, 2)
    expect(del.deleted_commitments).toBe(1)

    expect(seen).toEqual([
      { method: 'GET', path: `/agent/api/people/${person.id}`, body: null },
      { method: 'PATCH', path: `/agent/api/people/${person.id}`, body: '{"expected_version":1,"contact_interval_days":45}' },
      { method: 'POST', path: `/agent/api/commitments/${cmt.id}/complete`, body: '{"expected_version":1}' },
      { method: 'DELETE', path: `/agent/api/people/${person.id}?expected_version=2`, body: null },
    ])
  } finally {
    restore()
  }

  // Malformed response (mismatched id / invalid version 0) is rejected.
  const restoreBad = replaceGlobals({
    fetch: async () => Response.json({ ...detail, version: 0 }),
  })
  try {
    await expect(readPerson(person.id, new AbortController().signal)).rejects.toThrow()
  } finally {
    restoreBad()
  }
})
