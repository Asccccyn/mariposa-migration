export type DiaryWord = { word_id?: string; speaker: 'jiaming' | 'qiaosheng'; text: string }
export function storedDiaryWords(value: unknown): (DiaryWord & { word_id: string })[] | undefined
export function diaryWordsPatch(original: readonly DiaryWord[] | undefined, draft: readonly DiaryWord[]): { our_words?: DiaryWord[] }

type Intent = { action: string; args: Record<string, unknown>; target?: object }
type Attempt<T extends Intent> = T & { key: string; actor: string; status: 'sending' | 'unknown'; receiptOnly?: boolean }

export function diaryWriteRejected(error: unknown, confirming: boolean): boolean
export function createDiaryOperations<T extends Intent>(transport: {
  actor(): string
  newKey(): string
  tooLarge(attempt: Attempt<T>): boolean
  write(attempt: Attempt<T>): Promise<unknown>
  lookup(attempt: Attempt<T>): Promise<unknown>
}, changed?: () => void): {
  get(slot: string): Attempt<T> | undefined
  entries(): Attempt<T>[]
  run<R>(slot: string, intent: T): Promise<R>
}
