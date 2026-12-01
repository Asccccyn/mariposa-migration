import { validDiaryReceipt } from './diary-receipts.mjs'

// An update replaces the whole word list. An omitted list leaves the stored words alone.
export function storedDiaryWords(value) {
  if (!Array.isArray(value)) return undefined
  const ids = new Set()
  for (const word of value) {
    if (!word || typeof word.word_id !== 'string' || !word.word_id || ids.has(word.word_id)
        || !['qiaosheng', 'jiaming'].includes(word.speaker) || typeof word.text !== 'string') return undefined
    ids.add(word.word_id)
  }
  return value
}

export function diaryWordsPatch(original, draft) {
  if (!original) return {}
  const unchanged = original.length === draft.length && original.every((word, index) => {
    const next = draft[index]
    return word.word_id === next.word_id && word.speaker === next.speaker && word.text === next.text
  })
  if (unchanged) return {}
  return { our_words: draft.map(({ word_id, speaker, text }) => ({ ...(word_id ? { word_id } : {}), speaker, text })) }
}

// Match the values an HTML input/textarea can display. Unchanged fields never
// enter an update, so editing the title also preserves a stored CRLF body.
export function diaryFormFields(entry) {
  return {
    title: (entry?.original_title ?? '').replace(/[\r\n]/g, ''),
    text: (entry?.text ?? '').replace(/\r\n?/g, '\n'),
    mood: (entry?.mood ?? '').replace(/[\r\n]/g, ''),
  }
}

function changedFields(entry, draft) {
  const original = diaryFormFields(entry)
  const fields = {}
  for (const name of ['title', 'text', 'mood']) {
    if (draft[name] !== original[name]) fields[name] = draft[name]
  }
  return fields
}

export function diaryFieldPatch(entry, draft) {
  const fields = changedFields(entry, draft)
  const result = {}
  if (fields.title !== undefined) result.original_title = fields.title.trim()
  if (fields.text !== undefined) result.text = fields.text
  if (fields.mood !== undefined) result.mood = fields.mood.trim() || null
  return result
}

export function rebaseDiaryFields(entry, draft, latest) {
  return { ...diaryFormFields(latest), ...changedFields(entry, draft) }
}

export async function collectDiaryRequests(readPage) {
  const items = []
  let cursor
  do {
    const page = await readPage(cursor)
    if (!Array.isArray(page.items)) throw new Error('删除申请目录不完整。')
    items.push(...page.items)
    const next = page.next_cursor
    if (next && (typeof next.created_at !== 'string' || !next.created_at
      || typeof next.request_id !== 'string' || !next.request_id
      || (cursor && (next.created_at > cursor.created_at
        || (next.created_at === cursor.created_at && next.request_id >= cursor.request_id))))) {
      throw new Error('删除申请目录游标无效。')
    }
    cursor = next
  } while (cursor)
  return items
}

const uncertainCodes = new Set([
  'OUTCOME_UNKNOWN', 'DIARY_OUTCOME_UNKNOWN', 'IDEMPOTENCY_IN_PROGRESS', 'MARIPOSA_UNREACHABLE',
  'SESSION_CHANGED', 'INTERNAL', 'SERVICE_UNAVAILABLE', 'GATEWAY_TIMEOUT', 'BAD_GATEWAY',
])

export function diaryWriteRejected(error, confirming) {
  if (error?.detail?.diary_operation_status === 'not_committed') return true
  return !confirming && Number.isInteger(error?.status) && error.status >= 400 && error.status < 500
    && !uncertainCodes.has(error.code)
}

function unknownReceipt() {
  return Object.assign(new Error('日记操作结果待确认，原请求和草稿已保留。'), { code: 'DIARY_OUTCOME_UNKNOWN' })
}

/** Page-session state. The two authenticated transports provide their own exact JSON envelopes. */
export function createDiaryOperations(transport, changed = () => {}) {
  const attempts = new Map()
  const slotFor = (actor, slot) => actor + ':' + slot
  function publish(slot, attempt) {
    if (attempt) attempts.set(slot, attempt)
    else attempts.delete(slot)
    changed()
  }

  return {
    get: slot => attempts.get(slotFor(transport.actor(), slot)),
    entries() {
      const actor = transport.actor()
      return [...attempts.values()].filter(attempt => attempt.actor === actor)
    },
    async run(slot, intent) {
      const actor = transport.actor()
      const scoped = slotFor(actor, slot)
      const previous = attempts.get(scoped)
      if (previous?.status === 'sending') throw unknownReceipt()
      const attempt = previous ? { ...previous, status: 'sending' }
        : { ...structuredClone(intent), actor, key: transport.newKey(), status: 'sending' }
      if (!previous && transport.tooLarge(attempt)) {
        throw Object.assign(new Error('日记内容超过请求大小上限，请缩短后再保存。'), { code: 'BODY_TOO_LARGE', status: 413 })
      }

      publish(scoped, attempt)
      try {
        let result
        if (previous) {
          result = await transport.lookup(attempt)
          if (result?.diary_operation_status === 'unknown') {
            if (attempt.receiptOnly || Object.keys(result).length !== 1) throw unknownReceipt()
            result = await transport.write(attempt)
          }
        } else {
          result = await transport.write(attempt)
        }
        if (!validDiaryReceipt(attempt.action, attempt.args, actor, result, attempt.target)) throw unknownReceipt()
        publish(scoped)
        return result
      } catch (error) {
        if (error?.code === 'OPERATION_REPLAY_STALE' || diaryWriteRejected(error, Boolean(previous))) {
          publish(scoped)
        } else {
          publish(scoped, { ...attempt, status: 'unknown', receiptOnly: attempt.receiptOnly || error?.status === 413 })
        }
        throw error
      }
    },
  }
}
