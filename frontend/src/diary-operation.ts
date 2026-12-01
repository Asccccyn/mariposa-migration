import { useSyncExternalStore } from 'react'
import { validDiaryReceipt } from '../../contracts/diary-receipts.mjs'
import { api, ApiError, capabilityBody, diarySaveRejected, operationId, session } from './api'

export type DiaryWord = { word_id?: string; speaker: 'jiaming' | 'qiaosheng'; text: string }
export type DiaryDraft = { title: string; text: string; mood: string; words: DiaryWord[] }
type Action = 'create' | 'update' | 'pin' | 'delete' | 'delete.decide' | 'delete.withdraw'
type Intent = { action: Action; args: Record<string, unknown>; draft?: DiaryDraft; target?: object }
type Attempt = Intent & {
  key: string
  status: 'sending' | 'unknown'
  receiptOnly?: boolean
}

const attempts = new Map<string, Attempt>()
const listeners = new Set<() => void>()
let revision = 0
const actorSlot = (slot: string) => session.principal + ':' + slot
const watch = (listen: () => void) => { listeners.add(listen); return () => { listeners.delete(listen) } }
function setAttempt(slot: string, attempt?: Attempt) {
  if (attempt) attempts.set(slot, attempt)
  else attempts.delete(slot)
  revision++
  for (const listen of listeners) listen()
}

export function useDiaryAttempt(slot: string) {
  return useSyncExternalStore(watch, () => attempts.get(actorSlot(slot)))
}

export function useDiaryAttempts(action: Action) {
  useSyncExternalStore(watch, () => revision)
  const prefix = actorSlot('')
  return [...attempts.entries()].flatMap(([slot, attempt]) =>
    slot.startsWith(prefix) && attempt.action === action ? [attempt] : [])
}

const receiptUnknown = new ApiError('DIARY_OUTCOME_UNKNOWN', '已保留原操作，目前还没有可核实的保存回执。')
export async function runDiaryOperation<T>(slot: string, intent: Intent): Promise<T> {
  const scoped = actorSlot(slot)
  const previous = attempts.get(scoped)
  if (previous?.status === 'sending') throw receiptUnknown
  // Clone the exact original arguments, together with the editable draft.
  const attempt: Attempt = previous
    ? { ...previous, status: 'sending' }
    : { ...structuredClone(intent), key: operationId('ui-diary'), status: 'sending' }
  const matches = (value: unknown) => validDiaryReceipt(attempt.action, attempt.args, session.principal, value, attempt.target)
  const capability = 'memory.diary.' + attempt.action
  const bodyBytes = new TextEncoder().encode(capabilityBody(attempt.args)).length
  // Same UTF-8 JSON envelope and cap as Mariposa's /api/capability.
  const tooLarge = bodyBytes > 2 * 1024 * 1024
  if (!previous && tooLarge) throw new ApiError('BODY_TOO_LARGE', '日记内容超过请求大小上限，请缩短后再保存。', {}, 413)
  setAttempt(scoped, attempt)
  try {
    let result: unknown
    if (previous) {
      result = await api(capability, {}, attempt.key, true)
      if (!matches(result)) {
        if (tooLarge || attempt.receiptOnly
          || (result as { diary_operation_status?: string } | null)?.diary_operation_status !== 'unknown') throw receiptUnknown
        result = await api(capability, attempt.args, attempt.key)
      }
    } else result = await api(capability, attempt.args, attempt.key)
    if (!matches(result)) throw receiptUnknown
    setAttempt(scoped)
    return result as T
  } catch (error) {
    const stale = error instanceof ApiError && error.code === 'OPERATION_REPLAY_STALE'
    if (stale || diarySaveRejected(error, !!previous)) setAttempt(scoped)
    else setAttempt(scoped, { ...attempt, status: 'unknown',
      receiptOnly: attempt.receiptOnly || (error instanceof ApiError && error.status === 413) })
    throw error
  }
}
