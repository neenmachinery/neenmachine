import { expect, test } from 'bun:test'
import { act, createElement } from 'react'
import { createRoot } from 'react-dom/client'
import { createMemoryRouter, RouterProvider } from 'react-router'
import {
  type CommitmentRecord,
  type PersonDetail,
  type PersonRecord,
} from '../src/pages/agentMainApi'
import {
  buildCommitmentCreateInput,
  buildCommitmentUpdatePatch,
  buildPersonCreateInput,
  buildPersonUpdatePatch,
  commitmentToDraft,
  personToDraft,
  validateSnoozeDays,
} from '../src/pages/agentPeopleLogic'
import { AgentMemory } from '../src/pages/AgentMemory'
import { CommitmentForm, PersonForm, SnoozeForm } from '../src/pages/AgentPeopleForms'
import { replaceGlobals } from './globals'
import { OutageSurface, SurfaceAlert } from '../src/pages/agentOutage'

// A form inside its surface, as the people panel places it: refusals show in the surface's one alert.
const onSurface = (form: ReturnType<typeof createElement>) => createElement(OutageSurface, null, createElement(SurfaceAlert), form)

// Minimal DOM harness (matching agent-improvements-pagination.test.tsx) so React 19 mounts real forms
// and views for risky write reconciliation and CAS without mock.module.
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

for (const family of ['people', 'commitments'] as const) {
  test(`${family}: a lost create response preserves the draft and blocks POST until the exact record is checked`, async () => {
    const path = `/agent/api/${family}`
    const draft = family === 'people' ? 'Synth Committed' : 'Follow up with vendor'
    let posts = 0
    let reads = 0
    let id = ''
    let saved = ''
    const dom = setupDom(async (url, init) => {
      if (init?.method === 'POST' && url.pathname === path) {
        posts++
        id = JSON.parse(String(init.body)).create_id
        return family === 'people'
          ? new Response('bad gateway', { status: 502 })
          : Response.json(sampleCommitment({ id, version: 0 }), { status: 201 })
      }
      if (url.pathname === `${path}/${id}`) {
        if (++reads === 1) return new Response('unavailable', { status: 503 })
        return Response.json(family === 'people'
          ? sampleDetail({ id, display_name: draft })
          : sampleCommitment({ id, summary: draft }))
      }
      throw new Error(`unexpected ${url.pathname}`)
    })
    const callbacks = { onSaved: (row: { id: string }) => { saved = row.id }, onCancel: () => {} }
    try {
      await act(async () => dom.root.render(onSurface(family === 'people'
        ? createElement(PersonForm, { mode: 'create', ...callbacks })
        : createElement(CommitmentForm, { mode: 'create', personId: 'per_alpha001', personName: 'Synth Alpha', ...callbacks }))))
      const rows = dom.container.walk()
      const input = rows.find((el) => family === 'people' ? el.tagName === 'INPUT' && el.type === 'text' : el.tagName === 'TEXTAREA')!
      const form = rows.find((el) => el.tagName === 'FORM')!
      const submit = rows.find((el) => el.tagName === 'BUTTON' && el.type === 'submit')!
      await act(async () => { input.setValueAndInput(draft) })
      await act(async () => { form.submit() })
      expect(input.value).toBe(draft)
      expect(submit.disabled).toBe(true)
      await act(async () => { form.submit() })
      expect(posts).toBe(1)
      expect(reads).toBe(1)
      await act(async () => { dom.buttonByText('check again').click() })
      expect(input.value).toBe(draft)
      expect(submit.disabled).toBe(true)
      await act(async () => { dom.buttonByText('use saved record').click() })
      expect(saved).toBe(id)
      expect(posts).toBe(1)
    } finally {
      await act(async () => dom.root.unmount())
      dom.restore()
    }
  })
}

for (const family of ['people', 'commitments'] as const) {
  test(`${family}: a consumed create keeps the draft but blocks another submit`, async () => {
    const path = `/agent/api/${family}`
    const gone = () => Response.json({ code: 'create_id_consumed', detail: "This create's record was deleted." }, { status: 410 })
    let posts = 0
    let id = ''
    const dom = setupDom(async (url, init) => {
      if (init?.method === 'POST' && url.pathname === path) {
        posts++
        id = JSON.parse(String(init.body)).create_id
        // Cover both ways of learning that the create was consumed.
        return family === 'people' ? new Response('bad gateway', { status: 502 }) : gone()
      }
      if (family === 'people' && url.pathname === `${path}/${id}`) return gone()
      throw new Error(`unexpected ${url.pathname}`)
    })
    const callbacks = { onSaved: () => { throw new Error('deleted record cannot be saved') }, onCancel: () => {} }
    try {
      await act(async () => dom.root.render(onSurface(family === 'people'
        ? createElement(PersonForm, { mode: 'create', ...callbacks })
        : createElement(CommitmentForm, { mode: 'create', personId: 'per_alpha001', personName: 'Synth Alpha', ...callbacks }))))
      const rows = dom.container.walk()
      const input = rows.find((el) => family === 'people' ? el.tagName === 'INPUT' && el.type === 'text' : el.tagName === 'TEXTAREA')!
      const form = rows.find((el) => el.tagName === 'FORM')!
      const submit = rows.find((el) => el.tagName === 'BUTTON' && el.type === 'submit')!
      await act(async () => { input.setValueAndInput('Synth draft') })
      await act(async () => { form.submit() })
      expect(input.value).toBe('Synth draft')
      expect(submit.disabled).toBe(true)
      expect(dom.container.textContent).toContain('this create was saved and then deleted')
      expect(dom.container.textContent).not.toContain('check again')
      await act(async () => { form.submit() })
      expect(posts).toBe(1)
    } finally {
      await act(async () => dom.root.unmount())
      dom.restore()
    }
  })
}

for (const browserZone of ['Pacific/Kiritimati', 'Pacific/Honolulu']) {
  test(`${browserZone}: forms send the selected calendar date, not a browser instant`, () => {
    const original = process.env.TZ
    process.env.TZ = browserZone
    try {
      const date = '2026-12-21'
      const person = buildPersonCreateInput({ ...personToDraft(), displayName: 'Synth Alpha', lastContactDate: date })
      const commitment = buildCommitmentCreateInput('per_alpha001', { ...commitmentToDraft(), summary: 'Send the outline', dueDate: date })
      expect(person.ok && person.input.last_contact_date).toBe(date)
      expect(person.ok && person.input).not.toHaveProperty('last_contact_at')
      expect(commitment.ok && commitment.input.due_date).toBe(date)
      expect(commitment.ok && commitment.input).not.toHaveProperty('due_at')
    } finally {
      if (original === undefined) delete process.env.TZ
      else process.env.TZ = original
    }
  })
}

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
      dom.root.render(onSurface(createElement(PersonForm, {
        mode: 'edit',
        person: v1,
        hostToday: '2026-12-21',
        onSaved: (record) => { saved = record },
        onCancel: () => {},
      })))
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
      domGone.root.render(onSurface(createElement(PersonForm, { mode: 'edit', person: v1, hostToday: '2026-12-21', onSaved: () => {}, onCancel: () => {} })))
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
      domEdit.root.render(onSurface(createElement(CommitmentForm, {
        mode: 'edit',
        personId: v1.person_id,
        personName: v1.person_name,
        commitment: v1,
        hostToday: '2026-12-21',
        onSaved: (record) => { saved = record },
        onCancel: () => {},
      })))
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
      domLock.root.render(onSurface(createElement(CommitmentForm, {
        mode: 'edit',
        personId: v1.person_id,
        personName: v1.person_name,
        commitment: v1,
        hostToday: '2026-12-21',
        onSaved: () => {},
        onCancel: () => {},
      })))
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
      domSnooze.root.render(onSurface(createElement(SnoozeForm, {
        commitment: v1,
        hostToday: '2026-12-21',
        onSaved: () => {},
        onCancel: () => {},
      })))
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

test('initial people retry focuses the loaded people region', async () => {
  const person = samplePerson()
  let peopleReads = 0
  const dom = setupDom(async (url, init) => {
    if (url.pathname === '/agent/api/people/due') return Response.json(emptyDue())
    if (url.pathname === '/agent/api/commitments') {
      return Response.json({ commitments: [], total: 0, limit: 100, offset: 0, next_offset: null, today: '2026-12-21' })
    }
    if (url.pathname === '/agent/api/people' && (init?.method ?? 'GET') === 'GET') {
      if (++peopleReads === 1) return Response.json({ detail: 'unavailable' }, { status: 503 })
      return Response.json({ people: [person], total: 1, limit: 100, offset: 0, next_offset: null, today: '2026-12-21' })
    }
    throw new Error(`unexpected ${init?.method ?? 'GET'} ${url.pathname}`)
  })
  const router = createMemoryRouter(
    [{ path: '/agent', element: createElement(OutageSurface, null, createElement(SurfaceAlert), createElement(AgentMemory)) }],
    { initialEntries: ['/agent?memory&view=people'] },
  )

  try {
    await act(async () => dom.root.render(createElement(RouterProvider, { router })))
    await dom.flush()
    const retry = dom.buttonByText('retry')
    dom.doc.body.focus()
    await act(async () => { retry.click() })
    await dom.flush()

    const result = dom.container.walk().find((el) => el.getAttribute('data-person') === person.id)
    const heading = dom.container.walk().find((el) => el.tagName === 'H2' && el.textContent.trim() === 'people 1')
    if (!result || !heading) throw new Error('people results did not load after retry')
    expect([dom.doc.activeElement?.tagName, dom.doc.activeElement?.id]).toEqual(['H2', heading.id])
  } finally {
    await act(async () => dom.root.unmount())
    router.dispose()
    dom.restore()
  }
})

test('completing a stale commitment sends its displayed version and reloads the completed state', async () => {
  const versions: number[] = []
  const p = samplePerson()
  const c1 = sampleCommitment({ version: 1, status: 'active' })
  const c2Completed = sampleCommitment({ version: 2, status: 'completed', completed_at: '2026-12-21T16:00:00.000+00:00' })
  let completed = false

  const dom = setupDom(async (url, init) => {
    if (url.pathname === '/agent/api/people/due') return Response.json(emptyDue('2026-12-21', 1, completed ? 0 : 1))
    if (url.pathname === '/agent/api/people') {
      return Response.json({ people: [p], total: 1, limit: 100, offset: 0, next_offset: null, today: '2026-12-21' })
    }
    if (url.pathname === '/agent/api/commitments') {
      return Response.json({ commitments: completed ? [] : [c1], total: completed ? 0 : 1, limit: 100, offset: 0, next_offset: null, today: '2026-12-21' })
    }
    if (init?.method === 'POST' && url.pathname === `/agent/api/commitments/${c1.id}/complete`) {
      versions.push(JSON.parse(String(init.body)).expected_version)
      completed = true
      return Response.json({ code: 'conflict', detail: 'stale' }, { status: 409 })
    }
    if ((!init?.method || init.method === 'GET') && url.pathname === `/agent/api/commitments/${c1.id}`) {
      return Response.json(c2Completed)
    }
    throw new Error(`unexpected ${init?.method ?? 'GET'} ${url.pathname}`)
  })

  const router = createMemoryRouter(
    [{ path: '/agent', element: createElement(OutageSurface, null, createElement(SurfaceAlert), createElement(AgentMemory)) }],
    { initialEntries: ['/agent?memory&view=people'] },
  )

  try {
    await act(async () => dom.root.render(createElement(RouterProvider, { router })))
    await dom.flush()

    await act(async () => { dom.buttonByText('complete').click() })
    await dom.flush()
    expect(versions).toEqual([1])
    expect(dom.container.textContent).toContain('commitment is already completed (v2)')
  } finally {
    await act(async () => dom.root.unmount())
    router.dispose()
    dom.restore()
  }
})
