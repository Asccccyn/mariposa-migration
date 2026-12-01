import { useSyncExternalStore } from 'react'
import { createDiaryOperations } from '../../contracts/diary-operations.mjs'
import { api, capabilityBody, operationId, session } from './api'

export type DiaryWord = { word_id?: string; speaker: 'jiaming' | 'qiaosheng'; text: string }
type DiaryDraft = { title: string; text: string; mood: string; words: DiaryWord[] }
type Action = 'create' | 'update' | 'pin' | 'delete' | 'delete.decide' | 'delete.withdraw'
type Intent = { action: Action; args: Record<string, unknown>; draft?: DiaryDraft; target?: object }

const listeners = new Set<() => void>()
let revision = 0
function watch(listen: () => void) {
  listeners.add(listen)
  return () => { listeners.delete(listen) }
}

const operations = createDiaryOperations<Intent>({
  actor: () => session.principal,
  newKey: () => operationId('ui-diary'),
  tooLarge: attempt => new TextEncoder().encode(capabilityBody(attempt.args)).length > 2 * 1024 * 1024,
  write: attempt => api('memory.diary.' + attempt.action, attempt.args, attempt.key),
  lookup: attempt => api('memory.diary.' + attempt.action, {}, attempt.key, true),
}, () => {
  revision++
  for (const listen of listeners) listen()
})

export function useDiaryAttempt(slot: string) {
  return useSyncExternalStore(watch, () => operations.get(slot))
}

export function useDiaryAttempts(action: Action) {
  useSyncExternalStore(watch, () => revision)
  return operations.entries().filter(attempt => attempt.action === action)
}

export const runDiaryOperation = operations.run
