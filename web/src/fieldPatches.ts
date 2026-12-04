type Field = { before: unknown; optimistic: unknown }
type Patch = {
  entityKey: string
  sequence: number
  state: 'pending' | 'confirmed'
  settledAt: number
  fields: Readonly<Record<string, Field>>
}

// Raw query data is never overwritten by a patch, so rollback can reveal the latest
// server field rather than replaying a stale before value over a refresh.
export class FieldPatches {
  private next = 0
  private entities = new Map<string, Patch[]>()

  begin(entityKey: string, fields: Patch['fields']) {
    const patch: Patch = { entityKey, fields, sequence: ++this.next, state: 'pending', settledAt: Infinity }
    this.entities.set(entityKey, [...this.entities.get(entityKey) ?? [], patch])
    return patch
  }

  overlay<T extends object>(entityKey: string, entity: T, fetchFence: number, retireThrough = -Infinity): T {
    const patches = this.entities.get(entityKey)
    if (!patches) return entity
    const pending = patches.some((patch) => patch.state === 'pending')
    if (!pending && patches.every((patch) => patch.settledAt <= retireThrough)) {
      this.entities.delete(entityKey)
      return entity
    }
    const fields: Record<string, unknown> = {}
    const covered = new Set<string>()
    for (let index = patches.length - 1; index >= 0; index--) {
      const patch = patches[index]
      for (const [field, change] of Object.entries(patch.fields)) {
        if (covered.has(field)) continue
        covered.add(field)
        if (patch.state === 'pending' || patch.settledAt > fetchFence ||
            patches.some((older) => older.sequence < patch.sequence && older.state === 'pending' && field in older.fields)) {
          if (!Object.is(entity[field as keyof T], change.optimistic)) fields[field] = change.optimistic
        }
      }
    }
    return Object.keys(fields).length ? { ...entity, ...fields } : entity
  }

  confirm(patch: Patch) {
    patch.state = 'confirmed'
    patch.settledAt = performance.now()
    // An older write may commit last, so a read must start after it too, even
    // when the newer patch continues to own the visible field.
    this.advanceFence(patch)
  }

  reject(patch: Patch) {
    patch.settledAt = performance.now()
    this.advanceFence(patch)
    this.rollbackOwnedFields(patch)
  }

  private advanceFence(patch: Patch) {
    for (const newer of this.entities.get(patch.entityKey) ?? []) {
      if (newer.sequence > patch.sequence && newer.state === 'confirmed' &&
          Object.keys(patch.fields).some((field) => field in newer.fields)) newer.settledAt = patch.settledAt
    }
  }

  private rollbackOwnedFields(patch: Patch) {
    const remaining = this.entities.get(patch.entityKey)?.filter((owner) => owner !== patch) ?? []
    if (remaining.length) this.entities.set(patch.entityKey, remaining)
    else this.entities.delete(patch.entityKey)
  }
}
