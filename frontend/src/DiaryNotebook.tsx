import { useEffect, useRef, useState } from 'react'
import { collectDiaryRequests, diaryFieldPatch, diaryFormFields, rebaseDiaryFields, diaryWordsPatch, storedDiaryWords, type DiaryWord } from '../../contracts/diary-operations.mjs'
import { api, ApiError, errorMessage, session } from './api'
import { runDiaryOperation, useDiaryAttempt, useDiaryAttempts } from './diary-operation'

type PinSummary = { total: number; qiaosheng: number; limit: number; qiaosheng_limit: number }
type Diary = {
  memory_id: string; original_title: string; text: string; excerpt?: string
  author: string; written_date: string; created_at: string; updated_at: string
  mood?: string | null; unread?: boolean; version: number; pinned: boolean; our_words?: DiaryWord[]; pin_summary?: PinSummary
}
type DiaryPage = { items: Diary[]; next_cursor?: Record<string, string> | null; pin_summary: PinSummary }
const AUTHORS: Record<string, string> = { qiaosheng: '宿主用户', jiaming: 'char', unknown: '作者待核实' }
const button = 'rounded-full border border-[#d9c995] px-3 py-1.5 text-sm text-[#1f3a68] disabled:opacity-40'
const field = 'w-full rounded-lg border border-[#e6dcc3] bg-[#fffdf7] px-3 py-2 text-sm text-[#33405f] outline-none focus:border-[#a8862c]'

function PinCount({ summary }: { summary?: PinSummary }) {
  return <p className="text-xs leading-relaxed text-[#8a7a52]">
    {summary ? `开窗日记 ${summary.total}/${summary.limit} 条，其中宿主用户 ${summary.qiaosheng}/${summary.qiaosheng_limit} 条。` : '开窗日记最多 10 条，其中宿主用户最多 5 条。'}
    char的日记没有单独名额限制。取消 pin 只移出开窗包，日记仍保留。
  </p>
}

function DiaryEditor({ diary, onSaved, onCancel }: {
  diary?: Diary; onSaved: (entry: Diary) => void; onCancel: (deleted?: boolean) => void
}) {
  const [record, setRecord] = useState(diary)
  const slot = record ? 'edit:' + record.memory_id : 'create'
  const attempt = useDiaryAttempt(slot)
  const initial = attempt?.draft ?? diaryFormFields(diary)
  const [title, setTitle] = useState(initial.title)
  const [text, setText] = useState(initial.text)
  const [mood, setMood] = useState(initial.mood)
  const [notifyAgain, setNotifyAgain] = useState(false)
  const originalWords = record ? storedDiaryWords(record.our_words) : []
  const [words, setWords] = useState<DiaryWord[]>(() => attempt?.draft?.words ?? originalWords ?? [])
  const [version, setVersion] = useState(diary?.version)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [conflict, setConflict] = useState(false)
  const [comparison, setComparison] = useState<{ latest: Diary; submittedWords?: DiaryWord[] }>()
  const latest = comparison?.latest
  const [recovery, setRecovery] = useState<'stale' | 'deleted' | null>(null)
  const [savedId, setSavedId] = useState<string | null>(null)
  const inflight = useRef(false)
  const locked = busy || !!attempt || recovery !== null
  const deleted = recovery === 'deleted'
  const savedDiaryDeleted = () => {
    setRecovery('deleted'); setConflict(false); setSavedId(null)
    setError('这篇日记已经删除。可以复制当前草稿，然后关闭。')
  }
  const updateWord = (index: number, patch: Partial<DiaryWord>) =>
    setWords(previous => previous.map((word, i) => i === index ? { ...word, ...patch } : word))
  const loadLatest = async () => {
    const target = savedId || record?.memory_id
    if (!target || inflight.current || attempt) return
    inflight.current = true; setBusy(true)
    try {
      const fresh = await api<Diary>('memory.diary.get', { memory_id: target })
      const freshWords = storedDiaryWords(fresh?.our_words)
      if (fresh?.memory_id !== target || !Number.isInteger(fresh.version)) throw new Error('日记读取结果不完整，请重试。')
      const wordChanges = diaryWordsPatch(originalWords, words).our_words
      if (!freshWords && (wordChanges || (!recovery && !conflict))) throw new Error('“我们的话”尚未完整载入，请重试读取。')
      if (recovery === 'stale' || !wordChanges) setWords(freshWords ?? [])
      setComparison({ latest: fresh, submittedWords: recovery === 'stale' ? wordChanges : undefined })
      const rebased = rebaseDiaryFields(record, { title, text, mood }, fresh)
      setTitle(rebased.title); setText(rebased.text); setMood(rebased.mood)
      setRecord(fresh); setVersion(fresh.version); setConflict(false)
      setRecovery(null); setSavedId(null)
      setError('已读取现有日记。你的草稿仍保留，请对照下方内容后再保存；后续修改会写入这一篇日记。')
    } catch (e) {
      if (e instanceof ApiError && e.code === 'DIARY_DELETED') savedDiaryDeleted()
      else setError(errorMessage(e))
    } finally { inflight.current = false; setBusy(false) }
  }
  const save = async () => {
    if (inflight.current || attempt?.status === 'sending' || conflict || recovery === 'stale' || deleted) return
    const wordPatch = diaryWordsPatch(originalWords, words)
    if (!attempt) {
      if (!title.trim() || !text.trim()) { setError('请填写标题和正文。'); return }
      if (wordPatch.our_words?.some(word => !word.text.trim())) { setError('请填写每句话，或移除空白行。'); return }
    }
    const changes = { ...diaryFieldPatch(record, { title, text, mood }), ...wordPatch,
      ...(record && notifyAgain ? { notify_again: true } : {}) }
    if (record && !attempt && !Object.keys(changes).length) { onSaved(record); return }
    inflight.current = true; setBusy(true); setError('')
    try {
      const saved = await runDiaryOperation<Diary>(slot, {
        action: record ? 'update' : 'create', target: record,
        draft: { title, text, mood, words },
        args: {
          ...(record ? { memory_id: record.memory_id, expected_version: version } : {}),
          ...changes,
        },
      })
      onSaved(saved)
    } catch (e) {
      if (e instanceof ApiError && ((e.code === 'OPERATION_REPLAY_STALE' && e.detail.deleted === true)
        || (record && e.code === 'NOT_FOUND' && (!attempt || e.detail.diary_operation_status === 'not_committed')))) {
        savedDiaryDeleted()
      } else if (e instanceof ApiError && e.code === 'OPERATION_REPLAY_STALE') {
        const target = typeof e.detail.memory_id === 'string' ? e.detail.memory_id : record?.memory_id
        setSavedId(target || null); setRecovery('stale')
        setError('这次保存已经完成，日记随后又有修改。请读取现有日记核对；你的草稿仍保留。')
      } else if (e instanceof ApiError && e.code === 'VERSION_CONFLICT') {
        setConflict(true); setError(errorMessage(e))
      } else {
        setError(errorMessage(e))
      }
    } finally { inflight.current = false; setBusy(false) }
  }
  return <form className="space-y-3 rounded-xl border border-[#e6dcc3] bg-[#fbf6e8] p-4" onSubmit={e => { e.preventDefault(); void save() }}
    onKeyDown={e => {
      if (e.nativeEvent.isComposing || e.nativeEvent.keyCode === 229 || e.key !== 'Enter') return
      if (e.metaKey || e.ctrlKey) { e.preventDefault(); void save() }
      else if (e.target instanceof HTMLInputElement) e.preventDefault()
    }}>
    <h3 className="serif text-lg text-[#1f3a68]">{record ? '编辑日记' : '写今天的日记'}</h3>
    <p className="text-xs text-[#8a7a52]">{record ? `最初写于 ${record.written_date}，作者和写入日保留。` : '保存时记录今天的日期（上海时间）。可以回忆过去，不能补填写入日期。'}</p>
    <label className="block text-sm text-[#1f3a68]">标题<input aria-label="日记标题" className={`${field} mt-1`} maxLength={30} value={title} onChange={e => setTitle(e.target.value)} readOnly={locked} required /></label>
    <label className="block text-sm text-[#1f3a68]">心情（可选）<input aria-label="日记心情" className={field} value={mood} maxLength={200}
      readOnly={locked} onChange={e => setMood(e.target.value)} /></label>
    <label className="block text-sm text-[#1f3a68]">正文<textarea aria-label="日记正文" className={`${field} mt-1 min-h-[180px] resize-y`} value={text} onChange={e => setText(e.target.value)} readOnly={locked} required /></label>
    <fieldset className="space-y-2" disabled={!originalWords}>
      <legend className="mb-2 text-sm text-[#1f3a68]">我们的话（可选，不需要绑定原文）</legend>
      {words.map((word, i) => <div key={word.word_id || `new-${i}`} className="space-y-1 rounded-lg border border-[#e6dcc3] p-2">
        <div className="flex items-center gap-2">
          <select disabled={locked} aria-label={`第 ${i + 1} 句话的说话人`} className={field} value={word.speaker} onChange={e => updateWord(i, { speaker: e.target.value as DiaryWord['speaker'] })}>
            <option value="qiaosheng">宿主用户</option><option value="jiaming">char</option>
          </select>
          <button type="button" disabled={locked} className="shrink-0 text-xs text-[#8a7a52] underline" onClick={() => setWords(previous => previous.filter((_, n) => n !== i))}>移除这句话</button>
        </div>
        <textarea readOnly={locked} aria-label={`第 ${i + 1} 句话`} className={field} rows={2} value={word.text} onChange={e => updateWord(i, { text: e.target.value })} />
      </div>)}
      <button type="button" disabled={locked} className={button} onClick={() => setWords(previous => [...previous, { speaker: 'qiaosheng', text: '' }])}>添加一句话</button>
    </fieldset>
    {record && <label className="flex items-center gap-2 text-sm text-[#1f3a68]">
      <input type="checkbox" checked={attempt ? attempt.args?.notify_again === true : notifyAgain}
        disabled={locked} onChange={e => setNotifyAgain(e.target.checked)}/>
      保存后再提醒对方
    </label>}
    {!originalWords && <p role="status" className="text-sm">“我们的话”尚未完整载入。
      {!conflict && !recovery && <button type="button" className={button} disabled={locked} onClick={() => void loadLatest()}>重新读取我们的话</button>}
    </p>}
    {error && <p role="alert" className="text-sm text-[#a8622c]">{error}</p>}
    {attempt?.status === 'unknown' && <p role="status">保存结果待确认，草稿仍可复制。可以暂时退出，回来后确认原操作。</p>}
    {conflict && <button type="button" disabled={busy} className={button} onClick={() => void loadLatest()}>读取新版本，保留草稿</button>}
    {recovery === 'stale' && savedId && <button type="button" disabled={busy} className={button} onClick={() => void loadLatest()}>读取已保存日记，保留草稿</button>}
    {latest && <details className="text-sm text-[#5a6480]" open>
      <summary>对照最新版本：{latest.original_title}</summary><p className="whitespace-pre-wrap">{latest.text}</p>
      {latest.mood && <p>心情：{latest.mood}</p>}
      {storedDiaryWords(latest.our_words)?.map(word => <p key={word.word_id}>{AUTHORS[word.speaker]}：{word.text}</p>)}
      {comparison?.submittedWords && <><p>原请求中的话语（{comparison.submittedWords.length} 条）</p>
        {comparison.submittedWords.map((word, i) => <p key={word.word_id ?? i} className="whitespace-pre-wrap">{AUTHORS[word.speaker]}：{word.text}</p>)}</>}
    </details>}
    <div className="flex flex-wrap gap-2">
      <button type="submit" disabled={busy || attempt?.status === 'sending' || conflict || recovery === 'stale' || deleted} className={`${button} bg-[#1f3a68] text-[#fffdf7]`}>{busy || attempt?.status === 'sending' ? '保存中…' : attempt ? '重试确认' : '保存日记'}</button>
      <button type="button" className={button} onClick={() => onCancel(deleted)}>{attempt ? '暂时退出' : deleted ? '关闭草稿' : '取消'}</button>
    </div>
  </form>
}

type DeleteRequest = {
  request_id: string; memory_id: string; original_title?: string; reason: string
  requester_principal: string; approver_principal: string; status: string; author?: string
}
type DeleteResult = { status: string; deleted?: boolean; request_id?: string }

function DiaryDeletion({ diary, request, onChanged }: {
  diary?: Diary; request?: DeleteRequest; onChanged: (deleted: boolean) => void
}) {
  const slot = request ? 'request:' + request.request_id : 'delete:' + diary!.memory_id
  const pending = useDiaryAttempt(slot)
  const [reason, setReason] = useState(String(pending?.args.reason || pending?.args.rejection_reason || ''))
  const [message, setMessage] = useState('')
  const busy = pending?.status === 'sending'
  const own = diary?.author === session.principal
  const approving = request?.approver_principal === session.principal
  const submit = async (action: 'delete' | 'approve' | 'reject' | 'withdraw') => {
    if (busy) return
    if (!pending) {
      if ((action === 'reject' || (action === 'delete' && !own)) && !reason.trim()) {
        setMessage('请填写理由。'); return
      }
      if ((action === 'approve' || (action === 'delete' && own)) && !window.confirm('确认彻底删除这篇日记？')) return
    }
    setMessage('')
    try {
      const result = await runDiaryOperation<DeleteResult>(slot, pending ?? {
        action: action === 'delete' ? 'delete' : action === 'withdraw' ? 'delete.withdraw' : 'delete.decide',
        target: request ?? diary,
        args: action === 'delete' ? { memory_id: diary!.memory_id, ...(!own ? { reason: reason.trim() } : {}) }
          : { request_id: request!.request_id, ...(action !== 'withdraw' ? { decision: action } : {}),
              ...(action === 'reject' ? { rejection_reason: reason.trim() } : {}) },
      })
      const labels: Record<string, string> = { pending_approval: '申请已提交，等待原作者审批。', withdrawn: '申请已撤回。',
        rejected: '申请已被拒绝。', superseded: '申请已结束。', approved: '申请已获批准。', deleted: '日记已删除。' }
      setMessage(labels[result.status] || result.status); onChanged(result.deleted === true)
    } catch (e) {
      setMessage(errorMessage(e))
      if (e instanceof ApiError && ['DELETION_ALREADY_DECIDED', 'NOT_FOUND', 'CONFLICT', 'OPERATION_REPLAY_STALE'].includes(e.code)) {
        onChanged((e.code === 'NOT_FOUND' || e.detail.deleted === true) && !!diary)
      }
    }
  }
  if (diary && !['qiaosheng', 'jiaming'].includes(diary.author)) return <p>作者待核实，暂不可删除。</p>
  return <div className="my-3 space-y-2 text-sm">
    {request && <p>{request.original_title || request.memory_id} · {AUTHORS[request.requester_principal]}申请删除：{request.reason}</p>}
    {((diary && !own) || (request && approving)) && <label className="block">{request ? '拒绝理由' : '删除申请理由'}
      <input className={field} maxLength={500} value={reason} readOnly={!!pending} onChange={e => setReason(e.target.value)} /></label>}
    <div className="flex flex-wrap gap-2">
      {pending ? <button className={button} disabled={busy} onClick={() => void submit('delete')}>{busy ? '正在提交…' : '重试确认'}</button>
        : diary ? <button className={button} disabled={busy} onClick={() => void submit('delete')}>{own ? '删除日记' : '申请删除'}</button>
        : approving ? <><button className={button} disabled={busy || !request?.author || !['qiaosheng', 'jiaming'].includes(request.author)} onClick={() => void submit('approve')}>同意删除</button>
          <button className={button} disabled={busy} onClick={() => void submit('reject')}>拒绝删除</button></>
        : <button className={button} disabled={busy} onClick={() => void submit('withdraw')}>撤回申请</button>}
    </div>
    {message && <p role="status">{message}</p>}
  </div>
}

export function DiaryDetail({ memoryId, onChanged, onClose, onRead }: {
  memoryId: string; onChanged: () => void | Promise<void>; onClose?: () => void; onRead?: (id: string) => void
}) {
  const [diary, setDiary] = useState<Diary | null>(null)
  const [editing, setEditing] = useState(false)
  const [gone, setGone] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const sequence = useRef(0)
  const pinSlot = 'pin:' + memoryId
  const pinAttempt = useDiaryAttempt(pinSlot)
  const editAttempt = useDiaryAttempt('edit:' + memoryId)
  const detailWords = storedDiaryWords(diary?.our_words)
  const load = async () => {
    const seq = ++sequence.current
    setBusy(true); setError('')
    try {
      const fresh = await api<Diary>('memory.diary.get', { memory_id: memoryId })
      if (fresh?.memory_id !== memoryId || typeof fresh.pinned !== 'boolean') throw new Error('日记读取结果不完整。')
      if (seq === sequence.current) { setDiary(fresh); onRead?.(memoryId) }
    } catch (e) {
      if (seq !== sequence.current) return
      setError(errorMessage(e))
      if (e instanceof ApiError && e.code === 'DIARY_DELETED') setGone(true)
    }
    finally { if (seq === sequence.current) setBusy(false) }
  }
  useEffect(() => { void load(); return () => { sequence.current++ } }, [memoryId])
  const pin = async () => {
    if (!diary || busy || pinAttempt?.status === 'sending') return
    setError('')
    try {
      const result = await runDiaryOperation<{ pinned: boolean; pin_summary: PinSummary }>(pinSlot, {
        action: 'pin', args: { memory_id: memoryId, pinned: !diary.pinned },
      })
      setDiary({ ...diary, pinned: result.pinned, pin_summary: result.pin_summary })
      void onChanged()
    } catch (e) {
      if (e instanceof ApiError && e.code === 'OPERATION_REPLAY_STALE') {
        setDiary(null)
        await load()
        void onChanged()
      } else setError(errorMessage(e))
    }
  }
  return <section className="min-h-0 overflow-y-auto p-4 text-[#33405f]">
    {onClose && <button type="button" className={`${button} float-right`} onClick={onClose}>关闭</button>}
    {busy && !diary && <p role="status">正在读取日记…</p>}
    {error && <p role="alert" className="my-2 text-sm text-[#a8622c]">{error}</p>}
    {gone && <p>日记已删除。</p>}
    {!diary && !busy && !gone && <button className={button} onClick={() => void load()}>重试读取</button>}
    {diary && (editing ? <DiaryEditor diary={(editAttempt?.target as Diary | undefined) ?? diary} onCancel={removed => {
      setEditing(false)
      if (removed) { setGone(true); setDiary(null); onClose?.(); void onChanged() }
    }} onSaved={saved => {
      setEditing(false)
      if (storedDiaryWords(saved.our_words) && typeof saved.pinned === 'boolean') setDiary(saved)
      else { setDiary(null); void load() }
      void onChanged()
    }} /> : <>
      <h2 className="serif mt-2 text-xl font-bold text-[#1f3a68]">{diary.original_title}</h2>
      <p className="my-2 text-xs text-[#8a7a52]">{AUTHORS[diary.author] || diary.author} · 写于 {diary.written_date}{diary.updated_at !== diary.created_at ? ' · 已编辑' : ''}</p>
      {diary.mood && <p className="mb-2 text-sm">心情：{diary.mood}</p>}
      <p className="whitespace-pre-wrap break-words text-[15px] leading-loose">{diary.text}</p>
      {!!detailWords?.length && <div className="mt-4 space-y-2 rounded-lg bg-[#fbf6e8] p-3"><h3 className="text-sm text-[#a8862c]">我们的话</h3>{detailWords.map(word => <p key={word.word_id} className="whitespace-pre-wrap text-sm"><strong>{AUTHORS[word.speaker]}：</strong>{word.text}</p>)}</div>}
      {!detailWords && <p className="text-sm">“我们的话”尚未完整载入。<button className={button} disabled={busy} onClick={() => void load()}>重试读取</button></p>}
      <div className="my-4 flex flex-wrap gap-2">
        {diary.author === session.principal && <button className={button} disabled={busy || editAttempt?.status === 'sending'} onClick={() => setEditing(true)}>{editAttempt ? '恢复待确认编辑' : '编辑日记'}</button>}
        <button className={button} disabled={busy || pinAttempt?.status === 'sending'} aria-pressed={diary.pinned} onClick={() => void pin()}>{pinAttempt ? '确认 pin 操作' : diary.pinned ? '取消 pin' : 'pin 到开窗包'}</button>
      </div>
      <DiaryDeletion diary={diary} onChanged={removed => {
        if (removed) { setGone(true); setDiary(null); onClose?.() }
        void onChanged()
      }} />
      <PinCount summary={diary.pin_summary} />
      <p className="mt-2 text-xs text-[#8a7a52]">已 pin 的日记会带入下一次开窗包。删除对方的日记须由原作者审批。</p>
    </>)}
  </section>
}

export default function DiaryNotebook({ onChanged }: { onChanged: () => void | Promise<void> }) {
  const [author, setAuthor] = useState('')
  const [pinnedOnly, setPinnedOnly] = useState(false)
  const [unreadOnly, setUnreadOnly] = useState(false)
  const [requests, setRequests] = useState<DeleteRequest[]>([])
  const [items, setItems] = useState<Diary[]>([])
  const [cursor, setCursor] = useState<Record<string, string> | null>(null)
  const [summary, setSummary] = useState<PinSummary>()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [writing, setWriting] = useState(false)
  const [draftToResume, setDraftToResume] = useState<Diary>()
  const createAttempt = useDiaryAttempt('create')
  const pendingEdits = useDiaryAttempts('update')
  const pendingDeletes = useDiaryAttempts('delete')
  const pendingDecisions = useDiaryAttempts('delete.decide')
  const pendingWithdrawals = useDiaryAttempts('delete.withdraw')
  const [openId, setOpenId] = useState<string | null>(null)
  const sequence = useRef(0)
  const load = async (append = false) => {
    const seq = ++sequence.current
    setBusy(true); setError('')
    try {
      const [page, approvals] = await Promise.all([api<DiaryPage>('memory.diary.list', { limit: 50, ...(author ? { author } : {}), ...(pinnedOnly ? { pinned: true } : {}), ...(unreadOnly ? { unread_only: true } : {}), ...(append && cursor ? { cursor } : {}) }),
        append ? null : collectDiaryRequests<DeleteRequest>(cursor => api('memory.diary.delete.list', { status: 'pending', cursor }))])
      if (seq !== sequence.current) return
      setItems(previous => append ? [...previous, ...page.items] : page.items)
      setCursor(page.next_cursor || null); setSummary(page.pin_summary)
      if (approvals) setRequests(approvals)
    } catch (e) { if (seq === sequence.current) setError(errorMessage(e)) }
    finally { if (seq === sequence.current) setBusy(false) }
  }
  useEffect(() => { setItems([]); setCursor(null); void load(); return () => { sequence.current++ } }, [author, pinnedOnly, unreadOnly])
  const changed = () => { void load(); void onChanged() }
  const approvals = new Map(requests.map(request => [request.request_id, request]))
  for (const pending of [...pendingDecisions, ...pendingWithdrawals]) {
    const request = pending.target as DeleteRequest | undefined
    if (request && !approvals.has(request.request_id)) approvals.set(request.request_id, request)
  }
  return <section className="space-y-4 pb-4">
    <div className="flex flex-wrap items-center justify-between gap-3"><h2 className="serif text-xl font-bold text-[#1f3a68]">我们的日记</h2><button className={button} disabled={createAttempt?.status === 'sending'} onClick={() => { setDraftToResume(undefined); setWriting(true) }}>{createAttempt ? '恢复待确认日记' : '写今天的日记'}</button></div>
    <p className="text-sm text-[#8a7a52]">双方都可以写日记，各自编辑自己的日记。删除对方的日记须提交理由并由原作者审批。</p>
    <PinCount summary={summary} />
    {approvals.size > 0 && <section><h3>待处理的删除申请</h3>{[...approvals.values()].map(request =>
      <DiaryDeletion key={request.request_id} request={request} onChanged={changed} />)}</section>}
    {!writing && pendingEdits.map(pending => {
      const diary = pending.target as Diary
      return <button key={diary.memory_id} className={button} disabled={pending.status === 'sending'} onClick={() => {
        setDraftToResume(diary); setWriting(true)
      }}>恢复编辑「{diary.original_title}」</button>
    })}
    {pendingDeletes.filter(pending => !items.some(item => item.memory_id === pending.args.memory_id)).map(pending =>
      <section key={String(pending.args.memory_id)}>
        <p>确认「{(pending.target as Diary).original_title}」的删除操作</p>
        <DiaryDeletion diary={pending.target as Diary} onChanged={changed} />
      </section>)}
    {writing && <DiaryEditor key={draftToResume?.memory_id ?? 'new'} diary={draftToResume}
      onCancel={() => setWriting(false)} onSaved={() => { setWriting(false); changed() }} />}
    <div className="flex flex-wrap gap-2">
      {[['', '全部日记'], ['qiaosheng', '宿主用户的日记'], ['jiaming', 'char的日记']].map(([value, label]) => <button key={value} className={`${button} ${author === value ? 'bg-[#f3e6c2]' : ''}`} aria-pressed={author === value} onClick={() => setAuthor(value)}>{label}</button>)}
      <button className={`${button} ${pinnedOnly ? 'bg-[#f3e6c2]' : ''}`} aria-pressed={pinnedOnly} onClick={() => setPinnedOnly(value => !value)}>只看已 pin</button>
      <button className={`${button} ${unreadOnly ? 'bg-[#f3e6c2]' : ''}`} aria-pressed={unreadOnly} onClick={() => setUnreadOnly(value => !value)}>只看未读</button>
      <button className={button} disabled={busy} onClick={() => void load()}>刷新</button>
    </div>
    {error && <p role="alert" className="text-sm text-[#a8622c]">{error}</p>}
    {busy && <p role="status" className="text-sm text-[#8a7a52]">正在读取…</p>}
    {!busy && !items.length && !error && <p className="py-6 text-center text-sm text-[#8a7a52]">这里还没有日记。</p>}
    {items.map(item => <article key={item.memory_id} className="border-t border-[#e6dcc3] pt-3">
      <button className="w-full text-left" onClick={() => setOpenId(openId === item.memory_id ? null : item.memory_id)} aria-expanded={openId === item.memory_id}>
        <strong className="serif text-[#1f3a68]">{item.original_title}</strong>
        <span className="ml-2 text-xs text-[#a8862c]">{AUTHORS[item.author] || item.author} · {item.written_date}{item.pinned ? ' · 已 pin' : ''}{item.unread ? ' · 未读' : ''}</span>
        <p className="mt-1 line-clamp-3 text-sm text-[#4a5675]">{item.excerpt || item.text}</p>
      </button>
      {openId === item.memory_id && <DiaryDetail memoryId={item.memory_id} onChanged={changed}
        onRead={id => setItems(rows => rows.map(row => row.memory_id === id ? { ...row, unread: false } : row))} />}
    </article>)}
    {cursor && <button className={button} disabled={busy} onClick={() => void load(true)}>加载更多日记</button>}
  </section>
}
